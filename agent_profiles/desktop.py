"""macOS application discovery and desktop profile launch settings."""

import os
import plistlib
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from xml.parsers.expat import ExpatError


@dataclass(frozen=True)
class Desktop:
    title: str
    bundle: str
    mode: str = "native"
    url: Optional[str] = None

    @property
    def managed(self):
        return self.mode != "native"

    @property
    def hint(self):
        if self.mode == "web":
            return "Sign in once in this browser profile."
        if self.managed:
            return "Sign in inside this app profile."
        return "Switch accounts using the app's own controls."


DESKTOPS = {
    "chatgpt": Desktop("ChatGPT", "com.openai.codex", "web", "https://chatgpt.com/"),
    "zcode": Desktop("ZCode", "dev.zcode.app", "zcode"),
    "deepseek": Desktop("DeepSeek Harness", "com.deepseek.dsh", "deepseek"),
    "vscode": Desktop("VS Code", "com.microsoft.VSCode", "vscode"),
    "cursor": Desktop("Cursor", "com.todesktop.230313mzl4w4u92"),
    "windsurf": Desktop("Windsurf", "com.exafunction.windsurf"),
    "claude-desktop": Desktop("Claude Desktop", "com.anthropic.claudefordesktop", "web", "https://claude.ai/"),
    "antigravity-desktop": Desktop("Antigravity App", "com.google.antigravity"),
    "opencode-desktop": Desktop("OpenCode App", "ai.opencode.desktop"),
}
CHATGPT_CLASSIC = "com.openai.chat"
BROWSERS = ("com.google.Chrome", "com.brave.Browser", "com.microsoft.edgemac", "org.chromium.Chromium")


def bundle_info(path):
    try:
        with (path / "Contents" / "Info.plist").open("rb") as source:
            meta = plistlib.load(source)
        return meta if isinstance(meta, dict) else {}
    except (OSError, ValueError, ExpatError):
        return {}


def application_paths(root):
    for folder, directories, _ in os.walk(root):
        for name in sorted(directories):
            if name.lower().endswith(".app"):
                directories.remove(name)
                yield Path(folder) / name


def installed_bundles():
    if sys.platform != "darwin":
        return {}
    wanted = {app.bundle for app in DESKTOPS.values()} | set(BROWSERS) | {CHATGPT_CLASSIC}
    found = {}

    def register(paths):
        for path in paths:
            if not path.is_dir():
                continue
            bundle = bundle_info(path).get("CFBundleIdentifier")
            if isinstance(bundle, str) and bundle in wanted:
                found.setdefault(bundle, path)

    for root in (Path.home() / "Applications", Path("/Applications"), Path("/System/Applications"),
                 Path("/Users/Shared/Applications"), Path("/opt/homebrew/Caskroom"), Path("/usr/local/Caskroom")):
        register(application_paths(root))
    register((Path.home() / "Downloads").glob("*.app"))
    try:
        query = " || ".join(f'kMDItemCFBundleIdentifier == "{bundle}"' for bundle in sorted(wanted - found.keys()))
        if query:
            output = subprocess.run(["/usr/bin/mdfind", "-0", query], capture_output=True, timeout=1, check=True)
            register(Path(os.fsdecode(path)) for path in output.stdout.split(b"\0") if path)
    except (OSError, subprocess.SubprocessError):
        pass
    return found


def installed_desktops(bundles):
    apps = {name: bundles[app.bundle] for name, app in DESKTOPS.items() if app.bundle in bundles}
    if "chatgpt" not in apps and CHATGPT_CLASSIC in bundles:
        apps["chatgpt"] = bundles[CHATGPT_CLASSIC]
    return apps


def executable(bundle):
    name = bundle_info(bundle).get("CFBundleExecutable")
    if isinstance(name, str) and name and Path(name).name == name and name not in (".", ".."):
        path = bundle / "Contents" / "MacOS" / name
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None


def launch_spec(app, bundle, browser, home):
    """Return the executable, arguments and overrides for a managed launch."""
    if app.mode == "web":
        binary = executable(browser) if browser else None
        directory = home / "browser"
        return binary, [f"--user-data-dir={directory}", "--no-first-run", "--new-window", app.url], {}
    binary = executable(bundle)
    if app.mode == "vscode":
        return binary, [f"--user-data-dir={home / 'editor'}", f"--extensions-dir={home / 'extensions'}", "--new-window"], {}
    if app.mode == "zcode":
        return binary, [], {
            "HOME": str(home), "ZCODE_HOME": str(home / ".zcode"), "ZCODE_DATA_BASE_DIR": str(home),
            "ZCODE_DESKTOP_HOME_DIR": str(home), "ZCODE_DESKTOP_USER_DATA_DIR": str(home / "desktop"),
            "ZCODE_DESKTOP_SESSION_DATA_DIR": str(home / "desktop" / "session"),
        }
    if app.mode == "deepseek":
        return binary, [f"--user-data-dir={home / 'desktop'}"], {
            "HOME": str(home), "CFFIXED_USER_HOME": str(home), "DSH_HOME": str(home / ".dsh"),
        }
    raise ValueError(f"{app.title} manages profiles in the app.")
