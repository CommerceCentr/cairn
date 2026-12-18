"""Дешеве відкриття сховища, ledger_diverged, атомарна перебудова, замок міграції.

Запуск:  python tests/test_unified_store_open.py

Кожна перевірка здатна впасти: «замок зайнятий» — це справжнє друге
зʼєднання в окремому процесі, «обрив» — справжній виняток посеред перебудови,
«журнал підмінено» — справжній запис у файл журналу повз базу.
Падіння однієї перевірки не зупиняє решту — вердикт у кінці.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import cairn_unified  # noqa: E402
from cairn_unified import ledger, projections  # noqa: E402
from cairn_unified.canon import payload_hash, prefixed, utcnow, iso  # noqa: E402
from cairn_unified.errors import CairnError  # noqa: E402
from cairn_unified.ontology import DB_SCHEMA_VERSION  # noqa: E402
from cairn_unified.store import Store  # noqa: E402

SYSTEM = {"kind": "system", "id": "open-test"}


def ok(name: str, condition: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if condition else 'FAIL'} {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        raise AssertionError(name)


def env() -> dict:
    result = dict(os.environ)
    result["PYTHONPATH"] = str(ROOT)
    result["PYTHONIOENCODING"] = "utf-8"
    result["PYTHONDONTWRITEBYTECODE"] = "1"
    return result


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree(path: Path) -> dict:
    if not path.exists():
        return {}
    # JSON порівнюється за змістом: живий запис зберігає порядок ключів
    # виклику, а перебудова з журналу — канонічний (відсортований).
    return {p.relative_to(path).as_posix():
            json.dumps(json.loads(p.read_text(encoding="utf-8")), sort_keys=True)
            for p in sorted(path.rglob("*")) if p.is_file()}


class Case:
    def __init__(self) -> None:
        import shutil
        self._rm = shutil.rmtree
        self.temp = Path(tempfile.mkdtemp(prefix="cairn-open-"))
        self.root = self.temp / "p"
        self.root.mkdir()
        Store(self.root).init()
        self.store = Store.open(self.root)
        for index in range(3):
            self.object(f"obj-{index}")

    @property
    def ledger(self) -> Path:
        return ledger.ledger_path(self.root)

    @property
    def db(self) -> Path:
        return self.store.db_path

    def object(self, name: str) -> dict:
        body = {"id": name, "object_type": "decision", "lifecycle_state": "accepted",
                "title": f"title {name}", "summary": f"summary {name}", "trust_class": "human_decision"}
        return self.store.mutate(lambda con: self.store.append(
            con, "object.upserted", name, body, SYSTEM))

    def forge(self, name: str = "forged") -> dict:
        """Валідний рядок журналу повз базу: так виглядає падіння між журналом і COMMIT."""
        last = ledger.read_events(self.ledger)[-1]
        payload = {"id": name}
        stamp = iso(utcnow())
        event = {
            "event_id": prefixed("evt"), "seq": int(last["seq"]) + 1, "event_type": "agent.upserted",
            "schema_version": "2.0", "aggregate_id": name, "actor": SYSTEM,
            "occurred_at": stamp, "recorded_at": stamp, "causation_id": None,
            "correlation_id": None, "idempotency_key": None, "payload": payload,
            "payload_hash": payload_hash(payload), "prev_hash": last["chain_hash"],
            "integrity_version": 2,
        }
        event["chain_hash"] = ledger.chain_hash(
            last["chain_hash"], event["seq"], event["event_id"], event["event_type"],
            event["payload_hash"], event)
        ledger.append_line(self.ledger, event)
        return event

    def events_in_db(self) -> int:
        return self.store.read_one("SELECT COUNT(*) AS n FROM events")["n"]

    def set_version(self, version: int) -> None:
        con = sqlite3.connect(str(self.db))
        try:
            con.execute("UPDATE schema_meta SET version = ?", (version,))
            con.commit()
        finally:
            con.close()

    def stored_version(self) -> int:
        return Store(self.root).schema_state()["stored"]

    def open_in_subprocess(self, timeout: float = 40) -> tuple[subprocess.CompletedProcess, float]:
        code = ("import sys; from pathlib import Path; from cairn_unified.store import Store; "
                "Store.open(Path(sys.argv[1])); print('opened')")
        started = time.monotonic()
        done = subprocess.run([sys.executable, "-c", code, str(self.root)], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", env=env(),
                              cwd=str(ROOT), timeout=timeout)
        return done, time.monotonic() - started

    def close(self) -> None:
        self._rm(self.temp, ignore_errors=True)


def run_case(name: str, fn, results: list) -> None:
    print(f"\n{name}")
    case = Case()
    try:
        fn(case)
        results.append((name, True))
    except Exception:                                    # noqa: BLE001 — збираємо всі падіння
        traceback.print_exc(limit=3)
        results.append((name, False))
    finally:
        case.close()


class WriteLock:
    """Друге зʼєднання, що тримає замок на запис, як довга транзакція індексу."""

    def __init__(self, db: Path) -> None:
        self.con = sqlite3.connect(str(db), timeout=5, isolation_level=None)

    def __enter__(self):
        self.con.execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.con.execute("ROLLBACK")
        finally:
            self.con.close()


# --- 1-6 ---------------------------------------------------------------------

def s1_open_without_write_lock(case: Case) -> None:
    with WriteLock(case.db):
        done, elapsed = case.open_in_subprocess()
    ok("відкриття актуального сховища під чужим замком записує успішно",
       done.returncode == 0 and "opened" in done.stdout,
       f"код {done.returncode}; {elapsed:.1f} с; {done.stderr.strip()[-160:]}")
    ok("і не чекає busy_timeout", elapsed < 4.5, f"{elapsed:.1f} с")


def s2_open_does_not_read_ledger(case: Case) -> None:
    original = ledger.read_events

    def boom(*args, **kwargs):
        raise AssertionError("відкриття прочитало весь журнал")
    ledger.read_events = boom
    try:
        opened = Store.open(case.root)
    finally:
        ledger.read_events = original
    ok("Store.open на актуальному сховищі не читає журнал цілком", opened is not None)


def s3_locked_error_not_masked(case: Case) -> None:
    case.forge("tail-one")
    with WriteLock(case.db):
        done, _elapsed = case.open_in_subprocess()
    text = done.stderr + done.stdout
    ok("відкриття із хвостом і зайнятим замком падає", done.returncode != 0, f"код {done.returncode}")
    ok("у помилці названо замок", "locked" in text, text.strip()[-200:])
    ok("помилка замка не замаскована", "cannot rollback" not in text, text.strip()[-200:])
    ok("після звільнення замка хвіст докладено", Store.open(case.root).read_one(
        "SELECT 1 AS x FROM agents WHERE id = 'tail-one'") is not None)


def s4_orphan_tail_applied_exactly_once(case: Case) -> None:
    before = case.events_in_db()
    event = case.forge("orphan")
    result = Store.open(case.root)
    ok("докладено рівно один рядок", result.read_one("SELECT COUNT(*) AS n FROM events")["n"] == before + 1)
    ok("проєкція застосована", result.read_one("SELECT 1 AS x FROM agents WHERE id = 'orphan'") is not None)
    again = Store.open(case.root)
    ok("повторне відкриття нічого не докладає",
       again.read_one("SELECT COUNT(*) AS n FROM events")["n"] == before + 1)
    ok("seq і хеш у базі збігаються з журналом", again.read_one(
        "SELECT chain_hash FROM events WHERE event_id = ?", (event["event_id"],))["chain_hash"]
       == event["chain_hash"])


def _expect_diverged(case: Case, what: str) -> None:
    try:
        Store.open(case.root)
    except CairnError as exc:
        ok(what, exc.code == "ledger_diverged", f"код {exc.code}")
        return
    ok(what, False, "відкрилось мовчки")


def s5_missing_last_event_is_loud(case: Case) -> None:
    data = case.ledger.read_bytes()
    cut = data.rstrip(b"\n").rfind(b"\n") + 1
    case.ledger.write_bytes(data[:cut])
    _expect_diverged(case, "події, що є в базі й зникла з журналу, -> ledger_diverged")


def s6_replaced_last_line_is_loud(case: Case) -> None:
    data = case.ledger.read_bytes()
    marker = b'"chain_hash":"'
    at = data.rfind(marker) + len(marker)
    flipped = b"0" if data[at:at + 1] != b"0" else b"1"
    case.ledger.write_bytes(data[:at] + flipped + data[at + 1:])
    ok("довжина журналу не змінилась", len(case.ledger.read_bytes()) == len(data))
    _expect_diverged(case, "рядок тієї самої довжини, інший хеш -> ledger_diverged")


def s6b_fork_after_junction_is_loud(case: Case) -> None:
    """Хвіст, що не стикується з записаною головою, не докладається мовчки."""
    event = case.forge("good")
    lines = case.ledger.read_bytes().splitlines(keepends=True)
    forged = json.loads(lines[-1])
    forged["prev_hash"] = "f" * 64
    lines[-1] = (json.dumps(forged, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()
    case.ledger.write_bytes(b"".join(lines))
    ok("підготовлено хвіст із розривом", event["seq"] == forged["seq"])
    _expect_diverged(case, "розрив стику -> ledger_diverged")


def s7_ledger_state_tracks_appends(case: Case) -> None:
    state = case.store.read_one("SELECT * FROM ledger_state")
    events = ledger.read_events(case.ledger)
    ok("ledger_state є й дорівнює розміру журналу", state is not None
       and state["size"] == case.ledger.stat().st_size, str(dict(state) if state else None))
    ok("останній seq і хеш збігаються", state["last_seq"] == events[-1]["seq"]
       and state["last_chain_hash"] == events[-1]["chain_hash"])

    def batch(con):
        for name in ("b1", "b2", "b3"):
            case.store.append(con, "agent.upserted", name, {"id": name}, SYSTEM)
    case.store.mutate(batch, batch_ledger=True)
    state = case.store.read_one("SELECT * FROM ledger_state")
    events = ledger.read_events(case.ledger)
    ok("після пакетного запису стан слідує за журналом", state["size"] == case.ledger.stat().st_size
       and state["last_seq"] == events[-1]["seq"] == len(events))
    last_line = case.ledger.read_bytes()[state["last_offset"]:state["last_offset"] + state["last_length"]]
    ok("зсув і довжина вказують на останній рядок",
       json.loads(last_line)["chain_hash"] == state["last_chain_hash"])
    case.store.rebuild()
    again = case.store.read_one("SELECT * FROM ledger_state")
    ok("перебудова відновлює той самий стан", dict(again) == dict(state))


# --- міграція, замок, атомарність --------------------------------------------

def s8_hook_does_not_migrate(case: Case) -> None:
    import hook_record_edits as hook
    case.set_version(DB_SCHEMA_VERSION - 1)
    log = case.root / ".cairn" / "runtime" / hook.LOG
    snapshot = case.root / ".cairn" / "runtime" / hook.SNAPSHOT
    code = hook.main(["--root", str(case.root), "--repo", str(case.root), "--session", "s1"])
    ok("хук завершується кодом 0", code == 0)
    ok("схема не мігрована", case.stored_version() == DB_SCHEMA_VERSION - 1, str(case.stored_version()))
    ok("резервної копії немає", not list(case.db.parent.glob("*.bak")))
    # Свідома зміна (черга __pending__): знімок пишеться ДО відкриття сховища,
    # тож на migration_required він існує, але без жодної правки в черзі,
    # бо тека-фікстура не є репозиторієм і змінених шляхів немає.
    saved = json.loads(snapshot.read_text(encoding="utf-8")) if snapshot.exists() else {}
    ok("знімок хука не губить правок (черга порожня, бо правок не було)",
       saved.get(hook.PENDING_KEY, []) == [], str(saved)[:120])
    lines = [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()] if log.exists() else []
    ok("у лозі рівно один рядок про міграцію", len(lines) == 1 and "migrat" in lines[0].lower(),
       str(lines)[:200])


def s9_migration_runs_and_keeps_ledger(case: Case) -> None:
    before = sha(case.ledger)
    objects = tree(case.root / ".cairn" / "objects")
    events = case.events_in_db()
    case.set_version(DB_SCHEMA_VERSION - 1)
    opened = Store.open(case.root)
    ok("версія піднята", case.stored_version() == DB_SCHEMA_VERSION)
    ok("журнал не змінився ні на байт", sha(case.ledger) == before)
    ok("події на місці", opened.read_one("SELECT COUNT(*) AS n FROM events")["n"] == events)
    ok("objects/ відтворено тотожно", tree(case.root / ".cairn" / "objects") == objects)
    ok("резервна копія старої бази лежить поруч",
       bool(list(case.db.parent.glob(f"cairn.v{DB_SCHEMA_VERSION - 1}.bak"))))
    leftovers = [p.name for p in case.db.parent.iterdir() if p.name.endswith(".new")]
    ok("тимчасових файлів не лишилось", not leftovers, str(leftovers))


def s10_second_migrator_gets_clear_error(case: Case) -> None:
    from cairn_unified.zones import _NonBlockingLock
    case.set_version(DB_SCHEMA_VERSION - 1)
    events = case.events_in_db()
    lock = _NonBlockingLock(case.root / ".cairn" / "runtime" / "rebuild.lock")
    with lock:
        ok("замок утримується", lock.held)
        try:
            Store.open(case.root)
        except CairnError as exc:
            ok("другий відкривач отримує зрозумілу помилку", exc.code == "migration_in_progress", exc.code)
        else:
            ok("другий відкривач отримує зрозумілу помилку", False, "відкрилось")
    ok("стара база ціла й не напівпорожня", case.stored_version() == DB_SCHEMA_VERSION - 1
       and case.events_in_db() == events)
    Store.open(case.root)
    ok("після звільнення замка міграція проходить", case.stored_version() == DB_SCHEMA_VERSION)


def s11_killed_holder_cannot_stick_lock(case: Case) -> None:
    from cairn_unified.zones import _NonBlockingLock
    path = case.root / ".cairn" / "runtime" / "rebuild.lock"
    code = ("import sys, time; from pathlib import Path; from cairn_unified.zones import "
            "_NonBlockingLock; l = _NonBlockingLock(Path(sys.argv[1])); l.__enter__(); "
            "print('held' if l.held else 'busy', flush=True); time.sleep(120)")
    proc = subprocess.Popen([sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE,
                            text=True, env=env(), cwd=str(ROOT))
    try:
        ok("дочірній процес узяв замок", proc.stdout.readline().strip() == "held")
        probe = _NonBlockingLock(path)
        with probe:
            ok("поки процес живий, замок недоступний", not probe.held)
    finally:
        proc.kill()
        proc.wait(timeout=20)
    retry = _NonBlockingLock(path)
    with retry:
        ok("убитий процес не лишає замок завислим", retry.held)


def s12_interrupted_rebuild_keeps_old_state(case: Case) -> None:
    events = case.events_in_db()
    objects = tree(case.root / ".cairn" / "objects")
    ok("є що зберігати", events >= 4 and len(objects) == 3, f"{events}/{len(objects)}")
    original = projections.apply
    calls = {"n": 0}

    def flaky(con, event):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("обрив посеред перебудови")
        return original(con, event)
    projections.apply = flaky
    try:
        try:
            case.store.rebuild()
        except RuntimeError:
            pass
        else:
            ok("обрив має дійти до викликача", False)
    finally:
        projections.apply = original
    ok("стара база на місці", case.db.exists() and case.events_in_db() == events)
    ok("стара база відкривається й актуальна", Store.open(case.root).doctor()["ok"])
    ok("objects/ не зачеплено", tree(case.root / ".cairn" / "objects") == objects)
    stray = [p.name for p in case.db.parent.iterdir() if p.name.endswith(".new")]
    stray += [p.name for p in (case.root / ".cairn").iterdir() if p.name.startswith("objects.")]
    ok("недобудовані файли прибрано", not stray, str(stray))


def s13_stale_leftovers_do_not_break_next_rebuild(case: Case) -> None:
    """Імітація відключення світла: у теці лишились недобудована база й objects.new."""
    (case.db.parent / (case.db.name + ".new")).write_bytes(b"half-written garbage")
    (case.db.parent / (case.db.name + ".new-wal")).write_bytes(b"x" * 64)
    junk = case.root / ".cairn" / "objects.new" / "decision"
    junk.mkdir(parents=True)
    (junk / "stale.json").write_text("{}", encoding="utf-8")
    result = case.store.rebuild()
    ok("перебудова пройшла", result["applied"] == case.events_in_db())
    ok("недобудоване прибрано", not (case.db.parent / (case.db.name + ".new")).exists()
       and not (case.root / ".cairn" / "objects.new").exists())
    ok("сторонній файл не потрапив у objects/",
       not (case.root / ".cairn" / "objects" / "decision" / "stale.json").exists())
    ok("база здорова", Store.open(case.root).doctor()["ok"])


def s14_swap_failure_is_loud_and_old_state_intact(case: Case) -> None:
    events = case.events_in_db()
    objects = tree(case.root / ".cairn" / "objects")
    real = os.replace
    target = str(case.db)

    def locked(src, dst, *args, **kwargs):
        if str(dst) == target:
            raise PermissionError(13, "файл відкрито іншим процесом")
        return real(src, dst, *args, **kwargs)
    os.replace = locked
    try:
        try:
            case.store.rebuild()
        except CairnError as exc:
            ok("помилка підміни гучна й названа", exc.code == "rebuild_swap_failed", exc.code)
        else:
            ok("помилка підміни гучна й названа", False, "перебудова нічого не сказала")
    finally:
        os.replace = real
    ok("стара база ціла", case.events_in_db() == events and Store.open(case.root).doctor()["ok"])
    ok("objects/ ціле", tree(case.root / ".cairn" / "objects") == objects)
    ok("тимчасова база прибрана", not (case.db.parent / (case.db.name + ".new")).exists())


def s15_cli_rebuild_reachable_when_diverged(case: Case) -> None:
    data = case.ledger.read_bytes()
    case.ledger.write_bytes(data[:data.rstrip(b"\n").rfind(b"\n") + 1])
    base = [sys.executable, "-m", "cairn_unified", "--root", str(case.root)]
    done = subprocess.run(base + ["project", "rebuild"], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env(), cwd=str(ROOT), timeout=120)
    ok("project rebuild працює на розбіжному сховищі", done.returncode == 0, done.stdout[-200:] + done.stderr[-200:])
    after = subprocess.run(base + ["project", "doctor"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=env(), cwd=str(ROOT), timeout=120)
    ok("після перебудови doctor зелений", after.returncode == 0 and json.loads(after.stdout)["ok"])


CASES = (
    ("1. [падає] відкриття актуального сховища без замка на запис", s1_open_without_write_lock),
    ("2. [падає] відкриття не читає журнал цілком", s2_open_does_not_read_ledger),
    ("3. [падає] помилка замка не маскується rollback-ом", s3_locked_error_not_masked),
    ("4. хвіст повз базу докладається рівно раз", s4_orphan_tail_applied_exactly_once),
    ("5. [падає] зникла з журналу подія -> ledger_diverged", s5_missing_last_event_is_loud),
    ("6. [падає] підмінений останній рядок -> ledger_diverged", s6_replaced_last_line_is_loud),
    ("6b. розрив стику хвоста -> ledger_diverged", s6b_fork_after_junction_is_loud),
    ("7. ledger_state слідує за журналом", s7_ledger_state_tracks_appends),
    ("8. хук не мігрує і не просуває зріз", s8_hook_does_not_migrate),
    ("9. міграція: журнал без змін, objects/ тотожні, резерв поруч", s9_migration_runs_and_keeps_ledger),
    ("10. другий мігратор отримує зрозумілу помилку", s10_second_migrator_gets_clear_error),
    ("11. убитий процес не лишає замок завислим", s11_killed_holder_cannot_stick_lock),
    ("12. обрив перебудови лишає стару базу й objects/", s12_interrupted_rebuild_keeps_old_state),
    ("13. залишки після відключення світла не ламають перебудову", s13_stale_leftovers_do_not_break_next_rebuild),
    ("14. збій підміни файла гучний, стан цілий", s14_swap_failure_is_loud_and_old_state_intact),
    ("15. project rebuild досяжний на розбіжному сховищі", s15_cli_rebuild_reachable_when_diverged),
)


def main() -> int:
    print(f"cairn_unified: {cairn_unified.__file__}  sqlite {sqlite3.sqlite_version}")
    results: list[tuple[str, bool]] = []
    for name, fn in CASES:
        run_case(name, fn, results)
    failed = [name for name, passed in results if not passed]
    print(f"\n{len(results) - len(failed)}/{len(results)} перевірок пройдено")
    for name in failed:
        print(f"  FAIL {name}")
    if failed:
        print("ВЕРДИКТ: є падіння")
        return 1
    print("ВЕРДИКТ: відкриття, звірка з журналом і перебудова перевірені")
    return 0


if __name__ == "__main__":
    sys.exit(main())
