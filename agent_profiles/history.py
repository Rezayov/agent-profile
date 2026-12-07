"""Project history and visibility rules shared by the dashboard and CLI."""

import bisect
import math
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Session:
    id: str
    title: str
    created: float = 0
    updated: float = 0
    location: str = ""


@dataclass(frozen=True)
class HistoryEntry:
    agent: str
    owner: str
    id: str
    title: str
    public: bool
    updated: float
    location: str

    @property
    def tag(self):
        return "public" if self.public else f"private+{self.owner}"


def project_root(directory=None):
    directory = Path(directory or Path.cwd()).expanduser().resolve()
    try:
        output = subprocess.run(["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
                                capture_output=True, timeout=1, check=True).stdout
        return Path(output.decode(errors="surrogateescape").rstrip("\n")).resolve()
    except (OSError, subprocess.SubprocessError):
        return directory


def timestamp(value):
    try:
        if isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                date = datetime.fromisoformat(value.replace("Z", "+00:00"))
                value = date.replace(tzinfo=date.tzinfo or timezone.utc).timestamp()
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            return 0
        return max(0, value / 1000 if value >= 1e11 else value)
    except (ValueError, OverflowError, OSError):
        return 0


def clean_text(value, limit):
    if not isinstance(value, str):
        return ""
    printable = "".join(char if char.isprintable() else " " for char in value)
    return " ".join(printable.split())[:limit]


SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+\-]{0,255}\Z")


class ProjectHistory:
    def __init__(self, store, project=None):
        self.store = store
        self.project = project_root(project)

    @staticmethod
    def setup(db):
        db.execute("""
            CREATE TABLE IF NOT EXISTS history_policy (
                project TEXT NOT NULL,
                changed REAL NOT NULL,
                public INTEGER NOT NULL CHECK (public IN (0, 1)),
                PRIMARY KEY (project, changed)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS history_sessions (
                project TEXT NOT NULL,
                agent TEXT NOT NULL,
                owner TEXT NOT NULL,
                session TEXT NOT NULL,
                title TEXT NOT NULL,
                public INTEGER NOT NULL CHECK (public IN (0, 1)),
                updated REAL NOT NULL,
                location TEXT NOT NULL,
                manual INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (project, agent, owner, session)
            )
        """)

    def sharing(self, enabled=None):
        with self.store.transaction(write=enabled is not None) as db:
            row = db.execute("""
                SELECT public FROM history_policy WHERE project = ? ORDER BY changed DESC LIMIT 1
            """, (str(self.project),)).fetchone()
            current = bool(row and row[0])
            if enabled is not None and enabled != current:
                db.execute("INSERT INTO history_policy VALUES (?, ?, ?)",
                           (str(self.project), time.time(), enabled))
                return enabled
        return current

    def sync(self):
        from .history_sources import discover_sessions

        profiles, _ = self.store.snapshot()
        sessions = [(agent, profile.id, session)
                    for agent, group in profiles.items() for profile in group if not profile.linked
                    for session in discover_sessions(agent, self.store.home(profile) if profile.isolated else None,
                                                     self.project)]
        if not sessions:
            return
        with self.store.transaction(write=True) as db:
            owners = set(db.execute("SELECT agent, id FROM profiles"))
            policy = self._policy(db)
            for agent, owner, session in sessions:
                if owner == "system" or (agent, owner) in owners:
                    self._record(db, policy, agent, owner, session)

    def entries(self, agent, name=None, *, owner=None):
        with self.store.transaction() as db:
            if owner is None:
                owner = self.store._find(db, agent, name).id
            rows = db.execute("""
                SELECT agent, owner, session, title, public, updated, location
                FROM history_sessions WHERE project = ? AND (public = 1 OR (agent = ? AND owner = ?))
                ORDER BY updated DESC, agent, owner, session
            """, (str(self.project), agent, owner))
            return [HistoryEntry(a, p, s, t, bool(v), when, loc) for a, p, s, t, v, when, loc in rows]

    def add(self, agent, name, session_id, title, url=""):
        from .core import ProfileError

        if not SESSION_ID.fullmatch(session_id):
            raise ProfileError("Enter a session ID using letters, digits, or . _ : @ + - (up to 256 characters).")
        if url:
            parts = urlsplit(url)
            if parts.scheme != "https" or not parts.hostname or parts.username is not None or not url.isprintable():
                raise ProfileError("Enter an HTTPS conversation link or leave it blank.")
        with self.store.transaction(write=True) as db:
            profile = self.store._find(db, agent, name)
            now = time.time()
            self._record(db, self._policy(db), agent, profile.id,
                         Session(session_id, title, now, now, url), manual=True)

    def tag(self, agent, name, session_id, public, *, owner=None):
        from .core import ProfileError

        with self.store.transaction(write=True) as db:
            profile = self.store._find(db, agent, name)
            if owner is not None and profile.id != owner:
                raise ProfileError("The session's owning profile has changed. Reopen History Manager.")
            result = db.execute("""
                UPDATE history_sessions SET public = ?
                WHERE project = ? AND agent = ? AND owner = ? AND session = ?
            """, (public, str(self.project), agent, profile.id, session_id))
            if not result.rowcount:
                raise ProfileError(f"No session {session_id!r} belongs to {profile.name!r} in this project.")

    def _policy(self, db):
        rows = list(db.execute("SELECT changed, public FROM history_policy WHERE project = ? ORDER BY changed",
                               (str(self.project),)))
        return tuple(zip(*rows)) if rows else ((), ())

    def _record(self, db, policy, agent, owner, session, *, manual=False):
        if not isinstance(session.id, str) or not SESSION_ID.fullmatch(session.id):
            return
        changes, values = policy
        position = bisect.bisect_right(changes, session.created) - 1
        public = position >= 0 and bool(values[position]) and session.created <= time.time()
        title = clean_text(session.title, 240)
        db.execute("""
            INSERT INTO history_sessions (project, agent, owner, session, title, public, updated, location, manual)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (project, agent, owner, session) DO UPDATE SET
                title = COALESCE(NULLIF(excluded.title, ''), history_sessions.title),
                updated = MAX(history_sessions.updated, excluded.updated),
                location = COALESCE(NULLIF(excluded.location, ''), history_sessions.location),
                manual = MAX(history_sessions.manual, excluded.manual)
            WHERE excluded.manual = 1 OR history_sessions.manual = 0
        """, (str(self.project), agent, owner, session.id, title, public,
              max(session.updated, session.created), session.location, manual))
