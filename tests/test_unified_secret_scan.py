"""Пошук секретів у doctor: чистий рядок журналу не обходиться (той самий вирок).

Запуск:  python tests/test_unified_secret_scan.py

Тест 1 написано ДО правки й показано падаючим на старому коді: там doctor
обходить кожне тіло, зокрема чисту подію індексу. Тести 2-3 звіряють вирок
нового шляху зі старим `secret_hits` на позитивних зразках, згортанні
регістру, екрануванні JSON і випадкових рядках; тест 4 — що секрет у великій
події індексу doctor бачить на обох рівнях; тести 5-7 — що секрет, літерал
якого в байтах рядка сховано (`\\u`, `\\/`, знак Кельвіна U+212A замість `k`),
doctor однаково бачить; тест 8 — те саме для рядка в UTF-16.
"""

from __future__ import annotations

import json
import random
import re
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cairn_unified  # noqa: E402
import cairn_unified.redact as redact  # noqa: E402
import cairn_unified.store as store_mod  # noqa: E402
from cairn_unified import ledger  # noqa: E402
from cairn_unified.canon import canonical, parse_iso, sha256_text  # noqa: E402
from cairn_unified.store import Store  # noqa: E402

SYSTEM = {"kind": "system", "id": "scan-test"}
REPO = "repo-scan"
T1, T2 = "2026-03-01T10:00:00.000Z", "2026-03-02T10:00:00.000Z"


def ok(name: str, condition: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if condition else 'FAIL'} {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        raise AssertionError(name)


def many(count: int, fp: str = "f1") -> list[dict]:
    out = []
    for i in range(count):
        path, name = f"m{i % 7}.py", f"fn_{i:04d}"
        key = "nd-" + sha256_text(REPO + path + name)[:16]
        out.append({"id": key, "stable_key": key, "language": "python",
                    "qualified_name": f"function:{name}", "fingerprint": fp,
                    "body_fingerprint": fp, "precision": "ast", "path": path,
                    "span": {"start_line": i, "end_line": i + 2, "start_byte": i * 10,
                             "end_byte": i * 10 + 30}})
    return out


class Env:
    def __init__(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="cairn-scan-"))
        self.root = self.temp / "p"
        self.root.mkdir()
        Store(self.root).init()
        self.store = Store.open(self.root)
        self.now = T1
        self.store._clock = lambda: parse_iso(self.now)

    def index(self, when: str, revision: str, symbols: list[dict]) -> dict:
        self.now = when
        payload = {"repo_id": REPO, "revision": revision, "symbols": symbols,
                   "edges": [], "extractor": "test/1", "capabilities": [],
                   "files": sorted({s["path"] for s in symbols}),
                   "index_digest": sha256_text(json.dumps([revision, symbols], sort_keys=True))}
        key = f"code-index:{REPO}:{revision}:{payload['index_digest']}"
        return self.store.mutate(
            lambda con: self.store.append(con, "code.indexed", REPO, payload, SYSTEM, key))

    def ledger_line(self, event_id: str) -> tuple[dict, int, int]:
        for ev, offset, length in ledger.iter_events(ledger.ledger_path(self.root)):
            if ev["event_id"] == event_id:
                return ev, offset, length
        raise AssertionError(f"{event_id} немає в журналі")

    def close(self) -> None:
        shutil.rmtree(self.temp, ignore_errors=True)

SAMPLES = (
    "sk-ant-" + "a1B2c3D4e5F6g7H8i9J0",
    "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "AKIA" + "ABCDEFGHIJKLMNOP",
    "AIza" + "B" * 33,
    "xoxb-" + "1234567890ab",
    "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12,
    "-----BEGIN RSA PRIVATE KEY-----",
    "Bearer " + "x" * 24,
    "password=hunter22",
    "API-KEY: abcdef12",
    "postgres://user:pw@host/db",
)
#: Згортання регістру: `(?i)` ототожнює ці символи з ASCII, `bytes.lower()` — ні.
FOLDED = ("paſsword=hunter22", "api_Key=abcdef12", "BEARER " + "y" * 24,
          "İ password: zz" + "q" * 6, "PaSsWd=abcdefgh")


def walked_payloads(monkey: list) -> list:
    """Підмінити обхід (`secret_hits`) лічильником; повертає перелік обійдених тіл."""
    seen: list = []
    original = redact.secret_hits

    def spy(value):
        seen.append(value)
        return original(value)
    for module in (redact, store_mod):
        if hasattr(module, "secret_hits"):
            monkey.append((module, module.secret_hits))
            module.secret_hits = spy
    return seen


def unpatch(monkey: list) -> None:
    for module, value in monkey:
        module.secret_hits = value


def encodings(event: dict) -> list[tuple[str, bytes]]:
    text = canonical(event)
    out = [("canonical", text.encode("utf-8")),
           ("ensure_ascii", json.dumps(event, ensure_ascii=True, sort_keys=True).encode("ascii")),
           ("escaped_slash", text.replace("/", "\\/").encode("utf-8"))]
    for name, raw in out:
        if json.loads(raw) != event:
            raise AssertionError(f"кодування {name} не дає ту саму подію: тест без сили")
    return out


def same_verdict(payload) -> tuple[bool, str]:
    event = {"event_id": "e", "payload": payload}
    want = redact.secret_hits(payload)
    for name, raw in encodings(event):
        got = redact.secret_hits_line(raw, payload)
        if got != want:
            return False, f"{name}: {got} != {want} для {payload!r}"[:300]
    return True, ""


# --- 1: [падає сьогодні] ------------------------------------------------------

def t1_clean_index_not_walked(env: Env) -> None:
    ev = env.index(T1, "head-1", many(300))
    monkey: list = []
    seen = walked_payloads(monkey)
    try:
        report = env.store.doctor("full")
    finally:
        unpatch(monkey)
    ok("повний doctor зелений", report["ok"], str([c for c in report["checks"] if not c["ok"]]))
    walked_index = [p for p in seen if isinstance(p, dict) and "symbols" in p]
    ok("чисту подію індексу не обходили", not walked_index,
       f"обійдено тіл індексу: {len(walked_index)} (усього обходів {len(seen)})")
    _full, _offset, length = env.ledger_line(ev["event_id"])
    ok("рядок події індексу великий (інакше перевірка нічого не міряє)", length > 30_000, str(length))


# --- 2: вирок = старий вирок ---------------------------------------------------

def t2_same_verdict_samples(env: Env) -> None:
    positives = 0
    for text in SAMPLES + FOLDED:
        for wrap in (text, f"x {text} y", f"line\n{text}", text.upper(), text.lower()):
            for payload in (wrap, {"k": wrap}, {"a": [1, {"b": wrap}]}, {wrap[:20]: "v"}):
                positives += bool(redact.secret_hits(payload))
                same, detail = same_verdict(payload)
                if not same:
                    ok(f"той самий вирок: {wrap[:24]!r}", False, detail)
    ok("зразки справді є секретами (інакше перевірка порожня)", positives > 100, str(positives))
    for text in SAMPLES:
        hit = redact.secret_hits(text)
        ok(f"зразок {text[:12]!r} ловиться обома", hit and redact.secret_hits_line(
            canonical({"payload": text}).encode("utf-8"), text) == hit, str(hit))


def t3_same_verdict_fuzz(env: Env) -> None:
    rng = random.Random(20261218)
    pieces = ["sk-", "ant-", "AKIA", "AIza", "ghp_", "xoxp-", "eyJ", ".", "://", "@", ":", "=",
              "/", "password", "Passwd", "secret", "api_key", "API-key", "Bearer ", "bearer\t",
              "-----BEGIN ", "PRIVATE KEY-----", "K", "ſ", "İ", "ı", "\n",
              " ", "\\", '"', "A1b2C3d4E5", "QWERTYUIOPASDFGH", "zz", "é", "ї"]
    positives = 0
    for _ in range(4000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 12)))
        payload = {"s": text, "l": [text[::-1]]}
        positives += bool(redact.secret_hits(payload))
        same, detail = same_verdict(payload)
        if not same:
            ok("той самий вирок на випадковому рядку", False, detail)
    ok("серед випадкових є секрети (інакше перевірка порожня)", positives > 200, str(positives))
    # Перелік згортань — не з памʼяті: усі кодові точки проти `(?i)[a-z]`.
    letter = re.compile(r"(?i)[a-z]")
    folds = {chr(cp) for cp in range(128, 0x110000)
             if not 0xD800 <= cp <= 0xDFFF and letter.fullmatch(chr(cp))}
    ok("FOLDS_TO_ASCII = усі не-ASCII, що (?i) ототожнює з літерою", folds == set(redact.FOLDS_TO_ASCII),
       f"обчислено {sorted(map(hex, map(ord, folds)))}")
    covered = {n for n, _ in redact.PATTERNS if n not in redact.SKIP}
    ok("кожен шаблон має літерали", covered == set(redact.SECRET_LITERALS))


# --- 4: секрет у великій події індексу ---------------------------------------

def t4_secret_in_index_is_seen(env: Env) -> None:
    env.index(T1, "head-1", many(300))
    ok("повний зелений до витоку", env.store.doctor("full")["ok"])
    leak = many(300, fp="f2")
    leak[150]["qualified_name"] = "function:" + SAMPLES[2]      # GitHub-токен у символі
    saved = store_mod.redact_value
    store_mod.redact_value = lambda value, *a, **k: value    # пишемо в обхід редакції
    try:
        env.index(T2, "head-2", leak)
    finally:
        store_mod.redact_value = saved
    for level in ("fast", "full"):
        report = env.store.doctor(level)
        check = next(c for c in report["checks"] if c["name"] == "secrets")
        ok(f"{level}: секрет у події індексу видно", not check["ok"] and "GITHUB_TOKEN" in check["detail"],
           check["detail"])


# --- 5: секрет, якого НЕ видно в байтах рядка ---------------------------------

def leak_line(env: Env, text: str, rewrite) -> None:
    """Дописати подію з секретом в обхід редакції й переписати її рядок журналу
    тим самим JSON, але інакше закодованим (`rewrite`): ланцюжок і хеші
    рахуються з розібраних значень, тож лишаються чинними."""
    env.index(T1, "head-1", many(50))
    leak = many(50, fp="f2")
    leak[10]["qualified_name"] = "function:" + text
    saved = store_mod.redact_value
    store_mod.redact_value = lambda value, *a, **k: value
    try:
        env.index(T2, "head-2", leak)
    finally:
        store_mod.redact_value = saved
    path = ledger.ledger_path(env.root)
    lines = path.read_bytes().split(b"\n")
    last = lines[-2]
    event = json.loads(last)
    new = rewrite(canonical(event))
    new = new if isinstance(new, bytes) else new.encode("utf-8")
    ok("переписаний рядок — та сама подія", json.loads(new) == event)
    ok("старий обхід бачить секрет", bool(redact.secret_hits(event["payload"])),
       str(redact.secret_hits(event["payload"])))
    lit_seen = any(lit in new.lower() for lit in redact._LINE_LITERALS)
    ok("літералу в байтах рядка НЕМАЄ (інакше перевірка не про сховане)", not lit_seen)
    lines[-2] = new
    path.write_bytes(b"\n".join(lines))
    report = env.store.doctor("full")
    check = next(c for c in report["checks"] if c["name"] == "secrets")
    ok("повний doctor бачить сховений секрет", not check["ok"], check["detail"])


def t5_hidden_literal_still_found(env: Env) -> None:
    token = SAMPLES[2]                                   # ghp_…
    leak_line(env, token, lambda text: text.replace("ghp_", "\\u0067hp_"))


def t6_hidden_by_slash_escape(env: Env) -> None:
    leak_line(env, "postgres://user:pw@host/db",
              lambda text: text.replace("/", "\\/"))


def t7_hidden_by_case_fold(env: Env) -> None:
    leak_line(env, "api_\u212aey=abcdef12", lambda text: text)


def t8_hidden_by_utf16(env: Env) -> None:
    # `json.loads` на байтах розпізнає UTF-16: літерали в байтах — через 0.
    leak_line(env, SAMPLES[0], lambda text: text.encode("utf-16-le"))


CASES = (
    ("1. [падає сьогодні] чиста подія індексу не обходиться", t1_clean_index_not_walked),
    ("2. той самий вирок: зразки, регістр, екранування", t2_same_verdict_samples),
    ("3. той самий вирок: випадкові рядки; згортання; покриття шаблонів", t3_same_verdict_fuzz),
    ("4. секрет у великій події індексу видно на обох рівнях", t4_secret_in_index_is_seen),
    ("5. секрет, схований екрануванням \\u, doctor бачить", t5_hidden_literal_still_found),
    ("6. секрет, схований екрануванням \\/, doctor бачить", t6_hidden_by_slash_escape),
    ("7. секрет, схований згортанням регістру (K), doctor бачить", t7_hidden_by_case_fold),
    ("8. секрет у рядку в UTF-16 (json.loads його приймає), doctor бачить", t8_hidden_by_utf16),
)


def main() -> int:
    print(f"cairn_unified: {cairn_unified.__file__}")
    results: list[tuple[str, bool]] = []
    only = set(sys.argv[1:])
    for name, fn in CASES:
        if only and name.split(".")[0] not in only:
            continue
        print(f"\n{name}")
        env = Env()
        try:
            fn(env)
            results.append((name, True))
        except Exception:                                # noqa: BLE001 — збираємо всі падіння
            traceback.print_exc(limit=4)
            results.append((name, False))
        finally:
            env.close()
    failed = [name for name, passed in results if not passed]
    print(f"\n{len(results) - len(failed)}/{len(results)} перевірок пройдено")
    for name in failed:
        print(f"  FAIL {name}")
    if failed:
        print("ВЕРДИКТ: є падіння")
        return 1
    print("ВЕРДИКТ: чисті рядки журналу не обходяться, вирок той самий")
    return 0


if __name__ == "__main__":
    sys.exit(main())
