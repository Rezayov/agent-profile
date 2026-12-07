"""Read session metadata from known native stores without changing them."""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .history import SESSION_ID, Session, timestamp

try:
    from compression import zstd
except ImportError:
    zstd = None


MAX_RECORD = 8 * 1024 * 1024


def as_object(value):
    return value if isinstance(value, dict) else {}


def json_object(path):
    try:
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= MAX_RECORD:
            with path.open(encoding="utf-8") as source:
                return as_object(json.load(source))
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def json_lines(path, count):
    try:
        if path.is_file() and not path.is_symlink():
            with path.open(encoding="utf-8") as source:
                for _ in range(count):
                    line = source.readline(MAX_RECORD + 1)
                    if not line or len(line) > MAX_RECORD:
                        break
                    try:
                        yield as_object(json.loads(line))
                    except (ValueError, RecursionError):
                        continue
    except (OSError, UnicodeError):
        pass


def native_home(home, setting, default):
    if home is None and (value := os.environ.get(setting)):
        return Path(value).expanduser().absolute()
    return (home or Path.home()) / default


def data_home(home):
    return home / "data" if home is not None else native_home(None, "XDG_DATA_HOME", ".local/share")


def belongs(path, project):
    if not isinstance(path, str) or not path or "\0" in path:
        return False
    try:
        if path.startswith("file:"):
            url = urlsplit(path)
            if url.netloc not in ("", "localhost"):
                return False
            path = unquote(url.path)
        folder = Path(path)
        return folder.is_absolute() and folder.resolve().is_relative_to(project)
    except (OSError, RuntimeError, ValueError):
        return False


def birth(path):
    try:
        return getattr(path.stat(), "st_birthtime", 0)
    except OSError:
        return 0


def database(path, queries):
    if not path.is_file() or path.is_symlink():
        return []
    for options in ("?mode=ro", "?mode=ro&immutable=1"):
        try:
            with closing(sqlite3.connect(path.as_uri() + options, uri=True, timeout=0.2)) as db:
                for query in queries:
                    try:
                        return db.execute(query).fetchall()
                    except sqlite3.OperationalError as exc:
                        if not str(exc).startswith(("no such table", "no such column")):
                            raise
                return []
        except sqlite3.Error:
            continue
    return []


def db_sessions(path, queries, project):
    for session, cwd, title, created, updated in database(path, queries):
        if belongs(cwd, project):
            yield Session(session, title, timestamp(created), timestamp(updated), str(path))


def codex(home, project, *, desktop=False):
    root = home or native_home(None, "CODEX_HOME", ".codex")
    indexed = {}

    def version(path):
        return int(path.stem[6:]) if path.stem[6:].isdigit() else -1

    def desktop_origin(origin):
        return isinstance(origin, str) and origin.lower().startswith("codex") and "desktop" in origin.lower()

    for db in sorted(root.glob("state_*.sqlite"), key=version, reverse=True):
        rows = database(db, ("SELECT id, cwd, COALESCE(NULLIF(name, ''), title),"
                             " COALESCE(created_at_ms / 1000.0, created_at),"
                             " COALESCE(updated_at_ms / 1000.0, updated_at), rollout_path, originator FROM threads",
                             "SELECT id, cwd, title, created_at, updated_at, rollout_path, originator FROM threads",
                             "SELECT id, cwd, title, created_at, updated_at, rollout_path, NULL FROM threads"))
        for session, cwd, title, created, updated, rollout, origin in rows:
            if not belongs(cwd, project) or not belongs(rollout, root.resolve()):
                continue
            if home is None and not origin:
                header = next(json_lines(Path(rollout), 1), {})
                origin = as_object(header.get("payload")).get("originator")
            if home is None and desktop != desktop_origin(origin):
                continue
            indexed.setdefault(session, Session(session, title, timestamp(created), timestamp(updated), rollout))
        if rows:
            break
    yield from indexed.values()
    for pattern in ("sessions/*/*/*/rollout-*.jsonl", "archived_sessions/rollout-*.jsonl"):
        for path in root.glob(pattern):
            header = next(json_lines(path, 1), {})
            if header.get("type") != "session_meta":
                continue
            meta = as_object(header.get("payload"))
            if home is None and desktop != desktop_origin(meta.get("originator")):
                continue
            session = meta.get("id") or meta.get("session_id")
            if isinstance(session, str) and session not in indexed and belongs(meta.get("cwd"), project):
                yield Session(session, "", timestamp(meta.get("timestamp") or header.get("timestamp")),
                              location=str(path))


def chatgpt(home, project):
    if home is None:
        yield from codex(None, project, desktop=True)


def claude(home, project):
    root = native_home(home, "CLAUDE_CONFIG_DIR", ".claude")
    for path in (root / "projects").glob("*/*.jsonl"):
        for row in json_lines(path, 40):
            if row.get("sessionId") == path.stem and belongs(row.get("cwd"), project):
                title = row.get("customTitle") or row.get("slug")
                yield Session(path.stem, title, timestamp(row.get("timestamp")), location=str(path))
                break


def qwen(home, project):
    root = native_home(home, "QWEN_CODE_HOME", ".qwen")
    for path in (root / "projects").glob("*/chats/*.jsonl"):
        for row in json_lines(path, 24):
            if belongs(row.get("cwd"), project):
                yield Session(row.get("sessionId") or path.stem, "", timestamp(row.get("timestamp")), location=str(path))
                break


def pi(home, project):
    root = native_home(home, "PI_CODING_AGENT_DIR", ".pi/agent")
    for path in (root / "sessions").glob("*/*.jsonl"):
        row = next(json_lines(path, 1), {})
        if row.get("type") == "session" and belongs(row.get("cwd"), project):
            yield Session(row.get("id"), "", timestamp(row.get("timestamp")), location=str(path))


def gemini(home, project):
    root = native_home(home, "GEMINI_CLI_HOME", ".") / ".gemini"
    registry = as_object(json_object(root / "projects.json").get("projects"))
    buckets = {value for cwd, value in registry.items()
               if isinstance(value, str) and value not in ("", ".", "..") and Path(value).name == value and belongs(cwd, project)}
    buckets.add(hashlib.sha256(os.fsencode(project)).hexdigest())
    for bucket in buckets:
        for path in (root / "tmp" / bucket / "chats").glob("session-*.json*"):
            row = (next(json_lines(path, 1), {}) if path.suffix == ".jsonl" else json_object(path))
            yield Session(row.get("sessionId"), row.get("summary"), timestamp(row.get("startTime")),
                          timestamp(row.get("lastUpdated")), str(path))


def kimi(home, project):
    root = native_home(home, "KIMI_CODE_HOME", ".kimi-code") / "sessions"
    for path in root.glob("*/*/state.json"):
        row = json_object(path)
        if belongs(row.get("workDir"), project):
            yield Session(path.parent.name, row.get("title"), timestamp(row.get("createdAt")),
                          timestamp(row.get("updatedAt")), str(path.parent))
    legacy = native_home(home, "KIMI_SHARE_DIR", ".kimi") / "sessions"
    bucket = hashlib.md5(os.fsencode(project), usedforsecurity=False).hexdigest()
    for path in (legacy / bucket).glob("*/context.jsonl"):
        yield Session(path.parent.name, "", birth(path), location=str(path))


def opencode(home, project):
    root = data_home(home) / "opencode"
    setting = os.environ.get("OPENCODE_DB") if home is None else None
    path = Path(setting).expanduser() if setting else root / "opencode.db"
    if not path.is_absolute():
        path = root / path
    yield from db_sessions(path, (
        "SELECT id, directory, title, time_created, time_updated FROM session_v2",
        "SELECT id, directory, title, time_created, time_updated FROM session",
    ), project)


def goose(home, project):
    custom = os.environ.get("GOOSE_PATH_ROOT") if home is None else None
    root = Path(custom).expanduser().absolute() / "data" if custom else data_home(home) / "goose"
    yield from db_sessions(root / "sessions/sessions.db", (
        "SELECT id, working_dir, name, created_at, updated_at FROM sessions",
        "SELECT id, working_dir, description, created_at, updated_at FROM sessions",
    ), project)


def gravity(root, project):
    db = root / "conversation_summaries.db"
    query = "SELECT conversation_id, workspace_uris, title, last_modified_time FROM conversation_summaries WHERE step_count > 0"
    for session, workspaces, title, updated in database(db, (query,)):
        try:
            folders = json.loads(workspaces)
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
            continue
        if isinstance(folders, list) and any(belongs(folder, project) for folder in folders):
            files = [root / directory / (session + extension) for directory in ("conversations", "implicit")
                     for extension in (".db", ".pb")]
            source = next((path for path in files if path.is_file()), db)
            created = birth(source) if source != db else 0
            yield Session(session, title, created, timestamp(updated), str(source))


def antigravity(home, project):
    yield from gravity((home or Path.home()) / ".gemini/antigravity-cli", project)


def antigravity_desktop(home, project):
    yield from gravity((home or Path.home()) / ".gemini/antigravity", project)
    yield from editor(home, project, "Antigravity")


def zcode(home, project):
    root = native_home(home, "ZCODE_HOME", ".zcode")
    yield from db_sessions(root / "v2/tasks-index.sqlite", (
        "SELECT task_id, workspace_path, title, created_at, updated_at FROM tasks WHERE COALESCE(deleted, 0) = 0",
        "SELECT task_id, workspace_path, title, created_at, updated_at FROM tasks",
    ), project)


def compressed_header(path):
    if zstd is not None:
        try:
            with zstd.open(path, "rt", encoding="utf-8") as source:
                return as_object(json.loads(source.readline(MAX_RECORD + 1)))
        except (OSError, ValueError, EOFError, RecursionError, zstd.ZstdError):
            return {}
    binary = shutil.which("zstd")
    if binary:
        try:
            with subprocess.Popen([binary, "-dc", "--", str(path)], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as process:
                try:
                    line = process.stdout.readline(MAX_RECORD + 1)
                finally:
                    process.kill()
                return as_object(json.loads(line))
        except (OSError, ValueError, RecursionError):
            pass
    return {}


def deepseek(home, project):
    root = native_home(home, "DSH_HOME", ".dsh")
    for path in (root / "sessions").glob("*/*/session*.jsonl*"):
        if path.is_symlink():
            continue
        row = compressed_header(path) if path.suffix == ".zstd" else next(json_lines(path, 1), {})
        if belongs(row.get("cwd"), project):
            yield Session(row.get("id") or path.parent.name, row.get("title"), timestamp(row.get("createdAt")),
                          location=str(path))


def editor(home, project, name):
    if home is not None:
        config = home / "editor"
    elif sys.platform == "darwin":
        config = Path.home() / "Library/Application Support" / name
    else:
        config = native_home(None, "XDG_CONFIG_HOME", ".config") / name
    for folder in (config / "User/workspaceStorage").glob("*"):
        workspace = json_object(folder / "workspace.json")
        if not belongs(workspace.get("folder") or workspace.get("workspace"), project):
            continue
        for path in (folder / "chatSessions").glob("*.json*"):
            row = next(json_lines(path, 1), {}) if path.suffix == ".jsonl" else json_object(path)
            row = as_object(row.get("v")) if path.suffix == ".jsonl" else row
            if row:
                yield Session(row.get("sessionId") or path.stem, row.get("customTitle"), timestamp(row.get("creationDate")),
                              timestamp(row.get("lastMessageDate")), str(path))


SOURCES = {
    "antigravity": antigravity,
    "antigravity-desktop": antigravity_desktop,
    "chatgpt": chatgpt,
    "claude": claude,
    "codex": codex,
    "cursor": lambda home, project: editor(home, project, "Cursor"),
    "deepseek": deepseek,
    "gemini": gemini,
    "goose": goose,
    "kimi": kimi,
    "opencode": opencode,
    "pi": pi,
    "qwen": qwen,
    "vscode": lambda home, project: editor(home, project, "Code"),
    "windsurf": lambda home, project: editor(home, project, "Windsurf"),
    "zcode": zcode,
}


def discover_sessions(agent, home, project):
    source = SOURCES.get(agent)
    if source and (home is None or home.is_dir() and not home.is_symlink()):
        yield from source(home, project)
