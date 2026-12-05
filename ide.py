"""Open a file in the right JetBrains IDE from the page's "Open in IDE" button.

A step like `code C:/.../Notes/X.md` asks the user to retype a path into an editor
that may not be theirs. The page shows "Open in IDE" instead, and the local server runs
the IDE here. The IDE is picked from the repo's markers; the repo root is passed first, so
JetBrains reuses the window when that project is already open and opens it when it is not.

Launchers default to the command names JetBrains Toolbox puts on PATH (`idea`,
`webstorm`, `pycharm`, `rider`); config.json `ide_launchers` maps any of them to a full
path. Only files under config.json `code_roots` can be opened.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import rblib

DEFAULT_LAUNCHERS = {"idea": "idea", "webstorm": "webstorm", "pycharm": "pycharm", "rider": "rider"}
_CMD_META = set('&|<>^%!"()')  # characters cmd.exe acts on inside a batch file's arguments


class OpenRefused(Exception):
    """The path is not one the page may open."""


def _config() -> dict:
    return rblib.config()


def resolve(path: str, code_root: str | None = None) -> tuple[Path, Path]:
    """(file or folder, repo root). Only existing paths inside a code root."""
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        raise OpenRefused("no path")
    roots = [rblib.native_path(code_root)] if code_root else rblib.code_roots(_config())
    if not roots:
        raise OpenRefused("no code_roots in config.json")
    # The page sends the path as the runbook item names it, often a Windows path;
    # under WSL that is D:/x -> /mnt/d/x, the same mapping the configured roots get.
    target = rblib.native_path(path.strip().strip('"'))
    if not target.is_absolute():
        raise OpenRefused("path must be absolute")
    target = target.resolve()
    base = next((b.resolve() for b in roots
                 if target == b.resolve() or b.resolve() in target.parents), None)
    if base is None:
        raise OpenRefused("path is outside the code folders")
    if not target.exists():
        raise OpenRefused("no such file")
    repo = next((d for d in [target, *target.parents]
                 if (d / ".git").exists() and (d == base or base in d.parents)), None)
    return target, repo or (target if target.is_dir() else target.parent)


def pick_ide(repo: Path) -> str:
    """Which JetBrains IDE suits this repo."""
    if any(repo.glob("*.sln")) or any(repo.glob("*.csproj")):
        return "rider"
    if (repo / "package.json").exists():
        return "webstorm"
    if any((repo / m).exists() for m in ("pyproject.toml", "requirements.txt", "setup.py", "uv.lock")):
        return "pycharm"
    return "idea"


def command(path: str, code_root: str | None = None) -> tuple[list[str], str]:
    target, repo = resolve(path, code_root)
    ide = pick_ide(repo)
    launchers = dict(DEFAULT_LAUNCHERS)
    launchers.update({k: v for k, v in (_config().get("ide_launchers") or {}).items()
                      if isinstance(k, str) and isinstance(v, str)})
    exe = launchers.get(ide) or launchers["idea"]
    if not Path(exe).is_absolute():
        exe = shutil.which(exe) or exe
    args = [exe, str(repo)] + ([str(target)] if target != repo else [])
    return args, ide


def open_in_ide(path: str, popen=subprocess.Popen) -> str:
    args, ide = command(path)
    if not Path(args[0]).is_absolute() or not Path(args[0]).exists():
        raise OpenRefused(f"{ide} launcher not found: {args[0]} (set ide_launchers in config.json)")
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        if args[0].lower().endswith((".cmd", ".bat")) and any(
                c in a for a in args[1:] for c in _CMD_META):
            # A batch launcher (JetBrains Toolbox makes them) runs through cmd.exe, which
            # re-parses the arguments: `&` in a file name would start a command.
            raise OpenRefused(f"{ide}: this path cannot be passed to a .cmd launcher safely; "
                              "set ide_launchers in config.json to the IDE's .exe")
    popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
          close_fds=True, creationflags=flags)
    return ide
