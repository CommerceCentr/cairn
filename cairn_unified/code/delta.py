"""Події-різниці індексу коду (етап 5).

Повний знімок (`code.indexed`) несе всю таблицю символів, різниця
(`code.index_delta`) — лише змінене від стану з відбитком `base_digest`.
Тут один шлях запису для обох індексаторів (`nodes.index`, `code.php.index`),
одна формула відбитка й відтворення ланцюжка різниць для `doctor`.

Відбиток рахується з НОРМАЛЬНОЇ форми запису: рівно ті поля, які тримає
`code_symbols`. Тому стан, прочитаний з бази, і стан, складений із журналу,
дають той самий відбиток. Символи завжди впорядковано за `stable_key`. До різниць
відбиток брали в порядку запису (історичні файли йшли в кінці без сортування),
тож для них старе й нове значення різні за того самого вмісту.
"""

from __future__ import annotations

import json

from ..canon import sha256_text
from ..redact import redact_value

SNAPSHOT = "code.indexed"
DELTA = "code.index_delta"


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def symbol_record(sym: dict) -> dict:
    """Нормальна форма символа. `revision` є лише у символа з власною ревізією."""
    out = {
        "id": sym["id"], "stable_key": sym["stable_key"], "language": sym["language"],
        "qualified_name": sym["qualified_name"], "fingerprint": sym["fingerprint"],
        "body_fingerprint": sym.get("body_fingerprint") or sym["fingerprint"],
        "precision": sym.get("precision") or "structural", "path": sym["path"],
        "span": sym.get("span") or {},
    }
    if sym.get("revision"):
        out["revision"] = sym["revision"]
    return out


def edge_record(edge: dict) -> dict:
    return {
        "id": edge["id"], "from_key": edge["from_key"], "to_key": edge["to_key"],
        "relation_type": edge["relation_type"],
        "confidence": float(edge.get("confidence") or 1),
        "precision": edge.get("precision") or "heuristic",
    }


def _symbol_from_row(row) -> dict:
    sym = {key: row[key] for key in (
        "id", "stable_key", "language", "qualified_name", "fingerprint",
        "body_fingerprint", "precision", "path")}
    sym["span"] = json.loads(row["span_json"] or "{}")
    if row["own_revision"]:
        sym["revision"] = row["revision"]
    return symbol_record(sym)


def stored_symbols(con, repo_id: str) -> dict[str, dict]:
    return {row["id"]: _symbol_from_row(row) for row in con.execute(
        "SELECT * FROM code_symbols WHERE repo_id = ?", (repo_id,))}


def stored_edges(con, repo_id: str) -> dict[str, dict]:
    return {row["id"]: edge_record(dict(row)) for row in con.execute(
        "SELECT * FROM code_edges WHERE repo_id = ?", (repo_id,))}


def _digest(symbols: dict[str, tuple[str, str]], edges: dict[str, str]) -> str:
    """Відбиток із готових JSON-рядків: символи за `stable_key`, ребра за `id`."""
    left = ",".join(text for _key, _sid, text in sorted(
        (key, sid, text) for sid, (key, text) in symbols.items()))
    right = ",".join(edges[eid] for eid in sorted(edges))
    return sha256_text(f"[[{left}],[{right}]]")


def index_digest(symbols: dict[str, dict], edges: dict[str, dict]) -> str:
    return _digest({sid: (sym["stable_key"], _dump(sym)) for sid, sym in symbols.items()},
                   {eid: _dump(edge) for eid, edge in edges.items()})


def cost(payload: dict) -> int:
    """Ціна різниці в записах. Одиниця за саму подію обмежує довжину ланцюжка
    навіть тоді, коли коміти не міняють жодного символа."""
    return 1 + sum(len(payload.get(key) or []) for key in (
        "upserted", "removed", "edges_upserted", "edges_removed"))


def clean(records: list[dict]) -> list[dict]:
    """Редакція ДО відбитка. `append` редагує тіло ще раз, тож доводимо запис до
    нерухомої точки: інакше відбиток описував би не те, що лягло в журнал."""
    out = []
    for record in records:
        for _attempt in range(5):
            redacted = redact_value(record)
            if redacted == record:
                break
            record = redacted
        out.append(record)
    return out


def _plan(con, repo_id: str, revision: str, extractor: str, capabilities, build) -> dict:
    """Що писати для нового стану: нічого, різницю чи повний знімок."""
    row = con.execute("SELECT * FROM code_index_state WHERE repo_id = ?", (repo_id,)).fetchone()
    state = dict(row) if row else None
    raw_symbols, raw_edges = build(con)
    raw = {sym["id"]: sym for sym in raw_symbols}
    raw_e = {edge["id"]: edge for edge in raw_edges}
    symbols = {sid: symbol_record(sym) for sid, sym in raw.items()}
    edges = {eid: edge_record(edge) for eid, edge in raw_e.items()}
    digest = index_digest(symbols, edges)
    plan = {
        "state": state, "digest": digest, "symbols": len(symbols), "edges": len(edges),
        "files": len({sym["path"] for sym in symbols.values()}), "event_type": None,
        "key": f"code-index:v2:{repo_id}:{revision}:{digest}:"
               f"{state['event_id'] if state else 'none'}",
    }
    common = {"repo_id": repo_id, "revision": revision, "extractor": extractor,
              "capabilities": list(capabilities), "index_digest": digest}
    usable = (state is not None and state["index_digest"] and not state["diverged_event_id"]
              and state["extractor"] == extractor)
    if usable:
        if state["index_digest"] == digest and state["revision"] == revision:
            return plan                                  # стан уже такий: писати нічого
        old, old_e = stored_symbols(con, repo_id), stored_edges(con, repo_id)
        delta = {
            **common, "base_digest": state["index_digest"], "symbol_count": len(symbols),
            "upserted": [raw[sid] for sid in sorted(symbols) if old.get(sid) != symbols[sid]],
            "removed": sorted(set(old) - set(symbols)),
            "edges_upserted": [raw_e[eid] for eid in sorted(edges) if old_e.get(eid) != edges[eid]],
            "edges_removed": sorted(set(old_e) - set(edges)),
        }
        # Бюджет: різниці від останнього знімка разом не коштують більше за знімок.
        if state["delta_records"] + cost(delta) < state["snapshot_records"]:
            plan.update(event_type=DELTA, payload=delta)
            return plan
    plan.update(event_type=SNAPSHOT, payload={
        **common, "symbols": raw_symbols, "edges": raw_edges,
        "files": sorted({sym["path"] for sym in raw_symbols})})
    return plan


def write(store, repo_id: str, revision: str, actor: dict, *, extractor: str,
          capabilities, build) -> dict:
    """Записати стан індексу. `build(con)` дає (символи, ребра) повного нового стану.

    План рахується поза замком записувача; під замком лише звіряється, що
    стан, від якого його пораховано, досі чинний (інакше — перерахунок тут же).
    """
    def plan_on(con) -> dict:
        return _plan(con, repo_id, revision, extractor, capabilities, build)

    con = store.connect()
    try:
        con.execute("BEGIN")                             # один знімок для стану й символів
        ready = plan_on(con)
        con.execute("COMMIT")
    finally:
        con.close()

    def mark(state) -> tuple | None:
        return (state["event_id"], state["diverged_event_id"]) if state else None

    def op(con) -> dict:
        row = con.execute("SELECT event_id, diverged_event_id FROM code_index_state "
                          "WHERE repo_id = ?", (repo_id,)).fetchone()
        plan = ready if mark(row) == mark(ready["state"]) else plan_on(con)
        if plan["event_type"] is None:
            event_id, replayed = plan["state"]["event_id"], True
        else:
            # Типи буквально: за ними `verify_surfaces` знаходить, хто пише подію.
            payload, key = plan["payload"], plan["key"]
            event = (store.append(con, "code.index_delta", repo_id, payload, actor, key)
                     if plan["event_type"] == DELTA
                     else store.append(con, "code.indexed", repo_id, payload, actor, key))
            event_id, replayed = event["event_id"], event["replayed"]
        return {
            "repo_id": repo_id, "revision": revision, "symbols": plan["symbols"],
            "edges": plan["edges"], "files": plan["files"], "index_digest": plan["digest"],
            "event_id": event_id, "replayed": replayed, "extractor": extractor,
            "event_type": plan["event_type"],
        }

    return store.mutate(op)


class Replay:
    """Ланцюжок різниць, складений із самого журналу (повний `doctor`).

    Відбиток перераховується після КОЖНОЇ різниці, що приклалась. Знімок не
    перераховується: у знімках до етапу 5 відбиток брали до редакції секретів,
    тож там він законно може не збігатися зі збереженим тілом.
    """

    def __init__(self) -> None:
        self.repos: dict[str, dict] = {}
        self.problems: list[str] = []
        self.deltas = 0

    def feed(self, event: dict) -> None:
        kind = event.get("event_type")
        if kind not in (SNAPSHOT, DELTA):
            return
        payload = event.get("payload") or {}
        repo = payload.get("repo_id")
        if kind == SNAPSHOT:
            # Розкладаємо ліниво: між сусідніми знімками вміст нікому не потрібен.
            self.repos[repo] = {"digest": payload.get("index_digest"), "event_id": event["event_id"],
                                "diverged": None, "snapshot": payload}
            return
        state = self.repos.get(repo)
        if state is None or not state["digest"] or state["digest"] != payload.get("base_digest"):
            # Те саме правило, що в проєкції: чужа база — різниця не прикладається.
            if state is None:
                state = self.repos[repo] = {"digest": None, "event_id": event["event_id"],
                                            "snapshot": {}}
            state["diverged"] = event["event_id"]
            return
        self._unpack(state)
        for sym in payload.get("upserted") or []:
            record = symbol_record(sym)
            state["symbols"][record["id"]] = (record["stable_key"], _dump(record))
        for sid in payload.get("removed") or []:
            state["symbols"].pop(sid, None)
        for edge in payload.get("edges_upserted") or []:
            state["edges"][edge["id"]] = _dump(edge_record(edge))
        for eid in payload.get("edges_removed") or []:
            state["edges"].pop(eid, None)
        self.deltas += 1
        state["digest"], state["event_id"] = payload.get("index_digest"), event["event_id"]
        if _digest(state["symbols"], state["edges"]) != state["digest"]:
            self.problems.append(f"{event['event_id']}: відбиток після різниці не збігається")

    @staticmethod
    def _unpack(state: dict) -> None:
        snapshot = state.pop("snapshot", None)
        if snapshot is None:
            return
        state["symbols"] = {}
        for sym in snapshot.get("symbols") or []:
            record = symbol_record(sym)
            state["symbols"][record["id"]] = (record["stable_key"], _dump(record))
        state["edges"] = {edge["id"]: _dump(edge_record(edge))
                          for edge in snapshot.get("edges") or []}

    def compare(self, con, *, ledger_grew) -> list[str]:
        """Стан із журналу проти бази. `ledger_grew(con)` — писар встиг дописати
        під час проходу, тоді інша подія-джерело не є розбіжністю."""
        out = []
        con.execute("BEGIN")
        try:
            rows = {row["repo_id"]: row for row in con.execute("SELECT * FROM code_index_state")}
            grew = ledger_grew(con)
            for repo in sorted(set(rows) | set(self.repos), key=str):
                row, state = rows.get(repo), self.repos.get(repo)
                if row is None or state is None or row["event_id"] != state["event_id"] \
                        or row["diverged_event_id"] != state["diverged"]:
                    if not grew:
                        out.append(f"{repo}: подія-джерело стану інша, ніж у журналі")
                    continue
                self._unpack(state)
                if index_digest(stored_symbols(con, repo), stored_edges(con, repo)) \
                        != _digest(state["symbols"], state["edges"]):
                    out.append(f"{repo}: символи в базі інші, ніж складені з журналу")
        finally:
            con.execute("COMMIT")
        return out
