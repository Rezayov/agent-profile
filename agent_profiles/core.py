"""Profile persistence and native agent launch environments."""

import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional

from .desktop import BROWSERS, DESKTOPS, installed_bundles, installed_desktops, launch_spec
from .history import ProjectHistory

@dataclass(frozen=True)
class Agent:
    title: str
    binary: str
    auth: tuple[str, ...]
    hint: str


AGENTS = {
    "antigravity": Agent("Antigravity", "agy", (), "Sign in with Google inside agy."),
    "codex": Agent("Codex", "codex", ("login",), "Sign in with your ChatGPT account."),
    "opencode": Agent("OpenCode", "opencode", ("auth", "login"), "Connect providers in OpenCode."),
    "claude": Agent("Claude Code", "claude", ("auth", "login"), "Sign in with your Claude account."),
    "kimi": Agent("Kimi", "kimi", ("login",), "Sign in with your Kimi account."),
    "qwen": Agent("Qwen", "qwen", (), "Use /auth inside Qwen Code."),
    "pi": Agent("Pi", "pi", (), "Use /login inside Pi."),
    "goose": Agent("Goose", "goose", ("configure",), "Configure a provider in Goose."),
    "gemini": Agent("Gemini", "gemini", (), "Use /auth inside Gemini CLI."),
}
AGENTS.update({key: Agent(app.title, "", (), app.hint) for key, app in DESKTOPS.items()})
SYSTEM = "system"
NATIVE_PREFIX = "native:"
LOCAL_LINKS = Path(__file__).resolve().parents[1] / ".agent-profile-links.json"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._@+\-]{0,47}\Z")
MODEL_LIMIT = 160
MODEL_ID = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.:@+%-]+)+\Z")
# Keep the terminal, tool search path, and trust settings. Managed harnesses
# that use this list get credentials from their profile.
ISOLATED_ENV = {
    "PATH", "SHELL", "USER", "LOGNAME", "LANG", "LANGUAGE", "TZ", "TERM",
    "COLORTERM", "TERM_PROGRAM", "TERM_PROGRAM_VERSION", "TERMINFO", "TERMINFO_DIRS",
    "NO_COLOR", "FORCE_COLOR", "SSH_TTY", "SSH_CONNECTION", "SSH_CLIENT", "TMUX", "STY",
    "DISPLAY", "WAYLAND_DISPLAY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
}


def installed_agents():
    commands = {agent: path for agent, spec in AGENTS.items() if spec.binary and (path := shutil.which(spec.binary))}
    return {**commands, **installed_desktops(installed_bundles())}


class ProfileError(Exception):
    pass


@dataclass(frozen=True)
class Profile:
    id: str
    name: str
    model: Optional[str] = None

    @property
    def system(self):
        return self.id == SYSTEM

    @property
    def linked(self):
        return self.id.startswith(NATIVE_PREFIX)

    @property
    def isolated(self):
        return not (self.system or self.linked)


SYSTEM_PROFILE = Profile(SYSTEM, "System")


def clean_name(value):
    name = value.strip()
    if not NAME.fullmatch(name):
        raise ProfileError("Use 1–48 letters, digits, spaces, or . _ @ + - and start with a letter or digit.")
    if name.lower() == SYSTEM:
        raise ProfileError("System is reserved for the agent’s original setup.")
    return name


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if path.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ProfileError(f"Expected a private directory owned by you (mode 700) at {path}")


def atomic_json(path, value):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".profile-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(value, out, indent=2)
            out.write("\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class Store:
    def __init__(self, *, preview=None):
        override = os.environ.get("AGENT_PROFILE_HOME")
        data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
        self.root = Path(override).expanduser() if override else data / "agent-profile"
        self.root = self.root.absolute()
        self.homes = self.root / "profiles"
        self.db = self.root / "profiles.sqlite3"
        self.preview = preview
        if preview is None:
            private_directory(self.root)
            private_directory(self.homes)
        elif self.db.is_file():
            with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as source:
                source.backup(preview)
        with self.transaction(write=True) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS profiles (
                    id TEXT PRIMARY KEY,
                    agent TEXT NOT NULL,
                    name TEXT NOT NULL COLLATE NOCASE,
                    UNIQUE (agent, name)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS active (
                    agent TEXT PRIMARY KEY,
                    profile TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opencode_models (
                    profile TEXT PRIMARY KEY REFERENCES profiles(id) ON DELETE CASCADE,
                    model TEXT NOT NULL
                )
            """)
            ProjectHistory.setup(db)
            self._register_local_links(db)

    def _register_local_links(self, db):
        try:
            registration = json.loads(LOCAL_LINKS.read_text(encoding="utf-8"))
        except (FileNotFoundError, NotADirectoryError):
            return
        if not isinstance(registration, dict) or not isinstance(registration.get("profiles"), dict):
            raise ProfileError("Invalid local profile registration.")
        if registration.get("store") != str(self.root):
            return
        db.execute("CREATE TABLE IF NOT EXISTS registered_links (agent TEXT PRIMARY KEY)")
        for agent, label in registration["profiles"].items():
            if agent not in AGENTS or not isinstance(label, str):
                raise ProfileError(f"Invalid linked profile for {agent!r}.")
            added = db.execute("INSERT OR IGNORE INTO registered_links VALUES (?)", (agent,))
            if not added.rowcount:
                continue
            names = {name.lower() for (name,) in db.execute("SELECT name FROM profiles WHERE agent = ?", (agent,))}
            label = clean_name(label)
            candidate, suffix = label, 2
            while candidate.lower() in names:
                ending = f" - {suffix}"
                candidate = label[:48 - len(ending)].rstrip() + ending
                suffix += 1
            profile_id = NATIVE_PREFIX + agent
            db.execute("INSERT INTO profiles VALUES (?, ?, ?)", (profile_id, agent, candidate))
            db.execute("INSERT OR IGNORE INTO active VALUES (?, ?)", (agent, profile_id))

    @contextmanager
    def transaction(self, *, write=False):
        db = self.preview if self.preview is not None else sqlite3.connect(self.db, isolation_level=None)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            if self.preview is None:
                db.close()

    def snapshot(self):
        with self.transaction() as db:
            profiles = {agent: [SYSTEM_PROFILE] for agent in AGENTS}
            active = dict.fromkeys(AGENTS, SYSTEM)
            rows = db.execute("""
                SELECT p.agent, p.id, p.name, m.model FROM profiles p
                LEFT JOIN opencode_models m ON m.profile = p.id ORDER BY p.name
            """)
            for agent, profile_id, name, model in rows:
                profiles[agent].append(Profile(profile_id, name, model))
            active.update(db.execute("SELECT agent, profile FROM active"))
        return profiles, active

    def _find(self, db, agent, name):
        if name is None:
            row = db.execute("""
                SELECT p.id, p.name, m.model FROM profiles p
                JOIN active a ON a.profile = p.id
                LEFT JOIN opencode_models m ON m.profile = p.id WHERE a.agent = ?
            """, (agent,)).fetchone()
            return Profile(*row) if row else SYSTEM_PROFILE
        if name.lower() == SYSTEM:
            return SYSTEM_PROFILE
        row = db.execute("""
            SELECT p.id, p.name, m.model FROM profiles p LEFT JOIN opencode_models m ON m.profile = p.id
            WHERE p.agent = ? AND p.name = ?
        """, (agent, name)).fetchone()
        if row is None:
            raise ProfileError(f"No {AGENTS[agent].title} profile named {name!r}.")
        return Profile(*row)

    def add(self, agent, name):
        if agent in DESKTOPS and not DESKTOPS[agent].managed:
            raise ProfileError(f"Add and switch accounts inside {AGENTS[agent].title}.")
        profile = Profile(uuid.uuid4().hex, clean_name(name))
        with self.transaction(write=True) as db:
            try:
                db.execute("INSERT INTO profiles VALUES (?, ?, ?)", (profile.id, agent, profile.name))
            except sqlite3.IntegrityError:
                raise ProfileError(f"A profile named {profile.name!r} already exists.") from None
        return profile

    def use(self, agent, name):
        with self.transaction(write=True) as db:
            profile = self._find(db, agent, name)
            if profile.system:
                db.execute("DELETE FROM active WHERE agent = ?", (agent,))
            else:
                db.execute("INSERT OR REPLACE INTO active VALUES (?, ?)", (agent, profile.id))
        return profile

    def rename(self, agent, name, new_name):
        new_name = clean_name(new_name)
        with self.transaction(write=True) as db:
            profile = self._find(db, agent, name)
            if profile.system:
                raise ProfileError("The System profile has a fixed name.")
            try:
                db.execute("UPDATE profiles SET name = ? WHERE id = ?", (new_name, profile.id))
            except sqlite3.IntegrityError:
                raise ProfileError(f"A profile named {new_name!r} already exists.") from None
        return replace(profile, name=new_name)

    def set_opencode_model(self, name, model):
        if model is not None and (len(model) > MODEL_LIMIT or not MODEL_ID.fullmatch(model)):
            raise ProfileError("Enter a model ID in provider/model format.")
        with self.transaction(write=True) as db:
            profile = self._find(db, "opencode", name)
            if not profile.isolated:
                raise ProfileError("Choose a managed OpenCode profile to set its own model.")
            if model is None:
                db.execute("DELETE FROM opencode_models WHERE profile = ?", (profile.id,))
            else:
                db.execute("INSERT OR REPLACE INTO opencode_models VALUES (?, ?)", (profile.id, model))
        return replace(profile, model=model)

    def get(self, agent, name):
        with self.transaction() as db:
            return self._find(db, agent, name)

    def home(self, profile):
        return self.homes / profile.id

    def remove(self, agent, name):
        with self.transaction(write=True) as db:
            profile = self._find(db, agent, name)
            if profile.system:
                raise ProfileError("The System profile belongs to the original agent setup.")
            home = self.home(profile)
            if profile.isolated and (home.exists() or home.is_symlink()):
                with profile_lock(home, exclusive=True, name=profile.name):
                    shutil.rmtree(home)
            db.execute("DELETE FROM history_sessions WHERE agent = ? AND owner = ? AND public = 0",
                       (agent, profile.id))
            db.execute("DELETE FROM profiles WHERE id = ?", (profile.id,))
        return profile

    def detail(self, agent, profile):
        desktop = DESKTOPS.get(agent)
        if desktop:
            if profile.isolated:
                if desktop.mode == "web":
                    return "Opens a dedicated browser profile. Sign in there to save this account."
                return "Opens the desktop app with its own local data. Sign in inside the app."
            return "Opens the installed macOS app with its current settings and sign-in."
        if profile.linked:
            return "Uses the same sign-in and history as System."
        if profile.system:
            return "Uses the CLI's existing accounts, history, and settings."
        return f"Keeps its own local settings and sign-in. {AGENTS[agent].hint}"

    def run(self, agent, name=None, args=(), *, login=False):
        if agent in DESKTOPS:
            if args:
                raise ProfileError("Desktop profiles accept a profile name only.")
            return self.run_desktop(agent, name)
        executable = shutil.which(AGENTS[agent].binary)
        if not executable:
            raise ProfileError(f"{AGENTS[agent].binary} was not found on PATH.")
        native_args = AGENTS[agent].auth + tuple(args) if login else tuple(args)
        if login and not AGENTS[agent].auth and args:
            raise ProfileError(f"{AGENTS[agent].title} signs in inside its CLI. Use run to pass agent arguments.")
        with self._launch_profile(agent, name) as (profile, _):
            env = os.environ.copy()
            if profile.isolated:
                env, native_args = launch_settings(agent, self.home(profile), env, native_args, model=profile.model)
            env["AGENT_PROFILE_NAME"] = profile.name
            env["AGENT_PROFILE_AGENT"] = agent
            return subprocess.call([executable, *native_args], env=env, umask=0o077 if profile.isolated else -1)

    def run_desktop(self, agent, name):
        app = DESKTOPS[agent]
        bundles = installed_bundles()
        bundle = installed_desktops(bundles).get(agent)
        with self._launch_profile(agent, name) as (profile, lock):
            if not profile.isolated:
                if not bundle:
                    raise ProfileError(f"{app.title} desktop app was not found on this Mac.")
                return subprocess.call(["/usr/bin/open", "-a", bundle])

            browser = next((bundles[key] for key in BROWSERS if key in bundles), None)
            if app.mode == "web" and not browser:
                raise ProfileError("Managed browser profiles require Chrome, Brave, Edge, or Chromium.")
            if app.mode != "web" and not bundle:
                raise ProfileError(f"{app.title} desktop app was not found on this Mac.")
            binary, args, overrides = launch_spec(app, bundle, browser, self.home(profile))
            if not binary:
                raise ProfileError(f"Could not find the executable for {app.title}.")
            env = {key: value for key, value in os.environ.items() if key in ISOLATED_ENV or key.startswith("LC_")}
            env.update(overrides)
            if "HOME" not in env:
                env["HOME"] = str(Path.home())
            # The detached shell holds the profile lock until the GUI process
            # exits, so another manager instance cannot remove an open profile.
            process = subprocess.Popen(["/bin/sh", "-c", '"$@"; exit "$?"', "agent-profile", binary, *args],
                                       env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, start_new_session=True, pass_fds=(lock,), umask=0o077)
            try:
                return process.wait(timeout=0.6)
            except subprocess.TimeoutExpired:
                return 0

    @contextmanager
    def _launch_profile(self, agent, name):
        # Acquire the filesystem lock before releasing the DB transaction so removal
        # cannot race with a launch that has already resolved the profile.
        lock = None
        try:
            with self.transaction(write=True) as db:
                profile = self._find(db, agent, name)
                if profile.isolated:
                    private_directory(self.home(profile))
                    lock = open_profile_lock(self.home(profile), exclusive=False, name=profile.name)
            yield profile, lock
        finally:
            if lock is not None:
                os.close(lock)


def open_profile_lock(path, *, exclusive, name):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise ProfileError(f"Close running sessions for {name!r} before removing it.") from None
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def profile_lock(path, *, exclusive, name):
    fd = open_profile_lock(path, exclusive=exclusive, name=name)
    try:
        yield
    finally:
        os.close(fd)


def launch_settings(agent, home, env, args, *, model=None):
    if agent == "codex":
        for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
            env.pop(key, None)
        env["CODEX_HOME"] = str(home)
        return env, ('-c', 'cli_auth_credentials_store="file"', *args)

    if agent != "antigravity":
        env = {key: value for key, value in env.items() if key in ISOLATED_ENV or key.startswith("LC_")}

    if agent == "opencode":
        for arg in args:
            if arg == "--":
                break
            if arg == "--server" or arg.startswith("--server="):
                raise ProfileError("Managed OpenCode profiles use their own local server. Choose System for --server.")
        temp = home / "tmp"
        private_directory(temp)
        env.update(HOME=str(home), TMPDIR=str(temp), XDG_RUNTIME_DIR=str(temp))
        if model is not None:
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps({"model": model})
        setup_opencode(home)

    if agent in {"claude", "kimi", "qwen", "pi", "goose", "gemini"}:
        env["HOME"] = str(home)
        if agent == "claude":
            env["CLAUDE_CONFIG_DIR"] = str(home / ".claude")
        elif agent == "kimi":
            env["KIMI_CODE_HOME"] = str(home / ".kimi-code")
            env["KIMI_SHARE_DIR"] = str(home / ".kimi")
        elif agent == "pi":
            env["PI_CODING_AGENT_DIR"] = str(home / ".pi" / "agent")
        elif agent == "goose":
            env["GOOSE_DISABLE_KEYRING"] = "1"
        elif agent == "gemini":
            env["GEMINI_CLI_HOME"] = str(home)

    for folder in ("config", "data", "cache", "state"):
        env[f"XDG_{folder.upper()}_HOME"] = str(home / folder)
    if agent == "antigravity":
        if (home / "Library").exists() or (home / "Library").is_symlink():
            raise ProfileError(f"Remove the Library entry in {home} before launching this Antigravity profile.")
        env["HOME"] = str(home)
        for key in ("GEMINI_API_KEY", "AGY_ADC_AUTH", "GOOGLE_APPLICATION_CREDENTIALS"):
            env.pop(key, None)
        if sys.platform.startswith("linux"):
            # Keep the desktop's shared Secret Service out of managed agy homes.
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={home / '.unavailable-keyring'}"
    return env, args


def setup_opencode(home):
    # OpenCode 2.x stores the service toggle separately from cli.json. Set the
    # profile's equivalent of `opencode service set disabled true` before launch.
    directory = home / "config" / "opencode"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings = directory / "service.json"
    try:
        current = json.loads(settings.read_text(encoding="utf-8"))
    except FileNotFoundError:
        current = {}
    if not isinstance(current, dict):
        raise ProfileError(f"Expected a JSON object in {settings}")
    if current.get("disabled") is not True:
        atomic_json(settings, {**current, "disabled": True})
