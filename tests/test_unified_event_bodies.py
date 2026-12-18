"""Етап 4: тіла `code.indexed` не дублюються в базі (П3).

Запуск:  python tests/test_unified_event_bodies.py

Тест 1 написано ДО правки й показано падаючим на коді 16621da (лог у робочій
теці `stage4\\red` поза репозиторієм). Кожна перевірка може впасти: події будуються
вручну, а відповідь залежить від того, що саме записано в базу й журнал.
Падіння однієї перевірки не зупиняє решту — вердикт у кінці.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cairn_unified  # noqa: E402
from cairn_unified import context, federation, ledger, work as workmod  # noqa: E402
from cairn_unified.canon import canonical, parse_iso, sha256_text  # noqa: E402
from cairn_unified.errors import CairnError  # noqa: E402
from cairn_unified.store import Store  # noqa: E402

SYSTEM = {"kind": "system", "id": "bodies-test"}
HUMAN = {"kind": "human", "id": "owner"}
REPO = "repo-bodies"
T1, T2 = "2026-03-01T10:00:00.000Z", "2026-03-02T10:00:00.000Z"


def ok(name: str, condition: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if condition else 'FAIL'} {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        raise AssertionError(name)


def sym(name: str, fp: str = "f1", path: str = "a.py", start: int = 1) -> dict:
    key = "nd-" + sha256_text(REPO + path + name)[:16]
    return {
        "id": key, "stable_key": key, "language": "python",
        "qualified_name": f"function:{name}", "fingerprint": fp, "body_fingerprint": fp,
        "precision": "ast", "path": path,
        "span": {"start_line": start, "end_line": start + 2, "start_byte": start * 10,
                 "end_byte": start * 10 + 30},
    }


def many(count: int, fp: str = "f1") -> list[dict]:
    return [sym(f"fn_{i:04d}", fp=fp, path=f"m{i % 7}.py", start=i) for i in range(count)]


def index_payload(revision: str, symbols: list[dict], repo: str = REPO) -> dict:
    return {
        "repo_id": repo, "revision": revision, "symbols": symbols,
        "edges": [{"id": f"e-{revision}", "from_key": symbols[0]["stable_key"],
                   "to_key": symbols[-1]["stable_key"], "relation_type": "calls"}],
        "extractor": "test/1", "capabilities": [],
        "files": sorted({s["path"] for s in symbols}),
        "index_digest": sha256_text(json.dumps([revision, symbols], sort_keys=True)),
    }


class Env:
    def __init__(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="cairn-bodies-"))
        self.root = self.temp / "p"
        self.root.mkdir()
        Store(self.root).init()
        self.store = Store.open(self.root)
        self.now = T1
        self.store._clock = lambda: parse_iso(self.now)

    def index(self, when: str, revision: str, symbols: list[dict], *, repo: str = REPO,
              aggregate: str | None = REPO, batch: bool = False) -> dict:
        self.now = when
        payload = index_payload(revision, symbols, repo)
        key = f"code-index:{repo}:{revision}:{payload['index_digest']}"
        return self.store.mutate(
            lambda con: self.store.append(con, "code.indexed", aggregate, payload, SYSTEM, key),
            batch_ledger=batch)

    def row(self, event_id: str) -> dict:
        return self.store.read_one("SELECT * FROM events WHERE event_id = ?", (event_id,))

    def ledger_line(self, event_id: str) -> tuple[dict, int, int]:
        for ev, offset, length in ledger.iter_events(ledger.ledger_path(self.root)):
            if ev["event_id"] == event_id:
                return ev, offset, length
        raise AssertionError(f"{event_id} немає в журналі")

    def close(self) -> None:
        shutil.rmtree(self.temp, ignore_errors=True)


def run_case(name: str, fn, results: list) -> None:
    print(f"\n{name}")
    env = Env()
    try:
        fn(env)
        results.append((name, True))
    except Exception:                                    # noqa: BLE001 — збираємо всі падіння
        traceback.print_exc(limit=4)
        results.append((name, False))
    finally:
        env.close()


# --- 1: [падає сьогодні] ------------------------------------------------------

def t1_row_is_small_ledger_is_full(env: Env) -> None:
    ev = env.index(T1, "head-1", many(200))
    row = env.row(ev["event_id"])
    full, _offset, length = env.ledger_line(ev["event_id"])
    ok("рядок журналу повний: 200 символів", len(full["payload"]["symbols"]) == 200)
    ok("рядок журналу великий (інакше перевірка нічого не міряє)", length > 20_000, str(length))
    ok("payload_json рядка code.indexed менший за 2 КБ", len(row["payload_json"]) < 2048,
       f"{len(row['payload_json'])} Б")


# --- 2: повне тіло за зсувом ---------------------------------------------------

def t2_body_by_offset(env: Env) -> None:
    first = env.index(T1, "head-1", many(50))
    second = env.index(T2, "head-2", many(60, fp="f2"), batch=True)   # пакет: зсув після запису
    for ev in (first, second):
        row = env.row(ev["event_id"])
        _full, offset, length = env.ledger_line(ev["event_id"])
        ok(f"зсув і довжина в базі = в журналі ({ev['revision'] if 'revision' in ev else ''})",
           (row["ledger_offset"], row["ledger_length"]) == (offset, length),
           f"{(row['ledger_offset'], row['ledger_length'])} vs {(offset, length)}")
        body = env.store.event_payload(ev["event_id"])
        ok("хеш повного тіла = events.payload_hash",
           sha256_text(canonical(body)) == row["payload_hash"])
        ok("повне тіло має всі символи", len(body["symbols"]) in (50, 60))
    # Повтор за ключем ідемпотентності повертає ПОВНЕ тіло, не урізане.
    again = env.index(T2, "head-2", many(60, fp="f2"))
    ok("повтор за ключем помічено", again["replayed"] is True)
    ok("повтор повертає повне тіло", len(again["payload"]["symbols"]) == 60)
    # Інші типи подій не урізаються й не потребують журналу.
    other = env.store.read_one("SELECT payload_json, payload_hash, event_id FROM events "
                               "WHERE event_type = 'replica.created'")
    ok("інша подія: payload_json повний", sha256_text(other["payload_json"]) == other["payload_hash"])
    # Підмінений рядок журналу на тому самому зсуві — гучна відмова, а не чуже тіло.
    path = ledger.ledger_path(env.root)
    row = env.row(first["event_id"])
    raw = bytearray(path.read_bytes())
    start = row["ledger_offset"]
    segment = bytes(raw[start:start + row["ledger_length"]])
    raw[start:start + row["ledger_length"]] = segment.replace(b"fn_0001", b"fn_9991", 1)
    path.write_bytes(bytes(raw))
    try:
        env.store.event_payload(first["event_id"])
        refused = False
    except CairnError as exc:
        refused = exc.code == "ledger_diverged"
    ok("підмінений рядок за зсувом -> ledger_diverged", refused)


# --- 3: читачі урізаного тіла -------------------------------------------------

def t3_readers(env: Env) -> None:
    env.store.mutate(lambda con: env.store.append(con, "repository.upserted", REPO, {
        "id": REPO, "path": str(env.root), "fingerprint": "fp-bodies", "head": "head-2",
        "label": "bodies"}, SYSTEM))
    env.index(T1, "head-1", many(40))
    env.index(T2, "head-2", many(40, fp="f2"))
    task = workmod.create_work(env.store, title="bodies", actor=HUMAN, scope={"repo_id": REPO})["work"]
    before = context.build(env.store, task["id"], agent_id="a", purpose="review", use_cache=False)
    env.store.rebuild()
    after = context.build(env.store, task["id"], agent_id="a", purpose="review", use_cache=False)
    ok("cache_key до й після перебудови однаковий", before["cache_key"] == after["cache_key"])
    # semantic_revision справді входить у ключ: інший індекс -> інший ключ.
    env.index("2026-03-03T10:00:00.000Z", "head-3", many(40, fp="f3"))
    third = context.build(env.store, task["id"], agent_id="a", purpose="review", use_cache=False)
    ok("новий індекс змінює cache_key", third["cache_key"] != after["cache_key"])

    from tools.causal_scope import require_exclusive_store
    require_exclusive_store(env.store, REPO)
    ok("своя зона проходить", True)
    # Чужа зона відома ЛИШЕ з тіла: aggregate_id порожній, repo_id — у payload.
    env.index("2026-03-04T10:00:00.000Z", "foreign-1",
              [sym("foreign", path="f.py")] * 1, repo="repo-foreign", aggregate=None)
    try:
        require_exclusive_store(env.store, REPO)
        refused = None
    except CairnError as exc:
        refused = exc.code
    ok("чужий repo_id з урізаного тіла -> bundle_zone_mismatch",
       refused == "bundle_zone_mismatch", str(refused))


# --- 4: експорт -> відновлення ------------------------------------------------

def t4_export_restore(env: Env) -> None:
    env.index(T1, "head-1", many(30))
    env.index(T2, "head-2", many(35, fp="f2"))
    bundle = federation.export_bundle(env.store)
    ok("бандл несе повні тіла", any(len((ev.get("payload") or {}).get("symbols") or []) == 35
                                     for ev in bundle["events"]))
    target = env.temp / "restored"
    result = federation.restore_bundle(bundle, target, HUMAN)
    ok("відновлене сховище проходить doctor", result["doctor_ok"])
    restored = Store.open(target)
    columns = ("id", "repo_id", "stable_key", "qualified_name", "fingerprint", "path", "span_json")
    query = f"SELECT {', '.join(columns)} FROM code_symbols ORDER BY id"
    mine, theirs = env.store.read(query), restored.read(query)
    ok("code_symbols тотожні", mine == theirs and len(mine) == 35, f"{len(mine)} vs {len(theirs)}")
    small = restored.read("SELECT length(payload_json) AS n FROM events WHERE event_type='code.indexed'")
    ok("у відновленій базі тіла теж урізані", small and all(r["n"] < 2048 for r in small))


# --- 5: code_index_state і doctor ---------------------------------------------

def t5_index_state(env: Env) -> None:
    env.index(T1, "head-1", many(30))
    last = env.index(T2, "head-2", many(25, fp="f2"))
    state = env.store.read_one("SELECT * FROM code_index_state WHERE repo_id = ?", (REPO,))
    ok("стан є", state is not None)
    ok("index_digest = останньої події індексу", state["index_digest"] == last["payload"]["index_digest"])
    ok("revision і подія-джерело", (state["revision"], state["event_id"]) == ("head-2", last["event_id"]))
    ok("symbol_count = рядків code_symbols", state["symbol_count"] == 25)
    for level in ("fast", "full"):
        report = env.store.doctor(level)
        check = [c for c in report["checks"] if c["name"] == "index_state"]
        ok(f"doctor {level}: index_state є й чистий", check and check[0]["ok"], str(check))
    rebuilt_before = env.store.read("SELECT * FROM code_index_state")
    env.store.rebuild()
    ok("перебудова дає той самий стан", env.store.read("SELECT * FROM code_index_state") == rebuilt_before)
    # Реверс: рядок code_symbols зник без події -> doctor ловить розходження.
    con = sqlite3.connect(str(env.store.db_path))
    try:
        con.execute("DELETE FROM code_symbols WHERE id = (SELECT id FROM code_symbols LIMIT 1)")
        con.commit()
    finally:
        con.close()
    for level in ("fast", "full"):
        report = env.store.doctor(level)
        check = [c for c in report["checks"] if c["name"] == "index_state"]
        ok(f"doctor {level}: розбіжність кількості спіймано", check and not check[0]["ok"] and not report["ok"],
           check[0]["detail"] if check else "")


# --- 6: doctor звіряє зсуви ----------------------------------------------------

def t6_doctor_offsets(env: Env) -> None:
    ev = env.index(T1, "head-1", many(20))
    ok("повний doctor чистий", env.store.doctor("full")["ok"])
    con = sqlite3.connect(str(env.store.db_path))
    try:
        con.execute("UPDATE events SET ledger_offset = ledger_offset + 1 WHERE event_id = ?",
                    (ev["event_id"],))
        con.commit()
    finally:
        con.close()
    report = env.store.doctor("full")
    check = [c for c in report["checks"] if c["name"] == "events_match"]
    ok("зсув у базі не той -> events_match падає", check and not check[0]["ok"], str(check))


# --- 7: міграція 4 -> 5 --------------------------------------------------------

def t7_migration(env: Env) -> None:
    from cairn_unified.ontology import DB_SCHEMA_VERSION
    ok("версія схеми не нижча за 5", DB_SCHEMA_VERSION >= 5, str(DB_SCHEMA_VERSION))
    ev = env.index(T1, "head-1", many(80))
    full, _o, _l = env.ledger_line(ev["event_id"])
    # Імітуємо базу версії 4: повне тіло в events, без зсувів, без стану індексу.
    con = sqlite3.connect(str(env.store.db_path))
    try:
        con.execute("UPDATE events SET payload_json = ?, ledger_offset = NULL, ledger_length = NULL "
                    "WHERE event_id = ?", (json.dumps(full["payload"]), ev["event_id"]))
        con.execute("DELETE FROM code_index_state")
        con.execute("UPDATE schema_meta SET version = 4")
        con.commit()
    finally:
        con.close()
    from cairn_unified.store import _ENSURED
    _ENSURED.discard(str(env.store.db_path))
    reopened = Store.open(env.root)
    ok("версія піднята до поточної", reopened.schema_state()["stored"] == DB_SCHEMA_VERSION)
    row = reopened.read_one("SELECT * FROM events WHERE event_id = ?", (ev["event_id"],))
    ok("після міграції тіло урізане", len(row["payload_json"]) < 2048, str(len(row["payload_json"])))
    ok("після міграції зсув записано", row["ledger_offset"] is not None)
    ok("стан індексу відтворено", reopened.read_one(
        "SELECT symbol_count FROM code_index_state WHERE repo_id = ?", (REPO,))["symbol_count"] == 80)


def t8_init_migrates(env: Env) -> None:
    env.index(T1, "head-1", many(10))
    con = sqlite3.connect(str(env.store.db_path))
    try:
        con.execute("UPDATE schema_meta SET version = 4")
        con.commit()
    finally:
        con.close()
    other = Store(env.root)
    other._clock = env.store._clock
    from cairn_unified.store import _ENSURED
    _ENSURED.discard(str(env.store.db_path))
    result = other.init()
    ok("init на наявному сховищі повертає replayed", result["replayed"] is True)
    ok("init мігрував стару базу", other.schema_state()["stored"] == other.schema_state()["reader"])


CASES = (
    ("1. [падає сьогодні] payload_json < 2 КБ, рядок журналу повний", t1_row_is_small_ledger_is_full),
    ("2. повне тіло за зсувом: хеш = payload_hash; повтор; підміна", t2_body_by_offset),
    ("3. context cache_key і require_exclusive_store", t3_readers),
    ("4. експорт -> відновлення: code_symbols тотожні", t4_export_restore),
    ("5. code_index_state і перевірка doctor", t5_index_state),
    ("6. повний doctor звіряє зсуви", t6_doctor_offsets),
    ("7. міграція 4 -> 5", t7_migration),
    ("8. init на старій базі мігрує", t8_init_migrates),
)


def main() -> int:
    print(f"cairn_unified: {cairn_unified.__file__}  sqlite {sqlite3.sqlite_version}")
    results: list[tuple[str, bool]] = []
    only = set(sys.argv[1:])
    for name, fn in CASES:
        if only and name.split(".")[0] not in only:
            continue
        run_case(name, fn, results)
    failed = [name for name, passed in results if not passed]
    print(f"\n{len(results) - len(failed)}/{len(results)} перевірок пройдено")
    for name in failed:
        print(f"  FAIL {name}")
    if failed:
        print("ВЕРДИКТ: є падіння")
        return 1
    print("ВЕРДИКТ: тіла подій індексу не дублюються")
    return 0


if __name__ == "__main__":
    sys.exit(main())
