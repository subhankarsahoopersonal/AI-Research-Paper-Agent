"""Session state persistence for the autonomous research agent.

Provides an abstract SessionStore interface with InMemorySessionStore and
SQLiteSessionStore implementations so storage can later be swapped for Supabase
or another external database without changing orchestrator or tool code.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from contextlib import closing
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from tools.papers import canonical_paper_key


@dataclass
class SessionState:
    """Mutable per-session state shared across multi-turn agent interactions."""

    session_id: str
    history: list[dict] = field(default_factory=list)
    papers_by_key: dict[str, dict] = field(default_factory=dict)
    draft_chunks: list[str] = field(default_factory=list)
    draft_filename: str | None = None
    updated_at: float = field(default_factory=time.time)

    def add_papers(self, papers: list[dict]) -> tuple[int, int]:
        """Merges papers into papers_by_key by canonical key.

        Returns (added_count, total_count).
        """
        added = 0
        for p in papers:
            if not isinstance(p, dict):
                continue
            key = canonical_paper_key(p.get("doi"), p.get("title"))
            if not key:
                continue
            existing = self.papers_by_key.get(key)
            if existing is None:
                item = dict(p)
                item["canonical_key"] = key
                self.papers_by_key[key] = item
                added += 1
            else:
                for field_name in ("doi", "title", "year", "citations", "abstract", "pdf_url", "source"):
                    if not existing.get(field_name) and p.get(field_name):
                        existing[field_name] = p[field_name]
                if p.get("relevance_score") is not None:
                    existing["relevance_score"] = p["relevance_score"]
                if p.get("limitations_excerpt"):
                    existing["limitations_excerpt"] = p["limitations_excerpt"]
        self.updated_at = time.time()
        return added, len(self.papers_by_key)

    def set_draft(self, filename: str, chunks: list[str]) -> None:
        self.draft_filename = filename
        self.draft_chunks = list(chunks)
        self.updated_at = time.time()

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "history": self.history,
            "papers_by_key": self.papers_by_key,
            "draft_chunks": self.draft_chunks,
            "draft_filename": self.draft_filename,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> SessionState:
        return cls(
            session_id=str(data["session_id"]),
            history=list(data.get("history") or []),
            papers_by_key=dict(data.get("papers_by_key") or {}),
            draft_chunks=list(data.get("draft_chunks") or []),
            draft_filename=data.get("draft_filename"),
            updated_at=float(data.get("updated_at") or time.time()),
        )


class SessionStore(ABC):
    """Abstract interface for session persistence (swap with Supabase/Postgres later)."""

    @abstractmethod
    async def get(self, session_id: str) -> SessionState | None:
        """Fetches a session by ID, or returns None if not found."""

    @abstractmethod
    async def get_or_create(self, session_id: str | None = None) -> SessionState:
        """Fetches an existing session or creates a new one."""

    @abstractmethod
    async def save(self, session: SessionState) -> None:
        """Persists updated session state."""

    @abstractmethod
    async def delete(self, session_id: str) -> bool:
        """Deletes a session and returns True if it existed."""


class InMemorySessionStore(SessionStore):
    """Process-local session store suitable for single-worker dev/testing."""

    def __init__(self, max_sessions: int = 100) -> None:
        self._sessions: dict[str, SessionState] = {}
        self._max_sessions = max(1, max_sessions)
        self._lock = asyncio.Lock()

    async def get(self, session_id: str) -> SessionState | None:
        async with self._lock:
            state = self._sessions.get(session_id)
            return SessionState.from_dict(state.to_dict()) if state else None

    async def get_or_create(self, session_id: str | None = None) -> SessionState:
        async with self._lock:
            sid = (session_id or "").strip() or uuid.uuid4().hex[:12]
            existing = self._sessions.get(sid)
            if existing is not None:
                return SessionState.from_dict(existing.to_dict())
            if len(self._sessions) >= self._max_sessions:
                oldest_id = min(self._sessions, key=lambda k: self._sessions[k].updated_at)
                del self._sessions[oldest_id]
            created = SessionState(session_id=sid)
            self._sessions[sid] = created
            return SessionState.from_dict(created.to_dict())

    async def save(self, session: SessionState) -> None:
        async with self._lock:
            session.updated_at = time.time()
            self._sessions[session.session_id] = SessionState.from_dict(session.to_dict())

    async def delete(self, session_id: str) -> bool:
        async with self._lock:
            return self._sessions.pop(session_id, None) is not None


class SQLiteSessionStore(SessionStore):
    """SQLite-backed SessionStore so sessions survive server reloads."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        default_path = Path(__file__).resolve().parent.parent / "data" / "agent_sessions.db"
        self.db_path = Path(db_path) if db_path else default_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=15.0)

    def _init_db(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_sessions (
                    session_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )

    def _get_sync(self, session_id: str) -> SessionState | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT payload_json FROM agent_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if not row:
            return None
        return SessionState.from_dict(json.loads(row[0]))

    def _save_sync(self, session: SessionState) -> None:
        session.updated_at = time.time()
        payload = json.dumps(session.to_dict(), ensure_ascii=False)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO agent_sessions (session_id, payload_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (session.session_id, payload, session.updated_at),
            )

    def _delete_sync(self, session_id: str) -> bool:
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "DELETE FROM agent_sessions WHERE session_id = ?",
                (session_id,),
            )
            return cur.rowcount > 0

    async def get(self, session_id: str) -> SessionState | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_sync, session_id)

    async def get_or_create(self, session_id: str | None = None) -> SessionState:
        async with self._lock:
            sid = (session_id or "").strip() or uuid.uuid4().hex[:12]
            existing = await asyncio.to_thread(self._get_sync, sid)
            if existing is not None:
                return existing
            created = SessionState(session_id=sid)
            await asyncio.to_thread(self._save_sync, created)
            return created

    async def save(self, session: SessionState) -> None:
        async with self._lock:
            await asyncio.to_thread(self._save_sync, session)

    async def delete(self, session_id: str) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self._delete_sync, session_id)


def create_default_session_store() -> SessionStore:
    """Creates the configured SessionStore (SQLite by default, or in-memory)."""
    backend = os.getenv("SESSION_STORE_BACKEND", "sqlite").strip().lower()
    if backend == "memory":
        return InMemorySessionStore()
    db_path = os.getenv("SESSION_DB_PATH")
    return SQLiteSessionStore(db_path=db_path)
