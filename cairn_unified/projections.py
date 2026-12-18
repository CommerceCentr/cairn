"""Застосування події до проєкції. Ідемпотентне: повтор того самого event_id нічого не змінює."""

from __future__ import annotations

import json
import sqlite3

from .canon import canonical, payload_hash
from .code import delta
from .db import has_fts


def _j(value) -> str:
    return canonical(value if value is not None else {})


def _loads(text: str | None, fallback):
    if not text:
        return fallback
    return json.loads(text)


def index_text(con: sqlite3.Connection, object_id: str, title: str, body: str) -> None:
    # Рядок search_fts адресується цілим `search_fallback.id`, а не колонкою
    # object_id: вона UNINDEXED, і `DELETE ... WHERE object_id = ?` читав
    # увесь індекс на кожний обʼєкт.
    con.execute(
        "INSERT INTO search_fallback(object_id, title, body) VALUES (?, ?, ?) "
        "ON CONFLICT(object_id) DO UPDATE SET title = excluded.title, body = excluded.body",
        (object_id, title or "", body or ""))
    if has_fts(con):
        row_id = con.execute(
            "SELECT id FROM search_fallback WHERE object_id = ?", (object_id,)).fetchone()[0]
        con.execute("DELETE FROM search_fts WHERE rowid = ?", (row_id,))
        con.execute(
            "INSERT INTO search_fts(rowid, object_id, title, body) VALUES (?, ?, ?, ?)",
            (row_id, object_id, title or "", body or ""),
        )


def apply(con: sqlite3.Connection, event: dict) -> None:
    kind = event["event_type"]
    payload = event["payload"]
    handler = HANDLERS.get(kind)
    if handler is None:
        return
    handler(con, event, payload)


def _object(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO objects(
            id, object_type, namespace, stable_key, schema_version, lifecycle_state,
            title, summary, payload_json, trust_class, valid_from, valid_until,
            recorded_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            p["id"], p["object_type"], p.get("namespace"), p.get("stable_key"),
            p.get("schema_version", "2.0"), p["lifecycle_state"], p.get("title"),
            p.get("summary"), _j(p), p.get("trust_class", "source_observed"),
            p.get("valid_from"), p.get("valid_until"),
            p.get("recorded_at") or event["recorded_at"], p.get("updated_at") or event["recorded_at"],
        ),
    )
    # Ревізія обʼєкта (v3 §18.1). Раніше минулий payload жив ЛИШЕ в журналі,
    # тому `supersedes`/`superseded_by` і повний `as_of` будувати було ні на
    # чому. Усі зміни обʼєкта йдуть через `object.upserted`, тож одного місця
    # достатньо — другий шлях запису розійшовся б із першим.
    revision = con.execute(
        "SELECT COALESCE(MAX(revision), 0) + 1 AS n FROM object_revisions WHERE object_id = ?",
        (p["id"],),
    ).fetchone()["n"]
    con.execute(
        """INSERT OR REPLACE INTO object_revisions(
            id, object_id, revision, payload_json, payload_hash,
            valid_from, valid_until, recorded_at, source_event_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            f"{p['id']}:{revision}", p["id"], revision, _j(p),
            payload_hash(p), p.get("valid_from"), p.get("valid_until"),
            # ЧАС ТРАНЗАКЦІЇ береться з ПОДІЇ, не з payload: `recorded_at`
            # усередині обʼєкта — це час його створення, він копіюється в
            # кожну наступну редакцію й тому не впорядковує ревізії.
            # Виміряно: дві ревізії мали однаковий штамп, і `as_of`
            # віддавав теперішнє під виглядом минулого.
            event["recorded_at"], event.get("event_id"),
        ),
    )
    index_text(con, p["id"], p.get("title") or "", " ".join(
        x for x in (p.get("summary"), p.get("title"), json.dumps(p.get("semantic"), ensure_ascii=False)) if x
    ))


def _assertion(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO assertions(
            id, subject_id, predicate, object_ref, literal_json, claim_type, polarity,
            trust_class, confidence, valid_from, valid_until, recorded_at, source_event_id,
            author_json, review_state, scope_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            p["id"], p["subject_id"], p["predicate"], p.get("object_ref"),
            _j(p.get("literal")), p["claim_type"], p.get("polarity", "asserted"),
            p["trust_class"], p.get("confidence"), p.get("valid_from"), p.get("valid_until"),
            p.get("recorded_at") or event["recorded_at"], event["event_id"],
            _j(p.get("author")), p.get("review_state"), _j(p.get("scope")),
        ),
    )


def _relation(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO relations(
            id, from_id, to_id, relation_type, execution_effect, valid_from, valid_until,
            provenance_json, condition_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            p["id"], p["from_id"], p["to_id"], p["relation_type"], p["execution_effect"],
            p.get("valid_from"), p.get("valid_until"), _j(p.get("provenance")),
            # Докази ребра: намір і мотив саме ЦІЄЇ правки. Писались у
            # журнал і губились тут, через що «чому» доводилось брати з
            # сесійної автокомактації, яка цього вузла могла й не стосуватись.
            _j(p.get("condition")) if p.get("condition") is not None else None,
            p.get("created_at") or event["recorded_at"],
        ),
    )
    if p["relation_type"] in {"blocks", "depends_on", "waits_for", "conditional_blocks", "parent_of"}:
        con.execute(
            """INSERT OR REPLACE INTO work_dependencies(
                id, from_id, to_id, dependency_type, execution_effect, condition_json)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                p["id"], p["from_id"], p["to_id"], p["relation_type"],
                p["execution_effect"], _j(p.get("condition")),
            ),
        )


def _work(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO work_items(
            id, type, status, priority, parent_id, assignee_id, title, description,
            acceptance_json, scope_json, labels_json, capability_json, budget_limit_chars,
            base_revision, payload_json, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            p["id"], p["type"], p["status"], int(p.get("priority") or 0), p.get("parent_id"),
            p.get("assignee_id"), p["title"], p.get("description") or "",
            _j(p.get("acceptance") or []), _j(p.get("scope") or {}), _j(p.get("labels") or []),
            _j(p.get("capabilities") or []), p.get("budget_limit_chars"), p.get("base_revision"),
            _j(p), p.get("updated_at") or event["recorded_at"],
        ),
    )
    index_text(con, p["id"], p["title"], p.get("description") or "")


def _claim(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO claims(
            id, work_item_id, agent_id, fencing_token, claimed_at, expires_at, state, base_revision)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            p["id"], p["work_item_id"], p["agent_id"], int(p["fencing_token"]),
            p["claimed_at"], p["expires_at"], p["state"], p.get("base_revision"),
        ),
    )


def _agent(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO agents(id, provider, name, capability_json, trust_class)
           VALUES (?, ?, ?, ?, ?)""",
        (p["id"], p.get("provider") or "local", p.get("name") or p["id"],
         _j(p.get("capabilities") or []), p.get("trust_class") or "agent_proposed"),
    )


def _session(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO sessions(
            id, agent_id, project_id, state, started_at, ended_at, transcript_ref)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (p["id"], p.get("agent_id"), p.get("project_id"), p["state"],
         p["started_at"], p.get("ended_at"), p.get("transcript_ref")),
    )


def _evidence(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO evidence(
            id, evidence_type, source_ref, content_hash, collected_at, trust_class,
            subject_id, metadata_json, verifier_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            p["id"], p["evidence_type"], p.get("source_ref"), p["content_hash"],
            p["collected_at"], p.get("trust_class") or "verified_system", p.get("subject_id"),
            _j(p.get("metadata") or {}), _j(p.get("verifier") or {}),
        ),
    )


#: Поля, зміна яких є зміною ЗМІСТУ символа. Зсув рядків (`span`) і HEAD сюди
#: не входять: це положення й момент, а не зміст.
_CONTENT = ("stable_key", "language", "qualified_name", "fingerprint", "body_fingerprint",
            "precision", "path")


def _symbol_row(sym: dict, p: dict) -> dict:
    return {
        "id": sym["id"], "stable_key": sym["stable_key"], "language": sym["language"],
        "qualified_name": sym["qualified_name"], "fingerprint": sym["fingerprint"],
        "body_fingerprint": sym.get("body_fingerprint") or sym["fingerprint"],
        "revision": sym.get("revision") or p["revision"], "path": sym["path"],
        "span_json": _j(sym.get("span") or {}),
        "precision": sym.get("precision") or "structural",
        # Власна ревізія (історичний файл, збережений при частковій індексації):
        # її не підміняє HEAD, і свіжість у context.py рахується від неї.
        "own": 1 if sym.get("revision") else 0,
    }


def _symbol_object(row: dict, repo: str, revision: str, when: str, *, valid_from: str,
                   recorded_at: str) -> dict:
    return {
        "id": row["id"],
        "object_type": "symbol",
        "namespace": f"repo:{repo}",
        "stable_key": row["stable_key"],
        "schema_version": "2.0",
        # Було "current" — значення FRESHNESS у полі життєвого циклу.
        # Свіжість символа НЕ зберігається: context.py виводить її
        # порівнянням revision, і друга копія того самого факту
        # розходилася б із першою.
        "lifecycle_state": "accepted",
        "title": row["qualified_name"],
        "summary": row["path"],
        "trust_class": "source_observed",
        # recorded_at — перша поява; valid_from — остання (повторна) поява;
        # updated_at — остання зміна змісту; provenance.revision — коміт цієї
        # зміни. Раніше всі чотири дорівнювали часу останньої індексації.
        "valid_from": valid_from,
        "valid_until": None,
        "recorded_at": recorded_at,
        "updated_at": when,
        "semantic": {"kind": "code_symbol", "scope": [row["path"]], "precision": row["precision"]},
        "provenance": {"revision": revision, "source": "code-index",
                       "fingerprint": row["fingerprint"]},
    }


def _code(con, event, p):
    """Знімок символів -> різниця з поточним станом.

    Стан беремо з `code_symbols` (зміст) і `objects` (життєвий цикл), а не з
    події: тоді живе дописування й перебудова з журналу проходять той самий
    шлях і дають однакові `objects`, `object_revisions`, `code_symbols`.
    """
    repo = p["repo_id"]
    head, when = p["revision"], event["recorded_at"]
    # Дублікати id в одній події: останній виграє, як це було з
    # INSERT OR REPLACE. Нинішні індексатори їх не породжують (адреса
    # унікальна в межах файла, шлях входить у id), але подія може бути чужою.
    wanted = {sym["id"]: _symbol_row(sym, p) for sym in p.get("symbols") or []}
    current = {row["id"]: row for row in con.execute(
        "SELECT * FROM code_symbols WHERE repo_id = ?", (repo,))}
    objects = {row["id"]: row for row in con.execute(
        "SELECT id, valid_from, valid_until, recorded_at FROM objects "
        "WHERE object_type = 'symbol' AND namespace = ?", (f"repo:{repo}",))}
    # Зниклі символи: рядок виходить із поточного індексу, обʼєкт закривається
    # в часі (valid_until), а не лишається «чинним» без підстав.
    gone = [sid for sid in current if sid not in wanted]
    gone += [sid for sid, obj in objects.items()
             if sid not in wanted and sid not in current and obj["valid_until"] is None]
    _symbols(con, event, p, wanted, gone, current, objects)
    edges = p.get("edges") or []
    con.execute(
        "INSERT OR REPLACE INTO code_index_state(repo_id, index_digest, revision, event_id, "
        "symbol_count, indexed_at, extractor, snapshot_records, delta_records, diverged_event_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, NULL)",
        (repo, p.get("index_digest"), head, event["event_id"], len(wanted), when,
         p.get("extractor"), len(wanted) + len(edges)))
    con.execute("DELETE FROM code_edges WHERE repo_id = ?", (repo,))
    for edge in edges:
        _edge(con, repo, head, edge)


def _code_delta(con, event, p):
    """Різниця: ті самі три множини, що `_code` виводить зі знімка, уже готові.

    Прикладається лише до стану, від якого її пораховано. Чужа база (імпорт
    пакета у сховище з власним індексом) — стан не міняється, лишається
    позначка, і наступна локальна індексація пише повний знімок.
    """
    repo = p["repo_id"]
    head, when = p["revision"], event["recorded_at"]
    state = con.execute("SELECT * FROM code_index_state WHERE repo_id = ?", (repo,)).fetchone()
    if state is None:
        con.execute(
            "INSERT INTO code_index_state(repo_id, revision, event_id, symbol_count, indexed_at, "
            "diverged_event_id) VALUES (?, '', ?, 0, ?, ?)",
            (repo, event["event_id"], when, event["event_id"]))
        return
    if not state["index_digest"] or state["index_digest"] != p.get("base_digest"):
        con.execute("UPDATE code_index_state SET diverged_event_id = ? WHERE repo_id = ?",
                    (event["event_id"], repo))
        return
    wanted = {sym["id"]: _symbol_row(sym, p) for sym in p.get("upserted") or []}
    gone = [sid for sid in p.get("removed") or [] if sid not in wanted]
    current, objects = {}, {}
    for sid in [*wanted, *gone]:
        row = con.execute("SELECT * FROM code_symbols WHERE id = ? AND repo_id = ?",
                          (sid, repo)).fetchone()
        if row is not None:
            current[sid] = row
        obj = con.execute(
            "SELECT id, valid_from, valid_until, recorded_at FROM objects "
            "WHERE id = ? AND object_type = 'symbol' AND namespace = ?",
            (sid, f"repo:{repo}")).fetchone()
        if obj is not None:
            objects[sid] = obj
    _symbols(con, event, p, wanted, gone, current, objects)
    for eid in p.get("edges_removed") or []:
        con.execute("DELETE FROM code_edges WHERE id = ? AND repo_id = ?", (eid, repo))
    for edge in p.get("edges_upserted") or []:
        con.execute("DELETE FROM code_edges WHERE id = ? AND repo_id = ?", (edge["id"], repo))
        _edge(con, repo, head, edge)
    con.execute("UPDATE code_edges SET revision = ? WHERE repo_id = ? AND revision <> ?",
                (head, repo, head))
    # symbol_count — з події, а не з таблиці: тоді doctor звіряє два незалежні числа.
    con.execute(
        "UPDATE code_index_state SET index_digest = ?, revision = ?, event_id = ?, "
        "symbol_count = ?, indexed_at = ?, delta_records = delta_records + ? WHERE repo_id = ?",
        (p.get("index_digest"), head, event["event_id"], int(p["symbol_count"]), when,
         delta.cost(p), repo))


def _edge(con, repo: str, head: str, edge: dict) -> None:
    con.execute(
        """INSERT INTO code_edges(
            id, repo_id, from_key, to_key, relation_type, confidence, revision, precision)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            edge["id"], repo, edge["from_key"], edge["to_key"], edge["relation_type"],
            float(edge.get("confidence") or 1), head, edge.get("precision") or "heuristic",
        ),
    )


def _symbols(con, event, p, wanted: dict, gone: list, current: dict, objects: dict) -> None:
    """Додані й змінені (`wanted`) та вилучені (`gone`) символи — спільний шлях
    знімка й різниці. `current`/`objects` — чинні рядки щонайменше цих символів."""
    repo = p["repo_id"]
    head, when = p["revision"], event["recorded_at"]
    for sid, row in wanted.items():
        old = current.get(sid)
        obj = objects.get(sid)
        alive = obj is not None and obj["valid_until"] is None
        fields = (row["id"], repo, row["stable_key"], row["language"], row["qualified_name"],
                  row["fingerprint"], row["body_fingerprint"], row["revision"], row["path"],
                  row["span_json"], row["precision"], row["own"])
        if old is None:
            con.execute(
                """INSERT OR REPLACE INTO code_symbols(
                    id, repo_id, stable_key, language, qualified_name, fingerprint,
                    body_fingerprint, revision, path, span_json, precision, own_revision)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", fields)
        changed = old is not None and any(old[name] != row[name] for name in _CONTENT)
        if old is not None and (changed or old["span_json"] != row["span_json"]
                                or old["own_revision"] != row["own"]
                                or (row["own"] and old["revision"] != row["revision"])):
            con.execute(
                """UPDATE code_symbols SET stable_key = ?, language = ?, qualified_name = ?,
                    fingerprint = ?, body_fingerprint = ?, revision = ?, path = ?,
                    span_json = ?, precision = ?, own_revision = ? WHERE id = ?""",
                fields[2:] + (sid,))
        if alive and old is not None and not changed:
            continue                      # зміст той самий: ні ревізії, ні FTS
        # Поява (нова або повторна після закриття) чи справжня зміна змісту.
        first = obj["recorded_at"] if obj is not None else when
        stay = obj["valid_from"] if (alive and obj is not None) else when
        _object(con, event, _symbol_object(row, repo, head, when, valid_from=stay, recorded_at=first))
    # Свіжість у context.py читає `code_symbols.revision`: символам без власної
    # ревізії одним запитом ставимо HEAD (в унесених вище вже HEAD).
    con.execute(
        "UPDATE code_symbols SET revision = ? WHERE repo_id = ? AND own_revision = 0 AND revision <> ?",
        (head, repo, head))
    for sid in gone:
        con.execute("DELETE FROM code_symbols WHERE id = ? AND repo_id = ?", (sid, repo))
        obj = objects.get(sid)
        if obj is None or obj["valid_until"] is not None:
            continue
        body = json.loads(con.execute(
            "SELECT payload_json FROM objects WHERE id = ?", (sid,)).fetchone()[0])
        body["valid_until"] = when
        body["updated_at"] = when
        _object(con, event, body)


def _repo(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO repositories(id, path, fingerprint, head, label)
           VALUES (?, ?, ?, ?, ?)""",
        (p["id"], p["path"], p["fingerprint"], p.get("head"), p.get("label")),
    )


def _gate(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO gates(
            id, gate_type, subject_id, state, condition_json, evidence_id, deadline_at, resolved_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            p["id"], p["gate_type"], p.get("subject_id"), p["state"],
            _j(p.get("condition") or {}), p.get("evidence_id"), p.get("deadline_at"), p.get("resolved_by"),
        ),
    )


def _wdef(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO workflow_definitions(
            id, name, version, definition_json, content_hash)
           VALUES (?, ?, ?, ?, ?)""",
        (p["id"], p["name"], int(p["version"]), _j(p["definition"]), p["content_hash"]),
    )


def _wrun(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO workflow_runs(
            id, definition_id, definition_hash, state, input_json, checkpoint_json, retention, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            p["id"], p["definition_id"], p["definition_hash"], p["state"],
            _j(p.get("input") or {}), _j(p.get("checkpoint") or {}),
            p.get("retention") or "durable", p.get("updated_at") or event["recorded_at"],
        ),
    )


def _wstep(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO workflow_steps(
            id, run_id, step_key, state, attempt, idempotency_key, result_json)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            p["id"], p["run_id"], p["step_key"], p["state"], int(p.get("attempt") or 1),
            p["idempotency_key"], _j(p.get("result") or {}),
        ),
    )


def _lock(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO resource_locks(
            id, resource_key, holder_id, fencing_token, expires_at, mode, state)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            p["id"], p["resource_key"], p["holder_id"], int(p["fencing_token"]),
            p["expires_at"], p.get("mode") or "exclusive", p["state"],
        ),
    )


def _usage(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO usage_records(
            id, run_id, session_id, provider, input_tokens, output_tokens, cost_value, cost_status, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            p["id"], p.get("run_id"), p.get("session_id"), p.get("provider") or "local",
            int(p.get("input_tokens") or 0), int(p.get("output_tokens") or 0),
            p.get("cost_value"), p["cost_status"], p.get("recorded_at") or event["recorded_at"],
        ),
    )


def _replica(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO replicas(
            id, replica_key, topology, authority_scope, trust_state, last_sync_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (p["id"], p["replica_key"], p.get("topology") or "local",
         p.get("authority_scope") or "local", p.get("trust_state") or "local_authority",
         p.get("last_sync_at")),
    )


def _sync(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO sync_records(
            id, peer_id, direction, cursor, status, conflict_count, started_at, finished_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            p["id"], p.get("peer_id"), p["direction"], p.get("cursor"), p["status"],
            int(p.get("conflict_count") or 0), p["started_at"], p.get("finished_at"),
        ),
    )


def _config(con, event, p):
    con.execute(
        """INSERT OR REPLACE INTO config_values(key, scope, value_json, source, revision)
           VALUES (?, ?, ?, ?, ?)""",
        (p["key"], p["scope"], _j(p.get("value")), p.get("source") or "command", int(p["revision"])),
    )


def _handoff(con, event, p):
    con.execute(
        "INSERT OR REPLACE INTO handoffs(id, work_item_id, session_id, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
        (p["id"], p.get("work_item_id"), p.get("session_id"), _j(p), p.get("created_at") or event["recorded_at"]),
    )


def _context(con, event, p):
    con.execute(
        "INSERT OR REPLACE INTO context_packages(id, cache_key, payload_json, created_at) VALUES (?, ?, ?, ?)",
        (p["id"], p["cache_key"], _j(p["package"]), p.get("created_at") or event["recorded_at"]),
    )


HANDLERS = {
    "object.upserted": _object,
    "assertion.recorded": _assertion,
    "relation.recorded": _relation,
    "work.upserted": _work,
    "claim.upserted": _claim,
    "agent.upserted": _agent,
    "session.upserted": _session,
    "evidence.recorded": _evidence,
    "code.indexed": _code,
    "code.index_delta": _code_delta,
    "repository.upserted": _repo,
    "gate.upserted": _gate,
    "workflow_definition.upserted": _wdef,
    "workflow_run.upserted": _wrun,
    "workflow_step.upserted": _wstep,
    "lock.upserted": _lock,
    "usage.recorded": _usage,
    "replica.created": _replica,
    "sync.recorded": _sync,
    "config.recorded": _config,
    "handoff.recorded": _handoff,
    "context.recorded": _context,
}
