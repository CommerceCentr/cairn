"""Проєкція `code.indexed` різницею: ревізії, закриття, FTS, as_of, відтворюваність.

Запуск:  python tests/test_unified_code_projection.py

Кожна перевірка здатна впасти: події будуються вручну з керованим годинником,
тож відповідь залежить від того, що саме записала проєкція. Тести 1-4 і 9 були
написані ДО правки й падали на тодішньому коді (див. impl/progress.md).
Падіння однієї перевірки не зупиняє решту — вердикт у кінці.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cairn_unified  # noqa: E402
from cairn_unified import projections, semantic  # noqa: E402
from cairn_unified.canon import parse_iso, sha256_text  # noqa: E402
from cairn_unified.store import Store  # noqa: E402

SYSTEM = {"kind": "system", "id": "projection-test"}
REPO = "repo-projection"
T1, T2, T3, T4 = ("2026-03-01T10:00:00.000Z", "2026-03-02T10:00:00.000Z",
                  "2026-03-03T10:00:00.000Z", "2026-03-04T10:00:00.000Z")


def ok(name: str, condition: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if condition else 'FAIL'} {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        raise AssertionError(name)


def sym(name: str, fp: str = "f1", path: str = "a.py", start: int = 1, **extra) -> dict:
    key = "nd-" + sha256_text(REPO + path + name)[:16]
    out = {
        "id": key, "stable_key": key, "language": "python",
        "qualified_name": f"function:{name}", "fingerprint": fp, "body_fingerprint": fp,
        "precision": "ast", "path": path,
        "span": {"start_line": start, "end_line": start + 2, "start_byte": start * 10,
                 "end_byte": start * 10 + 30},
    }
    out.update(extra)
    return out


class Env:
    def __init__(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="cairn-proj-"))
        self.root = self.temp / "p"
        self.root.mkdir()
        Store(self.root).init()
        self.store = Store.open(self.root)
        self.now = T1
        self.store._clock = lambda: parse_iso(self.now)

    def index(self, when: str, revision: str, symbols: list[dict]) -> dict:
        self.now = when
        payload = {
            "repo_id": REPO, "revision": revision, "symbols": symbols, "edges": [],
            "extractor": "test/1", "capabilities": [],
            "files": sorted({s["path"] for s in symbols}),
            "index_digest": sha256_text(json.dumps(symbols, sort_keys=True)),
        }
        key = f"code-index:{REPO}:{revision}:{payload['index_digest']}:{when}"
        return self.store.mutate(
            lambda con: self.store.append(con, "code.indexed", REPO, payload, SYSTEM, key))

    def revisions(self, symbol_id: str) -> list[dict]:
        return self.store.read(
            "SELECT revision, payload_json, valid_from, valid_until, recorded_at "
            "FROM object_revisions WHERE object_id = ? ORDER BY revision", (symbol_id,))

    def obj(self, symbol_id: str) -> dict:
        row = self.store.read_one("SELECT * FROM objects WHERE id = ?", (symbol_id,))
        row["body"] = json.loads(row["payload_json"])
        return row

    def dump(self) -> dict:
        return {
            "objects": self.store.read("SELECT * FROM objects ORDER BY id"),
            "object_revisions": self.store.read("SELECT * FROM object_revisions ORDER BY id"),
            "code_symbols": self.store.read("SELECT * FROM code_symbols ORDER BY id"),
            "search_fallback": self.store.read(
                "SELECT object_id, title, body FROM search_fallback ORDER BY object_id"),
        }

    def close(self) -> None:
        shutil.rmtree(self.temp, ignore_errors=True)


def run_case(name: str, fn, results: list) -> None:
    print(f"\n{name}")
    env = Env()
    try:
        fn(env)
        results.append((name, True))
    except Exception:                                    # noqa: BLE001 — збираємо всі падіння
        traceback.print_exc(limit=3)
        results.append((name, False))
    finally:
        env.close()


# --- 1-4: ці чотири падали на коді до правки ------------------------------

def t1_same_symbols_new_head_one_revision(env: Env) -> None:
    a = sym("alpha")
    env.index(T1, "head-1", [a, sym("beta")])
    env.index(T2, "head-2", [a, sym("beta")])
    ok("символ має рівно 1 ревізію", len(env.revisions(a["id"])) == 1,
       f"ревізій {len(env.revisions(a['id']))}")


def t2_removed_symbol_is_closed(env: Env) -> None:
    keep, gone = sym("keep"), sym("gone")
    env.index(T1, "head-1", [keep, gone])
    env.index(T2, "head-2", [keep])
    row = env.obj(gone["id"])
    ok("valid_until проставлено", row["valid_until"] == T2, f"valid_until={row['valid_until']}")
    ids = {o["id"] for o in semantic.query(env.store, object_type="symbol")["objects"]}
    ok("query(symbol) не повертає зниклий", gone["id"] not in ids and keep["id"] in ids)
    ok("code_symbols не тримає зниклий", env.store.read_one(
        "SELECT 1 AS x FROM code_symbols WHERE id = ?", (gone["id"],)) is None)
    last = env.revisions(gone["id"])[-1]
    ok("остання ревізія закрита", last["valid_until"] == T2)


def t3_fts_delete_is_not_full_scan(env: Env) -> None:
    con = env.store.connect()
    seen: list[str] = []
    try:
        for i in range(30):
            projections.index_text(con, f"o-{i}", f"title {i}", f"body {i}")
        con.set_trace_callback(seen.append)
        projections.index_text(con, "o-7", "title seven", "body seven")
        con.set_trace_callback(None)
        deletes = [s for s in seen if re.match(r"\s*DELETE FROM search_fts", s, re.I)]
        ok("є DELETE з search_fts", bool(deletes), f"{len(seen)} операторів")
        plans = []
        for statement in deletes:
            plans += [r[3] for r in con.execute("EXPLAIN QUERY PLAN " + statement).fetchall()]
        # Для віртуальних таблиць SQLite завжди пише «SCAN»; повний прохід
        # відрізняє порожній рядок вибору індексу: «INDEX 0:» проти «INDEX 0:=».
        full = [p for p in plans if re.search(r"VIRTUAL TABLE INDEX \d+:$", p)]
        ok("видалення з FTS не читає весь індекс", not full, f"плани: {plans}")
    finally:
        con.close()


def t4_as_of_sees_unchanged_symbol(env: Env) -> None:
    a = sym("alpha")
    env.index(T1, "head-1", [a])
    env.index(T3, "head-2", [a])
    between = semantic.query(env.store, object_type="symbol", as_of=T2)["objects"]
    ok("as_of між t1 і t2 повертає незмінений символ",
       [o["id"] for o in between] == [a["id"]], f"повернуто {len(between)}")
    before = semantic.query(env.store, object_type="symbol", as_of="2026-02-01T00:00:00.000Z")
    ok("до першої появи символа немає", before["objects"] == [])


# --- 5-6: зміст, положення, свіжість ---------------------------------------

def t5_span_vs_content(env: Env) -> None:
    a = sym("alpha", start=1)
    env.index(T1, "head-1", [a])
    moved = sym("alpha", start=40)
    env.index(T2, "head-2", [moved])
    row = env.store.read_one("SELECT span_json FROM code_symbols WHERE id = ?", (a["id"],))
    ok("span_json оновлено", json.loads(row["span_json"])["start_line"] == 40)
    ok("зсув рядків не створив ревізії", len(env.revisions(a["id"])) == 1)
    edited = sym("alpha", fp="f2", start=40)
    env.index(T3, "head-3", [edited])
    revs = env.revisions(a["id"])
    ok("зміна fingerprint — рівно одна нова ревізія", len(revs) == 2, f"ревізій {len(revs)}")
    body = json.loads(revs[-1]["payload_json"])
    ok("нова ревізія несе provenance.fingerprint",
       body["provenance"]["fingerprint"] == "f2"
       and json.loads(revs[0]["payload_json"])["provenance"]["fingerprint"] == "f1")


def t6_freshness_revision_is_head(env: Env) -> None:
    a, b, c = sym("alpha"), sym("beta"), sym("gamma", start=9)
    hist = sym("hist", path="old.py", revision="old-head", precision="historical_file")
    env.index(T1, "head-1", [a, b, c, hist])
    env.index(T2, "head-2", [a, b, sym("gamma", start=70), hist])
    rows = {r["id"]: r for r in env.store.read("SELECT * FROM code_symbols")}
    ok("символи без власної ревізії — HEAD",
       all(rows[s["id"]]["revision"] == "head-2" for s in (a, b, c)),
       str({k[:8]: v["revision"] for k, v in rows.items()}))
    ok("власна ревізія збережена", rows[hist["id"]]["revision"] == "old-head")
    if "own_revision" in rows[a["id"]]:
        ok("own_revision позначено лише в історичного",
           [rows[s["id"]]["own_revision"] for s in (a, b, c, hist)] == [0, 0, 0, 1])


# --- 7: живі дописування = перебудова --------------------------------------

def t7_live_equals_rebuild(env: Env) -> None:
    a, b, c, d = sym("alpha"), sym("beta"), sym("gamma"), sym("delta")
    hist = sym("hist", path="old.py", revision="old-head", precision="historical_file")
    dup_first, dup_last = sym("dup", fp="d1"), sym("dup", fp="d2")
    env.index(T1, "head-1", [a, b, c, hist])
    env.index(T2, "head-2", [a, sym("beta", fp="b2"), sym("gamma", start=50), d, hist])
    env.index(T3, "head-3", [a, sym("beta", fp="b2"), hist, dup_first, dup_last])
    env.index(T4, "head-4", [a, sym("beta", fp="b2"), c, hist])         # gamma, delta
    live = env.dump()
    env.store.rebuild()
    first = env.dump()
    env.store.rebuild()
    second = env.dump()
    for table in live:
        ok(f"{table}: живі дописування = перебудова", live[table] == first[table],
           f"{len(live[table])} vs {len(first[table])}")
    ok("дві перебудови поспіль однакові", first == second)
    ok("перевірка не порожня", len(live["object_revisions"]) > 6 and len(live["code_symbols"]) == 4)


# --- 8: дублікати id в одній події -----------------------------------------

def t8_duplicate_ids_last_wins(env: Env) -> None:
    first = sym("dup", fp="d1", start=1)
    last = dict(sym("dup", fp="d2", start=9), path="z.py")             # той самий id
    ok("id збігаються", first["id"] == last["id"])
    env.index(T1, "head-1", [first, sym("other"), last])
    row = env.store.read_one("SELECT fingerprint, span_json FROM code_symbols WHERE id = ?",
                             (first["id"],))
    ok("code_symbols тримає останній", row["fingerprint"] == "d2"
       and json.loads(row["span_json"])["start_line"] == 9)
    n = env.store.read_one("SELECT COUNT(*) AS n FROM code_symbols")["n"]
    ok("рядків стільки, скільки різних id", n == 2, f"n={n}")
    ok("тіло обʼєкта відповідає останньому", env.obj(first["id"])["summary"] == "z.py"
       and env.store.read_one("SELECT path FROM code_symbols WHERE id = ?",
                              (first["id"],))["path"] == "z.py")


# --- 9: життєвий цикл часових полів і повторна поява ------------------------

def t9_timestamps_and_reappearance(env: Env) -> None:
    a = sym("alpha")
    env.index(T1, "head-1", [a, sym("beta")])
    env.index(T2, "head-2", [sym("alpha", fp="f2"), sym("beta")])
    row = env.obj(a["id"])
    ok("recorded_at — перша поява", row["recorded_at"] == T1, row["recorded_at"])
    ok("valid_from — поява, не остання індексація", row["valid_from"] == T1, row["valid_from"])
    ok("updated_at — остання зміна змісту", row["updated_at"] == T2, row["updated_at"])
    ok("provenance.revision — коміт зміни змісту",
       row["body"]["provenance"]["revision"] == "head-2")
    unchanged = env.obj(sym("beta")["id"])
    ok("незмінений: provenance.revision — коміт появи",
       unchanged["body"]["provenance"]["revision"] == "head-1")
    env.index(T3, "head-3", [sym("beta")])                              # alpha зникає
    ok("зниклий закрито", env.obj(a["id"])["valid_until"] == T3)
    n_closed = len(env.revisions(a["id"]))
    env.index(T4, "head-4", [sym("alpha", fp="f2"), sym("beta")])       # alpha повертається
    row = env.obj(a["id"])
    revs = env.revisions(a["id"])
    ok("повторна поява відкриває символ", row["valid_until"] is None and row["valid_from"] == T4,
       f"valid_from={row['valid_from']}")
    ok("повторна поява — нова ревізія", len(revs) == n_closed + 1, f"{n_closed}->{len(revs)}")
    ok("recorded_at лишився першою появою", row["recorded_at"] == T1)
    ok("повернувся у code_symbols", env.store.read_one(
        "SELECT 1 AS x FROM code_symbols WHERE id = ?", (a["id"],)) is not None)
    between = {o["id"] for o in semantic.query(env.store, object_type="symbol", as_of=T3)["objects"]}
    ok("as_of у проміжку зникнення без символа", a["id"] not in between)


# --- 10: FTS після VACUUM ---------------------------------------------------

def t10_fts_addressing_survives_vacuum(env: Env) -> None:
    con = env.store.connect()
    try:
        for name in ("a", "b", "c", "d", "e", "f"):
            projections.index_text(con, f"obj-{name}", f"title-{name}", f"body-{name}")
        # Діра в нумерації: без явного INTEGER PRIMARY KEY VACUUM її переномерує.
        projections.index_text(con, "obj-gap", "gap", "gap")
        con.execute("DELETE FROM search_fts WHERE object_id = 'obj-gap'")
        con.execute("DELETE FROM search_fallback WHERE object_id = 'obj-gap'")
        con.execute("DELETE FROM search_fts WHERE object_id = 'obj-b'")
        con.execute("DELETE FROM search_fallback WHERE object_id = 'obj-b'")
        projections.index_text(con, "obj-b", "title-b", "body-b")
        con.execute("VACUUM")
        # SQLite 3.50 на практиці зберігає rowid при VACUUM, але документація цього
        # не обіцяє. Тому переномерування МОДЕЛЮЄМО: таблицю копіюємо через
        # `SELECT *` у зворотному порядку. Явний `id` копіюється разом зі
        # стовпцями й лишається, неявний rowid отримує нові номери.
        ddl = con.execute("SELECT sql FROM sqlite_master WHERE name = 'search_fallback'").fetchone()[0]
        con.execute("ALTER TABLE search_fallback RENAME TO sf_old")
        con.execute(ddl)
        con.execute("INSERT INTO search_fallback SELECT * FROM sf_old ORDER BY object_id DESC")
        con.execute("DROP TABLE sf_old")
        before = {r[0]: r[1] for r in con.execute("SELECT object_id, title FROM search_fts")}
        projections.index_text(con, "obj-d", "title-d-NEW", "body-d-NEW")
        after = [(r[0], r[1]) for r in con.execute("SELECT object_id, title FROM search_fts")]
        after_map = dict(after)
        ok("рядків FTS стільки ж, без дублів", len(after) == len(before) == 6,
           f"{len(before)} -> {len(after)}")
        changed = {k for k in after_map if after_map[k] != before.get(k)}
        ok("змінився лише рядок обʼєкта", changed == {"obj-d"}, f"змінено {sorted(changed)}")
        ok("пошук знаходить новий текст саме в обʼєкта",
           [r[0] for r in con.execute(
               "SELECT object_id FROM search_fts WHERE search_fts MATCH 'NEW'")] == ["obj-d"])
        fb = con.execute("SELECT object_id, title FROM search_fallback ORDER BY object_id").fetchall()
        ok("search_fallback узгоджений із FTS", {r[0]: r[1] for r in fb} == after_map)
    finally:
        con.close()


def t11_schema_version(env: Env) -> None:
    from cairn_unified.ontology import DB_SCHEMA_VERSION
    ok("версія схеми не нижча за 4", DB_SCHEMA_VERSION >= 4, str(DB_SCHEMA_VERSION))
    cols = [r["name"] for r in env.store.read("PRAGMA table_info(code_symbols)")]
    ok("є колонка own_revision", "own_revision" in cols, str(cols))
    cols = [r["name"] for r in env.store.read("PRAGMA table_info(search_fallback)")]
    ok("search_fallback має явний цілий ключ", "id" in cols and "object_id" in cols, str(cols))


CASES = (
    ("1. [падає] однакові символи, інший HEAD -> одна ревізія", t1_same_symbols_new_head_one_revision),
    ("2. [падає] зниклий символ закривається", t2_removed_symbol_is_closed),
    ("3. [падає] видалення з FTS не сканує індекс", t3_fts_delete_is_not_full_scan),
    ("4. [падає] as_of бачить незмінений символ (Д2)", t4_as_of_sees_unchanged_symbol),
    ("5. span не створює ревізії, fingerprint створює одну", t5_span_vs_content),
    ("6. свіжість: revision = HEAD для символів без власної ревізії", t6_freshness_revision_is_head),
    ("7. живі дописування = перебудова", t7_live_equals_rebuild),
    ("8. дублікати id в одній події: останній виграє", t8_duplicate_ids_last_wins),
    ("9. часові поля й повторна поява", t9_timestamps_and_reappearance),
    ("10. FTS після VACUUM змінює лише свій рядок", t10_fts_addressing_survives_vacuum),
    ("11. версія схеми й колонки", t11_schema_version),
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
    print("ВЕРДИКТ: проєкція символів різницею перевірена")
    return 0


if __name__ == "__main__":
    sys.exit(main())
