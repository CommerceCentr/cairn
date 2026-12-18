"""Етап 5: у журнал іде різниця індексу, а не повний знімок (П1, Д3).

Запуск:  python tests/test_unified_index_delta.py [номери випадків]

Випадки 1 і 2 мають падати на коді до етапу 5. Репозиторії справжні (Git), події
пише той самий `nodes.index`, що й у хуках. Падіння одного випадку не
зупиняє решту — вердикт у кінці.
"""

from __future__ import annotations

import json
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import cairn_unified  # noqa: E402
from cairn_unified import code, federation, ledger, nodes  # noqa: E402
from cairn_unified.canon import canonical, payload_hash, sha256_text  # noqa: E402
from cairn_unified.errors import CairnError  # noqa: E402
from cairn_unified.ledger import chain_hash  # noqa: E402
from cairn_unified.store import Store  # noqa: E402

SYSTEM = {"kind": "system", "id": "delta-test"}
HUMAN = {"kind": "human", "id": "owner"}
KINDS = ("code.indexed", "code.index_delta")


def ok(name: str, condition: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if condition else 'FAIL'} {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        raise AssertionError(name)


def git(root: Path, *args: str) -> str:
    run = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                         encoding="utf-8", check=True)
    return run.stdout.strip()


def source(names, body: str = "return 1") -> str:
    return "".join(f"def {name}():\n    {body}\n\n\n" for name in names)


class Env:
    """Git-репозиторій і сховище в ньому."""

    def __init__(self, functions: int = 60) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="cairn-delta-"))
        self.root = self.temp / "repo"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "t@example.invalid")
        git(self.root, "config", "user.name", "t")
        git(self.root, "config", "core.autocrlf", "false")
        (self.root / ".gitignore").write_text(".cairn/\n", encoding="utf-8")
        self.put("base.py", source(f"fn_{i:03d}" for i in range(functions)))
        self.put("edit.py", source(["alpha", "beta"]))
        self.a = self.commit("a")
        Store(self.root).init()
        self.store = Store.open(self.root)
        ident = code.git.identity(str(self.root))
        self.repo = ident["id"]
        self.store.mutate(lambda con: self.store.append(
            con, "repository.upserted", self.repo, ident, SYSTEM, f"repo:{self.repo}"))

    def put(self, rel: str, text: str) -> None:
        (self.root / rel).write_text(text, encoding="utf-8", newline="\n")

    def commit(self, message: str) -> str:
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "--allow-empty", "-m", message)
        return git(self.root, "rev-parse", "HEAD")

    def index(self, **kwargs) -> dict:
        kwargs.setdefault("historical", True)
        kwargs.setdefault("tracked_only", True)
        return nodes.index(self.store, self.repo, SYSTEM, **kwargs)

    def lines(self) -> list[tuple[dict, int]]:
        return [(ev, length) for ev, _offset, length in
                ledger.iter_events(ledger.ledger_path(self.root)) if ev["event_type"] in KINDS]

    def state(self, store=None) -> dict:
        return (store or self.store).read_one(
            "SELECT * FROM code_index_state WHERE repo_id = ?", (self.repo,))

    def close(self) -> None:
        shutil.rmtree(self.temp, ignore_errors=True)


SYMBOLS = ("SELECT stable_key, qualified_name, fingerprint, body_fingerprint, revision, path, "
           "span_json, precision, own_revision FROM code_symbols ORDER BY stable_key")


def fresh_symbols(env: Env) -> list[dict]:
    """Індекс поточного HEAD, зроблений з нуля в іншому сховищі: еталон."""
    side = env.temp / f"side-{random.randrange(10**9)}"
    side.mkdir()
    Store(side).init()
    store = Store.open(side)
    ident = code.git.identity(str(env.root))
    store.mutate(lambda con: store.append(con, "repository.upserted", ident["id"], ident, SYSTEM))
    nodes.index(store, env.repo, SYSTEM, historical=True, tracked_only=True)
    return store.read(SYMBOLS)


def projection(store, *, ids: bool = True) -> dict:
    """Усе, що пише проєкція індексу. Без `ids` — незалежно від id і часу подій."""
    state = "SELECT * FROM code_index_state ORDER BY repo_id"
    revisions = "SELECT * FROM object_revisions ORDER BY object_id, revision"
    if not ids:
        state = "SELECT repo_id, index_digest, revision, symbol_count, diverged_event_id FROM code_index_state"
        revisions = ("SELECT object_id, revision, payload_hash, valid_from, valid_until, recorded_at "
                     "FROM object_revisions ORDER BY object_id, revision")
    return {
        "symbols": store.read("SELECT * FROM code_symbols ORDER BY id"),
        "edges": store.read("SELECT * FROM code_edges ORDER BY id"),
        "objects": store.read("SELECT * FROM objects WHERE object_type = 'symbol' ORDER BY id"),
        "search": store.read("SELECT object_id, title, body FROM search_fallback ORDER BY object_id"),
        "revisions": store.read(revisions), "state": store.read(state),
    }


def rewrite(env: Env, change) -> None:
    """Переписати журнал: `change(подія)` міняє тіло, хеші й ланцюжок цілі."""
    path = ledger.ledger_path(env.root)
    prev, out = "0" * 64, []
    for ev in ledger.read_events(path):
        change(ev)
        ev["payload_hash"] = sha256_text(canonical(ev["payload"]))
        ev["prev_hash"] = prev
        ev["chain_hash"] = prev = chain_hash(prev, ev["seq"], ev["event_id"], ev["event_type"],
                                             ev["payload_hash"], ev)
        out.append(canonical(ev) + "\n")
    path.write_text("".join(out), encoding="utf-8", newline="\n")


def check(report: dict, name: str) -> dict:
    return next(item for item in report["checks"] if item["name"] == name)


# --- 1 ------------------------------------------------------------------------

def t1_one_function(env: Env) -> None:
    env.index()
    env.put("edit.py", source(["alpha"], "return 2") + source(["beta"]))
    env.commit("b")
    env.index()
    (first, big), (second, small) = env.lines()
    ok("перша подія — знімок", first["event_type"] == "code.indexed")
    ok("друга менша за 10 % першої", small < big * 0.1, f"{small} Б проти {big} Б")
    ok("друга — різниця", second["event_type"] == "code.index_delta")
    names = {s["qualified_name"] for s in second["payload"]["upserted"]}
    ok("у різниці є змінена функція", any("alpha" in n for n in names), str(sorted(names)))
    ok("і немає незмінених", not any("fn_" in n for n in names))
    ok("індекс дорівнює зробленому з нуля", env.store.read(SYMBOLS) == fresh_symbols(env))
    raw = env.store.event_payload(first["event_id"])
    ok("формула відбитка та сама, що до різниць", raw["index_digest"] == sha256_text(json.dumps(
        [raw["symbols"], []], ensure_ascii=False, sort_keys=True, separators=(",", ":"))))


# --- 2 ------------------------------------------------------------------------

def t2_head_returns(env: Env) -> None:
    env.index()
    at_a = env.store.read(SYMBOLS)
    env.put("edit.py", source(["gamma"]))
    b = env.commit("b")
    env.index()
    at_b = env.store.read(SYMBOLS)
    ok("B справді інший", at_a != at_b)
    # historical_files читає всі гілки, тож еталон A — індекс, зроблений з нуля зараз.
    git(env.root, "checkout", "-q", env.a)
    env.index()
    ok("A -> B -> A: індекс знову A", env.store.read(SYMBOLS) == fresh_symbols(env))
    git(env.root, "checkout", "-q", b)
    result = env.index()
    ok("другий перехід A -> B не вважається повтором", not result["replayed"])
    ok("A -> B -> A -> B: індекс B", env.store.read(SYMBOLS) == at_b)


# --- 3 ------------------------------------------------------------------------

def t3_same_head(env: Env) -> None:
    first = env.index()
    path = ledger.ledger_path(env.root)
    size = path.stat().st_size
    again = env.index()
    ok("повтор на тому самому HEAD: 0 байтів", path.stat().st_size == size)
    ok("повтор повертає подію стану", again["replayed"] and again["event_id"] == first["event_id"])
    # Часткова індексація на тому самому HEAD теж нічого не міняє.
    part = env.index(paths=["edit.py"], historical=False, tracked_only=False)
    ok("часткова на тому самому HEAD: 0 байтів", path.stat().st_size == size, str(part["event_type"]))
    env.commit("порожній")
    env.index()
    last, length = env.lines()[-1]
    ok("коміт без змін символів: порожня різниця", last["event_type"] == "code.index_delta"
       and not last["payload"]["upserted"] and not last["payload"]["removed"], f"{length} Б")
    ok("свіжість: усі символи на новому HEAD", not env.store.read(
        "SELECT id FROM code_symbols WHERE own_revision = 0 AND revision <> ?",
        (last["payload"]["revision"],)))


# --- 4, 5 ---------------------------------------------------------------------

def history(env: Env, rng: random.Random, steps: int) -> None:
    names = {"x.py": ["x1", "x2"], "y.py": ["y1"]}
    for step in range(steps):
        move = rng.choice(("add", "edit", "drop", "delete", "restore", "shift", "none", "partial"))
        rel = rng.choice(sorted(names))
        if move == "add":
            names[rel].append(f"n{step}")
        elif move == "drop" and names[rel]:
            names[rel].pop(0)
        if move == "delete":
            (env.root / rel).unlink(missing_ok=True)
        elif move != "none":
            head = "# зсув\n" * (step if move == "shift" else 0)
            env.put(rel, head + source(names[rel], f"return {step if move == 'edit' else 1}"))
        env.commit(f"s{step}")
        if move == "partial":
            env.index(paths=[rel], historical=False, tracked_only=False)
        else:
            env.index()


def t4_rebuild(env: Env) -> None:
    env.index()
    history(env, random.Random(4), 25)
    kinds = [ev["event_type"] for ev, _length in env.lines()]
    ok("в історії є різниці", kinds.count("code.index_delta") > 10, str(kinds.count("code.index_delta")))
    live = projection(env.store)
    env.store.rebuild()
    again = projection(Store.open(env.root))
    for name in live:
        ok(f"перебудова дає те саме: {name}", live[name] == again[name], f"рядків {len(live[name])}")
    ok("повний doctor", env.store.doctor("full")["ok"])


def t5_snapshots_equal_deltas(env: Env) -> None:
    """Той самий перебіг повними знімками — тотожна проєкція."""
    total = 0
    for seed in range(4):
        inner = Env(functions=40)
        try:
            inner.index()
            history(inner, random.Random(seed), 12)
            # Розгортаємо кожну різницю в знімок, не користуючись проєкцією.
            side = inner.temp / "snap"
            side.mkdir()
            Store(side).init()
            store = Store.open(side)
            content: dict[str, dict] = {}
            for ev, _o, _l in ledger.iter_events(ledger.ledger_path(inner.root)):
                if ev["event_type"] not in KINDS:
                    continue
                p = ev["payload"]
                if ev["event_type"] == "code.indexed":
                    content = {s["id"]: s for s in p["symbols"]}
                else:
                    total += 1
                    content.update({s["id"]: s for s in p["upserted"]})
                    for sid in p["removed"]:
                        del content[sid]
                symbols = sorted(content.values(), key=lambda s: s["stable_key"])
                snap = {"repo_id": p["repo_id"], "revision": p["revision"], "symbols": symbols,
                        "edges": [], "extractor": p["extractor"], "capabilities": [],
                        "files": [], "index_digest": p["index_digest"]}
                store._clock = lambda when=ev["recorded_at"]: cairn_unified.canon.parse_iso(when)
                store.mutate(lambda con, snap=snap: store.append(
                    con, "code.indexed", p["repo_id"], snap, SYSTEM))
            mine, theirs = projection(inner.store, ids=False), projection(store, ids=False)
            for name in mine:
                ok(f"насіння {seed}: {name}", mine[name] == theirs[name], f"рядків {len(mine[name])}")
        finally:
            inner.close()
    ok("порівняння не порожнє", total > 20, f"різниць {total}")


# --- 6 ------------------------------------------------------------------------

def t6_foreign_base(env: Env) -> None:
    env.index()
    before = projection(env.store)
    payload = {"repo_id": env.repo, "revision": "f" * 40, "base_digest": "чужий", "index_digest": "інший",
               "symbol_count": 0, "upserted": [], "removed": [before["symbols"][0]["id"]],
               "edges_upserted": [], "edges_removed": [], "extractor": "x", "capabilities": []}
    ev = env.store.mutate(lambda con: env.store.append(con, "code.index_delta", env.repo, payload, SYSTEM))
    after = projection(env.store)
    ok("символи, обʼєкти й ревізії не змінено", all(
        before[k] == after[k] for k in before if k != "state"))
    ok("стоїть позначка", env.state()["diverged_event_id"] == ev["event_id"])
    ok("решта стану та сама", {**env.state(), "diverged_event_id": None} == before["state"][0])
    for level in ("fast", "full"):
        report = env.store.doctor(level)
        ok(f"doctor {level}: ok, але називає подію", report["ok"]
           and ev["event_id"] in check(report, "index_state")["detail"], check(report, "index_state")["detail"])
    env.index()
    last = env.lines()[-1][0]
    ok("наступна індексація пише знімок", last["event_type"] == "code.indexed")
    ok("позначку знято", env.state()["diverged_event_id"] is None)
    # Різниця в сховище, де стану ще немає: теж лише позначка.
    other = {**payload, "repo_id": "repo-other"}
    env.store.mutate(lambda con: env.store.append(con, "code.index_delta", "repo-other", other, SYSTEM))
    ok("без стану: 0 символів і позначка", env.store.read_one(
        "SELECT symbol_count, diverged_event_id FROM code_index_state WHERE repo_id = 'repo-other'")
        ["diverged_event_id"] is not None)
    ok("doctor після цього", env.store.doctor("full")["ok"])


# --- 7 ------------------------------------------------------------------------

def t7_transfer(env: Env) -> None:
    env.index()
    env.put("edit.py", source(["alpha"], "return 7"))
    env.commit("b")
    env.index()
    ok("у пакеті є різниця", env.lines()[-1][0]["event_type"] == "code.index_delta")
    bundle = federation.export_bundle(env.store)
    target = env.temp / "restored"
    federation.restore_bundle(bundle, target, HUMAN)
    restored = Store.open(target)
    ok("відновлення: символи тотожні", restored.read(SYMBOLS) == env.store.read(SYMBOLS))
    ok("відновлення: відбиток той самий",
       env.state(restored)["index_digest"] == env.state()["index_digest"])
    ok("відновлене сховище оголошує різниці",
       restored.manifest().get("ledger_features") == ["code.index_delta"])
    # Імпорт у сховище з власним індексом того самого репозиторію.
    side = env.temp / "own"
    side.mkdir()
    Store(side).init()
    own = Store.open(side)
    ident = code.git.identity(str(env.root))
    own.mutate(lambda con: own.append(con, "repository.upserted", ident["id"], ident, SYSTEM))
    env.put("edit.py", source(["delta"]))
    env.commit("c")
    nodes.index(own, env.repo, SYSTEM, tracked_only=True)
    result = federation.import_bundle(own, bundle, HUMAN, apply=True)
    ok("імпорт без винятку", result["applied_count"] > 0, str(result["applied_count"]))
    ok("doctor після імпорту", own.doctor("full")["ok"])
    nodes.index(own, env.repo, SYSTEM, historical=True, tracked_only=True)
    ok("після індексації — стан HEAD", own.read(SYMBOLS) == fresh_symbols(env))


# --- 8 ------------------------------------------------------------------------

def t8_zone(env: Env) -> None:
    from causal_scope import require_exclusive_store
    env.index()
    ok("одна зона проходить", require_exclusive_store(env.store, env.repo)["exclusive"])
    payload = {"repo_id": "repo-foreign", "revision": "1" * 40, "base_digest": "b", "index_digest": "d",
               "symbol_count": 0, "upserted": [], "removed": [], "edges_upserted": [],
               "edges_removed": [], "extractor": "x", "capabilities": []}
    env.store.mutate(lambda con: env.store.append(con, "code.index_delta", "repo-foreign", payload, SYSTEM))
    try:
        require_exclusive_store(env.store, env.repo)
        code_name = None
    except CairnError as exc:
        code_name = exc.code
    ok("чужа різниця -> відмова", code_name == "bundle_zone_mismatch", str(code_name))


# --- 9 ------------------------------------------------------------------------

def t9_tampered(env: Env) -> None:
    env.index()
    env.put("edit.py", source(["alpha"], "return 9") + source(["beta"]))
    env.commit("b")
    env.index()
    ok("чистий журнал: doctor ok", env.store.doctor("full")["ok"])

    def change(ev):
        if ev["event_type"] == "code.index_delta":
            ev["payload"]["upserted"][0]["fingerprint"] = "0" * 40
    rewrite(env, change)
    Store(env.root).rebuild()
    report = Store.open(env.root).doctor("full")
    ok("ланцюжок цілий", check(report, "ledger_chain")["ok"])
    ok("підміну в різниці видно", not check(report, "index_replay")["ok"],
       check(report, "index_replay")["detail"])


def t9b_database_changed(env: Env) -> None:
    """Рядок символа змінено в базі повз журнал."""
    env.index()
    con = env.store.connect()
    try:
        con.execute("UPDATE code_symbols SET fingerprint = 'x' WHERE id = "
                    "(SELECT id FROM code_symbols LIMIT 1)")
    finally:
        con.close()
    item = check(env.store.doctor("full"), "index_replay")
    ok("повний doctor бачить зміну", not item["ok"], item["detail"])


# --- 10 -----------------------------------------------------------------------

def t10_budget(env: Env) -> None:
    env.index()
    limit = env.state()["snapshot_records"]
    spent, kinds = 0, []
    for step in range(40):
        env.put("edit.py", source([f"e{i}" for i in range(8)], f"return {step}"))
        env.commit(f"s{step}")
        env.index()
        last = env.lines()[-1][0]
        kinds.append(last["event_type"])
        if last["event_type"] == "code.indexed":
            break
        spent += code.delta.cost(last["payload"])
        ok(f"крок {step}: витрачено {spent} < {limit}", spent < limit)
    ok("після бюджету — знімок", kinds[-1] == "code.indexed" and len(kinds) > 2, f"різниць {len(kinds) - 1}")
    ok("лічильник скинуто", env.state()["delta_records"] == 0)


# --- понад перелік проєкту -----------------------------------------------------

def t11_redaction(env: Env) -> None:
    """Секрет в імені файла: відбиток описує те, що лягло в журнал."""
    key = "sk-" + "A1b2" * 10
    env.put(f"{key}.py", source(["hidden"]))
    env.commit("secret")
    env.index()
    env.put("edit.py", source(["alpha"], "return 3"))
    env.commit("b")
    env.index()
    last = env.lines()[-1][0]
    ok("різниця не несе незмінений відредагований символ",
       last["event_type"] == "code.index_delta"
       and not any("hidden" in s["qualified_name"] for s in last["payload"]["upserted"]))
    ok("секрету в журналі немає", key.encode() not in ledger.ledger_path(env.root).read_bytes())
    ok("повний doctor", env.store.doctor("full")["ok"])


def t12_race(env: Env) -> None:
    """Стан змінився між плануванням і замком: план перераховано, а не застосовано."""
    second = Store.open(env.root)

    def race(between) -> tuple[dict, dict]:
        """`between()` в іншому потоці — після плану, перед замком першого."""
        real, inner = env.store.mutate, []

        def slow(fn, **kwargs):
            if not inner:
                worker = threading.Thread(target=lambda: inner.append(between()))
                worker.start()
                worker.join()
            return real(fn, **kwargs)
        env.store.mutate = slow
        try:
            return env.index(), inner[0]
        finally:
            del env.store.mutate

    def other() -> dict:
        return nodes.index(second, env.repo, SYSTEM, historical=True, tracked_only=True)

    def other_after_commit() -> dict:
        env.put("edit.py", source(["omega"]))
        env.commit("c")
        return other()

    env.index()
    env.put("edit.py", source(["alpha"], "return 4"))
    env.commit("b")
    result, inner = race(other)
    ok("перший писар записав різницю", inner["event_type"] == "code.index_delta")
    ok("другий побачив готовий стан", result["replayed"] and result["event_id"] == inner["event_id"])

    env.put("edit.py", source(["alpha"], "return 5"))
    env.commit("b2")
    result, inner = race(other_after_commit)
    ok("стани писарів справді різні", inner["index_digest"] != result["index_digest"])
    last = env.lines()[-1][0]
    ok("план перераховано від нового стану", last["event_id"] == result["event_id"]
       and last["payload"].get("base_digest") == inner["index_digest"])
    ok("розбіжності немає", env.state()["diverged_event_id"] is None
       and env.state()["index_digest"] == result["index_digest"] and env.store.doctor("full")["ok"])


def t13_features(env: Env) -> None:
    ok("до різниць маніфест без позначки", "ledger_features" not in env.store.manifest())
    env.index()
    env.commit("b")
    env.index()
    ok("з першою різницею — оголошено", env.store.manifest()["ledger_features"] == ["code.index_delta"])
    path = env.root / ".cairn" / "manifest.json"
    body = json.loads(path.read_text(encoding="utf-8"))
    body["ledger_features"].append("future.event")
    path.write_text(json.dumps(body), encoding="utf-8")
    for name, call in (("open", lambda: Store.open(env.root)), ("rebuild", lambda: Store(env.root).rebuild()),
                       ("init", lambda: Store(env.root).init())):
        try:
            call()
            got = None
        except CairnError as exc:
            got = exc.code
        ok(f"{name}: невідомий вид подій — відмова", got == "ledger_feature_unknown", str(got))


def t14_migration(env: Env) -> None:
    """База схеми 5 зі старим знімком: міграція, потім одразу різниця."""
    env.index()
    con = env.store.connect()
    try:
        con.execute("DROP TABLE code_index_state")
        con.execute("CREATE TABLE code_index_state (repo_id TEXT PRIMARY KEY, index_digest TEXT, "
                    "revision TEXT NOT NULL, event_id TEXT NOT NULL, symbol_count INTEGER NOT NULL, "
                    "indexed_at TEXT NOT NULL)")
        con.execute("UPDATE schema_meta SET version = 5")
    finally:
        con.close()
    from cairn_unified.store import _ENSURED
    _ENSURED.discard(str(env.store.db_path))
    env.store = Store.open(env.root)
    ok("схему піднято", env.store.schema_state()["stored"] == env.store.schema_state()["reader"] >= 6)
    env.commit("b")
    env.index()
    ok("перша індексація після міграції — різниця", env.lines()[-1][0]["event_type"] == "code.index_delta")
    ok("повний doctor", env.store.doctor("full")["ok"])


def t15_edges(env: Env) -> None:
    """Ребра (їх дає індексатор PHP) йдуть тією самою різницею."""
    base = [{"id": f"s{i}", "stable_key": f"k{i}", "language": "php", "qualified_name": f"q{i}",
             "fingerprint": "f", "path": "a.php", "kind": "function", "span": {}} for i in range(30)]
    edges = [{"id": f"e{i}", "from_key": "k0", "to_key": f"k{i}", "relation_type": "calls",
              "confidence": 1} for i in range(10)]

    def write(revision, symbols, links):
        return code.delta.write(env.store, "repo-php", revision, SYSTEM, extractor="php", capabilities=[],
                                build=lambda con: (symbols, links))
    write("r1", base, edges)
    changed = [{**edges[1], "confidence": 0.5}, *edges[2:]]
    write("r2", base, changed)
    last = env.lines()[-1][0]
    ok("різниця ребер", last["event_type"] == "code.index_delta" and not last["payload"]["upserted"]
       and [e["id"] for e in last["payload"]["edges_upserted"]] == ["e1"]
       and last["payload"]["edges_removed"] == ["e0"])
    rows = env.store.read("SELECT id, confidence, revision FROM code_edges ORDER BY id")
    ok("ребра в базі", len(rows) == 9 and rows[0] == {"id": "e1", "confidence": 0.5, "revision": "r2"}
       and {r["revision"] for r in rows} == {"r2"}, str(rows[:1]))
    write("r3", [{**base[0], "fingerprint": "g"}, *base[1:]], changed)
    ok("інший індексатор -> знімок", code.delta.write(
        env.store, "repo-php", "r3", SYSTEM, extractor="other", capabilities=[],
        build=lambda con: (base, changed))["event_type"] == "code.indexed")
    report = env.store.doctor("full")
    ok("повний doctor", check(report, "index_replay")["ok"], check(report, "index_replay")["detail"])
    ok("тіло різниці в базі урізане, повне — за зсувом", payload_hash(
        env.store.event_payload(last["event_id"])) == last["payload_hash"]
        and "edges_upserted" not in json.loads(env.store.read_one(
            "SELECT payload_json FROM events WHERE event_id = ?", (last["event_id"],))["payload_json"]))


CASES = (
    ("1. [падає до етапу 5] одна функція -> рядок < 10 %", t1_one_function),
    ("2. [падає до етапу 5] HEAD A -> B -> A -> B", t2_head_returns),
    ("3. той самий HEAD — 0 рядків; порожня різниця", t3_same_head),
    ("4. живі дописування = перебудова", t4_rebuild),
    ("5. різниці = рівнозначні знімки, випадкові історії", t5_snapshots_equal_deltas),
    ("6. чужа база: стан цілий, позначка, далі знімок", t6_foreign_base),
    ("7. експорт, відновлення, імпорт у власний індекс", t7_transfer),
    ("8. чужа різниця в зоні — відмова", t8_zone),
    ("9. підміна в різниці за цілого ланцюжка", t9_tampered),
    ("9b. символ змінено в базі", t9b_database_changed),
    ("10. бюджет різниць", t10_budget),
    ("11. секрет у шляху", t11_redaction),
    ("12. два індексатори одночасно", t12_race),
    ("13. ledger_features", t13_features),
    ("14. міграція 5 -> 6", t14_migration),
    ("15. ребра", t15_edges),
)


def main() -> int:
    print(f"cairn_unified: {cairn_unified.__file__}")
    only = set(sys.argv[1:])
    results: list[tuple[str, bool]] = []
    for name, fn in CASES:
        if only and name.split(".")[0] not in only:
            continue
        print(f"\n{name}")
        env = Env()
        try:
            fn(env)
            results.append((name, True))
        except Exception:                                # noqa: BLE001 — збираємо всі падіння
            traceback.print_exc(limit=6)
            results.append((name, False))
        finally:
            env.close()
    print()
    for name, passed in results:
        print(f"  {'ok  ' if passed else 'FAIL'} {name}")
    good = sum(1 for _name, passed in results if passed)
    print(f"\nВЕРДИКТ: різниці індексу {good}/{len(results)}")
    return 0 if good == len(results) and results else 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
