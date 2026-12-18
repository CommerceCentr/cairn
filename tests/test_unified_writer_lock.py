"""Єдиний писар сховища: замок записувача, хвіст перед записом, підміна бази.

Запуск:  python tests/test_unified_writer_lock.py

Відтворює дефекти незалежного ревʼю: розвилка журналу (дубль seq) при
перебудові, пошук із LIMIT до фільтра видимості, обрив між двома
перейменуваннями objects/. Дефекти 1 і 3 відтворюються РЕАЛЬНИМИ процесами:
перебудовник зупиняється перед підміною, поки інші пишуть.
Падіння однієї перевірки не зупиняє решту — вердикт у кінці.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cairn_unified  # noqa: E402
import cairn_unified.store as store_mod  # noqa: E402
from cairn_unified import ledger, semantic  # noqa: E402
from cairn_unified.canon import parse_iso, sha256_text  # noqa: E402
from cairn_unified.errors import CairnError  # noqa: E402
from cairn_unified.store import Store  # noqa: E402
from test_unified_store_open import Case, env, ok, tree  # noqa: E402

SYSTEM = {"kind": "system", "id": "writer-test"}


def put(store: Store, name: str) -> dict:
    body = {"id": name, "object_type": "decision", "lifecycle_state": "accepted",
            "title": name, "summary": name, "trust_class": "human_decision"}
    return store.mutate(lambda con: store.append(con, "object.upserted", name, body, SYSTEM))


# --- ролі дочірніх процесів -------------------------------------------------

def role(name: str, root: Path, *extra: str) -> int:
    marker = Path(str(root) + ".")
    if name == "rebuilder":                       # зупиняється перед підміною бази
        original = Store._swap_in

        def paused(self, *args):
            Path(str(root) + ".ready").write_text("1")
            while not Path(str(root) + ".go").exists():
                time.sleep(0.05)
            return original(self, *args)
        Store._swap_in = paused
        Store(root).rebuild()
    elif name == "longwriter":                    # відкрито ДО підміни, пише ПІСЛЯ
        store = Store.open(root)
        Path(str(root) + ".long-open").write_text("1")
        while not Path(str(root) + ".swapped").exists():
            time.sleep(0.05)
        print(put(store, "long-after")["seq"])
    elif name == "fresh":
        print(put(Store.open(root), extra[0])["seq"])
    elif name == "loop":                          # extra: тег, секунди, long|fresh
        tag, seconds, kind = extra[0], float(extra[1]), extra[2]
        store = Store.open(root) if kind == "long" else None
        end, done, errors = time.time() + seconds, 0, []
        while time.time() < end:
            try:
                put(store if store else Store.open(root), f"{tag}-{done}")
                done += 1
            except CairnError as exc:
                errors.append(exc.code)
            time.sleep(0.01)
        print(json.dumps({"n": done, "errors": errors}))
    elif name == "rebuild_loop":
        end, done, errors = time.time() + float(extra[0]), 0, []
        while time.time() < end:
            try:
                Store(root).rebuild()
                done += 1
            except CairnError as exc:
                errors.append(exc.code)
            time.sleep(0.05)
        print(json.dumps({"n": done, "errors": errors}))
    elif name == "holdwriter":
        with Store(root).writer_lock():
            Path(str(root) + ".held").write_text("1")
            time.sleep(float(extra[0]))
    elif name == "victim":                        # гине між двома перейменуваннями
        real, calls, point = os.replace, [0], extra[0]

        def rep(a, b):
            calls[0] += 1
            if point == "after_db_swap" and calls[0] == 2:
                os._exit(9)
            if point == "mid_objects" and calls[0] == 3:
                os._exit(9)
            return real(a, b)
        store_mod.os.replace = rep
        Store(root).rebuild()
    del marker
    return 0


def spawn(name: str, root: Path, *extra: str, out: bool = False) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "role", name, str(root), *extra],
                            env=env(), cwd=str(ROOT), text=True, encoding="utf-8",
                            stdout=subprocess.PIPE if out else None)


def wait_for(path: Path, seconds: float = 30) -> None:
    end = time.time() + seconds
    while not path.exists():
        if time.time() > end:
            raise TimeoutError(str(path))
        time.sleep(0.05)


def audit(case: Case, expected_names: set[str]) -> None:
    events = ledger.read_events(case.ledger)
    seqs = [e["seq"] for e in events]
    ok("seq журналу без дублів і без прогалин", seqs == list(range(1, len(seqs) + 1)), str(seqs)[-80:])
    ok("ланцюжок журналу цілий", ledger.verify(case.ledger)["ok"])
    reopened = Store.open(case.root)
    ok("сховище відкривається", reopened is not None)
    in_db = {r["id"] for r in reopened.read("SELECT id FROM objects")}
    ok("кожен запис журналу є в базі", expected_names <= in_db, str(sorted(expected_names - in_db))[:80])
    ok("подій у базі стільки ж, скільки в журналі",
       reopened.read_one("SELECT COUNT(*) AS n FROM events")["n"] == len(events))


# --- 1. розвилка журналу ----------------------------------------------------

def w1_no_fork_around_swap(case: Case) -> None:
    root = case.root
    put(case.store, "before-1")
    put(case.store, "before-2")
    long_proc = spawn("longwriter", root, out=True)
    rebuilder = spawn("rebuilder", root)
    try:
        _w1_body(case, root, long_proc, rebuilder)
    finally:                                       # жодних осиротілих дочірніх процесів
        Path(str(root) + ".go").write_text("1")
        Path(str(root) + ".swapped").write_text("1")
        for proc in (long_proc, rebuilder):
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()


def _w1_body(case: Case, root: Path, long_proc, rebuilder) -> None:
    wait_for(Path(str(root) + ".long-open"))
    wait_for(Path(str(root) + ".ready"))
    during = subprocess.run([sys.executable, str(Path(__file__).resolve()), "role", "fresh", str(root),
                             "during"], env=env(), cwd=str(ROOT), capture_output=True, text=True,
                            encoding="utf-8", timeout=60)
    ok("писар під час перебудови не блокується нею", during.returncode == 0, during.stderr[-200:])
    Path(str(root) + ".go").write_text("1")
    ok("перебудова завершилась", rebuilder.wait(timeout=60) == 0)
    Path(str(root) + ".swapped").write_text("1")
    long_out = long_proc.communicate(timeout=60)[0]
    ok("давно відкритий писар дописав після підміни", long_proc.returncode == 0, long_out[-100:])
    after = subprocess.run([sys.executable, str(Path(__file__).resolve()), "role", "fresh", str(root),
                            "after"], env=env(), cwd=str(ROOT), capture_output=True, text=True,
                           encoding="utf-8", timeout=60)
    ok("новий писар після підміни дописав", after.returncode == 0, after.stderr[-200:])
    audit(case, {"before-1", "before-2", "during", "long-after", "after"})


def w2_stress_writers_and_rebuilds(case: Case) -> None:
    for i in range(10):
        put(case.store, f"seed-{i}")
    seconds = "6"
    procs = [spawn("loop", case.root, f"f{i}", seconds, "fresh", out=True) for i in range(3)]
    procs.append(spawn("loop", case.root, "L", seconds, "long", out=True))
    procs.append(spawn("rebuild_loop", case.root, seconds, out=True))
    reports = [json.loads(p.communicate(timeout=120)[0].strip().splitlines()[-1]) for p in procs]
    written = sum(r["n"] for r in reports[:4])
    bad = {e for r in reports[:4] for e in r["errors"]} - {"store_locked"}
    ok("писарі не мають інших помилок, ніж «зайнято»", not bad, str(bad))
    ok("перебудови відбулись", reports[4]["n"] >= 1, str(reports[4]))
    bad_rebuild = set(reports[4]["errors"]) - {"rebuild_swap_failed", "rebuild_in_progress", "store_locked"}
    ok("перебудови не мають інших помилок", not bad_rebuild, str(bad_rebuild))
    events = ledger.read_events(case.ledger)
    ok("у журналі рівно стільки записів, скільки підтвердили писарі",
       len(events) == 1 + 3 + 10 + written, f"{len(events)} vs {14 + written}")
    audit(case, {f"seed-{i}" for i in range(10)})


# --- b: попередня звірка в транзакції ---------------------------------------

def w3_mutate_applies_tail_first(case: Case) -> None:
    case.forge("foreign")
    stale = Store(case.root)                      # без open: своя база не знає про хвіст
    event = put(stale, "mine")
    ok("власний запис іде ПІСЛЯ чужого хвоста", event["seq"] == len(ledger.read_events(case.ledger)))
    audit(case, {"mine", "obj-0"})
    ok("чужий хвіст застосовано", Store.open(case.root).read_one(
        "SELECT 1 AS x FROM agents WHERE id = 'foreign'") is not None)


def w4_mutate_refuses_diverged_before_writing(case: Case) -> None:
    data = case.ledger.read_bytes()
    case.ledger.write_bytes(data[:data.rstrip(b"\n").rfind(b"\n") + 1])
    size = case.ledger.stat().st_size
    try:
        put(case.store, "must-not-write")
    except CairnError as exc:
        ok("запис на розбіжному журналі відмовляє", exc.code == "ledger_diverged", exc.code)
    else:
        ok("запис на розбіжному журналі відмовляє", False, "записав")
    ok("нічого не дописано", case.ledger.stat().st_size == size)


# --- d: відкриття без замка записувача --------------------------------------

def w5_open_ignores_writer_lock(case: Case) -> None:
    holder = spawn("holdwriter", case.root, "6")
    try:
        wait_for(Path(str(case.root) + ".held"))
        done, elapsed = case.open_in_subprocess()
        ok("відкриття актуального сховища не чекає писаря", done.returncode == 0 and elapsed < 3,
           f"код {done.returncode}, {elapsed:.1f} с")
        old = store_mod.WRITER_WAIT
        store_mod.WRITER_WAIT = 0.4
        try:
            put(case.store, "blocked")
        except CairnError as exc:
            ok("запис під чужим замком — зрозуміла помилка", exc.code == "store_locked"
               and "locked" in exc.message, exc.code)
        else:
            ok("запис під чужим замком — зрозуміла помилка", False, "записав")
        finally:
            store_mod.WRITER_WAIT = old
    finally:
        holder.wait(timeout=30)


# --- c: порядок замків і фаза побудови --------------------------------------

def w6_lock_order_and_unlocked_build(case: Case) -> None:
    depths: list[int] = []
    original = Store._apply_ledger_event
    key = str(case.store.cairn / "runtime" / "ledger.lock")

    def spy(self, con, ev, *where):
        depths.append(store_mod._WRITERS.get(key, {}).get("depth", 0))
        return original(self, con, ev, *where)
    Store._apply_ledger_event = spy
    store_mod.LOCK_TRACE = []
    try:
        case.store.rebuild()
        trace = list(store_mod.LOCK_TRACE)
    finally:
        Store._apply_ledger_event = original
        store_mod.LOCK_TRACE = None
    ok("довга побудова йде без замка записувача", depths and all(d == 0 for d in depths), str(depths))
    ok("порядок замків: rebuild -> writer, відпуск навпаки",
       trace == ["rebuild:acquire", "writer:acquire", "writer:release", "rebuild:release"], str(trace))


def w7_swap_retry_releases_writer_lock(case: Case) -> None:
    real, calls, target = os.replace, [0], str(case.db)

    def flaky(a, b):
        if str(b) == target:
            calls[0] += 1
            if calls[0] <= 3:
                raise PermissionError(13, "файл тримає читач")
        return real(a, b)
    os.replace = flaky
    try:
        case.store.rebuild()
    finally:
        os.replace = real
    ok("підміна повторювалась і вдалась", calls[0] == 4, f"спроб {calls[0]}")
    ok("база здорова після повторів", Store.open(case.root).doctor()["ok"])
    # Тривала відмова: писар має проходити між спробами, стан лишається старим.
    events = case.events_in_db()
    old = Store.SWAP_RETRY_SECONDS
    Store.SWAP_RETRY_SECONDS = 3.0

    def always(a, b):
        if str(b) == target:
            raise PermissionError(13, "файл тримає читач")
        return real(a, b)
    os.replace = always
    appended: list[float] = []

    def writer():
        time.sleep(0.5)
        started = time.time()
        put(Store(case.root), "during-retry")
        appended.append(time.time() - started)
    thread = threading.Thread(target=writer)
    thread.start()
    try:
        case.store.rebuild()
    except CairnError as exc:
        ok("після ліміту — гучна помилка", exc.code == "rebuild_swap_failed", exc.code)
    else:
        ok("після ліміту — гучна помилка", False, "мовчки")
    finally:
        os.replace = real
        Store.SWAP_RETRY_SECONDS = old
        thread.join(timeout=30)
    ok("писар проходив між спробами підміни", appended and appended[0] < 0.5, str(appended))
    ok("стара база ціла й має запис, зроблений у вікні", Store.open(case.root).read_one(
        "SELECT COUNT(*) AS n FROM events")["n"] == events + 1)
    ok("тимчасові файли прибрано", not (case.db.parent / (case.db.name + ".new")).exists())


def w8_wal_guard_blocks_swap(case: Case) -> None:
    reader = sqlite3.connect(str(case.db), isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM events").fetchall()     # знімок, що не дає обнулити WAL
    put(case.store, "after-snapshot")
    real, replaced = os.replace, []

    def spy(a, b):
        if str(b) == str(case.db):
            replaced.append(str(a))
            raise PermissionError(13, "спостерігач")
        return real(a, b)
    old = Store.SWAP_RETRY_SECONDS
    Store.SWAP_RETRY_SECONDS = 0.6
    os.replace = spy
    try:
        try:
            case.store.rebuild()
        except CairnError as exc:
            ok("неперенесений WAL блокує підміну гучно", exc.code == "rebuild_swap_failed", exc.code)
        else:
            ok("неперенесений WAL блокує підміну гучно", False, "підмінено")
    finally:
        os.replace = real
        Store.SWAP_RETRY_SECONDS = old
        reader.execute("ROLLBACK")
        reader.close()
    ok("до підміни справа не дійшла", not replaced, str(replaced))


# --- 3. обрив між перейменуваннями -------------------------------------------

def _killed(case: Case, point: str) -> None:
    orphan = case.root / ".cairn" / "objects" / "decision" / "orphan.json"
    orphan.write_text("{}", encoding="utf-8")
    victim = subprocess.run([sys.executable, str(Path(__file__).resolve()), "role", "victim",
                             str(case.root), point], env=env(), cwd=str(ROOT), timeout=120)
    ok("жертва загинула посеред підміни", victim.returncode == 9, str(victim.returncode))


def w9_kill_after_db_swap(case: Case) -> None:
    _killed(case, "after_db_swap")
    put(Store(case.root), "post-kill")            # без open: пише в старий (застарілий) objects/
    Store.open(case.root)
    objects = case.root / ".cairn" / "objects"
    names = set(tree(objects))
    ok("objects/ добудовано: сирітського файла немає", "decision/orphan.json" not in names, str(sorted(names)))
    ok("записане після обриву збережено", "decision/post-kill.json" in names)
    ok("усі обʼєкти на місці", {f"decision/obj-{i}.json" for i in range(3)} <= names)
    left = [p.name for p in (case.root / ".cairn").iterdir() if p.name.startswith("objects.")]
    ok("службових файлів не лишилось", not left, str(left))


def w10_kill_between_renames(case: Case) -> None:
    _killed(case, "mid_objects")
    ok("objects/ зник (саме так виглядає обрив)", not (case.root / ".cairn" / "objects").exists())
    Store.open(case.root)
    names = set(tree(case.root / ".cairn" / "objects"))
    ok("відкриття повернуло objects/", {f"decision/obj-{i}.json" for i in range(3)} <= names, str(sorted(names)))
    ok("сирітського файла немає", "decision/orphan.json" not in names)
    left = [p.name for p in (case.root / ".cairn").iterdir() if p.name.startswith("objects.")]
    ok("службових файлів не лишилось", not left, str(left))


def w11_finish_does_not_touch_running_rebuild(case: Case) -> None:
    from cairn_unified.zones import _NonBlockingLock
    cairn = case.root / ".cairn"
    (cairn / "objects.new").mkdir()
    (cairn / "objects.new" / "x.json").write_text("{}", encoding="utf-8")
    (cairn / "objects.swap").write_text(json.dumps({"token": 1, "size": 0}), encoding="utf-8")
    lock = _NonBlockingLock(cairn / "runtime" / "rebuild.lock")
    with lock:
        ok("замок перебудови взято", lock.held)
        Store.open(case.root)
        ok("чужа перебудова не зачеплена", (cairn / "objects.new" / "x.json").exists()
           and (cairn / "objects.swap").exists())
    Store.open(case.root)
    ok("без перебудови застарілу позначку прибрано", not (cairn / "objects.swap").exists())


def w12_drop_leftovers_restores_old_objects(case: Case) -> None:
    cairn = case.root / ".cairn"
    os.replace(cairn / "objects", cairn / "objects.old")
    ok("objects/ немає", not (cairn / "objects").exists())
    case.store._drop_leftovers(case.db.with_name(case.db.name + ".new"), cairn / "objects.new",
                               cairn / "objects.old")
    ok("повернуто з objects.old", len(tree(cairn / "objects")) == 3 and not (cairn / "objects.old").exists())


# --- e: перебудова перевіряє ланцюжок ---------------------------------------

def _expect_broken(case: Case, what: str) -> None:
    events = case.events_in_db()
    snapshot = tree(case.root / ".cairn" / "objects")
    try:
        case.store.rebuild()
    except CairnError as exc:
        ok(what, exc.code == "ledger_broken", exc.code)
    else:
        ok(what, False, "перебудувала")
    ok("стара база ціла", case.events_in_db() == events and Store.open.__func__ is not None)
    ok("objects/ ціле", tree(case.root / ".cairn" / "objects") == snapshot)
    ok("недобудоване прибрано", not (case.db.parent / (case.db.name + ".new")).exists()
       and not (case.root / ".cairn" / "objects.new").exists())


def w13_rebuild_refuses_fork(case: Case) -> None:
    lines = case.ledger.read_bytes().splitlines(keepends=True)
    twin = json.loads(lines[-1])
    twin["event_id"] = "evt_fork"                 # та сама позиція, інша подія: розвилка
    lines.append((json.dumps(twin, sort_keys=True, separators=(",", ":")) + "\n").encode())
    case.ledger.write_bytes(b"".join(lines))
    _expect_broken(case, "розвилка журналу -> ledger_broken")


def w14_rebuild_refuses_tampered_payload(case: Case) -> None:
    data = case.ledger.read_bytes()
    case.ledger.write_bytes(data.replace(b"summary obj-1", b"summary OBJ-1", 1))
    _expect_broken(case, "підміна вмісту події -> ledger_broken")


# --- 2. пошук ---------------------------------------------------------------

def _sym(i: int) -> dict:
    sid = f"nd-{i:05d}"
    return {"id": sid, "stable_key": sid, "language": "python", "qualified_name": f"function:fn{i}",
            "fingerprint": "f", "body_fingerprint": "f", "precision": "ast", "path": "a.py",
            "span": {"start_line": 1, "end_line": 2, "start_byte": 0, "end_byte": 5}}


def w15_search_filters_before_limit(case: Case) -> None:
    stamps = ["2026-04-01T10:00:00.000Z", "2026-04-02T10:00:00.000Z"]
    now = {"t": stamps[0]}
    case.store._clock = lambda: parse_iso(now["t"])

    def index(rev: str, symbols: list[dict]) -> None:
        payload = {"repo_id": "r", "revision": rev, "symbols": symbols, "edges": [], "extractor": "t",
                   "capabilities": [], "files": ["a.py"], "index_digest": sha256_text(rev)}
        case.store.mutate(lambda con: case.store.append(con, "code.indexed", "r", payload, SYSTEM, rev))
    index("h1", [_sym(i) for i in range(700)])
    now["t"] = stamps[1]
    index("h2", [_sym(i) for i in range(700, 720)])
    found = semantic.query(case.store, object_type="symbol", text="function")["objects"]
    ok("чинні символи не витіснені закритими з перших 500", len(found) == 20, f"{len(found)} із 20")
    past = semantic.query(case.store, object_type="symbol", text="fn12", as_of="2026-04-01T20:00:00.000Z")
    ok("as_of-пошук бачить закриті символи (рядки індексу лишились)", len(past["objects"]) == 11,
       f"{len(past['objects'])}")
    ok("а тепер закритих немає", not semantic.query(case.store, object_type="symbol", text="fn12")["objects"])
    ok("тип відбирається до ліміту", len(semantic.query(
        case.store, object_type="decision", text="function")["objects"]) == 0)


def w16_append_does_not_scan_events(case: Case) -> None:
    seen: list[str] = []
    real = Store.connect

    def traced(self):
        con = real(self)
        con.set_trace_callback(seen.append)
        return con
    Store.connect = traced
    try:
        put(case.store, "single")

        def batch(con):
            for name in ("b1", "b2", "b3"):
                case.store.append(con, "agent.upserted", name, {"id": name}, SYSTEM)
        case.store.mutate(batch, batch_ledger=True)
        put(case.store, "after-batch")
    finally:
        Store.connect = real
    scans = [s for s in seen if "FROM events" in s and "ORDER BY seq" in s]
    ok("append не скануватиме events заради seq", not scans, str(scans[:1]))
    audit(case, {"single", "after-batch"})
    ok("seq послідовні в пакеті", [e["seq"] for e in ledger.read_events(case.ledger)][-5:]
       == list(range(len(ledger.read_events(case.ledger)) - 4, len(ledger.read_events(case.ledger)) + 1)))
    fresh = Case.__new__(Case)                      # перша подія порожнього сховища
    fresh.temp = Path(__import__("tempfile").mkdtemp(prefix="cairn-empty-"))
    fresh.root = fresh.temp / "p"
    fresh.root.mkdir()
    try:
        Store(fresh.root).init()
        first = ledger.read_events(ledger.ledger_path(fresh.root))[0]
        ok("перша подія: seq 1 і нульовий prev_hash", first["seq"] == 1 and first["prev_hash"] == "0" * 64)
        ok("ланцюжок цілий", ledger.verify(ledger.ledger_path(fresh.root))["ok"])
    finally:
        import shutil
        shutil.rmtree(fresh.temp, ignore_errors=True)


# --- ревʼю 2: привиди, кеш голови, замок лише для читання, zones, відкат ---------

def w17_no_ghost_files(case: Case) -> None:
    objects = case.root / ".cairn" / "objects" / "decision"
    body = {"id": "ghost1", "object_type": "decision", "lifecycle_state": "accepted",
            "title": "g", "summary": "g", "trust_class": "human_decision"}

    def bad(con):
        case.store.append(con, "object.upserted", "ghost1", body, SYSTEM)
        raise RuntimeError("відкат")
    try:
        case.store.mutate(bad, batch_ledger=True)
    except RuntimeError:
        pass
    ok("відкочений пакет не лишає файла в objects/", not (objects / "ghost1.json").exists())
    real = ledger.append_lines

    def failing(path, events):
        raise OSError("диск")
    ledger.append_lines = failing
    try:
        case.store.mutate(lambda con: case.store.append(con, "object.upserted", "ghost2",
                                                         dict(body, id="ghost2"), SYSTEM),
                          batch_ledger=True)
    except OSError:
        pass
    finally:
        ledger.append_lines = real
    ok("збій запису журналу не лишає файла", not (objects / "ghost2.json").exists())

    def good(con):
        for name in ("p1", "p2"):
            case.store.append(con, "object.upserted", name, dict(body, id=name), SYSTEM)
    case.store.mutate(good, batch_ledger=True)
    ok("успішний пакет матеріалізує файли", (objects / "p1.json").exists() and (objects / "p2.json").exists())
    audit(case, {"p1", "p2"})


def w18_head_cache_sees_same_size_replacement(case: Case) -> None:
    put(case.store, "last")
    calls = [0]
    real = ledger.read_line_at

    def counting(*args):
        calls[0] += 1
        return real(*args)
    ledger.read_line_at = counting
    try:
        put(case.store, "cheap")
        ok("власний запис не коштує читання рядка", calls[0] == 0, f"читань {calls[0]}")
    finally:
        ledger.read_line_at = real
    data = case.ledger.read_bytes()
    marker = b'"title":"cheap"'
    at = data.rfind(marker)
    case.ledger.write_bytes(data[:at] + b'"title":"CHEAP"' + data[at + len(marker):])
    ok("довжина та сама", case.ledger.stat().st_size == len(data))
    size = case.ledger.stat().st_size
    try:
        put(case.store, "after")
    except CairnError as exc:
        ok("довгоживучий екземпляр бачить підміну рядка тієї самої довжини",
           exc.code == "ledger_diverged", exc.code)
    else:
        ok("довгоживучий екземпляр бачить підміну рядка тієї самої довжини", False, "дописав мовчки")
    ok("нічого не дописано", case.ledger.stat().st_size == size)
    try:
        Store.open(case.root)
    except CairnError as exc:
        ok("новий відкривач теж бачить", exc.code == "ledger_diverged", exc.code)
    else:
        ok("новий відкривач теж бачить", False, "відкрилось")


def w19_readonly_lock_file_is_clear_error(case: Case) -> None:
    import stat
    put(case.store, "warm")
    for name, action in (("ledger.lock", lambda: put(case.store, "x")),
                         ("rebuild.lock", lambda: case.store.rebuild())):
        path = case.root / ".cairn" / "runtime" / name
        path.write_bytes(b"") if not path.exists() else None
        os.chmod(path, stat.S_IREAD)
        try:
            try:
                action()
            except CairnError as exc:
                ok(f"{name} лише для читання -> CairnError", exc.code == "store_lock_unavailable", exc.code)
            except PermissionError as exc:
                ok(f"{name} лише для читання -> CairnError", False, f"сирий {exc!r}")
            else:
                ok(f"{name} лише для читання -> CairnError", False, "пройшло")
        finally:
            os.chmod(path, stat.S_IREAD | stat.S_IWRITE)


def w20_zones_import_takes_writer_lock(case: Case) -> None:
    import tempfile
    from cairn_unified import zones
    actor = {"kind": "human", "id": "z"}
    zones.descriptor(case.store, "z.loc", repo="a" * 40, pathspec="*.php", actor=actor)
    bundle = zones.export_bundle(case.store, ["z.loc"])
    target_root = Path(tempfile.mkdtemp(prefix="cairn-zimp-", dir=str(case.temp)))
    Store(target_root).init()
    target = Store.open(target_root)
    size = ledger.ledger_path(target_root).stat().st_size
    holder = spawn("holdwriter", target_root, "5")
    old = store_mod.WRITER_WAIT
    try:
        wait_for(Path(str(target_root) + ".held"))
        store_mod.WRITER_WAIT = 0.4
        try:
            zones.import_bundle(target, bundle, actor=actor)
        except CairnError as exc:
            ok("імпорт зон чекає замка писаря й відмовляє зрозуміло", exc.code == "store_locked", exc.code)
        else:
            ok("імпорт зон чекає замка писаря й відмовляє зрозуміло", False, "записав повз замок")
    finally:
        store_mod.WRITER_WAIT = old
        holder.wait(timeout=30)
    ok("журнал цілі не зачеплено", ledger.ledger_path(target_root).stat().st_size == size)
    result = zones.import_bundle(target, bundle, actor=actor)
    ok("без чужого замка імпорт проходить", result["ok"], str(result.get("status")))


def w21_rollback_resets_head_cache(case: Case) -> None:
    put(case.store, "cached")
    ok("після запису кеш голови є", case.store._known_head is not None)

    def bad(con):
        case.store.append(con, "agent.upserted", "doomed", {"id": "doomed"}, SYSTEM)
        raise RuntimeError("відкат після запису рядка в журнал")
    try:
        case.store.mutate(bad)
    except RuntimeError:
        pass
    # Рядок уже в журналі, база відкотилась: довіряти кешу голови не можна.
    ok("після відкату кеш голови скинуто", case.store._known_head is None)
    put(case.store, "next")
    audit(case, {"cached", "next"})


CASES = (
    ("1. [падає] розвилка журналу навколо підміни, реальні процеси", w1_no_fork_around_swap),
    ("2. [падає] стрес: писарі + перебудови в циклі", w2_stress_writers_and_rebuilds),
    ("3. [падає] запис спершу докладає чужий хвіст", w3_mutate_applies_tail_first),
    ("4. запис на розбіжному журналі нічого не пише", w4_mutate_refuses_diverged_before_writing),
    ("5. відкриття не чекає замка писаря; запис — зрозуміла помилка", w5_open_ignores_writer_lock),
    ("6. порядок замків і побудова без замка", w6_lock_order_and_unlocked_build),
    ("7. повтори підміни, писар проходить між спробами", w7_swap_retry_releases_writer_lock),
    ("8. WAL-сторож блокує підміну", w8_wal_guard_blocks_swap),
    ("9. [падає] обрив після підміни бази добудовується при відкритті", w9_kill_after_db_swap),
    ("10. [падає] обрив між перейменуваннями objects/", w10_kill_between_renames),
    ("11. відкриття не чіпає перебудову, що йде", w11_finish_does_not_touch_running_rebuild),
    ("12. _drop_leftovers повертає objects.old", w12_drop_leftovers_restores_old_objects),
    ("13. перебудова відмовляє на розвилці журналу", w13_rebuild_refuses_fork),
    ("14. перебудова відмовляє на підміненому вмісті", w14_rebuild_refuses_tampered_payload),
    ("15. [падає] пошук: видимість у SQL до LIMIT", w15_search_filters_before_limit),
    ("16. [падає] append не скануває events заради seq", w16_append_does_not_scan_events),
    ("17. [падає] відкочений пакет не лишає файлів-привидів", w17_no_ghost_files),
    ("18. [падає] кеш голови бачить підміну рядка тієї самої довжини", w18_head_cache_sees_same_size_replacement),
    ("19. [падає] замок лише для читання -> зрозуміла помилка", w19_readonly_lock_file_is_clear_error),
    ("20. імпорт зон бере замок писаря", w20_zones_import_takes_writer_lock),
    ("21. відкат скидає кеш голови", w21_rollback_resets_head_cache),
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
    if len(sys.argv) > 2 and sys.argv[1] == "role":
        return role(sys.argv[2], Path(sys.argv[3]), *sys.argv[4:])
    print(f"cairn_unified: {cairn_unified.__file__}  sqlite {sqlite3.sqlite_version}")
    results: list[tuple[str, bool]] = []
    only = set(sys.argv[1:])                      # номери кейсів для вибіркового прогону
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
    print("ВЕРДИКТ: єдиний писар, підміна бази й пошук перевірені")
    return 0


if __name__ == "__main__":
    sys.exit(main())
