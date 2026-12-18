"""Черга правок хука: правка не губиться, якщо вузла ще немає або привʼязка впала.

Дефект (виміряно 2026-12-18, робоче сховище): 5 правок о 09:02-09:05 не
потрапили до сховища. Знімок зберігався ДО привʼязки; новий файл
індексується лише після коміту, тож `no_indexed_node_for_changed_paths`, а
після коміту шлях зникав із `git status` і більше не повторювався.

Кожен сценарій має власне твердження про РЕБРА у сховищі, не про звіт хука.

Запуск:  python tests/test_hook_pending.py
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from fixture_repo import PY_FILE, git, make_repo  # noqa: E402

from cairn_unified import code, compaction_link, nodes  # noqa: E402
import cairn_unified.store as store_mod  # noqa: E402
from cairn_unified.ontology import DB_SCHEMA_VERSION  # noqa: E402
from cairn_unified.store import Store  # noqa: E402
import tools.hook_record_edits as hook  # noqa: E402

NEW_FILE = "src/app/fresh.py"
SESSION = "sess-pending"
ACTOR = {"kind": "system", "id": "hook-pending-test"}


def ok(name: str, condition: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if condition else 'FAIL'} {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        raise AssertionError(name)


class Case:
    def __init__(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="cairn-pend-"))
        made = make_repo(self.temp / "repo",
                         files={PY_FILE: "def a():\n    return 1\n"})
        self.repo = Path(made["path"])
        self.root = self.temp / "store"
        Store(self.root).init()
        self.store = Store.open(self.root)
        ident = code.git.identity(self.repo)
        self.repo_id = ident["id"]
        self.store.mutate(lambda con: self.store.append(
            con, "repository.upserted", self.repo_id, ident,
            {"kind": "human", "id": "gate"}, f"repo:{self.repo_id}"))
        nodes.index(self.store, self.repo_id, ACTOR, paths=[PY_FILE])
        self.runtime = self.root / ".cairn" / "runtime"

    def close(self) -> None:
        shutil.rmtree(self.temp, ignore_errors=True)

    def reopen(self) -> None:
        self.store = Store.open(self.root)

    def run(self) -> dict:
        return hook.run(self.root, self.repo, SESSION)

    def snapshot(self) -> dict:
        return json.loads((self.runtime / hook.SNAPSHOT).read_text(encoding="utf-8"))

    def pending_paths(self) -> list[str]:
        return sorted(Path(e["path"]).name for e in self.snapshot().get(hook.PENDING_KEY, []))

    def edge_count(self, path_fragment: str) -> int:
        """Ребра `caused_by` від правок хука для файла (за доказом у ребрі)."""
        self.reopen()
        rows = self.store.read("SELECT condition_json FROM relations")
        count = 0
        for row in rows:
            text = row["condition_json"] or ""
            if "hook:" in text and path_fragment in text:
                count += 1
        return count

    def total_relations(self) -> int:
        self.reopen()
        return self.store.read("SELECT COUNT(*) c FROM relations")[0]["c"]

    def log(self) -> str:
        path = self.runtime / hook.LOG
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def set_version(self, version: int) -> None:
        db = self.store.db_path
        con = sqlite3.connect(str(db))
        try:
            con.execute("UPDATE schema_meta SET version = ?", (version,))
            con.commit()
        finally:
            con.close()

    def edit(self, rel: str = PY_FILE, text: str = "\ndef b():\n    return 2\n") -> None:
        target = self.repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        old = target.read_text(encoding="utf-8") if target.exists() else ""
        target.write_text(old + text, encoding="utf-8")

    def commit_all(self, message: str) -> None:
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", message)


def a_migration_required_then_commit(case: Case) -> None:
    case.edit()
    case.set_version(DB_SCHEMA_VERSION - 1)
    first = case.run()
    ok("перший запуск: migration_required", first.get("reason") == "migration_required", str(first))
    ok("правка в черзі", case.pending_paths() == ["service.py"], str(case.pending_paths()))
    case.commit_all("commit before migration")
    ok("шлях покинув git status", PY_FILE not in hook.changed_paths(case.repo))
    case.set_version(DB_SCHEMA_VERSION)
    before = case.total_relations()
    second = case.run()
    ok("другий запуск привʼязав", second.get("linked", 0) >= 1, str(second))
    ok("ребро у сховищі", case.edge_count("service.py") >= 1 and case.total_relations() > before)
    ok("черга порожня", case.pending_paths() == [])


def b_new_file_not_indexed(case: Case) -> None:
    case.edit(NEW_FILE, "def fresh():\n    return 0\n")
    first = case.run()
    ok("новий файл: у черзі, не привʼязано", first.get("linked") == 0 and first.get("queued") == 1, str(first))
    ok("черга містить fresh.py", case.pending_paths() == ["fresh.py"], str(case.pending_paths()))
    ok("ребер для fresh.py немає", case.edge_count("fresh.py") == 0)
    case.commit_all("add fresh")
    ok("шлях покинув git status", NEW_FILE not in hook.changed_paths(case.repo))
    nodes.index(case.store, case.repo_id, ACTOR, paths=[PY_FILE, NEW_FILE])
    second = case.run()
    ok("після індексації привʼязано", second.get("linked", 0) >= 1, str(second))
    ok("ребро для fresh.py у сховищі", case.edge_count("fresh.py") >= 1)
    ok("черга порожня", case.pending_paths() == [])


def c_link_raises(case: Case) -> None:
    case.edit()
    original = compaction_link.link_mutations

    def boom(*args, **kwargs):
        raise RuntimeError("link failed on purpose")

    compaction_link.link_mutations = boom
    try:
        raised = False
        try:
            case.run()
        except RuntimeError:
            raised = True
        ok("виняток дійшов до викликача (main його залогує)", raised)
    finally:
        compaction_link.link_mutations = original
    ok("черга збережена", case.pending_paths() == ["service.py"], str(case.pending_paths()))
    ok("ребер ще немає", case.edge_count("service.py") == 0)
    case.commit_all("commit after failure")
    second = case.run()
    ok("наступний запуск привʼязав", second.get("linked", 0) >= 1, str(second))
    ok("ребро у сховищі", case.edge_count("service.py") >= 1)
    ok("черга порожня", case.pending_paths() == [])


def d_no_duplicates(case: Case) -> None:
    case.edit()
    case.run()
    edges, total = case.edge_count("service.py"), case.total_relations()
    ok("після першого запуску ребро є", edges >= 1)
    again = case.run()
    ok("другий запуск нічого не привʼязав", again.get("linked") == 0, str(again))
    ok("ребер і звʼязків не побільшало",
       case.edge_count("service.py") == edges and case.total_relations() == total,
       f"{edges}/{total} -> {case.edge_count('service.py')}/{case.total_relations()}")
    # навіть примусово повернена в чергу та сама подія не дублює ребро
    snap = case.snapshot()
    event = hook.canonical_events(case.repo, [PY_FILE], SESSION, 1)[0]
    event["queued_at"] = time.time()
    snap[hook.PENDING_KEY] = [event]
    hook.save_snapshot(case.runtime, snap)
    case.run()
    ok("повторна подія з тим самим id не дублює ребро",
       case.edge_count("service.py") == edges, str(case.edge_count("service.py")))


def e_expiry_logged(case: Case) -> None:
    now = time.time()
    old = hook.canonical_events(case.repo, ["gone/old.py"], SESSION, 100)[0]
    old["queued_at"] = now - 15 * 24 * 3600
    young = hook.canonical_events(case.repo, ["gone/young.py"], SESSION, 101)[0]
    young["queued_at"] = now - 3600
    hook.save_snapshot(case.runtime, {hook.SEQ_KEY: 101, hook.PENDING_KEY: [old, young]})
    report = case.run()
    ok("прострочену видалено", report.get("dropped") == 1, str(report))
    ok("жива лишилась", case.pending_paths() == ["young.py"], str(case.pending_paths()))
    log = case.log()
    ok("у лозі рядок про втрату з шляхом і кількістю",
       "pending_dropped(expired)" in log and "count=1" in log and "old.py" in log
       and "young.py" not in log, log[-200:])
    # стеля
    many = []
    for i in range(hook.PENDING_CAP + 3):
        ev = hook.canonical_events(case.repo, [f"cap/f{i}.py"], SESSION, 1000 + i)[0]
        ev["queued_at"] = now - 1000 + i
        many.append(ev)
    hook.save_snapshot(case.runtime, {hook.SEQ_KEY: 9999, hook.PENDING_KEY: many})
    report = case.run()
    ok("стеля: 3 найстаріші видалено", report.get("dropped") == 3
       and report.get("still_pending") == hook.PENDING_CAP, str(report))
    ok("у лозі стеля названа", "count=3" in case.log() and "f0.py" in case.log())


def f_legacy_snapshot(case: Case) -> None:
    case.edit()
    legacy = {PY_FILE: "stale-digest", hook.SEQ_KEY: 4}
    hook.save_snapshot(case.runtime, legacy)
    report = case.run()
    ok("знімок без __pending__ працює", report.get("linked", 0) >= 1, str(report))
    ok("ребро у сховищі", case.edge_count("service.py") >= 1)


def spawn_hook(case: Case, tag: str) -> subprocess.Popen:
    env = {**os.environ, "PYTHONUTF8": "1"}
    return subprocess.Popen(
        [sys.executable, str(ROOT / "tools" / "hook_record_edits.py"),
         "--root", str(case.root), "--repo", str(case.repo), "--session", tag],
        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def g_concurrent_processes(case: Case) -> None:
    """T1: паралельні процеси хука не гублять і не дублюють правки."""
    names = [f"src/app/n{i}.py" for i in range(6)]
    case.edit()
    for i, rel in enumerate(names):
        case.edit(rel, f"def n{i}():\n    return {i}\n")
    procs = [spawn_hook(case, f"s{i % 3}") for i in range(10)]
    codes = [p.wait(timeout=180) for p in procs]
    ok("усі процеси вийшли з кодом 0", codes == [0] * 10, str(codes))
    ok("жодного Traceback у лозі (до коміту)", "Traceback" not in case.log(), case.log()[-400:])
    ok("нові файли в черзі, жодного не втрачено",
       set(case.pending_paths()) >= {Path(n).name for n in names}, str(case.pending_paths()))
    case.commit_all("commit concurrent")
    nodes.index(case.store, case.repo_id, ACTOR, paths=[PY_FILE, *names])
    procs = [spawn_hook(case, f"s{i % 3}") for i in range(8)]
    codes = [p.wait(timeout=180) for p in procs]
    ok("другий залп: коди 0", codes == [0] * 8, str(codes))
    final = case.run()
    ok("жодного Traceback у лозі", "Traceback" not in case.log(), case.log()[-400:])
    ok("черга порожня", case.pending_paths() == [], str(case.pending_paths()) + str(final))
    for rel in [PY_FILE, *names]:
        n = case.edge_count(Path(rel).name)
        ok(f"{Path(rel).name}: ребро рівно одне", n == 1, str(n))


def h_store_locked(case: Case) -> None:
    """T2: сховище під замком писаря -> store_locked, черга лишається."""
    case.edit()
    ready, release = case.temp / "held.flag", case.temp / "release.flag"
    code = ("import sys,time,pathlib\nsys.path.insert(0, sys.argv[1])\n"
            "from cairn_unified.store import Store\n"
            "with Store(pathlib.Path(sys.argv[2])).writer_lock():\n"
            "    pathlib.Path(sys.argv[3]).write_text('1')\n"
            "    end=time.time()+60\n"
            "    while time.time()<end and not pathlib.Path(sys.argv[4]).exists():\n"
            "        time.sleep(0.05)\n")
    holder = subprocess.Popen([sys.executable, "-c", code, str(ROOT), str(case.root),
                               str(ready), str(release)],
                              env={**os.environ, "PYTHONUTF8": "1"})
    old = store_mod.WRITER_WAIT
    try:
        deadline = time.time() + 30
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.05)
        ok("замок утримується", ready.exists())
        store_mod.WRITER_WAIT = 0.4
        report = case.run()
        ok("reason == store_locked", report.get("reason") == "store_locked", str(report))
        ok("нічого не привʼязано", report.get("linked") == 0 and case.edge_count("service.py") == 0)
        ok("черга збережена", case.pending_paths() == ["service.py"], str(case.pending_paths()))
        ok("у лозі store_locked", "store_locked" in case.log())
    finally:
        store_mod.WRITER_WAIT = old
        release.write_text("1")
        holder.wait(timeout=60)
    case.commit_all("commit after lock")
    second = case.run()
    ok("після звільнення привʼязано", second.get("linked", 0) >= 1, str(second))
    ok("ребро у сховищі", case.edge_count("service.py") >= 1)
    ok("черга порожня", case.pending_paths() == [])


def i_corrupt_snapshot(case: Case) -> None:
    """T3: зіпсований знімок не губиться мовчки."""
    case.edit()
    case.runtime.mkdir(parents=True, exist_ok=True)
    garbage = '{"__pending__": [{"event_id": "x", '
    (case.runtime / hook.SNAPSHOT).write_text(garbage, encoding="utf-8")
    report = case.run()
    kept = sorted(case.runtime.glob("hook_snapshot.corrupt-*.json"))
    ok("зіпсований файл перейменовано", len(kept) == 1, str(kept))
    ok("вміст збережено для ручного відновлення",
       kept[0].read_text(encoding="utf-8") == garbage)
    ok("у лозі snapshot_corrupt: renamed to", "snapshot_corrupt: renamed to " + kept[0].name in case.log(),
       case.log()[-300:])
    ok("робота продовжилась із порожнім знімком", report.get("linked", 0) >= 1, str(report))
    ok("новий знімок валідний", isinstance(case.snapshot(), dict))


def j_save_snapshot_concurrent(case: Case) -> None:
    """F1: паралельні save_snapshot не стикаються на тимчасовому файлі."""
    errors: list[str] = []
    barrier = threading.Barrier(8)

    def worker(n: int) -> None:
        barrier.wait()
        for k in range(40):
            try:
                hook.save_snapshot(case.runtime, {"w": n, "k": k})
            except BaseException as exc:          # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ok("жодної помилки запису", not errors, "; ".join(errors[:2]))
    ok("знімок цілий", "w" in case.snapshot())
    ok("тимчасових файлів не лишилось", not list(case.runtime.glob("*.tmp")),
       str(list(case.runtime.glob("*.tmp"))))


def k_lock_timeout_and_removal_lock(case: Case) -> None:
    """Замок знімка: таймаут першого кроку нічого не пише; крок видалення теж під замком."""
    old = hook.SNAPSHOT_LOCK_WAIT
    hook.SNAPSHOT_LOCK_WAIT = 0.5
    try:
        case.edit()
        case.runtime.mkdir(parents=True, exist_ok=True)
        with hook.snapshot_lock(case.runtime):
            hook.SNAPSHOT_LOCK_WAIT = 0.3
            report = case.run()
        ok("перший крок: snapshot_lock_timeout", report.get("reason") == "snapshot_lock_timeout", str(report))
        ok("нічого не записано", not (case.runtime / hook.SNAPSHOT).exists())
        ok("у лозі один рядок snapshot_lock_timeout", case.log().count("snapshot_lock_timeout") == 1)
        # другий крок: замок займається, поки триває привʼязка
        hook.SNAPSHOT_LOCK_WAIT = 0.5
        stack = contextlib.ExitStack()
        original = compaction_link.link_mutations

        def link_then_hold(*args, **kwargs):
            result = original(*args, **kwargs)
            stack.enter_context(hook.snapshot_lock(case.runtime))
            return result

        compaction_link.link_mutations = link_then_hold
        try:
            report = case.run()
        finally:
            compaction_link.link_mutations = original
            stack.close()
        ok("другий крок: snapshot_lock_timeout", report.get("reason") == "snapshot_lock_timeout", str(report))
        ok("подію НЕ знято з черги без замка", case.pending_paths() == ["service.py"],
           str(case.pending_paths()))
    finally:
        hook.SNAPSHOT_LOCK_WAIT = old
    edges = case.edge_count("service.py")
    again = case.run()
    ok("наступний запуск знімає з черги без дубля ребра",
       case.pending_paths() == [] and case.edge_count("service.py") == edges, str(again))


def l_removal_rereads_snapshot(case: Case) -> None:
    """Подія, додана паралельним викликом під час привʼязки, не стирається."""
    case.edit()
    original = compaction_link.link_mutations
    injected = hook.canonical_events(case.repo, ["gone/injected.py"], "other", 900)[0]
    injected["queued_at"] = time.time()

    def link_and_inject(*args, **kwargs):
        result = original(*args, **kwargs)
        with hook.snapshot_lock(case.runtime):
            snap = hook.load_snapshot(case.runtime)
            snap[hook.PENDING_KEY] = hook._pending_of(snap) + [injected]
            hook.save_snapshot(case.runtime, snap)
        return result

    compaction_link.link_mutations = link_and_inject
    try:
        case.run()
    finally:
        compaction_link.link_mutations = original
    ok("привʼязана подія знята, чужа додана лишилась",
       case.pending_paths() == ["injected.py"], str(case.pending_paths()))
    ok("ребро для service.py є", case.edge_count("service.py") >= 1)


def m_reason_always_present(case: Case) -> None:
    """F4: у звіті завжди є reason."""
    case.edit()
    ok("успіх: reason == linked", case.run().get("reason") == "linked")
    ok("без змін: reason є", bool(case.run().get("reason")))
    case.edit("src/app/zzz.py", "x = 1\n")
    ok("без вузла: reason є", bool(case.run().get("reason")))



SCENARIOS = (a_migration_required_then_commit, b_new_file_not_indexed,
             c_link_raises, d_no_duplicates, e_expiry_logged, f_legacy_snapshot,
             g_concurrent_processes, h_store_locked, i_corrupt_snapshot,
             j_save_snapshot_concurrent, k_lock_timeout_and_removal_lock,
             l_removal_rereads_snapshot, m_reason_always_present)


def main() -> int:
    failed = 0
    for scenario in SCENARIOS:
        print(scenario.__name__)
        case = Case()
        try:
            scenario(case)
        except Exception:                  # noqa: BLE001
            failed += 1
            traceback.print_exc()
        finally:
            case.close()
    print(f"ВЕРДИКТ: черга правок хука ({len(SCENARIOS) - failed}/{len(SCENARIOS)})")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
