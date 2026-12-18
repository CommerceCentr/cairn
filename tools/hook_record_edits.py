"""Автоматичний запис правок у сховище: хук, а не дисциплінa агента.

Проблема, виміряна на цьому ж проєкті: у журналі сесії Claude Code було
**0 мутацій `cairn_unified/verification.py`**, хоча коміт `d820af9` змінив
саме цей файл. Причина не в Cairn: правки вносились `python`-скриптами
через оболонку, а матриця можливостей джерела чесно оголошує
`claude_code: mutation = "partial:write_edit_only"`. Журнал бачить лише
правки інструментами редагування, а не те, що зробила оболонка.

Вимагати від людини «редагуй лише інструментом» — перекласти дефект
обліку на користувача. Тому облік бере на себе Git: він знає про зміну
файла незалежно від того, хто і чим її зробив.

Запускається хуком після кожного виклику інструмента. Порівнює робоче
дерево з попереднім зрізом і кладе знайдені правки ТИМ САМИМ конвеєром,
що й `tools/index_agent_history.py` (`compaction_link.link_mutations`), а
не власним шляхом запису: два шляхи розійшлися б.

Черга замість «зберегти й забути». Дефект, виміряний 2026-12-18 у робочому
сховищі: 5 правок (09:02-09:05) не потрапили до сховища. Зріз зберігався
ПІСЛЯ порівняння, але ДО привʼязки; якщо вузла ще не було (новий файл
індексується лише після коміту, `no_indexed_node_for_changed_paths`) або
привʼязка падала, правку вже вважали баченою, а після коміту шлях зникав із
`git status` і повернення до нього не було. Так само на `migration_required`.
Тепер у ТОМУ САМОМУ знімку лежить черга `__pending__`: події з
`queued_at`. Один атомарний запис тримає знімок і чергу узгодженими. Знімок
із чергою пишеться ДО відкриття сховища; з черги знімаються лише події,
що привʼязані (або відкинуті з названою причиною). `node_not_indexed`
лишається в черзі; прострочені (понад 14 днів) і понад стелю 5000
видаляються з рядком у `hook_edits.log` — втрата завжди видима.

Ніколи не ламає роботу агента: будь-яка помилка -> код 0 і запис у
`.cairn/runtime/hook_edits.log`.

    python tools/hook_record_edits.py --root . --repo . --verbose
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import subprocess
import sys
import time
import traceback
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

SNAPSHOT = "hook_snapshot.json"
LOG = "hook_edits.log"
LOCK = "hook_snapshot.lock"
SNAPSHOT_LOCK_WAIT = 10.0             # секунди очікування замка знімка
REPLACE_RETRY_WAIT = 2.0              # секунди повторів os.replace (Windows)
SEQ_KEY = "__seq__"
PENDING_KEY = "__pending__"
PENDING_MAX_AGE = 14 * 24 * 3600      # секунди; старіше -> видалено з рядком у лозі
PENDING_CAP = 5000                    # стеля черги; найстаріші йдуть першими
# Коди відкриття сховища, після яких правка лишається в черзі до наступного запуску.
OPEN_RETRY_CODES = ("migration_required", "store_locked", "store_lock_unavailable")


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    return done.stdout if done.returncode == 0 else ""


def changed_paths(repo: Path) -> list[str]:
    """Шляхи, які Git вважає зміненими або невідстежуваними.

    Беремо саме у Git, а не з аргументів інструмента: аргумент знає лише
    про `Edit`, а `--porcelain` бачить і те, що записав скрипт.
    """
    out = _git(repo, "status", "--porcelain=v1", "--untracked-files=all")
    paths = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        name = line[3:].strip().strip('"')
        if " -> " in name:                      # перейменування
            name = name.split(" -> ", 1)[1]
        paths.append(name)
    return paths


def digest(repo: Path, rel: str) -> str:
    target = repo / rel
    try:
        if not target.is_file():
            return "absent"
        return hashlib.sha256(target.read_bytes()).hexdigest()
    except OSError:
        return "unreadable"


class SnapshotLockTimeout(Exception):
    """Замок знімка не отримано за SNAPSHOT_LOCK_WAIT."""


@contextlib.contextmanager
def snapshot_lock(runtime: Path):
    """Ексклюзивний міжпроцесний замок `runtime/hook_snapshot.lock`.

    Береться ЛИШЕ на «прочитати знімок -> порахувати -> записати»; ніколи на
    відкриття сховища чи привʼязку (вони тривають секунди). Той самий
    `_NonBlockingLock`, що й замок писаря сховища; тут лише очікування.
    """
    from cairn_unified.zones import _NonBlockingLock
    deadline = time.monotonic() + SNAPSHOT_LOCK_WAIT
    path = runtime / LOCK
    while True:
        lock = _NonBlockingLock(path)
        try:
            lock.__enter__()
        except OSError:
            lock = None
        if lock is not None and lock.held:
            break
        if time.monotonic() >= deadline:
            raise SnapshotLockTimeout(str(path))
        time.sleep(0.02)
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def load_snapshot(runtime: Path) -> dict:
    """Знімок із диска. Відсутній -> {}. Зіпсований -> перейменовано в
    `hook_snapshot.corrupt-<мітка>.json` з рядком у лозі, далі порожній."""
    path = runtime / SNAPSHOT
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("snapshot is not an object")
        return data
    except ValueError as exc:
        stamp = time.strftime("%Y%m%dT%H%M%S") + f"{int(time.time() * 1000) % 1000:03d}"
        target = runtime / f"hook_snapshot.corrupt-{stamp}.json"
        try:
            os.replace(path, target)
            _log_line(runtime.parent.parent,
                      f"snapshot_corrupt: renamed to {target.name} ({exc})")
        except OSError as rename_exc:
            _log_line(runtime.parent.parent,
                      f"snapshot_corrupt: rename failed ({rename_exc})")
        return {}


def save_snapshot(runtime: Path, data: dict) -> None:
    """Атомарний запис: унікальне імʼя тимчасового файла на процес, повтори
    `os.replace` при PermissionError (Windows) до REPLACE_RETRY_WAIT."""
    runtime.mkdir(parents=True, exist_ok=True)
    tmp = runtime / f"{SNAPSHOT}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    target = runtime / SNAPSHOT
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True),
                       encoding="utf-8")
        deadline = time.monotonic() + REPLACE_RETRY_WAIT
        while True:
            try:
                os.replace(tmp, target)
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def canonical_events(repo: Path, diffs: list[str], session_id: str,
                     base_seq: int) -> list[dict]:
    """Канонічні події мутацій — та сама форма, що в `adapters.normalize`."""
    stamp = time.time()
    events = []
    for index, rel in enumerate(sorted(diffs)):
        seq = base_seq + index
        events.append({
            "event_id": f"hook:{session_id}:{seq}",
            "kind": "mutation",
            "path": str((repo / rel).resolve()),
            "seq": seq,
            "ts": stamp,
            "session_id": session_id,
            "message_id": f"hook:{session_id}:{seq}",
            "text": "",
            # Правка вже на диску — зріз порівнює вміст ПІСЛЯ запису, тож
            # незавершених мутацій цей шлях не породжує. Без цього поля
            # класифікатор віддавав `mutation_not_completed` для всіх.
            "status": "completed",
            # Межа названа в ДАНИХ, не лише в документації: хук знає, ЩО
            # змінилось, і не знає, який саме фрагмент тексту переписано.
            "evidence_scope": "file",
            "evidence_origin": "git_worktree_hook",
        })
    return events


def _log_line(root: Path, text: str) -> None:
    runtime = Path(root) / ".cairn" / "runtime"
    try:
        runtime.mkdir(parents=True, exist_ok=True)
        with (runtime / LOG).open("a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%dT%H:%M:%S") + " " + text + "\n")
    except OSError:
        pass


def _expire(pending: list[dict], now: float) -> tuple[list[dict], list[dict]]:
    """Розділити чергу на живу й прострочену (за віком, потім за стелею)."""
    fresh, dropped = [], []
    for ev in pending:
        queued = ev.get("queued_at")
        age_ok = isinstance(queued, (int, float)) and now - queued <= PENDING_MAX_AGE
        (fresh if age_ok else dropped).append(ev)
    if len(fresh) > PENDING_CAP:
        fresh.sort(key=lambda e: (e.get("queued_at") or 0, int(e.get("seq") or 0)))
        excess = len(fresh) - PENDING_CAP
        dropped.extend(fresh[:excess])
        fresh = fresh[excess:]
    return fresh, dropped


def _log_dropped(root: Path, dropped: list[dict], why: str) -> None:
    if dropped:
        paths = sorted({str(ev.get("path")) for ev in dropped})
        _log_line(root, f"pending_dropped({why}): count={len(dropped)} "
                        f"paths={json.dumps(paths, ensure_ascii=False)}")


def _pending_of(snapshot: dict) -> list[dict]:
    raw = snapshot.get(PENDING_KEY)
    return [ev for ev in raw if isinstance(ev, dict)] if isinstance(raw, list) else []


def run(root: Path, repo: Path, session_id: str) -> dict:
    from cairn_unified import compaction_link
    from cairn_unified.code import git as gitmod
    from cairn_unified.errors import CairnError
    from cairn_unified.store import Store

    runtime = Path(root) / ".cairn" / "runtime"
    now = time.time()

    # (1)-(3) Читання знімка, різниця й запис знімка з чергою — під замком
    # знімка, БЕЗ сховища: далі що завгодно може впасти, правка вже в черзі.
    try:
        with snapshot_lock(runtime):
            snapshot = load_snapshot(runtime)
            current = {rel: digest(repo, rel) for rel in changed_paths(repo)}
            diffs = [rel for rel, sha in current.items() if snapshot.get(rel) != sha]
            raw_seq = snapshot.get(SEQ_KEY)
            base = int(raw_seq) if isinstance(raw_seq, int) else 0
            events = canonical_events(repo, diffs, session_id, base + 1) if diffs else []
            for ev in events:
                ev["queued_at"] = now
            pending, expired = _expire(_pending_of(snapshot) + events, now)
            _log_dropped(root, expired, "expired")
            save_snapshot(runtime, {**current, SEQ_KEY: base + len(events),
                                    PENDING_KEY: pending})
    except SnapshotLockTimeout:
        # Нічого не записано: різницю знайде наступний запуск.
        _log_line(root, "snapshot_lock_timeout")
        return {"changed": 0, "queued": 0, "linked": 0, "still_pending": 0,
                "dropped": 0, "reason": "snapshot_lock_timeout"}
    report = {"changed": len(diffs), "queued": len(events), "linked": 0,
              "still_pending": len(pending), "dropped": len(expired)}

    # (4) Хук не мігрує: перебудова триває хвилини, а хук має відповісти за
    # секунди. Черга лишається, наступний запуск спробує знову.
    try:
        store = Store.open(root, migrate=False)
    except CairnError as exc:
        if exc.code not in OPEN_RETRY_CODES:
            raise
        _log_line(root, f"{exc.code}: {exc.message} (у черзі {len(pending)})")
        return {**report, "reason": exc.code}
    if not pending:
        return {**report, "reason": "no_change_since_snapshot"}

    # (5) Готові до ребра — за сесіями; решта — за причиною.
    repo_id = gitmod.identity(repo)["id"]
    ready, unresolved = compaction_link.mutation_readiness(
        store, pending, repo_id, (str(repo),))
    groups: dict[str, list[dict]] = {}
    for event, _path, _resolved in ready:
        groups.setdefault(str(event.get("session_id") or session_id), []).append(event)
    actor = {"kind": "agent", "id": "claude_code"}
    done: set[str] = set()
    linked_total = 0
    last_session = ""
    retry_reason = ""
    for sid, group in sorted(groups.items()):
        try:
            group_ids = {str(ev["event_id"]) for ev in group}
            scope = sorted({str(node["stable_key"])
                            for ev, _p, resolved in ready
                            if str(ev["event_id"]) in group_ids for node in resolved})
            tail = max(int(ev.get("seq") or 0) for ev in group)
            descriptor = {"message_id": f"hook:{sid}:tail",
                          "seq": tail,
                          "summary": "",
                          "keep_id": "",
                          # Починається з `no_`, тому верифікатор знає: компактації
                          # в джерелі немає за побудовою, а не загублена.
                          "reason": "no_compaction_hook_recorded"}
            session = compaction_link.session_object(
                store, session_id=sid, compaction=descriptor, repo_id=repo_id,
                actor=actor, scope=scope, source_kind="claude_code",
                session_source="claude_code", source_ref=f"{sid}.jsonl",
                opencode_db="")
            linked = compaction_link.link_mutations(
                store, events=group, session_obj_id=session["id"], repo_id=repo_id,
                repo_path=(str(repo),), actor=actor, compact_relations=True)
            linked_total += len(linked.get("links") or [])
            last_session = session["id"][:16]
            done |= group_ids          # лише після успіху link_mutations

        except CairnError as exc:
            if exc.code not in OPEN_RETRY_CODES:
                raise
            _log_line(root, f"{exc.code}: {exc.message} (привʼязка перервана, "
                            f"у черзі лишається)")
            retry_reason = exc.code
            break

    drop_reasons = {str(u.get("event_id")): str(u.get("reason"))
                    for u in unresolved if u.get("reason") != "node_not_indexed"}
    for event_id, reason in sorted(drop_reasons.items()):
        _log_line(root, f"pending_dropped(unresolved): event_id={event_id} "
                        f"reason={reason}")

    # (6) Знімаємо з черги лише обраховане; знімок перечитуємо ПІД ЗАМКОМ, щоб
    # запис не стер події, додані паралельним викликом.
    remove = done | set(drop_reasons)
    try:
        with snapshot_lock(runtime):
            fresh = load_snapshot(runtime)
            left = [ev for ev in _pending_of(fresh)
                    if str(ev.get("event_id")) not in remove]
            if len(left) != len(_pending_of(fresh)):
                save_snapshot(runtime, {**fresh, PENDING_KEY: left})
    except SnapshotLockTimeout:
        # Події лишились у черзі; повторна привʼязка ідемпотентна за event_id.
        _log_line(root, "snapshot_lock_timeout")
        left = pending
        report["reason"] = "snapshot_lock_timeout"
    report.update({"linked": linked_total, "still_pending": len(left),
                   "dropped": report["dropped"] + len(drop_reasons),
                   "unresolved": len(unresolved)})
    if last_session:
        report["session"] = last_session
    if "reason" not in report:
        report["reason"] = (retry_reason if retry_reason
                            else "linked" if groups
                            else "no_indexed_node_for_changed_paths")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hook_record_edits")
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--session", default="")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    session_id = args.session
    if not session_id and not sys.stdin.isatty():
        try:
            payload = json.loads(sys.stdin.read() or "{}")
            session_id = str(payload.get("session_id") or "")
        except ValueError:
            session_id = ""
    session_id = session_id or "unknown-session"

    root, repo = args.root.resolve(), args.repo.resolve()
    try:
        report = run(root, repo, session_id)
        if args.verbose:
            print(json.dumps(report, ensure_ascii=False))
    except Exception:              # noqa: BLE001 — хук не має права ламати сесію
        runtime = root / ".cairn" / "runtime"
        try:
            runtime.mkdir(parents=True, exist_ok=True)
            with (runtime / LOG).open("a", encoding="utf-8") as fh:
                fh.write("--- " + time.strftime("%Y-%m-%dT%H:%M:%S") + "\n")
                fh.write(traceback.format_exc())
        except OSError:
            pass
        if args.verbose:
            print(json.dumps({"error": "logged"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
