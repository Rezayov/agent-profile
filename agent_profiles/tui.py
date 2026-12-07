"""Keyboard-driven curses dashboard."""

import curses
import os
import sqlite3
import unicodedata
from dataclasses import dataclass
from textwrap import wrap
from typing import Optional

from .core import AGENTS, MODEL_LIMIT, ProfileError, installed_agents
from .desktop import DESKTOPS
from .discovery import read_accounts
from .history import ProjectHistory


HELP = (
    ("1–9 / Tab", "Choose a harness"),
    ("↑ ↓ / j k", "Move through profiles"),
    ("/", "Search profile names"),
    ("f / i", "Rescan apps or expand account details"),
    ("h", "Manage the selected profile's session history"),
    ("Enter", "Set the active profile"),
    ("o", "Open the selected profile"),
    ("l", "Open native sign-in"),
    ("m", "Set the managed OpenCode profile's model"),
    ("a / r / d", "Add, rename, or remove"),
    ("Esc / q", "Clear search or quit"),
)


@dataclass
class Modal:
    action: str
    value: str = ""
    error: str = ""
    offset: int = 0
    account: int = 0
    session: int = 0
    visibility: Optional[bool] = None
    message: str = ""


def text_rows(value, width):
    row, used = "", 0
    for char in value:
        cells = 0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in ("F", "W") else 1
        if used + cells > width:
            yield row
            row, used = "", 0
        row += char
        used += cells
    yield row


def profile_list_width(columns):
    return min(36, max(17, columns // 3))


def mouse_click():
    try:
        _, x, y, _, event = curses.getmouse()
    except curses.error:
        return None
    if event & (curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED):
        return x, y
    return None


class Theme:
    def __init__(self):
        self.normal = curses.A_NORMAL
        self.muted = curses.A_DIM
        self.brand = curses.A_BOLD
        self.active = curses.A_BOLD
        self.error = curses.A_BOLD
        self.selected = curses.A_REVERSE | curses.A_BOLD
        self.tab = curses.A_REVERSE | curses.A_BOLD
        if os.environ.get("NO_COLOR") is not None or not curses.has_colors():
            return
        curses.start_color()
        try:
            curses.use_default_colors()
            background = -1
        except curses.error:
            background = curses.COLOR_BLACK
        palette = (252, 245, 147, 84, 210, 60) if curses.COLORS >= 256 else (
            curses.COLOR_WHITE, curses.COLOR_WHITE, curses.COLOR_CYAN,
            curses.COLOR_GREEN, curses.COLOR_RED, -1,
        )
        foreground, muted, brand, active, error, highlight = palette
        colors = {
            "normal": (foreground, background, curses.A_NORMAL),
            "muted": (muted, background, curses.A_DIM if curses.COLORS < 256 else 0),
            "brand": (brand, background, curses.A_BOLD),
            "active": (active, background, curses.A_BOLD),
            "error": (error, background, curses.A_BOLD),
            "selected": (foreground, highlight, curses.A_BOLD),
            "tab": (curses.COLOR_BLACK, brand, curses.A_BOLD),
        }
        for index, (role, (fg, bg, attr)) in enumerate(colors.items(), 1):
            if role == "selected" and highlight == -1:
                continue
            curses.init_pair(index, fg, bg)
            setattr(self, role, curses.color_pair(index) | attr)


class Dashboard:
    def __init__(self, screen, store):
        self.screen = screen
        self.store = store
        self.theme = Theme()
        self.tab = 0
        self.agents = []
        self.installed = {}
        self.native_accounts = {}
        self.managed_accounts = {}
        self.index = 0
        self.scroll = 0
        self.query = ""
        self.searching = False
        self.modal = None
        self.notice = ""
        self.failed = False
        self.history = ProjectHistory(store)
        self.history_share = self.history.sharing()
        self.history_entries = []
        self.history_targets = []
        self.rescan()

    @property
    def agent(self):
        return self.agents[self.tab] if self.agents else None

    def visible(self):
        return [profile for profile in self.profiles.get(self.agent, ()) if self.query.lower() in profile.name.lower()]

    def rescan(self):
        current = self.agent
        self.installed = installed_agents()
        self.profiles, self.active = self.store.snapshot()
        self.agents = [agent for agent in AGENTS if agent in self.installed or len(self.profiles[agent]) > 1]
        self.tab = self.agents.index(current) if current in self.agents else 0
        self.native_accounts = {agent: read_accounts(agent, executable=path) for agent, path in self.installed.items()}
        self.managed_accounts.clear()
        self.history_share = self.history.sharing()
        self.refresh_profiles(focus_active=True)

    def accounts(self, profile):
        if not profile:
            return []
        if not profile.isolated:
            return self.native_accounts.get(self.agent, [])
        if profile.id not in self.managed_accounts:
            self.managed_accounts[profile.id] = read_accounts(self.agent, self.store.home(profile))
        return self.managed_accounts[profile.id]

    def refresh_profiles(self, focus_active=False, focus=None):
        self.profiles, self.active = self.store.snapshot()
        profiles = self.visible()
        if focus_active:
            focus = self.active.get(self.agent)
        if focus is not None:
            self.index = next((index for index, profile in enumerate(profiles) if profile.id == focus), 0)
        self.index = max(0, min(self.index, len(profiles) - 1))

    def selected(self):
        profiles = self.visible()
        return profiles[self.index] if profiles else None

    def report(self, message, failed=False):
        self.notice = message
        self.failed = failed

    def put(self, y, x, value, style=0, width=None):
        height, columns = self.screen.getmaxyx()
        limit = columns - x - 1
        if width is not None:
            limit = min(limit, width)
        if 0 <= y < height and limit > 0:
            self.screen.addstr(y, x, next(text_rows(value, limit)), style)

    def rule(self, y, x, width):
        self.put(y, x, "─" * width, self.theme.muted)

    def tabs(self, columns):
        y, x = 3, 2
        tabs = []
        for index, agent in enumerate(self.agents):
            shortcut = f"{index + 1} " if index < 9 else ""
            title = f" {shortcut}{AGENTS[agent].title} "
            if x + len(title) >= columns - 1:
                y, x = y + 1, 2
            tabs.append((y, x, title))
            x += len(title) + 1
        return tabs

    def switch_tab(self, index):
        self.tab = index
        self.query = ""
        self.scroll = 0
        self.report("")
        self.refresh_profiles(focus_active=True)

    def paint_profile_details(self, profile, heading, x, width, end):
        theme = self.theme
        self.put(heading, x, "PROFILE DETAILS", theme.brand, width)
        if not profile:
            self.put(heading + 2, x, "No profile selected.", theme.muted, width)
            return

        accounts = self.accounts(profile)
        description = (self.store.detail(self.agent, profile) if self.agent in self.installed
                       else "Install this app or CLI to open the profile.")
        if heading + 2 < end:
            self.history_control(heading + 2, x, "[ H Manage History ]", "history", theme.active, width)
        lines = [(f"History share  {'On' if self.history_share else 'Off'}", theme.normal)]
        lines.extend((row, theme.muted) for row in wrap(description, width))
        if self.agent == "opencode" and profile.isolated:
            lines.append((f"Model  {profile.model or 'OpenCode default'}", theme.normal))
        if not accounts:
            message = "Account details are shown in the app." if self.agent in DESKTOPS else "No local sign-in detected."
            lines.extend((row, theme.normal) for row in wrap(message, width))
        elif len(accounts) == 1:
            account = accounts[0]
            for field, value in account.details():
                lines.extend((row, theme.normal) for row in text_rows(f"{field}  {value}", width))
        else:
            lines.append((f"ACCOUNTS  {len(accounts)}", theme.brand))
            for account in accounts:
                identity = account.name or account.email or account.label
                provider = f" · {account.provider}" if account.provider and not identity.startswith(account.provider) else ""
                state = f" · {account.state}" if account.state in {"Active", "Saved"} else ""
                lines.append((f"{identity}{provider}{state}", theme.normal))
                if account.name and account.email:
                    lines.append((account.email, theme.muted))

        self.put(heading + 1, x, profile.name, theme.brand, width)
        start = heading + 3
        capacity = end - start
        if capacity <= 0:
            return
        if len(lines) > capacity and capacity >= 7 and accounts:
            lines = lines[:capacity - 1] + [("I  Expand account details", theme.muted)]
        for offset, (value, style) in enumerate(lines[:capacity]):
            self.put(start + offset, x, value, style, width)

    def paint(self):
        screen, theme = self.screen, self.theme
        rows, columns = screen.getmaxyx()
        screen.erase()
        self.history_targets.clear()
        tabs = self.tabs(columns)
        last_tab = tabs[-1][0] if tabs else 3
        minimum = last_tab + 11
        if rows < minimum or columns < 48:
            self.put(1, 2, "Agent Profiles", theme.brand)
            self.put(3, 2, f"Resize to at least 48 × {minimum}. Q quits.", theme.muted)
            screen.refresh()
            return
        self.put(1, 2, "◈  Agent Profiles", theme.brand)
        if not tabs:
            self.put(4, 2, "No supported terminal or desktop apps found.", theme.normal)
            self.put(6, 2, "F Rescan  Q Quit", theme.muted)
            screen.refresh()
            return
        for index, (y, x, label) in enumerate(tabs):
            self.put(y, x, label, theme.tab if index == self.tab else theme.normal)
        self.rule(last_tab + 1, 2, columns - 4)
        heading, first = last_tab + 3, last_tab + 5
        list_width = profile_list_width(columns)
        profiles = self.visible()
        count = len(self.profiles[self.agent]) - 1
        label = f"PROFILES   {count} saved"
        if self.searching or self.query:
            label = f"/ {self.query}{'▏' if self.searching else ''}   {len(profiles)} found"
        self.put(heading, 2, label, theme.brand, list_width)
        capacity = max(1, rows - first - 5)
        self.scroll = min(self.scroll, max(0, len(profiles) - capacity))
        self.scroll = max(0, min(self.scroll, self.index), self.index - capacity + 1)
        if not profiles:
            self.put(first, 3, "No matching profiles.", theme.muted, list_width)
        for index, profile in enumerate(profiles[self.scroll:self.scroll + capacity], self.scroll):
            selected = index == self.index
            active = profile.id == self.active[self.agent]
            compact = list_width < 26
            tag = ("● " if compact else " ACTIVE ") if active else ""
            tag_width = 2 if compact else 8
            name_width = list_width - 4 - tag_width
            title = profile.name if len(profile.name) <= name_width else profile.name[:name_width - 1] + "…"
            line = f" {'›' if selected else ' '}  {title:<{name_width}}{tag:>{tag_width}}"
            self.put(first + index - self.scroll, 2, line, theme.selected if selected else theme.active if active else theme.normal, list_width)
        if len(profiles) > capacity:
            count_label = f"{self.index + 1}/{len(profiles)}"
            if not (self.searching or self.query) and list_width >= len(label) + len(count_label) + 1:
                self.put(heading, 2 + list_width - len(count_label), count_label, theme.muted)
        profile = self.selected()
        desktop = DESKTOPS.get(self.agent)
        managed_opencode = profile and self.agent == "opencode" and profile.isolated
        for y in range(heading, rows - 5):
            self.put(y, list_width + 3, "│", theme.muted)
        right = list_width + 6
        self.paint_profile_details(profile, heading, right, columns - right - 2, rows - 5)
        self.rule(rows - 5, 2, columns - 4)
        if self.notice:
            self.put(rows - 4, 2, self.notice, theme.error if self.failed else theme.active)
        elif not count and (not desktop or desktop.managed):
            self.put(rows - 4, 2, "Press A to add an account profile.", theme.muted)
        if desktop:
            self.put(rows - 3, 2, "Enter Switch & open  O Open  L Login", theme.normal)
        elif managed_opencode:
            self.put(rows - 3, 2, "O Open  L Login  M Model  ? Help", theme.normal)
        elif columns >= 67:
            self.put(rows - 3, 2, "Enter Active  O Open  L Sign in  F Rescan", theme.normal)
        else:
            self.put(rows - 3, 2, "O Open  L Login  F Rescan", theme.normal)
        if desktop and not desktop.managed:
            self.put(rows - 2, 2, "F Rescan  Tab Next app  Q Quit", theme.muted)
        elif columns >= 67:
            self.put(rows - 2, 2, "A Add   R Rename   D Remove   Tab Next agent   Q Quit", theme.muted)
        else:
            self.put(rows - 2, 2, "A Add  R Rename  D Remove  Tab Agent  Q Quit", theme.muted)
        if self.modal:
            self.paint_modal(rows, columns)
        screen.refresh()

    def paint_modal(self, rows, columns):
        modal, theme = self.modal, self.theme
        accounts = self.accounts(self.selected()) if modal.action == "accounts" else []
        if modal.action == "help":
            height = min(rows, len(HELP) + 4)
        elif modal.action in ("accounts", "history"):
            height = min(rows - 2, 20)
        else:
            height = 8
        width = min(84 if modal.action in ("accounts", "history") else 66, columns - 4)
        top, left = (rows - height) // 2, (columns - width) // 2
        window = self.screen.derwin(height, width, top, left)
        window.erase()
        window.attrset(theme.brand)
        window.box()
        content_width = width - 5
        if modal.action == "help":
            self.put(top + 1, left + 2, "Keyboard shortcuts", theme.brand)
            for index, (key, action) in enumerate(HELP[:height - 4]):
                self.put(top + 3 + index, left + 2, f"{key:<13}{action}", theme.normal, content_width)
        elif modal.action == "history":
            self.paint_history(top, left + 2, height, content_width)
        elif modal.action == "accounts":
            profile = self.selected()
            self.put(top + 1, left + 2, f"Account details  ·  {AGENTS[self.agent].title}", theme.brand, content_width)
            self.put(top + 2, left + 2, profile.name, theme.muted, content_width)
            if not accounts:
                message = "View sign-in details inside the app." if self.agent in DESKTOPS else "No local sign-in detected for this profile."
                self.put(top + 4, left + 2, message, theme.muted, content_width)
            else:
                account = accounts[modal.account]
                self.put(top + 4, left + 2, f"{modal.account + 1}/{len(accounts)}  {account.label}", theme.brand, content_width)
                capacity = height - 7
                fields = []
                for field, value in account.details():
                    lines = list(text_rows(value, content_width - 18))
                    fields.append((field, lines[0]))
                    fields.extend(("", continuation) for continuation in lines[1:])
                modal.offset = min(modal.offset, max(0, len(fields) - capacity))
                for index, (field, value) in enumerate(fields[modal.offset:modal.offset + capacity]):
                    self.put(top + 5 + index, left + 2, field, theme.muted, 17)
                    self.put(top + 5 + index, left + 20, value, theme.normal, content_width - 18)
            hint = "← → Account   ↑ ↓ Scroll   Esc Close" if len(accounts) > 1 else "↑ ↓ Scroll   Esc Close" if accounts else "Esc Close"
            self.put(top + height - 2, left + 2, hint, theme.muted, content_width)
        elif modal.action == "remove":
            self.put(top + 1, left + 2, "Remove profile", theme.error)
            self.put(top + 2, left + 2, modal.value, theme.brand, content_width)
            profile = self.selected()
            message = "Removes this link from Agent Profiles." if profile.linked else "Deletes local sign-in, settings, and sessions."
            self.put(top + 3, left + 2, message, theme.normal, content_width)
            self.put(top + 6, left + 2, "Y  Remove    Esc / N  Cancel", theme.muted)
        else:
            title = {"add": "Add profile", "rename": "Rename profile", "model": "Default model"}[modal.action]
            self.put(top + 1, left + 2, f"{title}  ·  {AGENTS[self.agent].title}", theme.brand, content_width)
            if modal.action == "model":
                self.put(top + 2, left + 2, "provider/model · Blank uses OpenCode default", theme.muted, content_width)
            value = (modal.value + "▏")[-content_width:]
            self.put(top + 3, left + 2, value.ljust(content_width), theme.selected, content_width)
            self.put(top + 5, left + 2, modal.error or "Enter  Save    Esc  Cancel", theme.error if modal.error else theme.muted, content_width)

    def paint_history(self, top, left, height, width):
        modal, theme = self.modal, self.theme
        entries = self.history_entries
        profile = self.selected()
        share = "On" if self.history_share else "Off"
        self.history_targets.clear()
        self.put(top + 1, left, f"History Manager  ·  {profile.name}", theme.brand, width)
        self.put(top + 2, left, f"{self.history.project.name}  ·  {AGENTS[self.agent].title}", theme.muted, width)
        self.put(top + 3, left, f"Project history share  {share}", theme.muted, width)
        capacity = height - 10
        if not entries:
            self.put(top + 4, left, "No visible sessions for this profile.", theme.muted, width)
        else:
            modal.offset = max(0, min(modal.offset, modal.session), modal.session - capacity + 1)
            for index, entry in enumerate(entries[modal.offset:modal.offset + capacity], modal.offset):
                tag = "Public" if entry.public else "Private"
                row = f"{tag}  {AGENTS[entry.agent].title}  {entry.title or entry.id}"
                style = theme.selected if index == modal.session else theme.normal
                y = top + 4 + index - modal.offset
                if modal.visibility is None:
                    self.history_control(y, left, row, index, style, width)
                else:
                    self.put(y, left, row, style, width)
            entry = entries[modal.session]
            self.put(top + height - 6, left, f"ID  {entry.id}", theme.normal, width)
            owner = next((p.name for p in self.profiles[entry.agent] if p.id == entry.owner), "Removed profile")
            self.put(top + height - 5, left, f"{entry.tag}  ·  {owner}", theme.muted, width)
        self.put(top + height - 4, left, modal.error or modal.message,
                 theme.error if modal.error else theme.active, width)
        if modal.visibility is None:
            self.put(top + height - 3, left, "↑ ↓ Session  ← → Profile  Esc Close", theme.muted, width)
            if entries:
                self.history_control(top + height - 2, left, "[ Enter Manage ]", "manage", theme.active)
            offset = 18 if entries else 0
            self.put(top + height - 2, left + offset, "S Share   R Refresh", theme.muted, width - offset)
        else:
            for offset, label, public in ((0, "[ Private ]", False), (13, "[ Public ]", True)):
                style = theme.selected if modal.visibility == public else theme.normal
                self.history_control(top + height - 3, left + offset, label,
                                     "public" if public else "private", style)
            self.history_control(top + height - 3, left + 25, "[ Save ]", "save", theme.active)
            self.put(top + height - 2, left, "← → Choose  Enter Save  Esc Cancel", theme.muted, width)

    def history_control(self, row, x, label, action, style, width=None):
        self.put(row, x, label, style, width)
        end = x + (len(label) if width is None else min(len(label), width))
        self.history_targets.append((row, x, end, action))

    def history_hit(self, x, y):
        return next((action for row, start, end, action in self.history_targets
                     if y == row and start <= x < end), None)

    def open_history(self):
        self.history_entries = []
        self.modal = Modal("history")
        self.refresh_history(sync=True)

    def refresh_history(self, *, sync=False):
        modal = self.modal
        selected = self.history_entries[modal.session] if self.history_entries else None
        if sync:
            self.history.sync()
        self.history_share = self.history.sharing()
        self.history_entries = self.history.entries(self.agent, owner=self.selected().id)
        modal.session = max(0, min(modal.session, len(self.history_entries) - 1))
        if selected:
            identity = (selected.agent, selected.owner, selected.id)
            modal.session = next((i for i, entry in enumerate(self.history_entries)
                                  if (entry.agent, entry.owner, entry.id) == identity), modal.session)

    def choose_visibility(self, key):
        modal = self.modal
        if key == "\x1b":
            modal.visibility = None
        elif key in (curses.KEY_LEFT, "private"):
            modal.visibility = False
        elif key in (curses.KEY_RIGHT, "public"):
            modal.visibility = True
        elif key in ("\n", "\r", curses.KEY_ENTER, "save"):
            entry = self.history_entries[modal.session]
            self.history.tag(self.agent, self.selected().name, entry.id, modal.visibility, owner=entry.owner)
            modal.message = "Saved as Public." if modal.visibility else "Saved as Private."
            modal.visibility = None
            self.refresh_history()

    def handle_history(self, key):
        modal = self.modal
        if key == curses.KEY_MOUSE:
            point = mouse_click()
            key = self.history_hit(*point) if point else None
            if key is None:
                return
            if isinstance(key, int):
                modal.session = key
                modal.error = modal.message = ""
                return
        modal.error = ""
        modal.message = ""
        if modal.visibility is not None:
            self.choose_visibility(key)
        elif key == "\x1b" or key in ("h", "H", "q", "Q"):
            self.modal = None
        elif key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_LEFT, curses.KEY_RIGHT, "j", "k"):
            self.move_history(key)
        elif key in ("s", "S"):
            self.history_share = self.history.sharing(not self.history.sharing())
        elif key in ("r", "R"):
            self.refresh_history(sync=True)
        elif key in (" ", "\n", "\r", curses.KEY_ENTER, "manage") and self.history_entries:
            self.manage_session()

    def move_history(self, key):
        modal = self.modal
        if key in (curses.KEY_UP, curses.KEY_DOWN, "j", "k"):
            direction = -1 if key in (curses.KEY_UP, "k") else 1
            modal.session = max(0, min(modal.session + direction, len(self.history_entries) - 1))
        elif key in (curses.KEY_LEFT, curses.KEY_RIGHT):
            direction = -1 if key == curses.KEY_LEFT else 1
            self.index = (self.index + direction) % len(self.visible())
            modal.session = modal.offset = 0
            self.history_entries = []
            self.refresh_history()

    def manage_session(self):
        modal = self.modal
        entry = self.history_entries[modal.session]
        if (entry.agent, entry.owner) == (self.agent, self.selected().id):
            modal.visibility = entry.public
        else:
            modal.error = "Edit from the owning profile."

    def handle_modal(self, key):
        modal = self.modal
        if modal.action == "history":
            self.handle_history(key)
            return
        if key == "\x1b" or modal.action == "help":
            self.modal = None
            return
        if modal.action == "accounts":
            if key in (curses.KEY_UP, "k"):
                modal.offset = max(0, modal.offset - 1)
            elif key in (curses.KEY_DOWN, "j"):
                modal.offset += 1
            elif key in (curses.KEY_LEFT, curses.KEY_RIGHT, "h", "l", "\t"):
                accounts = self.accounts(self.selected())
                if accounts:
                    direction = -1 if key in (curses.KEY_LEFT, "h") else 1
                    modal.account = (modal.account + direction) % len(accounts)
                    modal.offset = 0
            elif key in ("q", "Q", "\n", "\r", curses.KEY_ENTER):
                self.modal = None
            return
        if modal.action == "remove":
            if key in ("n", "N"):
                self.modal = None
            elif key in ("y", "Y"):
                self.modal = None
                profile = self.store.remove(self.agent, modal.value)
                self.refresh_profiles()
                self.report(f"Removed {profile.name}.")
            return
        if key in ("\n", "\r", curses.KEY_ENTER):
            try:
                if modal.action == "add":
                    profile = self.store.add(self.agent, modal.value)
                    self.report(f"Added {profile.name}. Press L to sign in.")
                elif modal.action == "model":
                    profile = self.store.set_opencode_model(self.selected().name, modal.value.strip() or None)
                    self.report(f"Model for {profile.name}: {profile.model or 'OpenCode default'}.")
                else:
                    profile = self.store.rename(self.agent, self.selected().name, modal.value)
                    self.report(f"Renamed to {profile.name}.")
            except ProfileError as exc:
                modal.error = str(exc)
                return
            self.modal = None
            self.query = ""
            self.refresh_profiles(focus=profile.id)
        elif key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
            modal.value = modal.value[:-1]
        elif key == "\x15":
            modal.value = ""
        elif (isinstance(key, str) and key.isascii() and key.isprintable()
              and len(modal.value) < (MODEL_LIMIT if modal.action == "model" else 48)):
            modal.value += key
        else:
            return
        if self.modal:
            modal.error = ""

    def handle_search(self, key):
        if key in ("\x1b", "\n", "\r", curses.KEY_ENTER):
            self.searching = False
            if key == "\x1b":
                self.query = ""
        elif key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
            self.query = self.query[:-1]
        elif key == "\x15":
            self.query = ""
        elif isinstance(key, str) and key.isascii() and key.isprintable() and len(self.query) < 48:
            self.query += key
        else:
            return
        self.index = self.scroll = 0

    def launch(self, profile, login):
        curses.def_prog_mode()
        curses.endwin()
        try:
            result = self.store.run(self.agent, profile.name, login=login)
            if result:
                code = result if result > 0 else 128 - result
                self.report(f"{AGENTS[self.agent].title} exited with code {code}.", True)
                input(f"\n{AGENTS[self.agent].title} exited with code {code}. Press Enter to return.")
            else:
                self.report(f"Opened {profile.name}." if self.agent in DESKTOPS else f"Returned from {profile.name}.")
        except (KeyboardInterrupt, EOFError):
            self.report("Session closed.")
        finally:
            curses.reset_prog_mode()
            self.screen.clearok(True)
            self.managed_accounts.pop(profile.id, None)
            if not profile.isolated:
                self.native_accounts[self.agent] = read_accounts(self.agent, executable=self.installed.get(self.agent))
            self.refresh_profiles(focus=profile.id)

    def handle(self, key):
        if key == curses.KEY_RESIZE:
            return True
        rows, columns = self.screen.getmaxyx()
        tabs = self.tabs(columns)
        minimum = (tabs[-1][0] if tabs else 3) + 11
        if rows < minimum or columns < 48:
            return key not in ("q", "Q", "\x03")
        if self.modal:
            self.handle_modal(key)
            return True
        if self.searching:
            self.handle_search(key)
            return True
        if key in ("q", "Q", "\x03"):
            return False
        if key in ("f", "F"):
            self.rescan()
            self.report(f"Detected {len(self.installed)} installed apps and CLIs.")
            return True
        if not self.agents:
            return True
        if key in ("\t", curses.KEY_BTAB):
            self.switch_tab((self.tab + (-1 if key == curses.KEY_BTAB else 1)) % len(self.agents))
            return True
        if isinstance(key, str) and len(key) == 1 and key in "123456789" and int(key) <= len(self.agents):
            self.switch_tab(int(key) - 1)
            return True
        if key == curses.KEY_MOUSE:
            point = mouse_click()
            if not point:
                return True
            x, y = point
            if self.history_hit(x, y) == "history" and self.selected():
                self.open_history()
                return True
            for index, (tab_y, tab_x, label) in enumerate(tabs):
                if y == tab_y and tab_x <= x < tab_x + len(label):
                    self.switch_tab(index)
                    return True
            first = tabs[-1][0] + 5
            if 2 <= x < 2 + profile_list_width(columns) and first <= y < rows - 5:
                index = self.scroll + y - first
                if index < len(self.visible()):
                    self.index = index
            return True
        profile = self.selected()
        if key in (curses.KEY_UP, "k", curses.KEY_DOWN, "j"):
            direction = -1 if key in (curses.KEY_UP, "k") else 1
            self.index = max(0, min(self.index + direction, len(self.visible()) - 1))
        elif key == "/":
            self.searching = True
            self.report("")
        elif key == "\x1b":
            self.query = ""
            self.refresh_profiles(focus_active=True)
        elif key == "?":
            self.modal = Modal("help")
        elif key in ("a", "A"):
            if self.agent in DESKTOPS and not DESKTOPS[self.agent].managed:
                self.report("Manage accounts inside this app.")
            else:
                self.modal = Modal("add")
        elif profile:
            if key in ("\n", "\r", curses.KEY_ENTER):
                self.store.use(self.agent, profile.name)
                self.refresh_profiles(focus=profile.id)
                message = f"{AGENTS[self.agent].title} now uses {profile.name}."
                self.report(message + (" Press O to open it." if self.agent == "opencode" else ""))
                if self.agent in DESKTOPS:
                    self.launch(profile, login=False)
            elif key in ("o", "O", "l", "L"):
                self.launch(profile, key.lower() == "l")
            elif key in ("i", "I"):
                self.modal = Modal("accounts")
            elif key in ("h", "H"):
                self.open_history()
            elif key in ("m", "M") and self.agent == "opencode":
                if profile.isolated:
                    self.modal = Modal("model", profile.model or "")
                else:
                    self.report("Choose a managed profile to set its own model.", True)
            elif key in ("r", "R", "d", "D"):
                if profile.system:
                    self.report("System belongs to the original CLI setup.", True)
                else:
                    self.modal = Modal("rename" if key.lower() == "r" else "remove", profile.name)
        return True


def dashboard(screen, store):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    curses.set_escdelay(40)
    curses.mousemask(curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED)
    view = Dashboard(screen, store)
    while True:
        view.paint()
        try:
            if not view.handle(screen.get_wch()):
                break
        except (ProfileError, OSError, ValueError, sqlite3.Error) as exc:
            if view.modal and view.modal.action == "history":
                view.modal.error = str(exc)
            else:
                view.report(str(exc), True)
