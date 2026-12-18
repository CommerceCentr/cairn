"""Рівні `doctor`: повний, швидкий (хвіст після позначки), auto; одна перевірка на синхронізацію.

Запуск:  python tests/test_unified_doctor_tiers.py

Кожна перевірка здатна впасти: «зіпсовано» — справжній байт у файлі журналу,
«сирота» — справжній рядок у базі, «прочитано цілком» — лічильник викликів
`ledger.iter_events` від нуля. Падіння однієї перевірки не зупиняє решту.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import traceback
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import cairn_unified  # noqa: E402
from cairn_unified import ledger  # noqa: E402
from cairn_unified.canon import utcnow  # noqa: E402
from cairn_unified.store import Store  # noqa: E402
from fixture_repo import git, make_repo  # noqa: E402

SYSTEM = {"kind": "system", "id": "doctor-test"}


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


def check(report: dict, name: str) -> dict | None:
    return next((c for c in report["checks"] if c["name"] == name), None)


def failed(report: dict) -> list[str]:
    return [c["name"] for c in report["checks"] if not c["ok"]]


class FullReads:
    """Скільки разів журнал читали від початку (`iter_events` зі start=0)."""

    def __init__(self) -> None:
        self.count = 0
        self._orig = ledger.iter_events

    def __enter__(self):
        def counted(path, start=0, limit=None):
            if start == 0:
                self.count += 1
            return self._orig(path, start, limit)
        ledger.iter_events = counted
        return self

    def __exit__(self, *exc) -> None:
        ledger.iter_events = self._orig


class Case:
    def __init__(self) -> None:
        import shutil
        self._rm = shutil.rmtree
        self.temp = Path(tempfile.mkdtemp(prefix="cairn-doctor-"))
        self.root = self.temp / "p"
        self.root.mkdir()
        Store(self.root).init()
        self.store = Store.open(self.root)
        for index in range(3):
            self.object(f"obj-{index}")

    @property
    def ledger(self) -> Path:
        return ledger.ledger_path(self.root)

    def object(self, name: str, summary: str | None = None) -> dict:
        body = {"id": name, "object_type": "decision", "lifecycle_state": "accepted",
                "title": f"title {name}", "summary": summary or f"summary {name}",
                "trust_class": "human_decision"}
        return self.store.mutate(lambda con: self.store.append(
            con, "object.upserted", name, body, SYSTEM))

    def lines(self) -> list[tuple[int, bytes]]:
        out, offset = [], 0
        for line in self.ledger.read_bytes().splitlines(keepends=True):
            out.append((offset, line))
            offset += len(line)
        return out

    def flip(self, index: int, old: bytes, new: bytes) -> None:
        """Підмінити байти рядка `index` тієї самої довжини прямо у файлі."""
        assert len(old) == len(new)
        offset, line = self.lines()[index]
        pos = line.index(old)
        with self.ledger.open("r+b") as fh:
            fh.seek(offset + pos)
            fh.write(new)

    def sql(self, statement: str, params: tuple = ()) -> None:
        con = sqlite3.connect(str(self.store.db_path))
        try:
            con.execute(statement, params)
            con.commit()
        finally:
            con.close()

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


# --- сценарії -----------------------------------------------------------------

def s1_fast_reads_only_tail(case: Case) -> None:
    full = case.store.doctor("full")
    ok("повний зелений", full["ok"], str(failed(full)))
    ok("повний ставить позначку", case.store.doctor_mark_path.exists())
    case.object("after-1")
    case.object("after-2")
    with FullReads() as reads:
        fast = case.store.doctor("fast")
    ok("швидкий зелений", fast["ok"], str(failed(fast)))
    ok("швидкий не читає журнал від початку", reads.count == 0, f"читань від нуля {reads.count}")
    ok("швидкий бачив рівно дві нові події", fast["scanned"]["events"] == 2, str(fast["scanned"]))
    ok("швидкий не робить integrity_check", check(fast, "sqlite") is None
       and "sqlite integrity_check" in fast["skipped"])
    again = case.store.doctor("fast")
    ok("позначка просунулась: другий швидкий бачить 0 подій", again["scanned"]["events"] == 0,
       str(again["scanned"]))


def s2_middle_corruption_full_only(case: Case) -> None:
    ok("повний зелений до псування", case.store.doctor("full")["ok"])
    case.flip(1, b"summary obj-0", b"summary obj-X")      # середина, та сама довжина
    full = case.store.doctor("full")
    ok("повний падає на зіпсованій середині", not full["ok"]
       and not check(full, "ledger_chain")["ok"], str(failed(full)))
    fast = case.store.doctor("fast")
    # Чесна межа швидкого рівня: середину він не перечитує (design 2.8).
    ok("швидкий середини не бачить (задокументована межа)", fast["ok"], str(failed(fast)))


def s3_tail_corruption_fast_fails(case: Case) -> None:
    ok("повний зелений", case.store.doctor("full")["ok"])
    case.object("tail-a")
    case.object("tail-b")
    index = len(case.lines()) - 2                             # передостанній: не голова ledger_state
    case.flip(index, b"summary tail-a", b"summary tail-X")
    fast = case.store.doctor("fast")
    ok("швидкий падає на зіпсованому хвості", not fast["ok"]
       and not check(fast, "ledger_chain")["ok"], str(failed(fast)))
    ok("ledger_state сам цього не бачить (ловить саме хвіст)", check(fast, "ledger_state")["ok"])
    mark = json.loads(case.store.doctor_mark_path.read_text(encoding="utf-8"))
    ok("позначка не просунулась за зіпсоване", mark["size"] <= case.lines()[index][0],
       f"позначка {mark['size']}")


def s4_orphan_symbol_caught_by_fast(case: Case) -> None:
    ok("швидкий зелений до підсадки", case.store.doctor("fast")["ok"])
    case.sql("""INSERT INTO objects(id, object_type, namespace, stable_key, schema_version,
                lifecycle_state, title, summary, payload_json, trust_class, valid_from,
                valid_until, recorded_at, updated_at)
                VALUES ('sym-orphan', 'symbol', 'repo:x', 'k', '2.0', 'accepted', 't', 's',
                        '{}', 'source_observed', '2026-01-01', NULL, '2026-01-01', '2026-01-01')""")
    fast = case.store.doctor("fast")
    ok("швидкий ловить чинний символ поза code_symbols", not check(fast, "symbols")["ok"],
       check(fast, "symbols")["detail"])
    case.sql("UPDATE objects SET valid_until = '2026-02-01' WHERE id = 'sym-orphan'")
    ok("закритий символ — не сирота", case.store.doctor("fast")["ok"])


def s5_cli_default_is_full(case: Case) -> None:
    base = [sys.executable, "-m", "cairn_unified", "--root", str(case.root), "project", "doctor"]
    plain = subprocess.run(base, capture_output=True, text=True, encoding="utf-8", env=env(),
                           cwd=str(ROOT), timeout=120)
    report = json.loads(plain.stdout)
    ok("project doctor без параметрів — повний", plain.returncode == 0 and report["level"] == "full"
       and check(report, "sqlite") is not None and report["ok"], plain.stderr[-300:])
    fast = subprocess.run(base + ["--level", "fast"], capture_output=True, text=True,
                          encoding="utf-8", env=env(), cwd=str(ROOT), timeout=120)
    ok("--level fast — швидкий", json.loads(fast.stdout)["level"] == "fast")


def s6_secret_in_tail_is_loud_and_sticky(case: Case) -> None:
    ok("повний зелений", case.store.doctor("full")["ok"])
    # Секрет у журнал без редагування: append редагує, тож пишемо подію в обхід.
    case.object("plain-1")
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    before = len(case.lines())
    from cairn_unified.redact import secret_hits
    if not secret_hits({"s": token}):
        raise AssertionError("тестовий токен не розпізнається як секрет: перевірка без сили")
    orig = Store.append

    def raw_append(self, con, event_type, aggregate_id, payload, actor, *a, **k):
        import cairn_unified.store as st
        saved = st.redact_value
        st.redact_value = lambda value, *x, **y: value
        try:
            return orig(self, con, event_type, aggregate_id, payload, actor, *a, **k)
        finally:
            st.redact_value = saved
    Store.append = raw_append
    try:
        case.object("leak", summary=f"token {token}")
    finally:
        Store.append = orig
    ok("подію з секретом дописано", len(case.lines()) == before + 1)
    fast = case.store.doctor("fast")
    ok("швидкий бачить секрет у хвості", not check(fast, "secrets")["ok"], check(fast, "secrets")["detail"])
    again = case.store.doctor("fast")
    ok("позначка не просунулась: повтор знову бачить", not check(again, "secrets")["ok"]
       and again["scanned"]["events"] == fast["scanned"]["events"])


def s7_auto_escalates(case: Case) -> None:
    first = case.store.doctor("auto")
    ok("без позначки auto робить повний", first["level"] == "full" and "escalated" in first,
       first.get("escalated", ""))
    second = case.store.doctor("auto")
    ok("зі свіжою позначкою auto швидкий", second["level"] == "fast" and "escalated" not in second)
    case.store._clock = lambda: utcnow() + timedelta(days=Store.DOCTOR_FULL_DAYS + 1)
    third = case.store.doctor("auto")
    ok("давня повна перевірка -> auto повний", third["level"] == "full", third.get("escalated", ""))
    fourth = case.store.doctor("auto")
    ok("після повної auto знову швидкий", fourth["level"] == "fast")
    os.environ[Store.DOCTOR_FULL_DAYS_ENV] = "0"
    try:
        fifth = case.store.doctor("auto")
    finally:
        del os.environ[Store.DOCTOR_FULL_DAYS_ENV]
    ok("поріг 0 днів -> завжди повний", fifth["level"] == "full")


def s8_bad_mark(case: Case) -> None:
    ok("повний зелений", case.store.doctor("full")["ok"])
    mark = json.loads(case.store.doctor_mark_path.read_text(encoding="utf-8"))
    mark["last_chain_hash"] = "0" * 64                       # вказує не на той рядок
    case.store.doctor_mark_path.write_text(json.dumps(mark), encoding="utf-8")
    fast = case.store.doctor("fast")
    ok("швидкий відмовляє з недійсною позначкою", not fast["ok"]
       and not check(fast, "doctor_mark")["ok"], check(fast, "doctor_mark")["detail"])
    auto = case.store.doctor("auto")
    ok("auto з недійсною позначкою робить повний і лагодить її", auto["level"] == "full" and auto["ok"])
    ok("після повного швидкий знову зелений", case.store.doctor("fast")["ok"])


def s9_truncated_below_mark(case: Case) -> None:
    ok("повний зелений", case.store.doctor("full")["ok"])
    data = case.ledger.read_bytes()
    last_offset = case.lines()[-1][0]
    case.ledger.write_bytes(data[:last_offset])
    fast = case.store.doctor("fast")
    ok("обрізаний журнал — швидкий падає", not fast["ok"], str(failed(fast)))
    ok("і ledger_state, і позначка це бачать", not check(fast, "ledger_state")["ok"]
       and not check(fast, "doctor_mark")["ok"])


def s10_db_differs_from_ledger(case: Case) -> None:
    ok("повний зелений", case.store.doctor("full")["ok"])
    case.object("tail-db")
    last = ledger.read_events(case.ledger)[-1]
    case.sql("UPDATE events SET chain_hash = ? WHERE event_id = ?", ("f" * 64, last["event_id"]))
    fast = case.store.doctor("fast")
    ok("швидкий бачить, що база інакша за хвіст журналу", not check(fast, "events_match")["ok"],
       check(fast, "events_match")["detail"])
    full = case.store.doctor("full")
    ok("повний теж", not check(full, "events_match")["ok"])


def s11_full_counts_db_rows(case: Case) -> None:
    ok("повний зелений", case.store.doctor("full")["ok"])
    case.sql("INSERT INTO events SELECT 'evt_extra', -5, event_type, aggregate_id, actor_json, "
             "occurred_at, recorded_at, causation_id, correlation_id, NULL, payload_json, "
             "payload_hash, prev_hash, chain_hash, ledger_offset, ledger_length "
             "FROM events WHERE seq = 1")
    full = case.store.doctor("full")
    ok("повний бачить зайвий рядок у базі", not check(full, "events_count")["ok"],
       check(full, "events_count")["detail"])


def s12_sync_runs_one_doctor(case: Case) -> None:
    repo = case.temp / "repo"
    make_repo(repo)
    os.environ["OPENCODE_DB"] = str(case.temp / "no-opencode.db")
    base = [sys.executable, "-m", "cairn_unified", "--root", str(repo)]
    for args in (["project", "init"], ["repo", "add", str(repo)]):
        done = subprocess.run(base + args, capture_output=True, text=True, encoding="utf-8",
                              env=env(), cwd=str(ROOT), timeout=120)
        ok(" ".join(args[:2]), done.returncode == 0, done.stderr[-300:])
    sys.path.insert(0, str(ROOT))
    import tools.sync_project_causality as sync
    levels: list[str] = []
    orig = Store.doctor

    def counted(self, level="full"):
        levels.append(level)
        return orig(self, level)

    def run_sync() -> tuple[int, dict, int]:
        argv = sys.argv
        sys.argv = ["sync", "--root", str(repo), "--repo", str(repo)]
        out = io.StringIO()
        try:
            with FullReads() as reads, redirect_stdout(out):
                code = sync.main()
        finally:
            sys.argv = argv
        return code, json.loads(out.getvalue()), reads.count

    Store.doctor = counted
    try:
        code1, rep1, reads1 = run_sync()
        ok("перша синхронізація: один doctor, auto", code1 == 0 and levels == ["auto"], str(levels))
        ok("перша: повний (позначки ще немає), журнал від нуля не більше 1 разу",
           rep1["doctor"]["level"] == "full" and reads1 <= 1, f"читань {reads1}")
        (repo / "extra.txt").write_text("x\n", encoding="utf-8")
        git(repo, "add", "extra.txt")
        git(repo, "commit", "-q", "-m", "third")
        levels.clear()
        code2, rep2, reads2 = run_sync()
        ok("друга синхронізація: один doctor", code2 == 0 and levels == ["auto"], str(levels))
        ok("друга: швидкий, журнал від нуля не читано", rep2["doctor"]["level"] == "fast"
           and reads2 == 0, f"читань {reads2}, {rep2['doctor']}")
        ok("друга перевірила рівно хвіст", rep2["doctor"]["scanned"]["events"] > 0,
           str(rep2["doctor"]["scanned"]))
    finally:
        Store.doctor = orig
        os.environ.pop("OPENCODE_DB", None)


def s13_tools_skip_doctor_on_request(case: Case) -> None:
    repo = case.temp / "repo2"
    make_repo(repo)
    import tools.index_git_archive as index_git
    calls: list[str] = []
    orig = Store.doctor
    Store.doctor = lambda self, level="full": calls.append(level) or orig(self, level)
    try:
        quiet = index_git.run(case.root, repo, doctor=False)
        ok("index_git з doctor=False не кличе doctor", calls == [] and "doctor_ok" not in quiet)
        index_git.run(case.root, repo)
        ok("index_git без параметра — як раніше, повний doctor", calls == ["full"], str(calls))
    finally:
        Store.doctor = orig


def s14_writer_during_doctor(case: Case) -> None:
    """Писар комітить просто перед тим, як doctor читає свідка журналу."""
    ok("повний зелений", case.store.doctor("full")["ok"])
    orig = Store._ledger_state
    fired = []

    def racing(con):
        if not fired:
            fired.append(1)
            Store.open(case.root).mutate(lambda c: Store.open(case.root).append(
                c, "object.upserted", "racer", {"id": "racer", "object_type": "decision",
                                                 "lifecycle_state": "accepted", "title": "r",
                                                 "summary": "r", "trust_class": "human_decision"},
                SYSTEM))
        return orig(con)
    Store._ledger_state = staticmethod(racing)
    try:
        fast = case.store.doctor("fast")
    finally:
        Store._ledger_state = staticmethod(orig)
    ok("запис під час doctor відбувся", bool(fired))
    ok("doctor не бачить хибної розбіжності", fast["ok"], str(failed(fast)))


CASES = (
    ("1. швидкий читає лише хвіст і просуває позначку", s1_fast_reads_only_tail),
    ("2. зіпсована середина: повний падає, швидкий — ні (межа)", s2_middle_corruption_full_only),
    ("3. зіпсований хвіст: швидкий падає", s3_tail_corruption_fast_fails),
    ("4. швидкий ловить чинний символ поза індексом", s4_orphan_symbol_caught_by_fast),
    ("5. CLI без параметрів — повний", s5_cli_default_is_full),
    ("6. секрет у хвості гучний і не забувається", s6_secret_in_tail_is_loud_and_sticky),
    ("7. auto: повний без позначки, за давністю і з порогом 0", s7_auto_escalates),
    ("8. недійсна позначка: fast відмовляє, auto лагодить повним", s8_bad_mark),
    ("9. журнал коротший за позначку", s9_truncated_below_mark),
    ("10. база інакша за журнал у хвості", s10_db_differs_from_ledger),
    ("11. повний рахує рядки бази", s11_full_counts_db_rows),
    ("12. синхронізація: один doctor, журнал від нуля не перечитується", s12_sync_runs_one_doctor),
    ("13. інструмент без doctor на прохання викликача", s13_tools_skip_doctor_on_request),
    ("14. запис між розміром журналу і свідком не дає хибної розбіжності", s14_writer_during_doctor),
)


def main() -> int:
    print(f"cairn_unified: {cairn_unified.__file__}  sqlite {sqlite3.sqlite_version}")
    results: list[tuple[str, bool]] = []
    for name, fn in CASES:
        run_case(name, fn, results)
    failed_names = [name for name, passed in results if not passed]
    print(f"\n{len(results) - len(failed_names)}/{len(results)} перевірок пройдено")
    for name in failed_names:
        print(f"  FAIL {name}")
    if failed_names:
        print("ВЕРДИКТ: є падіння")
        return 1
    print("ВЕРДИКТ: рівні doctor перевірені")
    return 0


if __name__ == "__main__":
    sys.exit(main())
