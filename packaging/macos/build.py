"""Build the macOS binary using a relocatable, standalone CPython interpreter."""

import argparse
import os
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SKIP = {"__pycache__", "site-packages", "test", "tests", "ensurepip", "idlelib", "tkinter"}


def include_runtime_entry(entry):
    if entry.name.rsplit("/", 1)[-1] in SKIP or entry.name.endswith((".a", ".pyc")):
        return None
    if "_tkinter." in entry.name:
        return None
    if not (entry.isfile() or entry.isdir()):
        raise ValueError(f"Expected a regular file or directory in the runtime: {entry.name}")
    entry.uid = entry.gid = 0
    entry.uname = entry.gname = ""
    return entry


def build(output):
    runtime = Path(sys.executable).resolve()
    stdlib = Path(sysconfig.get_path("stdlib"))
    if sys.platform != "darwin" or not (stdlib / "LICENSE.txt").is_file():
        raise SystemExit("Run this builder with a standalone macOS CPython distribution that includes its license.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="agent-profile-build-") as temporary:
        work = Path(temporary)
        app = work / "app.pyz"
        with zipfile.ZipFile(app, "w") as archive:
            archive.write(ROOT / "agent-profile", "__main__.py")
            for source in sorted((ROOT / "agent_profiles").glob("*.py")):
                archive.write(source, source.relative_to(ROOT))
        with tarfile.open(work / "runtime.tar.gz", "w:gz", compresslevel=6) as archive:
            archive.add(runtime, "bin/python3", filter=include_runtime_entry)
            archive.add(stdlib, f"lib/{stdlib.name}", filter=include_runtime_entry)
            archive.add(app, app.name, filter=include_runtime_entry)
        shutil.copyfile(Path(__file__).with_name("main.go"), work / "main.go")
        env = {**os.environ, "CGO_ENABLED": "0", "GOCACHE": str(work / "go-cache"), "GOTOOLCHAIN": "local"}
        subprocess.run(["go", "build", "-trimpath", "-ldflags", "-s -w", "-o", output, "main.go"],
                       cwd=work, env=env, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "bin" / "agent-profile")
    build(parser.parse_args().output.resolve())
