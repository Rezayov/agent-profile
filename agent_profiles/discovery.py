"""Read non-secret sign-in metadata from local harnesses."""

import base64
import json
import os
import re
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class Account:
    label: str
    state: str
    name: Optional[str] = None
    email: Optional[str] = None
    provider: Optional[str] = None
    organization: Optional[str] = None
    plan: Optional[str] = None
    method: Optional[str] = None
    updated: Optional[str] = None
    expires: Optional[str] = None
    source: Optional[str] = None

    def details(self):
        return tuple((key, value) for key, value in (
            ("Name", self.name), ("Email", self.email), ("Provider", self.provider),
            ("Organization", self.organization), ("Plan", self.plan), ("Status", self.state),
            ("Sign-in method", self.method), ("Last updated", self.updated),
            ("Credential expiry", self.expires), ("Source", self.source),
        ) if value is not None)


EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._@+\-]{0,47}")
SECRET_PREFIX = re.compile(r"^(sk[-_]|gh[pousr]_|github_pat_|eyJ|AIza|xox[baprs]-)", re.I)
AUTH_METHODS = {
    "oauth": "OAuth", "oauth_token": "OAuth token", "claude.ai": "Claude sign-in",
    "api": "API key", "api_key": "API key", "apikey": "API key", "api-key": "API key", "key": "API key",
    "api_key_helper": "API key helper", "command": "Provider command", "third_party": "Third-party provider",
    "environment": "Environment", "adc": "Application Default Credentials",
}


def email_address(value):
    if isinstance(value, str) and len(value) <= 254 and EMAIL.fullmatch(value):
        return value
    return None


def display_text(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > 100 or not all(char.isprintable() for char in value):
        return None
    if any(SECRET_PREFIX.match(word) for word in value.split()):
        return None
    if " " not in value and len(value) >= 24 and value.isascii() and value.isalnum():
        return None
    return value


def method_name(value):
    if isinstance(value, str):
        return AUTH_METHODS.get(value.lower())
    return None


def timestamp(value):
    try:
        if type(value) in (float, int):
            stamp = datetime.fromtimestamp(value / 1000 if value > 100_000_000_000 else value, timezone.utc)
        elif isinstance(value, str):
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                return None
        else:
            return None
        if stamp.year >= 2000:
            return stamp.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        pass
    return None


def jwt_claims(token):
    # These are cached display claims, not validation of the signed token.
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return claims if isinstance(claims, dict) else {}
    except (AttributeError, IndexError, ValueError):
        return {}


def label(value, fallback):
    if not isinstance(value, str):
        return fallback
    value = value.strip()
    if email_address(value):
        return value
    if LABEL.fullmatch(value) and not SECRET_PREFIX.match(value):
        if len(value) <= 24 or " " in value:
            return value
    return fallback


def json_object(path):
    try:
        with path.open("rb") as source:
            raw = source.read(2_000_001)
        value = json.loads(raw) if len(raw) <= 2_000_000 else None
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def configured_path(key, default, env):
    return Path(env.get(key) or default).expanduser().absolute()


def status(executable, args):
    if not executable:
        return None
    try:
        return subprocess.run([executable, *args], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, errors="replace", timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None


def codex(home, env, executable):
    config = configured_path("CODEX_HOME", home / ".codex", env)
    auth = json_object(config / "auth.json")
    tokens = auth.get("tokens")
    if isinstance(tokens, dict) and (tokens.get("access_token") or tokens.get("refresh_token")):
        claims = jwt_claims(tokens.get("id_token"))
        access = jwt_claims(tokens.get("access_token"))
        profile = access.get("https://api.openai.com/profile")
        profile = profile if isinstance(profile, dict) else {}
        authorization = claims.get("https://api.openai.com/auth") or access.get("https://api.openai.com/auth")
        authorization = authorization if isinstance(authorization, dict) else {}
        email = email_address(claims.get("email")) or email_address(profile.get("email"))
        name = display_text(claims.get("name")) or display_text(profile.get("name"))
        return [Account(email or "ChatGPT", "Saved sign-in", name=name, email=email, provider="OpenAI",
                        plan=display_text(authorization.get("chatgpt_plan_type")), method="ChatGPT sign-in",
                        updated=timestamp(auth.get("last_refresh")), expires=timestamp(access.get("exp")),
                        source="Local Codex account")]
    if auth.get("OPENAI_API_KEY"):
        return [Account("OpenAI API key", "Saved credential", provider="OpenAI", method="API key", source="Local Codex account")]
    result = status(executable, ("login", "status"))
    if result and result.returncode == 0:
        kind = "ChatGPT" if "chatgpt" in result.stdout.lower() else "Codex"
        return [Account(kind, "Signed in", provider="OpenAI",
                        method="ChatGPT sign-in" if kind == "ChatGPT" else None, source="Codex login status")]
    return []


def claude(home, env, executable):
    root = configured_path("CLAUDE_CONFIG_DIR", home, env)
    cached = json_object(root / ".claude.json").get("oauthAccount")
    cached = cached if isinstance(cached, dict) else {}
    cached_email = email_address(cached.get("emailAddress"))
    result = status(executable, ("auth", "status", "--json"))
    if result:
        try:
            info = json.loads(result.stdout)
            if isinstance(info, dict) and "loggedIn" in info:
                if info["loggedIn"] is not True:
                    return []
                email = email_address(info.get("email"))
                matches = email and cached_email and email.casefold() == cached_email.casefold()
                account = cached if matches else {}
                return [Account(email or "Claude", "Signed in",
                                name=display_text(info.get("name") or account.get("displayName") or account.get("fullName")),
                                email=email, provider="Anthropic" if info.get("apiProvider") in (None, "firstParty") else label(info.get("apiProvider"), "Claude"),
                                organization=display_text(info.get("orgName") or account.get("organizationName")),
                                plan=display_text(info.get("subscriptionType") or account.get("seatTier")),
                                method=method_name(info.get("authMethod")), expires=timestamp(info.get("loginExpiresAt")),
                                source="Claude auth status")]
        except ValueError:
            pass
    if cached_email:
        return [Account(cached_email, "Cached account", name=display_text(cached.get("displayName") or cached.get("fullName")),
                        email=cached_email, provider="Anthropic", organization=display_text(cached.get("organizationName")),
                        plan=display_text(cached.get("seatTier")), method="Claude sign-in", source="Local Claude account")]
    return []


def opencode(home, env):
    data = configured_path("XDG_DATA_HOME", home / ".local" / "share", env) / "opencode"
    override = env.get("OPENCODE_DB")
    if override == ":memory:":
        return []
    database = (data / override if override else data / "opencode.db").absolute()
    if database.is_file():
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(credential)")}
                updated = "time_updated" if "time_updated" in columns else "NULL"
                method = "method_id" if "method_id" in columns else "NULL"
                # Project the credential type only. The value also contains secrets.
                kind = "CASE WHEN json_valid(value) THEN json_extract(value, '$.type') END" if "value" in columns else "NULL"
                rows = db.execute(f"""
                    SELECT integration_id, label, active, {method}, {kind}, {updated} FROM credential
                    ORDER BY active DESC, integration_id, label
                """).fetchall()
            accounts = []
            for index, (integration, saved_label, active, method, kind, updated) in enumerate(rows, 1):
                provider = label(integration, "Provider")
                name = label(saved_label, f"Account {index}")
                accounts.append(Account(f"{provider} · {name}", "Active" if active else "Saved",
                                        name=None if email_address(name) else name, email=email_address(name),
                                        provider=provider, method=method_name(kind) or method_name(method),
                                        updated=timestamp(updated), source="OpenCode credential database"))
            return accounts
        except sqlite3.Error:
            pass
    return provider_records(json_object(data / "auth.json"))


def provider_records(credentials):
    accounts = []
    for provider, value in credentials.items():
        if not isinstance(value, dict) or not value.get("type"):
            continue
        provider = label(provider, "Provider")
        email = email_address(value.get("email"))
        accounts.append(Account(email or provider, "Saved credential", name=display_text(value.get("name")),
                                email=email, provider=provider, method=method_name(value.get("type")),
                                expires=timestamp(value.get("expires") or value.get("expires_at")),
                                source="Local provider credentials"))
    return accounts


def antigravity(home):
    root = home / ".gemini" / "antigravity-cli"
    own_token = root / "antigravity-oauth-token"
    for path in (own_token, home / ".gemini" / "jetski-standalone-oauth-token"):
        data = json_object(path)
        token = data.get("token")
        if not isinstance(token, dict) or not (token.get("access_token") or token.get("refresh_token")):
            continue
        claims = jwt_claims(data.get("id_token"))
        email = email_address(claims.get("email"))
        return [Account(email or "Google", "Saved sign-in", name=display_text(claims.get("name")),
                        email=email, provider="Google", method=method_name(data.get("auth_method")) or "Google sign-in",
                        expires=timestamp(token.get("expiry")), source="Local Antigravity account")]
    if own_token.is_file():
        return [Account("Google", "Saved sign-in", provider="Google", source="Local Antigravity account")]
    paths = sorted((root / "log").glob("cli-*.log"), reverse=True)[:3]
    for path in paths:
        try:
            with path.open("rb") as source:
                source.seek(max(0, path.stat().st_size - 400_000))
                content = source.read(400_000).decode("utf-8", "replace")
        except OSError:
            continue
        for line in reversed(content.splitlines()):
            if re.search(r"\b(logged out|signed out|logout succeeded)\b", line, re.I):
                return []
            if re.search(r"\b(auth succeeded|signed in as|logged in as)\b", line, re.I):
                email = EMAIL.search(line)
                address = email_address(email.group()) if email else None
                date_match = re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", line)
                return [Account(address or "Google", "Last recorded sign-in", email=address, provider="Google",
                                method="Google sign-in", updated=timestamp(date_match.group()) if date_match else None,
                                source="Antigravity CLI log")]
    return []


def kimi(home, env):
    accounts = []
    for key, directory in (("KIMI_CODE_HOME", ".kimi-code"), ("KIMI_SHARE_DIR", ".kimi")):
        root = configured_path(key, home / directory, env)
        for path in sorted((root / "credentials").glob("*.json")):
            data = json_object(path)
            if not (data.get("access_token") or data.get("refresh_token")):
                continue
            provider = "Kimi Code" if path.stem == "kimi-code" else label(path.stem, "Kimi")
            claims = jwt_claims(data.get("id_token"))
            email = email_address(data.get("email")) or email_address(claims.get("email"))
            accounts.append(Account(email or provider, "Saved sign-in", name=display_text(data.get("name") or claims.get("name")),
                                    email=email, provider=provider, method="OAuth", expires=timestamp(data.get("expires_at")),
                                    source="Local Kimi credentials"))
    return list(dict.fromkeys(accounts))


def goose(home, env):
    config = configured_path("XDG_CONFIG_HOME", home / ".config", env) / "goose" / "config.yaml"
    provider = env.get("GOOSE_PROVIDER")
    if not provider:
        try:
            with config.open(encoding="utf-8", errors="replace") as source:
                match = re.search(r"^GOOSE_PROVIDER:\s*['\"]?([A-Za-z0-9_.-]+)", source.read(100_000), re.M)
            provider = match.group(1) if match else None
        except OSError:
            pass
    provider = label(provider, None)
    return [Account(provider, "Configured provider", provider=provider, source="Goose configuration")] if provider else []


def google_cli(root, display):
    token = json_object(root / "oauth_creds.json")
    if not (token.get("access_token") or token.get("refresh_token")):
        return []
    info = json_object(root / "google_accounts.json")
    claims = jwt_claims(token.get("id_token"))
    claim_email = email_address(claims.get("email"))
    email = email_address(info.get("active")) or claim_email
    name = display_text(claims.get("name")) if claim_email == email else None
    return [Account(email or display, "Saved sign-in", name=name, email=email, provider=display, method="OAuth",
                    expires=timestamp(token.get("expiry_date") or token.get("expires_at")), source="Local OAuth account")]


def read_accounts(agent, home=None, executable=None):
    native = home is None
    env = os.environ if native else {}
    home = Path.home() if native else home
    if agent == "codex":
        return codex(home, env if native else {"CODEX_HOME": str(home)}, executable if native else None)
    if agent == "claude":
        return claude(home, env if native else {"CLAUDE_CONFIG_DIR": str(home / ".claude")}, executable if native else None)
    if agent == "antigravity":
        return antigravity(home)
    if agent == "opencode":
        return opencode(home, env if native else {"XDG_DATA_HOME": str(home / "data")})
    if agent == "kimi":
        return kimi(home, env)
    if agent == "qwen":
        return google_cli(home / ".qwen", "Qwen")
    if agent == "pi":
        root = configured_path("PI_CODING_AGENT_DIR", home / ".pi" / "agent", env)
        return provider_records(json_object(root / "auth.json"))
    if agent == "goose":
        return goose(home, env if native else {"XDG_CONFIG_HOME": str(home / "config")})
    if agent == "gemini":
        root = configured_path("GEMINI_CLI_HOME", home, env) / ".gemini"
        return google_cli(root, "Google")
    return []
