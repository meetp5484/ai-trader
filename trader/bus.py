"""Message bus: how the agents talk to each other.

- publish(): an agent announces something ("snapshot ready", "new signal").
  Every message is stored in SQLite, so it doubles as a permanent log you can
  review later to see why a trade happened.
- ask(): an agent asks another agent a question and gets an answer back
  (e.g. the analyst asks the observer "what's the H1 trend on XAUUSD?").
"""
import json
import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("bus")


class MessageBus:
    def __init__(self, db_path: str | Path):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._lock = threading.Lock()
        self._agents = {}
        with self._lock:
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    payload TEXT NOT NULL
                )"""
            )
            self._conn.commit()

    def register(self, agent) -> None:
        """Make an agent reachable by name. The agent needs .name and .answer(question, **kwargs)."""
        self._agents[agent.name] = agent

    def publish(self, sender: str, topic: str, payload: dict) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO messages (created_at, sender, topic, payload) VALUES (?, ?, ?, ?)",
                (datetime.now(timezone.utc).isoformat(), sender, topic, json.dumps(payload, default=str)),
            )
            self._conn.commit()
            return cur.lastrowid

    def ask(self, sender: str, to: str, question: str, **kwargs):
        if to not in self._agents:
            raise KeyError(f"No agent named {to!r} is registered on the bus")
        answer = self._agents[to].answer(question, **kwargs)
        log.debug("%s asked %s %s %s", sender, to, question, kwargs)
        return answer

    def latest(self, topic: str, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, created_at, sender, payload FROM messages WHERE topic = ? ORDER BY id DESC LIMIT ?",
                (topic, limit),
            ).fetchall()
        return [
            {"id": r[0], "created_at": r[1], "sender": r[2], "payload": json.loads(r[3])}
            for r in rows
        ]

    def count_since(self, topic: str, since: datetime) -> int:
        """How many messages of this topic were published at or after `since` (local time if naive)."""
        cutoff = since.astimezone(timezone.utc).isoformat()
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE topic = ? AND created_at >= ?", (topic, cutoff)
            ).fetchone()[0]

    def close(self) -> None:
        self._conn.close()
