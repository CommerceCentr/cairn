"""Append-only журнал подій із ланцюжком хешів."""

from __future__ import annotations

import json
import os
from pathlib import Path

from .canon import canonical, sha256_text
from .errors import CairnError


def ledger_path(root: Path) -> Path:
    return root / ".cairn" / "events" / "ledger.jsonl"


def iter_events(path: Path, start: int = 0, limit: int | None = None):
    """Потокове читання: (подія, зсув рядка в байтах, довжина рядка з переводом).

    `start` — зсув початку рядка (межа подій), не довільний байт. `limit` —
    читати лише повні рядки, що закінчуються в межах цього розміру: так
    побудова без замка не ковтає рядок, який писар допише просто зараз.
    """
    if not path.exists():
        return
    with path.open("rb") as fh:
        fh.seek(start)
        offset = start
        for line_no, line in enumerate(fh, 1):
            length = len(line)
            if limit is not None and (offset + length > limit or not line.endswith(b"\n")):
                return
            raw = line.strip()
            if raw:
                try:
                    event = json.loads(raw)
                except ValueError as exc:     # JSONDecodeError і UnicodeDecodeError
                    raise CairnError("ledger_corrupt", f"рядок {line_no} не є JSON") from exc
                yield event, offset, length
            offset += length


def read_events(path: Path) -> list[dict]:
    return [event for event, _offset, _length in iter_events(path)]


def read_line_at(path: Path, offset: int, length: int) -> bytes:
    with path.open("rb") as fh:
        fh.seek(offset)
        return fh.read(length)


def append_line(path: Path, event: dict) -> tuple[int, int]:
    """Дописати подію; повертає (зсув, довжина) рядка в байтах."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (canonical(event) + "\n").encode("utf-8")
    with path.open("ab") as fh:
        offset = fh.seek(0, os.SEEK_END)
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    return offset, len(line)


def append_lines(path: Path, events: list[dict]) -> tuple[int, int, int] | None:
    """Persist one transaction's contiguous events with a single sync.

    Повертає (зсув першого рядка, зсув останнього, довжина останнього).
    """
    if not events:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as fh:
        first = fh.seek(0, os.SEEK_END)
        last = first
        length = 0
        for event in events:
            line = (canonical(event) + "\n").encode("utf-8")
            last, length = fh.tell(), len(line)
            fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    return first, last, length


def chain_hash(prev: str, seq: int, event_id: str, event_type: str, phash: str,
               event: dict | None = None) -> str:
    if event and int(event.get("integrity_version") or 1) >= 2:
        envelope = {key: event.get(key) for key in (
            "integrity_version", "schema_version", "event_id", "seq", "event_type", "aggregate_id",
            "actor", "occurred_at", "recorded_at", "causation_id",
            "correlation_id", "idempotency_key", "payload_hash")}
        return sha256_text(canonical({"prev_hash": prev, "envelope": envelope}))
    return sha256_text(f"{prev}|{seq}|{event_id}|{event_type}|{phash}")


def verify(path: Path) -> dict:
    return verify_events(read_events(path))


def verify_events(events: list[dict]) -> dict:
    """Перевірка ланцюжка для вже завантажених подій (експорт/імпорт)."""
    prev = "0" * 64
    seen: set[str] = set()
    problems: list[str] = []
    for index, ev in enumerate(events, 1):
        eid = ev.get("event_id")
        if eid in seen:
            problems.append(f"дубль event_id {eid}")
            continue
        seen.add(eid)
        expect_seq = index if not problems else ev.get("seq")
        phash = sha256_text(canonical(ev.get("payload")))
        if phash != ev.get("payload_hash"):
            problems.append(f"{eid}: payload_hash не збігається")
        expected = chain_hash(prev, int(ev.get("seq") or 0), eid,
                              ev.get("event_type", ""), phash, ev)
        if ev.get("prev_hash") != prev or ev.get("chain_hash") != expected:
            problems.append(f"{eid}: розрив ланцюжка")
        if problems:
            break
        if int(ev.get("seq") or 0) != expect_seq:
            problems.append(f"{eid}: seq {ev.get('seq')} замість {expect_seq}")
            break
        prev = ev["chain_hash"]
    return {"ok": not problems, "count": len(events), "problems": problems, "head": prev}
