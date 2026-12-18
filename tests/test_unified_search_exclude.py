"""Текстовий пошук і `search.exclude_paths`: шум із шляхів виводу не витісняє справжнє.

Запуск:  python tests/test_unified_search_exclude.py

Символи зі шляхів виводу (`evidence/…`, `*.log`) не можна прибрати з індексу:
вони кінці причинних звʼязків, перевірка потребує їх у `code_symbols`, а хук
правок ставив би в чергу правки неіндексованих файлів. Тому виключення діє
лише в ТЕКСТОВОМУ пошуку, і в SQL до `LIMIT 500`.
Падіння однієї перевірки не зупиняє решту — вердикт у кінці.
"""

from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cairn_unified import mcp, nodes, semantic  # noqa: E402
from cairn_unified.canon import parse_iso, sha256_text  # noqa: E402
from cairn_unified.errors import CairnError  # noqa: E402
from test_unified_store_open import Case, ok  # noqa: E402

SYSTEM = {"kind": "system", "id": "search-exclude-test"}
HUMAN = {"kind": "human", "id": "search-exclude-human"}
KEY = "search.exclude_paths"


def configure(case: Case, value, scope: str = "project.json") -> None:
    folder = case.store.cairn / "config"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / scope).write_text(json.dumps({KEY: value}), encoding="utf-8")


def sym(sid: str, path: str, name: str = "work") -> dict:
    return {"id": sid, "stable_key": sid, "language": "python", "qualified_name": f"function:{name}",
            "fingerprint": "f", "body_fingerprint": "f", "precision": "ast", "path": path,
            "span": {"start_line": 1, "end_line": 2, "start_byte": 0, "end_byte": 5}}


def index(case: Case, symbols: list[dict], rev: str = "h1") -> None:
    case.store._clock = lambda: parse_iso("2026-05-01T10:00:00.000Z")
    files = sorted({s["path"] for s in symbols})
    payload = {"repo_id": "r", "revision": rev, "symbols": symbols, "edges": [], "extractor": "t",
               "capabilities": [], "files": files, "index_digest": sha256_text(rev)}
    case.store.mutate(lambda con: case.store.append(con, "code.indexed", "r", payload, SYSTEM, rev))


def ids(case: Case, **kw) -> set[str]:
    return {o["id"] for o in semantic.query(case.store, **kw)["objects"]}


PATHS = {
    "e1": "evidence/a/b.py",          # префікс
    "e2": "src/evidence/x.py",        # не від кореня
    "e3": "evidence_x.py",            # схожа назва
    "l1": "run/out.log",              # *.log
    "l2": "out.log.py",               # не *.log
    "u1": "my_dir/a.py",              # `_` літеральний
    "u2": "myXdir/a.py",              # лишається
    "p1": "pct%/a.py",                # `%` літеральний
    "p2": "pctZZ/a.py",
    "r1": "src/real.py",
}


def seed_paths(case: Case) -> None:
    index(case, [sym(f"nd-{k}", p) for k, p in PATHS.items()])


def c01_no_config_identical(case: Case) -> None:
    seed_paths(case)
    out = semantic.query(case.store, object_type="symbol", text="function")
    ok("без конфігу ключа excluded_by_path немає", "excluded_by_path" not in out)
    ok("без конфігу всі символи на місці", len(out["objects"]) == len(PATHS), str(len(out["objects"])))
    configure(case, [])
    out2 = semantic.query(case.store, object_type="symbol", text="function")
    ok("порожній список = те саме, без ключа", out2 == out)
    ok("--all без конфігу теж те саме",
       semantic.query(case.store, object_type="symbol", text="function", include_excluded=True) == out)


def c02_filter_before_limit(case: Case) -> None:
    noisy = [sym(f"nd-n{i:04d}", f"evidence/run{i % 7}/o.py") for i in range(650)]
    real = [sym(f"nd-r{i}", f"src/m{i}.py") for i in range(3)]
    index(case, noisy + real)
    before = ids(case, object_type="symbol", text="function")
    ok("без фільтра ліміт 500 заповнено шумом", len(before) == 500, str(len(before)))
    configure(case, ["evidence/"])
    out = semantic.query(case.store, object_type="symbol", text="function")
    got = {o["id"] for o in out["objects"]}
    ok("справжні знайдені попри 650 шумових", got == {f"nd-r{i}" for i in range(3)}, str(sorted(got))[:80])
    ok("excluded_by_path рахує без ліміту 500", out["excluded_by_path"] == 650, str(out["excluded_by_path"]))
    ok("include_excluded повертає 500 (ліміт) і лишає лічильник відсутнім",
       len(ids(case, object_type="symbol", text="function", include_excluded=True)) == 500
       and "excluded_by_path" not in semantic.query(case.store, text="function", include_excluded=True))


def c03_prefix_vs_lookalike(case: Case) -> None:
    seed_paths(case)
    configure(case, ["evidence/"])
    got = ids(case, object_type="symbol", text="function")
    ok("evidence/a/b.py прихований", "nd-e1" not in got)
    ok("src/evidence/x.py лишився", "nd-e2" in got)
    ok("evidence_x.py лишився", "nd-e3" in got)
    configure(case, ["Evidence/"])
    ok("регістр префікса значущий", "nd-e1" in ids(case, object_type="symbol", text="function"))


def c04_basename_glob(case: Case) -> None:
    seed_paths(case)
    configure(case, ["*.log"])
    got = ids(case, object_type="symbol", text="function")
    ok("run/out.log прихований (базове імʼя)", "nd-l1" not in got)
    ok("out.log.py лишився", "nd-l2" in got)
    configure(case, ["a*"])      # glob за базовим імʼям, не за повним шляхом
    got = ids(case, object_type="symbol", text="function")
    ok("`a*` не чіпає my_dir/a.py за каталогом, але чіпає базове імʼя a.py",
       "nd-u1" not in got and "nd-e1" in got and "nd-r1" in got)
    configure(case, ["src/real*"])  # зі `/` — за повним шляхом
    got = ids(case, object_type="symbol", text="function")
    ok("шаблон зі `/` — повний шлях", "nd-r1" not in got and "nd-e2" in got)
    configure(case, ["*.LOG"])
    ok("регістр значущий", "nd-l1" in ids(case, object_type="symbol", text="function"))


def c05_underscore_percent_literal(case: Case) -> None:
    seed_paths(case)
    configure(case, ["my_dir/", "pct%/"])
    got = ids(case, object_type="symbol", text="function")
    ok("my_dir/ прихований", "nd-u1" not in got)
    ok("`_` не підстановка: myXdir/ лишився", "nd-u2" in got)
    ok("pct%/ прихований", "nd-p1" not in got)
    ok("`%` не підстановка: pctZZ/ лишився", "nd-p2" in got)


def c06_non_symbols_kept(case: Case) -> None:
    seed_paths(case)
    for name, typ in (("dec-1", "decision"), ("fact-1", "fact")):
        body = {"id": name, "object_type": typ, "lifecycle_state": "accepted",
                "title": "function mentions evidence/a/b.py", "summary": "function",
                "trust_class": "human_decision"}
        case.store.mutate(lambda con, b=body, n=name: case.store.append(con, "object.upserted", n, b, SYSTEM))
    configure(case, ["evidence/", "*.log"])
    got = ids(case, text="function")
    ok("рішення й факт зі згадкою шляху лишились", {"dec-1", "fact-1"} <= got, str(sorted(got)))
    ok("символи за шляхом приховані", not ({"nd-e1", "nd-l1"} & got))
    out = semantic.query(case.store, text="function")
    ok("excluded_by_path = 2 (лише символи)", out["excluded_by_path"] == 2, str(out["excluded_by_path"]))


def c07_include_excluded(case: Case) -> None:
    seed_paths(case)
    configure(case, ["evidence/", "*.log"])
    everything = ids(case, object_type="symbol", text="function", include_excluded=True)
    ok("include_excluded повертає все", everything == {f"nd-{k}" for k in PATHS}, str(len(everything)))
    out = semantic.query(case.store, object_type="symbol", text="function")
    ok("за замовчуванням сховано e1 і l1", out["excluded_by_path"] == 2
       and {"nd-e1", "nd-l1"}.isdisjoint({o["id"] for o in out["objects"]}))
    ok("без тексту фільтр не діє і ключа немає",
       "excluded_by_path" not in semantic.query(case.store, object_type="symbol")
       and len(ids(case, object_type="symbol")) == len(PATHS))


def c08_all_excluded_no_misleading_fallback(case: Case) -> None:
    index(case, [sym("nd-a", "evidence/a.py", "alpha"), sym("nd-b", "evidence/b.py", "alpha")])
    configure(case, ["evidence/"])
    out = semantic.query(case.store, object_type="symbol", text="alpha")
    ok("усе виключено -> порожньо", out["objects"] == [] and out["excluded_by_path"] == 2, str(out))
    # LIKE вловив би «lph» у обох; але FTS уже мав збіг, тож проходу LIKE немає
    index(case, [sym("nd-a", "evidence/a.py", "alpha"), sym("nd-b", "evidence/b.py", "alpha"),
                 sym("nd-c", "src/c.py", "alphabet")], rev="h2")
    out = semantic.query(case.store, object_type="symbol", text="alpha")
    ok("FTS: alphabet по префіксу знайдено, evidence приховано",
       {o["id"] for o in out["objects"]} == {"nd-c"} and out["excluded_by_path"] == 2, str(out))
    out = semantic.query(case.store, object_type="symbol", text="lph")
    ok("FTS без збігу -> LIKE працює, і теж фільтрований",
       {o["id"] for o in out["objects"]} == {"nd-c"} and out["excluded_by_path"] == 2, str(out))


def c09_like_branch_filtered(case: Case) -> None:
    noisy = [sym(f"nd-n{i:04d}", "evidence/o.py") for i in range(620)]
    index(case, noisy + [sym("nd-r", "src/r.py"), sym("nd-l", "x/out.log")])
    configure(case, ["evidence/", "*.log"])
    real_has = semantic.has_fts
    semantic.has_fts = lambda con: False        # збірка SQLite без FTS5
    try:
        out = semantic.query(case.store, object_type="symbol", text="function")
        ok("LIKE-гілка: справжній знайдено попри 620 шумових", {o["id"] for o in out["objects"]} == {"nd-r"},
           str(len(out["objects"])))
        ok("LIKE-гілка: лічильник", out["excluded_by_path"] == 621, str(out["excluded_by_path"]))
        ok("LIKE-гілка: --all повертає шум",
           len(ids(case, object_type="symbol", text="function", include_excluded=True)) == 500)
    finally:
        semantic.has_fts = real_has


def c10_invalid_config(case: Case) -> None:
    seed_paths(case)
    for bad in ("evidence/", [""], ["  "], [1], {"a": 1}, None, ["ok", None]):
        configure(case, bad)
        try:
            semantic.query(case.store, object_type="symbol", text="function")
            ok(f"помилка для {bad!r}", False, "відповідь без помилки")
        except CairnError as exc:
            ok(f"помилка для {bad!r}", exc.code == "search_config_invalid", exc.code)
    ok("без тексту невалідний конфіг не заважає", semantic.query(case.store, object_type="symbol") is not None)
    configure(case, ["evidence/"], "project.local.json")
    configure(case, ["evidence/"])
    ok("шар project.local читається", "nd-e1" not in ids(case, object_type="symbol", text="function"))


def c11_lookups_unchanged(case: Case) -> None:
    seed_paths(case)
    configure(case, ["evidence/", "*.log"])
    rel = semantic.relate(case.store, from_id="nd-e1", to_id="nd-r1", relation="caused_by", actor=SYSTEM)
    ok("звʼязок до символа виключеного шляху записано", rel["relation"]["from_id"] == "nd-e1")
    row = case.store.read_one("SELECT id FROM objects WHERE id = 'nd-e1'")
    ok("обʼєкт за id знаходиться", row is not None)
    ok("code_symbols тримає рядок", case.store.read_one(
        "SELECT path FROM code_symbols WHERE id = 'nd-e1'")["path"] == "evidence/a/b.py")
    found = nodes.resolve(case.store, "r", "evidence/a/b.py")
    ok("resolve за шляхом бачить символ", [r["stable_key"] for r in found] == ["nd-e1"])
    tool = mcp.call_tool(case.store, "cairn_code_explore", {"symbol": "nd-e1"}, HUMAN)
    ok("cairn_code_explore бачить символ", "nd-e1" in json.dumps(tool, ensure_ascii=False))
    ok("relations читаються", case.store.read_one(
        "SELECT to_id FROM relations WHERE from_id = 'nd-e1'")["to_id"] == "nd-r1")


def c12_mcp_surface(case: Case) -> None:
    seed_paths(case)
    schema = next(t for t in mcp.tools_list()["tools"] if t["name"] == "cairn_semantic_query")
    ok("схема має include_excluded:boolean",
       schema["inputSchema"]["properties"]["include_excluded"] == {"type": "boolean"})
    ok("без конфігу в data немає excluded_by_path",
       "excluded_by_path" not in mcp.call_tool(case.store, "cairn_semantic_query",
                                               {"text": "function", "object_type": "symbol"}, HUMAN)["data"])
    configure(case, ["evidence/"])
    data = mcp.call_tool(case.store, "cairn_semantic_query",
                         {"text": "function", "object_type": "symbol"}, HUMAN)["data"]
    ok("excluded_by_path у data", data["excluded_by_path"] == 1 and len(data["objects"]) == len(PATHS) - 1,
       str(data.get("excluded_by_path")))
    data = mcp.call_tool(case.store, "cairn_semantic_query",
                         {"text": "function", "object_type": "symbol", "include_excluded": True}, HUMAN)["data"]
    ok("include_excluded через MCP", len(data["objects"]) == len(PATHS) and "excluded_by_path" not in data)


CASES = (
    ("1. без конфігу — як було", c01_no_config_identical),
    ("2. фільтр до LIMIT 500", c02_filter_before_limit),
    ("3. префікс і схожі шляхи", c03_prefix_vs_lookalike),
    ("4. glob за базовим імʼям і повним шляхом", c04_basename_glob),
    ("5. `_` і `%` літеральні", c05_underscore_percent_literal),
    ("6. не-символи лишаються", c06_non_symbols_kept),
    ("7. include_excluded і лічильник", c07_include_excluded),
    ("8. усе виключено — без оманливого LIKE", c08_all_excluded_no_misleading_fallback),
    ("9. LIKE-гілка теж фільтрується", c09_like_branch_filtered),
    ("10. невалідний конфіг — помилка", c10_invalid_config),
    ("11. id, звʼязки, resolve без змін", c11_lookups_unchanged),
    ("12. MCP", c12_mcp_surface),
)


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


def main() -> int:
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
    print("ВЕРДИКТ: виключення шляхів із тексту пошуку перевірено")
    return 0


if __name__ == "__main__":
    sys.exit(main())
