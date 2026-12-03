"""Tiny SQLite store: one row per Front conversation."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone


class Store:
    def __init__(self, data_dir: str):
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(data_dir, "agent.db")
        self.lock = threading.Lock()
        with self._conn() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS jobs (
                conversation_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                data TEXT NOT NULL,
                updated_at TEXT NOT NULL)""")
            c.execute("CREATE TABLE IF NOT EXISTS events (event_id TEXT PRIMARY KEY, received_at TEXT NOT NULL)")

    def first_time_seen(self, event_id: str) -> bool:
        """Front delivers at least once; returns False for a repeated event_id."""
        if not event_id:
            return True
        now = datetime.now(timezone.utc).isoformat()
        with self.lock, self._conn() as c:
            cur = c.execute("INSERT OR IGNORE INTO events(event_id, received_at) VALUES (?,?)", (event_id, now))
            return cur.rowcount == 1

    def _conn(self):
        return sqlite3.connect(self.path)

    def get(self, conversation_id: str) -> tuple[str, dict] | None:
        with self.lock, self._conn() as c:
            row = c.execute("SELECT status, data FROM jobs WHERE conversation_id=?", (conversation_id,)).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def put(self, conversation_id: str, status: str, data: dict) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.lock, self._conn() as c:
            c.execute("""INSERT INTO jobs(conversation_id, status, data, updated_at) VALUES (?,?,?,?)
                         ON CONFLICT(conversation_id) DO UPDATE SET status=excluded.status,
                         data=excluded.data, updated_at=excluded.updated_at""",
                      (conversation_id, status, json.dumps(data), now))
