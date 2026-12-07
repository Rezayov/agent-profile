"""Command-line entry point and shell integration."""

import argparse
import json
import os
import shlex
import sqlite3
import sys
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

from .core import AGENTS, ProfileError, Store, installed_agents
from .desktop import DESKTOPS
from .discovery import read_accounts
from .history import ProjectHistory


def parser():
    root = argparse.ArgumentParser(prog="agent-profile", description="Manage account profiles for terminal and desktop agents.")
    commands = root.add_subparsers(dest="action", metavar="COMMAND")
    commands.add_parser("tui", help="open the profile dashboard (default)")
    listing = commands.add_parser("list", help="list profiles and active selections")
    listing.add_argument("agent", choices=AGENTS, nargs="?")
    discovery = commands.add_parser("discover", help="find installed harnesses and their existing local accounts")
    discovery.add_argument("agent", choices=AGENTS, nargs="?")
    discovery.add_argument("--json", action="store_true", help="print account metadata as JSON")
    accounts = commands.add_parser("accounts", help="show account details for a harness profile")
    accounts.add_argument("agent", choices=AGENTS)
    accounts.add_argument("profile", nargs="?", help="profile name (defaults to the active profile)")
    accounts.add_argument("--json", action="store_true", help="print account details as JSON")
    model = commands.add_parser("model", help="view or set a managed OpenCode profile's default model")
    model.add_argument("profile")
    choice = model.add_mutually_exclusive_group()
    choice.add_argument("model_id", metavar="provider/model", nargs="?")
    choice.add_argument("--clear", action="store_true", help="use OpenCode's default model selection")
    history = commands.add_parser("history", help="manage session history for the current project")
    history.add_argument("--project", metavar="PATH", help="choose the project directory")
    actions = history.add_subparsers(dest="history_action", required=True, metavar="ACTION")
    share = actions.add_parser("share", help="view or change the project's default visibility for new sessions")
    share.add_argument("state", nargs="?", choices=("on", "off"))
    for action, hint in (
        ("list", "show public sessions and private sessions for a profile"),
        ("add", "register a session or conversation link in this project"),
        ("tag", "change the visibility of one of this profile's sessions"),
    ):
        command = actions.add_parser(action, help=hint)
        command.add_argument("agent", choices=AGENTS)
        command.add_argument("--profile", metavar="NAME", help="defaults to the active profile")
        if action == "list":
            command.add_argument("--json", action="store_true", help="print session metadata as JSON")
        else:
            command.add_argument("session_id")
        if action == "tag":
            command.add_argument("visibility", choices=("public", "private"))
        elif action == "add":
            command.add_argument("--title", default="")
            command.add_argument("--url", default="", help="HTTPS link to a conversation")
    for action, hint in (
        ("add", "create a named profile"),
        ("use", "set the active profile for future launches"),
        ("rename", "change a profile's label"),
        ("remove", "remove a profile and any isolated local data"),
    ):
        command = commands.add_parser(action, help=hint)
        command.add_argument("agent", choices=AGENTS)
        command.add_argument("name")
        if action == "rename":
            command.add_argument("new_name")
        if action == "remove":
            command.add_argument("--yes", action="store_true", help="confirm permanent removal")
    for action, hint in (("run", "launch the agent and forward its arguments"), ("login", "open the agent's sign-in flow")):
        command = commands.add_parser(action, help=hint)
        command.add_argument("--profile", metavar="NAME", help="choose a profile for this launch only")
        command.add_argument("agent", choices=AGENTS)
        command.add_argument("args", nargs=argparse.REMAINDER, metavar="[--] AGENT_ARGS")
    commands.add_parser("shell-init", help="print functions for using active profiles in zsh or bash")
    return root


def shell_init():
    executable = os.environ.get("AGENT_PROFILE_EXECUTABLE") or str(Path(sys.argv[0]).resolve())
    launcher = shlex.quote(executable)
    installed = [agent for agent in installed_agents() if agent not in DESKTOPS]
    if installed:
        binaries = " ".join(AGENTS[agent].binary for agent in installed)
        print(f"unalias {binaries} 2>/dev/null || true")
    for agent in installed:
        spec = AGENTS[agent]
        print(f"function {spec.binary}() {{ {launcher} run {agent} \"$@\"; }}")


def show_discovery(options):
    installed = installed_agents()
    if options.agent:
        installed = {options.agent: installed[options.agent]} if options.agent in installed else {}
    detected = {agent: read_accounts(agent, executable=path) for agent, path in installed.items()}
    if options.json:
        print(json.dumps({agent: [account_json(account) for account in accounts]
                          for agent, accounts in detected.items()}, indent=2))
    else:
        for agent, accounts in detected.items():
            print(AGENTS[agent].title)
            for account in accounts:
                print(f"  {account.label}  [{account.state}]")
            if not accounts:
                print("  Sign-in is shown inside the app" if agent in DESKTOPS else "  No local sign-in detected")
        if not detected:
            print("No supported terminal or desktop apps found.")
    return 0


def account_json(account):
    return {key: value for key, value in asdict(account).items() if value is not None}


def show_accounts(options, store):
    agent = options.agent
    profile = store.get(agent, options.profile)
    home = store.home(profile) if profile.isolated else None
    accounts = read_accounts(agent, home, executable=installed_agents().get(agent))
    kind = "Managed" if profile.isolated else "Linked to System" if profile.linked else "System"
    if options.json:
        data = {"agent": agent, "profile": profile.name, "type": kind,
                "accounts": [account_json(account) for account in accounts]}
        if profile.model:
            data["default_model"] = profile.model
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    print(f"{AGENTS[agent].title} / {profile.name} ({kind})")
    if profile.model:
        print(f"Default model  {profile.model}")
    if not accounts:
        print("Sign-in is shown inside the app." if agent in DESKTOPS else "No local sign-in detected for this profile.")
    for account in accounts:
        print(f"\n{account.label}")
        for field, value in account.details():
            print(f"  {field:<18} {value}")
    return 0


def manage_history(options, store):
    history = ProjectHistory(store, options.project)
    if options.history_action == "share":
        enabled = options.state == "on" if options.state else None
        print(f"History share  {'On' if history.sharing(enabled) else 'Off'}")
        return 0
    if options.history_action == "add":
        history.add(options.agent, options.profile, options.session_id, options.title, options.url)
        print(f"Registered session {options.session_id}.")
        return 0
    history.sync()
    if options.history_action == "tag":
        public = options.visibility == "public"
        history.tag(options.agent, options.profile, options.session_id, public)
        print(f"Session {options.session_id} is {options.visibility}.")
        return 0
    entries = history.entries(options.agent, options.profile)
    if options.json:
        print(json.dumps([dict(asdict(entry), tag=entry.tag) for entry in entries], ensure_ascii=True, indent=2))
    else:
        print(f"{history.project}  ·  History share {'On' if history.sharing() else 'Off'}")
        if not entries:
            print("No visible sessions.")
        for entry in entries:
            print(f"{entry.tag}  {AGENTS[entry.agent].title}  {entry.id}" + (f"  {entry.title}" if entry.title else ""))
    return 0


def dispatch(options, store):
    if options.action == "history":
        return manage_history(options, store)
    if options.action == "list":
        profiles, active = store.snapshot()
        installed = installed_agents()
        agents = [options.agent] if options.agent else [a for a in AGENTS if a in installed or len(profiles[a]) > 1]
        for agent in agents:
            print(AGENTS[agent].title)
            for profile in profiles[agent]:
                marker = "*" if profile.id == active[agent] else " "
                linked = " (linked)" if profile.linked else ""
                print(f"  {marker} {profile.name}{linked}")
    elif options.action in ("run", "login"):
        args = options.args[1:] if options.args[:1] == ["--"] else options.args
        result = store.run(options.agent, options.profile, args, login=options.action == "login")
        return result if result >= 0 else 128 - result
    elif options.action == "model":
        profile = (store.set_opencode_model(options.profile, options.model_id)
                   if options.clear or options.model_id is not None else store.get("opencode", options.profile))
        print(f"{profile.name}: {profile.model or ('OpenCode default' if profile.isolated else 'System model settings')}")
    elif options.action == "add":
        profile = store.add(options.agent, options.name)
        print(f"Added {profile.name}.")
        print(f"Sign in with agent-profile login --profile {shlex.quote(profile.name)} {options.agent}")
    elif options.action == "use":
        profile = store.use(options.agent, options.name)
        print(f"{AGENTS[options.agent].title} now uses {profile.name}.")
    elif options.action == "rename":
        profile = store.rename(options.agent, options.name, options.new_name)
        print(f"Renamed to {profile.name}.")
    elif options.action == "remove":
        profile = store.get(options.agent, options.name)
        if profile.system:
            raise ProfileError("The System profile belongs to the original agent setup.")
        if not options.yes:
            if not sys.stdin.isatty():
                raise ProfileError("Pass --yes to confirm permanent removal in a non-interactive shell.")
            what = f"the link {profile.name!r}" if profile.linked else f"{profile.name!r} and its local data"
            if input(f"Permanently remove {what}? [y/N] ").lower() not in ("y", "yes"):
                print("Removal canceled.")
                return 0
        profile = store.remove(options.agent, options.name)
        print(f"Removed {profile.name}.")
    return 0


def main():
    options = parser().parse_args()
    if options.action == "shell-init":
        shell_init()
        return 0
    try:
        if options.action == "discover":
            return show_discovery(options)
        if options.action in ("list", "accounts"):
            with closing(sqlite3.connect(":memory:", isolation_level=None)) as preview:
                store = Store(preview=preview)
                return show_accounts(options, store) if options.action == "accounts" else dispatch(options, store)
        if options.action in (None, "tui"):
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                raise ProfileError("Open the TUI in an interactive terminal, or run agent-profile --help for CLI commands.")
            import curses
            from .tui import dashboard

            try:
                curses.wrapper(dashboard, Store())
            except curses.error as exc:
                raise ProfileError(f"Could not open the terminal interface ({exc}). Check TERM or use --help.") from exc
            return 0
        return dispatch(options, Store())
    except (ProfileError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"agent-profile: {exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        return 130
