"""Сховище Unified: журнал, проєкція, конфігурація, doctor, rebuild."""

from __future__ import annotations

import contextlib
import json
import os
import random
import shutil
import sqlite3
import threading
import time
from pathlib import Path

from . import ledger, projections
from .code import delta
from .canon import canonical, iso, parse_iso, payload_hash, prefixed, sha256_text, utcnow, write_json_atomic
from .db import connect, ensure, set_version as db_set_version, stored_version as db_stored_version
from .errors import CairnError
from .ledger import chain_hash
from .ontology import (DB_SCHEMA_VERSION, DEFAULTS, LEDGER_FEATURES, RESERVED_SURFACES,
                       SCHEMA_VERSION)
from .redact import redact_value, secret_hits_line


INIT_FOLDERS = (
    "config", "events", "evidence", "exports", "objects",
    "cache", "runtime", "secrets", "runtime/locks", "runtime/sessions",
    "runtime/worktrees", "runtime/checkpoints",
)


#: Шляхи, для яких DDL уже прогнано в цьому процесі. Процес живе один
#: виклик CLI, тож кеш не застаріває; `rebuild`/`migrate` його скидають.
_ENSURED: set[str] = set()

#: Скільки чекати замок записувача (як `busy_timeout` бази), секунд.
WRITER_WAIT = 5.0
#: Журнал порядку замків для тестів: None — не вестись.
LOCK_TRACE: list | None = None

#: Події, чиє тіло в `events.payload_json` зберігається без цих полів. Повне
#: тіло лежить у журналі; рядок події там знаходить `events.ledger_offset`.
#: Правило привʼязане до ТИПУ: читачі великих тіл інших типів (`git.commit_*`)
#: беруть їх із бази й нічого не помічають.
SLIM_BODIES: dict[str, tuple[str, ...]] = {
    "code.indexed": ("symbols", "edges", "files"),
    "code.index_delta": ("upserted", "removed", "edges_upserted", "edges_removed"),
}


def stored_payload(event_type: str, payload: dict | None) -> str:
    """Що кладемо в `events.payload_json`: повне тіло або урізане за типом."""
    body = payload or {}
    drop = SLIM_BODIES.get(event_type)
    if drop:
        body = {key: value for key, value in body.items() if key not in drop}
    return canonical(body)
_WRITERS: dict[str, dict] = {}
_WRITERS_GUARD = threading.Lock()


def _trace(entry: str) -> None:
    if LOCK_TRACE is not None:
        LOCK_TRACE.append(entry)


class _WriterLock:
    """Єдиний писар сховища: замок ОС (відпускається разом із процесом) + RLock.

    Порядок замків скрізь однаковий: `rebuild.lock` -> `ledger.lock` -> запис у
    SQLite. Повторний вхід того самого потоку не блокується; інші потоки й
    процеси чекають до `WRITER_WAIT` і отримують `store_locked`.
    """

    def __init__(self, path: Path):
        self.path = Path(path)

    def __enter__(self) -> "_WriterLock":
        with _WRITERS_GUARD:
            entry = _WRITERS.setdefault(str(self.path), {
                "rlock": threading.RLock(), "depth": 0, "os": None})
        self.entry = entry
        if not entry["rlock"].acquire(timeout=WRITER_WAIT):
            raise self._busy()
        try:
            if entry["depth"] == 0:
                from .zones import _NonBlockingLock
                deadline = time.monotonic() + WRITER_WAIT
                while True:
                    lock = _NonBlockingLock(self.path)
                    try:
                        lock.__enter__()
                    except OSError as exc:       # файл замка лише для читання / недоступний
                        raise CairnError("store_lock_unavailable",
                                         f"не вдалося відкрити {self.path.name} для замка ({exc})",
                                         exit_code=4) from exc
                    if lock.held:
                        break
                    if time.monotonic() >= deadline:
                        raise self._busy()
                    time.sleep(0.02)
                entry["os"] = lock
                _trace("writer:acquire")
            entry["depth"] += 1
        except BaseException:
            entry["rlock"].release()
            raise
        return self

    def __exit__(self, *exc) -> None:
        entry = self.entry
        entry["depth"] -= 1
        try:
            if entry["depth"] == 0:
                _trace("writer:release")
                lock, entry["os"] = entry["os"], None
                lock.__exit__(None, None, None)
        finally:
            entry["rlock"].release()

    @staticmethod
    def _busy() -> CairnError:
        return CairnError("store_locked",
                          "сховище зайняте іншим записувачем (database is locked: ledger.lock); "
                          "повторіть пізніше", exit_code=4)


class _SwapBusy(Exception):
    """Підміну не вдалося виконати зараз (базу тримає читач): можна повторити."""


class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.cairn = self.root / ".cairn"
        self.db_path = self.cairn / "runtime" / "cairn.sqlite"
        self.objects_dir = self.cairn / "objects"
        self._build_phase = False       # довга побудова нової бази йде без замка записувача
        self._verify_chain = False
        # (розмір, chain_hash, mtime_ns) журналу одразу після НАШОГО останнього запису
        self._known_head: tuple | None = None
        self._pending_materialize: list[dict] | None = None
        self.correlation_id: str | None = None
        self._pending_ledger: list[dict] | None = None
        self._declared: set[str] = set()

    def clock(self):
        fn = getattr(self, "_clock", None)
        return fn() if fn else utcnow()

    def now(self) -> str:
        return iso(self.clock())

    @classmethod
    def open(cls, root: Path, *, migrate: bool = True) -> "Store":
        """`migrate=False` — для хуків: стара схема дає `migration_required`, а не перебудову."""
        store = cls(root)
        if not (store.cairn / "manifest.json").exists():
            raise CairnError("not_initialized", "немає .cairn/manifest.json — спочатку project init", exit_code=2)
        store.check_ledger_features()
        store.migrate(allow=migrate)
        store.finish_objects_swap()
        store.reconcile()
        return store

    def manifest(self) -> dict:
        path = self.cairn / "manifest.json"
        if not path.exists():
            raise CairnError("not_initialized", "manifest відсутній", exit_code=2)
        return json.loads(path.read_text(encoding="utf-8"))

    def check_ledger_features(self) -> None:
        """Відмова, якщо журнал оголошує події, яких цей код не вміє відтворити."""
        try:
            declared = self.manifest().get("ledger_features") or []
        except (CairnError, OSError, ValueError):
            return                                       # про маніфест скаже той, хто його читає
        unknown = sorted(set(map(str, declared)) - LEDGER_FEATURES)
        if unknown:
            raise CairnError(
                "ledger_feature_unknown",
                f"журнал містить події, яких цей код не знає: {', '.join(unknown)}; оновіть Cairn",
                exit_code=4, details={"unknown": unknown, "known": sorted(LEDGER_FEATURES)})

    def _declare_feature(self, event_type: str) -> None:
        """Оголосити вид події в маніфесті з першою такою подією. Найкраща спроба:
        маніфест без позначки не робить журнал неправильним."""
        if event_type not in LEDGER_FEATURES or event_type in self._declared:
            return
        self._declared.add(event_type)
        try:
            body = self.manifest()
            known = list(body.get("ledger_features") or [])
            if event_type not in known:
                body["ledger_features"] = sorted([*known, event_type])
                write_json_atomic(self.cairn / "manifest.json", body)
        except (CairnError, OSError, ValueError):
            pass

    def init(self) -> dict:
        path = self.cairn / "manifest.json"
        if path.exists():
            # Як `open`: звірка з журналом пише в `events` колонками поточної схеми,
            # тож стару базу спершу мігруємо (інакше — OperationalError на хвості).
            self.check_ledger_features()
            self.migrate()
            self.reconcile()
            return {"replayed": True, **self.manifest()}
        for folder in INIT_FOLDERS:
            (self.cairn / folder).mkdir(parents=True, exist_ok=True)
        gitignore = self.cairn / ".gitignore"
        gitignore.write_text("cache/\nruntime/\nsecrets/\n", encoding="utf-8", newline="\n")
        project_id = prefixed("prj")
        replica_id = prefixed("rep")
        created = self.now()
        body = {
            "schema": "cairn-unified/2.0",
            "schema_version": SCHEMA_VERSION,
            "db_schema_version": DB_SCHEMA_VERSION,
            "project_id": project_id,
            "replica_id": replica_id,
            "created_at": created,
        }
        write_json_atomic(path, body)
        (self.cairn / "config" / "project.json").write_text("{}\n", encoding="utf-8", newline="\n")
        self.mutate(lambda con: self.append(con, "replica.created", replica_id, {
            "id": replica_id,
            "replica_key": replica_id,
            "topology": "local",
            "authority_scope": "local",
            "trust_state": "local_authority",
        }, {"kind": "system", "id": "init"}))
        return {"replayed": False, **body}

    def connect(self) -> sqlite3.Connection:
        """Зʼєднання. DDL проганяється ОДИН раз на шлях у цьому процесі.

        Було: `ensure()` на кожному виклику, а `read()` відкриває нове
        зʼєднання на кожен запит — тобто кожне читання проганяло весь
        `executescript(SCHEMA)` і `CREATE VIRTUAL TABLE` проти WAL-бази.
        Це і ціна на гарячому шляху, і зайва DDL-конкуренція.
        """
        con = connect(self.db_path)
        key = str(self.db_path)
        if key not in _ENSURED:
            self._last_stored_version = ensure(con, self.now())
            _ENSURED.add(key)
        return con

    def schema_state(self) -> dict:
        """Версія схеми в базі й у читачі. Відкриває власне зʼєднання."""
        con = connect(self.db_path)
        try:
            return {"stored": db_stored_version(con), "reader": DB_SCHEMA_VERSION}
        finally:
            con.close()

    @contextlib.contextmanager
    def _rebuild_lock(self, code: str):
        """Одна перебудова на сховище. Замок ОС: убитий процес його не тримає."""
        from .zones import _NonBlockingLock
        lock = _NonBlockingLock(self.cairn / "runtime" / "rebuild.lock")
        try:
            lock.__enter__()
        except OSError as exc:
            raise CairnError("store_lock_unavailable",
                             f"не вдалося відкрити rebuild.lock для замка ({exc})", exit_code=4) from exc
        with contextlib.ExitStack() as stack:
            stack.push(lock)
            if not lock.held:
                raise CairnError(code, "інший процес перебудовує або мігрує це сховище; "
                                       "повторіть, коли він завершиться", exit_code=4)
            _trace("rebuild:acquire")
            try:
                yield
            finally:
                _trace("rebuild:release")

    def migrate(self, *, allow: bool = True) -> dict:
        """Forward-only міграція проєкції: резервна копія -> перебудова.

        SQLite тут — ПРОЄКЦІЯ журналу, не джерело істини, тому коректна
        міграція це не ALTER, а відтворення з `ledger.jsonl`. Жодного
        рукописного ALTER немає й не мусить бути: вони додають другий шлях
        отримання тих самих даних, який ніхто не перевіряє.

        Нову базу будують поруч і підміняють лише після перевірки
        (`_rebuild_locked`), тож обрив лишає стару базу робочою.
        """
        state = self.schema_state()
        stored, reader = state["stored"], state["reader"]
        if stored is None or stored >= reader:
            return {"migrated": False, **state}
        if not allow:
            raise CairnError("migration_required",
                             f"схема бази {stored} старіша за читач {reader}: потрібна міграція",
                             exit_code=4, details=state)
        with self._rebuild_lock("migration_in_progress"):
            state = self.schema_state()                 # поки чекали, могли домігрувати
            stored = state["stored"]
            if stored is None or stored >= reader:
                return {"migrated": False, **state}
            backup = None
            if self.db_path.exists():
                backup = self.db_path.with_suffix(f".v{stored}.bak")
                self._checkpoint(self.db_path)          # копіюємо базу разом із її WAL
                shutil.copy2(self.db_path, backup)
            self._rebuild_locked()
        con = self.connect()
        try:
            db_set_version(con, reader, self.now())
            integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            con.close()
        if integrity != "ok":
            raise CairnError("migration_integrity", f"integrity_check: {integrity}",
                             exit_code=4, details={"backup": str(backup) if backup else None})
        return {"migrated": True, "from": stored, "to": reader,
                "backup": str(backup) if backup else None, "integrity": integrity}

    def writer_lock(self) -> _WriterLock:
        return _WriterLock(self.cairn / "runtime" / "ledger.lock")

    def mutate(self, fn, *, batch_ledger: bool = False):
        # Замок записувача — ДО зʼєднання: після підміни бази іншим процесом
        # ми відкриваємо вже нову базу, а seq і prev_hash беремо з актуального стану.
        with self.writer_lock():
            con = self.connect()
            try:
                con.execute("BEGIN IMMEDIATE")
                if batch_ledger:
                    if self._pending_ledger is not None:
                        raise CairnError("nested_ledger_batch", "nested ledger batch")
                    self._pending_ledger = []
                    self._pending_materialize = []
                try:
                    # Журнал міг вирости (чужий запис, перебудова): спершу хвіст, і
                    # `ledger_diverged` ДО будь-якого запису.
                    self._sync_in_txn(con)
                    result = fn(con)
                    if self._pending_ledger is not None:
                        placed = ledger.append_lines(ledger.ledger_path(self.root), self._pending_ledger)
                        if placed:
                            for event, (offset, length) in zip(self._pending_ledger, placed):
                                con.execute("UPDATE events SET ledger_offset = ?, ledger_length = ? "
                                            "WHERE event_id = ?", (offset, length, event["event_id"]))
                            self._advance_ledger_state(con, self._pending_ledger[-1], placed[0][0],
                                                       *placed[-1])
                        # Файли objects/ — лише ПІСЛЯ запису журналу: відкочений пакет не лишає
                        # файлів для подій, яких у журналі немає.
                        for event in self._pending_materialize or []:
                            self.materialize(event)
                    head = self._ledger_state(con)
                    con.execute("COMMIT")
                    self._known_head = self._head_stamp(head)
                    return result
                except Exception:
                    self._known_head = None
                    con.execute("ROLLBACK")
                    raise
                finally:
                    if batch_ledger:
                        self._pending_ledger = None
                        self._pending_materialize = None
            finally:
                con.close()

    def read(self, sql: str, params: tuple = ()):
        con = self.connect()
        try:
            return [dict(row) for row in con.execute(sql, params).fetchall()]
        finally:
            con.close()

    def read_one(self, sql: str, params: tuple = ()) -> dict | None:
        rows = self.read(sql, params)
        return rows[0] if rows else None

    def append(self, con, event_type: str, aggregate_id: str | None, payload: dict,
               actor: dict, idempotency_key: str | None = None, causation_id: str | None = None,
               occurred_at: str | None = None) -> dict:
        payload = redact_value(payload)
        if idempotency_key:
            prev = con.execute(
                "SELECT * FROM events WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if prev:
                return {"replayed": True, **self._event_from_row(prev)}
        self._declare_feature(event_type)
        seq, prev_hash = self._next_position(con)
        stamp = self.now()
        event_id = prefixed("evt")
        phash = payload_hash(payload)
        event = {
            "event_id": event_id,
            "seq": seq,
            "event_type": event_type,
            "schema_version": SCHEMA_VERSION,
            "aggregate_id": aggregate_id,
            "actor": actor,
            "occurred_at": occurred_at or stamp,
            "recorded_at": stamp,
            "causation_id": causation_id,
            "correlation_id": self.correlation_id,
            "idempotency_key": idempotency_key,
            "payload": payload,
            "payload_hash": phash,
            "prev_hash": prev_hash,
            "integrity_version": 2,
        }
        chash = chain_hash(prev_hash, seq, event_id, event_type, phash, event)
        event["chain_hash"] = chash
        if self._pending_ledger is None:
            offset, length = ledger.append_line(ledger.ledger_path(self.root), event)
            self._advance_ledger_state(con, event, offset, offset, length)
            self._insert_event(con, event, offset, length)
        else:
            # Зсув рядка стане відомий після `append_lines`: `mutate` допише його.
            self._pending_ledger.append(event)
            self._insert_event(con, event, None, None)
        projections.apply(con, event)
        if self._pending_ledger is None:
            self.materialize(event)                 # рядок уже в журналі
        else:
            self._pending_materialize.append(event)  # після `append_lines`, у `mutate`
        event["replayed"] = False
        return event

    def _head_stamp(self, head: dict | None) -> tuple | None:
        """Відбиток журналу одразу після нашого запису; None, якщо ще хтось дописав."""
        if not head:
            return None
        try:
            stat = ledger.ledger_path(self.root).stat()
        except OSError:
            return None
        if stat.st_size != head["size"]:
            return None
        return (head["size"], head["last_chain_hash"], stat.st_mtime_ns)

    def _next_position(self, con) -> tuple[int, str]:
        """(seq, prev_hash) нової події без скану `events`.

        `events.seq` не має індексу: `ORDER BY seq DESC LIMIT 1` читав таблицю з
        тілами подій (0,63 с із 2,2 с замка на справжніх даних). Голову ланцюжка
        вже тримає `ledger_state`, а `mutate` звіряє його з журналом у ТІЙ САМІЙ
        транзакції; події цього ж пакета ще не в `ledger_state`, тож беремо їх з черги.
        """
        if self._pending_ledger:
            tail = self._pending_ledger[-1]
            return int(tail["seq"]) + 1, tail["chain_hash"]
        state = self._ledger_state(con)
        if state is not None:
            return state["last_seq"] + 1, state["last_chain_hash"] or "0" * 64
        last = con.execute("SELECT seq, chain_hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        return (1, "0" * 64) if last is None else (int(last["seq"]) + 1, last["chain_hash"])

    def materialize(self, event: dict) -> None:
        kind = event["event_type"]
        payload = event["payload"]
        folder = {
            "object.upserted": payload.get("object_type", "object"),
            "work.upserted": "work",
            "evidence.recorded": "evidence",
            "gate.upserted": "gate",
            "workflow_definition.upserted": "workflow",
        }.get(kind)
        if not folder or "id" not in payload:
            return
        dest = self.objects_dir / folder
        dest.mkdir(parents=True, exist_ok=True)
        (dest / f"{payload['id']}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
        )

    @staticmethod
    def _ledger_state(con) -> dict | None:
        row = con.execute("SELECT * FROM ledger_state WHERE id = 1").fetchone()
        return dict(row) if row else None

    @staticmethod
    def _advance_ledger_state(con, event: dict, first_offset: int, last_offset: int,
                              last_length: int) -> None:
        """Свідок журналу слідує за записом у ТІЙ САМІЙ транзакції, що й `events`.

        Якщо перед нашим рядком у журналі є байти, яких свідок не бачив, його
        не просуваємо: наступне відкриття докладе їх як хвіст або відмовить.
        """
        row = con.execute("SELECT size FROM ledger_state WHERE id = 1").fetchone()
        if first_offset != 0 and (row is None or int(row["size"]) != first_offset):
            return
        con.execute(
            "INSERT OR REPLACE INTO ledger_state(id, size, last_seq, last_chain_hash, "
            "last_offset, last_length) VALUES (1, ?, ?, ?, ?, ?)",
            (last_offset + last_length, int(event["seq"]), event["chain_hash"],
             last_offset, last_length))

    @staticmethod
    def _diverged(why: str) -> CairnError:
        return CairnError(
            "ledger_diverged",
            f"журнал не збігається з тим, що застосовано в базі: {why}. "
            "Якщо журнал змінено навмисно (git pull, відновлення), виконайте project rebuild",
            exit_code=4)

    def _check_ledger_head(self, path: Path, state: dict, size: int) -> None:
        """Журнал не коротший за записаний, а його записаний останній рядок той самий."""
        if size < state["size"]:
            raise self._diverged(f"журнал {size} Б, а застосовано {state['size']} Б")
        if not state["last_length"]:
            return
        if size == state["size"] and self._known_head is not None:
            # Цей рядок щойно записали ми. Повторне читання файла коштує ~5 мс на
            # Windows, тож, поки розмір І час зміни такі, як після нашого запису,
            # вважаємо рядок тим самим (підміну збереженням mtime такий захист не бачить).
            if (self._known_head[:2] == (state["size"], state["last_chain_hash"])
                    and path.stat().st_mtime_ns == self._known_head[2]):
                return
        raw = ledger.read_line_at(path, state["last_offset"], state["last_length"])
        try:
            head = json.loads(raw)
        except ValueError:
            head = None
        if (not isinstance(head, dict) or head.get("chain_hash") != state["last_chain_hash"]
                or head.get("seq") != state["last_seq"]):
            raise self._diverged(f"останній застосований рядок (seq {state['last_seq']}) інший")
        # Рядок міг бути переписаний із тим самим chain_hash: перераховуємо хеші з його вмісту.
        problem = self._chain_problem(head, str(head.get("prev_hash")), int(head["seq"]) - 1)
        if problem:
            raise self._diverged(f"останній застосований рядок пошкоджено: {problem}")

    @staticmethod
    def _insert_event(con, ev: dict, offset: int | None, length: int | None, *,
                      ignore: bool = False) -> None:
        """Єдиний шлях рядка `events` — і для `append`, і для звірки з журналом.

        Раніше це були дві копії одного INSERT; правка тіла в одній без другої
        дала б різну базу після живого запису й після перебудови.
        """
        con.execute(
            f"""INSERT {'OR IGNORE ' if ignore else ''}INTO events(
                event_id, seq, event_type, aggregate_id, actor_json, occurred_at, recorded_at,
                causation_id, correlation_id, idempotency_key, payload_json, payload_hash,
                prev_hash, chain_hash, ledger_offset, ledger_length)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ev["event_id"], int(ev["seq"]), ev["event_type"], ev.get("aggregate_id"),
                canonical(ev.get("actor") or {}), ev["occurred_at"], ev["recorded_at"],
                ev.get("causation_id"), ev.get("correlation_id"), ev.get("idempotency_key"),
                stored_payload(ev["event_type"], ev.get("payload")), ev["payload_hash"],
                ev["prev_hash"], ev["chain_hash"], offset, length,
            ),
        )

    def _apply_ledger_event(self, con, ev: dict, offset: int, length: int) -> None:
        self._declare_feature(ev["event_type"])
        self._insert_event(con, ev, offset, length, ignore=True)
        projections.apply(con, ev)
        self.materialize(ev)

    def _event_from_row(self, row) -> dict:
        return {
            "event_id": row["event_id"],
            "seq": row["seq"],
            "event_type": row["event_type"],
            "aggregate_id": row["aggregate_id"],
            "actor": json.loads(row["actor_json"]),
            "occurred_at": row["occurred_at"],
            "recorded_at": row["recorded_at"],
            "payload": self._row_payload(row),
            "payload_hash": row["payload_hash"],
            "idempotency_key": row["idempotency_key"],
        }

    def event_payload(self, event_id: str) -> dict:
        """Повне тіло події: з бази, а урізане — з рядка журналу за зсувом."""
        row = self.read_one("SELECT * FROM events WHERE event_id = ?", (event_id,))
        if row is None:
            raise CairnError("event_not_found", f"подія {event_id} не знайдена", exit_code=2)
        return self._row_payload(row)

    def _row_payload(self, row) -> dict:
        """Тіло рядка `events`. Повне тіло впізнаємо за хешем, а не за типом:
        тоді й рядок, записаний до урізання, читається з бази."""
        stored = row["payload_json"]
        if sha256_text(stored) == row["payload_hash"]:
            return json.loads(stored)
        for event in self._pending_ledger or []:     # той самий пакет, журнал ще не записано
            if event["event_id"] == row["event_id"]:
                return event["payload"]
        offset, length = row["ledger_offset"], row["ledger_length"]
        if offset is None or not length:
            raise self._diverged(f"тіло події {row['event_id']} урізане, а зсуву в журналі немає")
        raw = ledger.read_line_at(ledger.ledger_path(self.root), int(offset), int(length))
        try:
            event = json.loads(raw)
        except ValueError:
            event = None
        if (not isinstance(event, dict) or event.get("event_id") != row["event_id"]
                or payload_hash(event.get("payload")) != row["payload_hash"]):
            raise self._diverged(f"рядок журналу за зсувом {offset} не є подією {row['event_id']}")
        return event["payload"]

    def _repo_path_fix(self, con) -> dict | None:
        """Тотожність репозиторію, якщо шлях у базі інший (інакше None).

        Repository paths are device-local. A restored store inside the
        same Git repository must point at this checkout, not its source PC.
        """
        if not (self.root / ".git").exists():
            return None
        rows = con.execute("SELECT id, path FROM repositories").fetchall()
        if not rows:
            return None
        from .code import git
        try:
            identity = git.identity(self.root)
        except (CairnError, OSError):
            return None
        if identity and any(r["id"] == identity["id"] and r["path"] != identity["path"] for r in rows):
            return identity
        return None

    @staticmethod
    def _set_repo_path(con, identity: dict | None) -> None:
        if identity:
            con.execute("UPDATE repositories SET path = ? WHERE id = ?",
                        (identity["path"], identity["id"]))

    @staticmethod
    def _write_ledger_state(con, size: int, last: tuple | None) -> None:
        if last is None:
            row = (0, 0, "", 0, 0)
        else:
            ev, offset, length = last
            row = (size, int(ev["seq"]), ev["chain_hash"], offset, length)
        con.execute(
            "INSERT OR REPLACE INTO ledger_state(id, size, last_seq, last_chain_hash, "
            "last_offset, last_length) VALUES (1, ?, ?, ?, ?, ?)", row)

    def _chain_problem(self, ev: dict, prev_hash: str, prev_seq: int) -> str | None:
        """Подія стикується з попередньою і сама цілісна (як `ledger.verify_events`)."""
        eid = ev.get("event_id")
        if int(ev.get("seq") or 0) != prev_seq + 1:
            return f"{eid}: seq {ev.get('seq')} замість {prev_seq + 1}"
        phash = sha256_text(canonical(ev.get("payload")))
        if phash != ev.get("payload_hash"):
            return f"{eid}: payload_hash не збігається"
        expected = chain_hash(prev_hash, int(ev["seq"]), eid, ev.get("event_type", ""), phash, ev)
        if ev.get("prev_hash") != prev_hash or ev.get("chain_hash") != expected:
            return f"{eid}: розрив ланцюжка (seq {ev.get('seq')})"
        return None

    def reconcile(self) -> dict:
        """Звірка бази з журналом. Нічого нового в журналі — жодних замків на запис."""
        path = ledger.ledger_path(self.root)
        con = self.connect()
        try:
            state = self._ledger_state(con)
            if state is not None:
                size = path.stat().st_size if path.exists() else 0
                self._check_ledger_head(path, state, size)
                if size == state["size"]:
                    self._repo_path_apply(con)
                    return {"applied": 0, "ledger": state["last_seq"]}
            with (contextlib.nullcontext() if self._build_phase else self.writer_lock()):
                con.execute("BEGIN IMMEDIATE")      # поза try: помилка замка не маскується ROLLBACK-ом
                try:
                    applied = self._sync_in_txn(con)
                    self._set_repo_path(con, self._repo_path_fix(con))
                    con.execute("COMMIT")
                except Exception:
                    con.execute("ROLLBACK")
                    raise
            return {"applied": applied, "ledger": self._ledger_state(con)["last_seq"]}
        finally:
            con.close()

    def _repo_path_apply(self, con) -> None:
        fix = self._repo_path_fix(con)
        if not fix:
            return
        with (contextlib.nullcontext() if self._build_phase else self.writer_lock()):
            con.execute("BEGIN IMMEDIATE")
            try:
                self._set_repo_path(con, fix)
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise

    def _sync_in_txn(self, con) -> int:
        """Догнати базу до журналу всередині ВЖЕ відкритої транзакції запису."""
        path = ledger.ledger_path(self.root)
        size = path.stat().st_size if path.exists() else 0
        state = self._ledger_state(con)
        if state is None:                        # стара база без свідка: повний прохід
            return self._full_in_txn(con, path, size)
        self._check_ledger_head(path, state, size)
        if size == state["size"]:
            return 0
        return self._tail_in_txn(con, path, state, size)

    def _full_in_txn(self, con, path: Path, size: int) -> int:
        have = {row[0] for row in con.execute("SELECT event_id FROM events")}
        applied = 0
        last = None
        prev_hash, prev_seq = "0" * 64, 0
        # Без замка писар може дописувати просто зараз: беремо лише повні рядки
        # в межах `size`, а свідка ставимо на кінець останнього з них.
        events = ledger.iter_events(path, 0, size if self._build_phase else None)
        for ev, offset, length in events:
            if self._verify_chain:
                problem = self._chain_problem(ev, prev_hash, prev_seq)
                if problem:
                    raise CairnError("ledger_broken", f"журнал не проходить перевірку ланцюжка: {problem}",
                                     exit_code=4)
                prev_hash, prev_seq = ev["chain_hash"], int(ev["seq"])
            last = (ev, offset, length)
            if ev["event_id"] in have:
                continue
            self._apply_ledger_event(con, ev, offset, length)
            applied += 1
        if self._build_phase:
            size = last[1] + last[2] if last else 0
        self._write_ledger_state(con, size, last)
        return applied

    def _tail_in_txn(self, con, path: Path, state: dict, size: int) -> int:
        prev_hash = state["last_chain_hash"] or "0" * 64
        prev_seq = state["last_seq"]
        applied = 0
        last = None
        for ev, offset, length in ledger.iter_events(path, state["size"]):
            problem = self._chain_problem(ev, prev_hash, prev_seq)
            if problem:
                raise self._diverged(f"хвіст не стикується з ланцюжком: {problem}")
            prev_hash, prev_seq = ev["chain_hash"], int(ev["seq"])
            last = (ev, offset, length)
            if con.execute("SELECT 1 FROM events WHERE event_id = ?", (ev["event_id"],)).fetchone():
                continue
            self._apply_ledger_event(con, ev, offset, length)
            applied += 1
        if last is not None:
            self._write_ledger_state(con, size, last)
        return applied

    #: Скільки пробувати підмінити базу, поки її тримає читач (Windows), секунд.
    SWAP_RETRY_SECONDS = 10.0

    def rebuild(self) -> dict:
        """Відтворює проєкцію з журналу. Стара база лишається, доки нова не готова."""
        self.check_ledger_features()
        with self._rebuild_lock("rebuild_in_progress"):
            return self._rebuild_locked()

    @staticmethod
    def _checkpoint(path: Path) -> None:
        """Перенести WAL у файл бази й обнулити його. Найкраща спроба."""
        try:
            con = connect(path)
            try:
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                con.close()
        except sqlite3.Error:
            pass

    def _rebuild_locked(self) -> dict:
        """Нова база й objects/ будуються поруч (`*.new`) і підміняються після успіху.

        Раніше стару базу й objects/ видаляли ДО відтворення: обрив (світло,
        kill, виняток у проєкції) лишав сховище без бази. Тепер обрив лишає
        стару пару цілою, а недобудовані `*.new` прибирає наступна перебудова.

        Довга побудова йде БЕЗ замка записувача (інші процеси пишуть далі);
        замок береться лише для останньої фази: докласти хвіст, що зʼявився за
        цей час, і підмінити базу. Побудова перевіряє ланцюжок хешів.
        """
        db = self.db_path
        new_db = db.with_name(db.name + ".new")
        new_objects = self.cairn / "objects.new"
        old_objects = self.cairn / "objects.old"
        self.finish_objects_swap(have_rebuild_lock=True)
        self._drop_leftovers(new_db, new_objects, old_objects)
        _ENSURED.discard(str(db))
        worker = Store(self.root)
        worker.db_path, worker.objects_dir = new_db, new_objects
        worker._build_phase, worker._verify_chain = True, True
        if hasattr(self, "_clock"):
            worker._clock = self._clock
        self._rebuild_worker = worker
        self._rebuild_token = random.randrange(1, 2**31 - 1)
        try:
            new_objects.mkdir(parents=True)
            result = worker.reconcile()
            con = connect(new_db)
            try:
                integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                con.close()
            if integrity != "ok":
                raise CairnError("rebuild_integrity", f"integrity_check нової бази: {integrity}",
                                 exit_code=4)
        except BaseException:
            _ENSURED.discard(str(new_db))
            self._drop_leftovers(new_db, new_objects, old_objects)
            raise
        self._db_swapped = False
        try:
            self._swap_in(new_db, new_objects, old_objects)
        except BaseException:
            if not self._db_swapped:                 # після підміни бази objects.new ще потрібне
                _ENSURED.discard(str(new_db))
                self._drop_leftovers(new_db, new_objects, old_objects)
            raise
        return result

    def _drop_leftovers(self, new_db: Path, new_objects: Path, old_objects: Path) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(str(new_db) + suffix).unlink(missing_ok=True)
        shutil.rmtree(new_objects, ignore_errors=True)
        if old_objects.exists():
            if self.objects_dir.exists():
                shutil.rmtree(old_objects, ignore_errors=True)
            else:                                   # обрив між двома перейменуваннями
                os.replace(old_objects, self.objects_dir)

    def _swap_in(self, new_db: Path, new_objects: Path, old_objects: Path) -> None:
        deadline = time.monotonic() + self.SWAP_RETRY_SECONDS
        while True:
            try:
                with self.writer_lock():             # лише на одну коротку спробу
                    self._swap_attempt(new_db, new_objects, old_objects)
                return
            except _SwapBusy as busy:
                if time.monotonic() >= deadline:
                    _ENSURED.discard(str(new_db))
                    self._drop_leftovers(new_db, new_objects, old_objects)
                    raise CairnError("rebuild_swap_failed",
                                     f"не вдалося підмінити базу за {self.SWAP_RETRY_SECONDS:g} с "
                                     f"({busy}); стару базу й objects/ збережено",
                                     exit_code=4, details={"error": str(busy)}) from busy
                time.sleep(0.2)

    def _swap_attempt(self, new_db: Path, new_objects: Path, old_objects: Path) -> None:
        """Під замком записувача: ніщо не дописується між хвостом і підміною."""
        db = self.db_path
        worker = self._rebuild_worker
        marker = self.cairn / "objects.swap"
        worker._build_phase = False                 # замок записувача вже наш (повторний вхід)
        worker.reconcile()                          # хвіст, що зʼявився за час побудови
        path = ledger.ledger_path(self.root)
        con = connect(new_db)
        try:
            state = self._ledger_state(con)
            if (state["size"] if state else 0) != (path.stat().st_size if path.exists() else 0):
                raise self._diverged("нова база не догнала журнал перед підміною")
            con.execute(f"PRAGMA user_version = {int(self._rebuild_token)}")
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            con.execute("PRAGMA journal_mode=DELETE")         # один файл без -wal/-shm
        finally:
            con.close()
        _ENSURED.discard(str(new_db))
        if db.exists():
            self._checkpoint(db)
            wal = Path(str(db) + "-wal")
            if wal.exists() and wal.stat().st_size:
                raise _SwapBusy("у старої бази лишився неперенесений WAL: її тримає читач")
        # Позначка про намір підміни: за нею відкриття добудує objects/, якщо
        # процес загине між двома перейменуваннями.
        marker.write_text(json.dumps({"token": self._rebuild_token, "size": state["size"]}),
                          encoding="utf-8")
        try:
            os.replace(new_db, db)
        except OSError as exc:
            marker.unlink(missing_ok=True)
            raise _SwapBusy(str(exc)) from exc
        self._db_swapped = True
        _ENSURED.discard(str(db))
        # WAL і SHM належать СТАРОМУ файлу: нова база не мусить їх успадкувати.
        for suffix in ("-wal", "-shm"):
            Path(str(db) + suffix).unlink(missing_ok=True)
        self._swap_objects(new_objects, old_objects)
        marker.unlink(missing_ok=True)

    def _swap_objects(self, new_objects: Path, old_objects: Path) -> None:
        try:
            if self.objects_dir.exists():
                os.replace(self.objects_dir, old_objects)
            os.replace(new_objects, self.objects_dir)
        except OSError as exc:
            raise CairnError("rebuild_swap_failed",
                             f"базу підмінено, але objects/ — ні ({exc}); наступне відкриття "
                             "це доведе, або повторіть project rebuild", exit_code=4,
                             details={"error": str(exc)}) from exc
        shutil.rmtree(old_objects, ignore_errors=True)

    def finish_objects_swap(self, *, have_rebuild_lock: bool = False) -> None:
        """Довести до кінця підміну objects/, перервану між двома перейменуваннями.

        Звичайний випадок коштує два `stat` і жодного замка. Якщо перебудова йде
        в іншому процесі (його замок зайнятий) — нічого не чіпаємо.
        """
        marker = self.cairn / "objects.swap"
        old_objects = self.cairn / "objects.old"
        if not marker.exists() and (self.objects_dir.exists() or not old_objects.exists()):
            return
        if have_rebuild_lock:
            self._finish_locked(marker, old_objects)
            return
        from .zones import _NonBlockingLock
        lock = _NonBlockingLock(self.cairn / "runtime" / "rebuild.lock")
        try:
            lock.__enter__()
        except OSError:
            return                                   # замок недоступний: нічого не чіпаємо
        with contextlib.ExitStack() as stack:
            stack.push(lock)
            if lock.held:
                self._finish_locked(marker, old_objects)

    def _finish_locked(self, marker: Path, old_objects: Path) -> None:
        new_objects = self.cairn / "objects.new"
        with self.writer_lock():
            try:
                data = json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else None
            except (OSError, ValueError):
                data = None
            if data is not None:
                con = self.connect()
                try:
                    live = con.execute("PRAGMA user_version").fetchone()[0]
                finally:
                    con.close()
                if live == data.get("token"):         # базу вже підмінено: добудовуємо objects/
                    if new_objects.exists():
                        worker = Store(self.root)
                        worker.objects_dir = new_objects
                        for ev, _offset, _length in ledger.iter_events(
                                ledger.ledger_path(self.root), int(data.get("size") or 0)):
                            worker.materialize(ev)    # події, дописані після підміни
                        self._swap_objects(new_objects, old_objects)
                    marker.unlink(missing_ok=True)
                else:                                 # підміна бази не відбулась: позначка застаріла
                    marker.unlink(missing_ok=True)
            elif marker.exists():
                marker.unlink(missing_ok=True)
            if not self.objects_dir.exists() and old_objects.exists():
                os.replace(old_objects, self.objects_dir)
            elif old_objects.exists():
                shutil.rmtree(old_objects, ignore_errors=True)

    def config_value(self, key: str, cli_value=None) -> dict:
        if key not in DEFAULTS:
            raise CairnError("unknown_config", f"невідомий ключ {key}", exit_code=2)
        value = DEFAULTS[key]
        source = "builtin"
        scope = "default"
        found: list[dict] = [{
            "scope": "default", "source": "builtin", "value": value,
        }]
        files = (
            ("project.shared", self.cairn / "config" / "project.json"),
            ("project.local", self.cairn / "config" / "project.local.json"),
            ("machine.local", self.cairn / "config" / "machine.local.json"),
            ("user.local", self.cairn / "config" / "user.local.json"),
        )
        for scope_name, file in files:
            if not file.exists():
                continue
            try:
                data = json.loads(file.read_text(encoding="utf-8-sig") or "{}")
            except json.JSONDecodeError as exc:
                raise CairnError("config_invalid", f"{file.name}: {exc}") from exc
            if key in data:
                found.append({"scope": scope_name, "source": str(file.relative_to(self.root)),
                              "value": data[key]})
                value = data[key]
                source = str(file.relative_to(self.root))
                scope = scope_name
        env_name = "CAIRN_" + key.upper()
        if env_name in os.environ and os.environ[env_name] != "":
            raw = os.environ[env_name]
            value = _coerce(DEFAULTS[key], raw)
            found.append({"scope": "runtime.env", "source": "env:" + env_name, "value": value})
            source = "env:" + env_name
            scope = "runtime.env"
        if cli_value is not None:
            value = cli_value
            found.append({"scope": "runtime.cli", "source": "cli", "value": value})
            source = "cli"
            scope = "runtime.cli"
        # Порядок: останній виграє. Усі попередні — ті, що затьмарені.
        shadowed = [item for item in found if item is not found[-1]]
        return {
            "key": key,
            "value": value,
            "source": source,
            "scope": scope,
            "precedence": "cli > env > user.local > machine.local > project.local > project.shared > default",
            "secret_class": "none",
            "shadowed": shadowed,
        }

    #: Рівні `doctor`. `full` — увесь журнал, `integrity_check`; `fast` — лише
    #: хвіст після позначки «перевірено до»; `auto` — `fast`, але `full`, коли
    #: позначки немає, вона недійсна або повна перевірка давніша за поріг.
    DOCTOR_LEVELS = ("full", "fast", "auto")
    #: Поріг для `auto`, днів; змінюється змінною середовища.
    DOCTOR_FULL_DAYS = 7.0
    DOCTOR_FULL_DAYS_ENV = "CAIRN_DOCTOR_FULL_DAYS"

    @property
    def doctor_mark_path(self) -> Path:
        """Позначка «перевірено до»: локальна (runtime/), як і сама база."""
        return self.cairn / "runtime" / "doctor.json"

    def _doctor_mark(self) -> dict | None:
        try:
            mark = json.loads(self.doctor_mark_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return mark if isinstance(mark, dict) else None

    def _mark_problem(self, path: Path, mark: dict, size: int) -> str | None:
        """Позначка вказує на справжній рядок цього журналу (як `_check_ledger_head`)."""
        try:
            msize, offset, length = int(mark["size"]), int(mark["last_offset"]), int(mark["last_length"])
            mseq, mhash = int(mark["last_seq"]), str(mark["last_chain_hash"])
        except (KeyError, TypeError, ValueError):
            return "позначка пошкоджена"
        if msize == 0:
            return None
        if msize > size:
            return f"журнал {size} Б коротший за перевірені {msize} Б"
        if offset + length != msize or length <= 0:
            return "позначка пошкоджена"
        try:
            head = json.loads(ledger.read_line_at(path, offset, length))
        except (OSError, ValueError):
            head = None
        if (not isinstance(head, dict) or head.get("chain_hash") != mhash
                or head.get("seq") != mseq):
            return f"перевірений останнім рядок (seq {mseq}) інший"
        problem = self._chain_problem(head, str(head.get("prev_hash")), mseq - 1)
        return f"перевірений останнім рядок пошкоджено: {problem}" if problem else None

    def _full_due(self, mark: dict | None, problem: str | None) -> str | None:
        if mark is None:
            return "позначки перевірки немає"
        if problem:
            return f"позначка недійсна: {problem}"
        if not mark.get("full_at"):
            return "повної перевірки ще не було"
        try:
            days = float(os.environ.get(self.DOCTOR_FULL_DAYS_ENV, self.DOCTOR_FULL_DAYS))
        except ValueError:
            days = self.DOCTOR_FULL_DAYS
        try:
            age = (self.clock() - parse_iso(str(mark["full_at"]))).total_seconds() / 86400
        except ValueError:
            return "позначка пошкоджена"
        if age >= days:
            return f"остання повна перевірка {mark['full_at']} (поріг {days:g} дн.)"
        return None

    def doctor(self, level: str = "full") -> dict:
        """Перевірка сховища. Типово повна; хуки синхронізації беруть `auto`.

        Межа `fast`: доводить цілість хвоста після позначки і що перевірений
        останнім рядок той самий, але НЕ бачить переписаної середини журналу
        тієї самої довжини і не сканує сторінок бази. Це ловить лише `full`.
        """
        if level not in self.DOCTOR_LEVELS:
            raise CairnError("bad_level", f"рівень doctor: {', '.join(self.DOCTOR_LEVELS)}", exit_code=2)
        path = ledger.ledger_path(self.root)
        con = self.connect()
        try:
            # Спершу свідок, потім розмір: писар дописує журнал ДО коміту
            # `ledger_state`, тож так розмір не менший за записаний свідком.
            state = self._ledger_state(con)
        except Exception:
            con.close()
            raise
        size = path.stat().st_size if path.exists() else 0
        mark = self._doctor_mark()
        mark_problem = self._mark_problem(path, mark, size) if mark is not None else None
        escalated = None
        if level == "auto":
            escalated = self._full_due(mark, mark_problem)
            level = "full" if escalated else "fast"
        full = level == "full"
        checks = []

        def add(name: str, ok: bool, detail: str):
            checks.append({"name": name, "ok": ok, "detail": detail})

        add("manifest", (self.cairn / "manifest.json").exists(), "manifest.json")
        start, prev_hash, prev_seq = 0, "0" * 64, 0
        if not full and mark is not None:
            if mark_problem:
                add("doctor_mark", False, f"{mark_problem}; потрібен повний project doctor")
            else:
                start, prev_hash, prev_seq = (int(mark["size"]), str(mark["last_chain_hash"]),
                                              int(mark["last_seq"]))
        scanned = {"from": start, "events": 0, "bytes": 0}
        try:
            version = con.execute("SELECT version FROM schema_meta").fetchone()
            add("schema", version is not None and int(version["version"]) == DB_SCHEMA_VERSION,
                f"версія {version['version'] if version else 'немає'}")
            if state is None:
                add("ledger_state", True, "свідка журналу ще немає")
            else:
                try:
                    self._check_ledger_head(path, state, size)
                    add("ledger_state", True, f"застосовано {state['size']} Б із {size}")
                except CairnError as exc:
                    add("ledger_state", False, exc.message)
            applied_to = int(state["size"]) if state else 0
            secrets: list[str] = []
            mismatched: list[str] = []
            applied = [0]
            replay = delta.Replay() if full else None

            def visit(ev: dict, offset: int, length: int, raw: bytes) -> None:
                # Чистий за літералами рядок не обходимо: той самий вирок, у рази швидше.
                secrets.extend(secret_hits_line(raw, ev.get("payload")))
                if offset >= applied_to:
                    return                      # ще не застосовано: відкриття докладе
                applied[0] += 1
                if replay is not None:
                    replay.feed(ev)
                row = con.execute("SELECT seq, chain_hash, payload_hash, ledger_offset, ledger_length "
                                  "FROM events WHERE event_id = ?", (ev.get("event_id"),)).fetchone()
                # Зсув звіряємо теж: за ним читається повне тіло урізаних подій.
                if row is None or row["chain_hash"] != ev.get("chain_hash") \
                        or row["seq"] != ev.get("seq") or row["payload_hash"] != ev.get("payload_hash") \
                        or row["ledger_offset"] != offset or row["ledger_length"] != length:
                    mismatched.append(str(ev.get("event_id")))

            chain = None
            if not any(item["name"] == "doctor_mark" for item in checks):
                try:
                    chain = ledger.scan(path, start, prev_hash, prev_seq, limit=size, visit=visit,
                                         raw=True)
                except CairnError as exc:
                    add("ledger_chain", False, exc.message)
            if chain is not None:
                scanned.update(events=chain["count"], bytes=chain["end"] - start)
                where = "" if full else f"хвіст від байта {start}: "
                add("ledger_chain", chain["ok"],
                    f"{where}подій {chain['count']}; {'; '.join(chain['problems'])}")
                add("secrets", not secrets, "чисто" if not secrets else ",".join(sorted(set(secrets))))
                if state is not None:
                    add("events_match", not mismatched,
                        f"звірено з базою {applied[0]}" if not mismatched else
                        f"у базі інакше або немає: {len(mismatched)} ({', '.join(mismatched[:5])})")
                if full and state is not None and not mismatched:
                    stored = con.execute("SELECT count(*) FROM events WHERE seq <= ?",
                                         (int(state["last_seq"]),)).fetchone()[0]
                    add("events_count", stored == applied[0],
                        f"у базі {stored}, у журналі {applied[0]}")
                if replay is not None and state is not None:
                    problems = replay.problems + replay.compare(
                        con, ledger_grew=lambda c: int(self._ledger_state(c)["size"]) > applied_to)
                    add("index_replay", not problems,
                        f"різниць відтворено {replay.deltas}" if not problems else
                        "; ".join(problems[:5]))
            orphans = con.execute(
                "SELECT o.id FROM objects o WHERE o.object_type = 'symbol' AND o.valid_until IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM code_symbols c WHERE c.id = o.id) LIMIT 6").fetchall()
            add("symbols", not orphans,
                "чинні символи є в індексі" if not orphans else
                "чинний символ поза code_symbols: " + ", ".join(row[0] for row in orphans[:5]))
            add(*self._index_state_check(con))
            if full:
                integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
                add("sqlite", integrity == "ok", str(integrity))
        finally:
            con.close()
        repos = self.read("SELECT id, path, head FROM repositories")
        if not repos:
            add("git", True, "репозиторіїв ще немає")
        else:
            for repo in repos:
                exists = Path(repo["path"]).exists()
                add(f"git:{repo['id'][:12]}", exists, repo["path"])
        ok = all(item["ok"] for item in checks)
        self._advance_doctor_mark(chain, checks, mark, full, start)
        report = {
            # Поверхні, які існують у схемі, але нічим не заповнюються.
            # Без цього рядка читач дізнається про них лише з коду.
            "reserved_surfaces": dict(RESERVED_SURFACES), "ok": ok, "checks": checks,
            "schema_version": SCHEMA_VERSION, "level": level, "scanned": scanned}
        if escalated:
            report["escalated"] = escalated
        if not full:
            report["skipped"] = ["sqlite integrity_check", "events_count", "index_replay",
                                 f"ланцюжок і секрети до байта {start}"]
        return report

    #: Перевірки, без яких позначка «перевірено до» не просувається.
    _MARK_CHECKS = ("ledger_chain", "secrets", "events_match")
    #: Перевірки, без яких повна перевірка не вважається пройденою для `auto`.
    _FULL_CHECKS = _MARK_CHECKS + ("events_count", "sqlite", "ledger_state", "symbols",
                                   "index_state", "index_replay")

    @staticmethod
    def _index_state_check(con) -> tuple[str, bool, str]:
        """`code_index_state.symbol_count` = рядків `code_symbols` того ж репозиторію.

        Обидва пише одна проєкція в одній транзакції; розбіжність означає, що
        `code_symbols` змінили повз подію (або проєкцію зламано).
        """
        bad = con.execute(
            "SELECT s.repo_id, s.symbol_count, s.diverged_event_id, "
            "(SELECT count(*) FROM code_symbols c WHERE c.repo_id = s.repo_id) AS n "
            "FROM code_index_state s").fetchall()
        problems = [f"{row['repo_id']}: стан {row['symbol_count']}, рядків {row['n']}"
                    for row in bad if row["symbol_count"] != row["n"]]
        stray = con.execute(
            "SELECT DISTINCT repo_id FROM code_symbols WHERE repo_id NOT IN "
            "(SELECT repo_id FROM code_index_state) LIMIT 5").fetchall()
        problems += [f"{row[0]}: символи без стану індексу" for row in stray]
        if problems:
            return "index_state", False, "; ".join(problems[:5])
        detail = f"репозиторіїв {len(bad)}, кількість символів збігається"
        # Не вада сховища: стан чинний, а наступна індексація запише повний знімок.
        apart = [f"{row['repo_id']} ({row['diverged_event_id']})" for row in bad
                 if row["diverged_event_id"]]
        if apart:
            detail += "; різницю не прикладено, база чужа: " + ", ".join(apart[:5])
        return "index_state", True, detail

    def _advance_doctor_mark(self, chain: dict | None, checks: list, mark: dict | None,
                             full: bool, start: int) -> None:
        """Позначку пишемо лише за чистого проходу; найкраща спроба (інший doctor поруч)."""
        status = {item["name"]: item["ok"] for item in checks}
        if chain is None or not all(status.get(name, True) for name in self._MARK_CHECKS):
            return
        full_ok = full and all(status.get(name, True) for name in self._FULL_CHECKS)
        if chain["count"] == 0 and not full_ok:
            return
        if chain["last"] is None:
            body = {"size": 0, "last_offset": 0, "last_length": 0, "last_seq": 0,
                    "last_chain_hash": ""}
        else:
            offset, length = chain["last"]
            body = {"size": offset + length, "last_offset": offset, "last_length": length,
                    "last_seq": chain["seq"], "last_chain_hash": chain["head"]}
        now = self.now()
        body["version"] = 1
        body["verified_at"] = now
        body["full_at"] = now if full_ok else (mark or {}).get("full_at")
        try:
            write_json_atomic(self.doctor_mark_path, body)
        except OSError:
            pass


def parse_actor(value: str | dict | None, *, default: str = "human:local") -> dict:
    if isinstance(value, dict):
        if value.get("kind") not in {"human", "agent", "system"}:
            raise CairnError("bad_actor", "актор має kind human|agent|system")
        return {"kind": value["kind"], "id": value.get("id") or value["kind"]}
    raw = value or default
    kind, _, ident = raw.partition(":")
    if kind not in {"human", "agent", "system"} or not ident:
        raise CairnError("bad_actor", "актор у формі human:id, agent:id або system:id", exit_code=2)
    return {"kind": kind, "id": ident}


def require_human(actor: dict) -> None:
    if actor["kind"] != "human":
        raise CairnError(
            "authority_required",
            "цю дію записує лише людина через CLI або панель, не агент",
            details={"actor": actor},
        )


def _coerce(sample, raw: str):
    if isinstance(sample, bool):
        return raw.lower() in {"1", "true", "yes"}
    if isinstance(sample, int) and not isinstance(sample, bool):
        return int(raw)
    if isinstance(sample, list):
        return [part.strip() for part in raw.split(",") if part.strip()]
    return raw
