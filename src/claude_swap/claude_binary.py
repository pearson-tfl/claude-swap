"""Resolve Claude Code without executing arbitrary PATH wrappers."""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

from .exceptions import SessionError

_NATIVE_MAGIC = (
    b"\x7fELF", b"MZ",  # Linux / Windows
    b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe",  # Mach-O
    b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",  # universal Mach-O
    b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca",
)


def _npm_entry(package_dir: Path) -> Path | None:
    package_dir = package_dir.resolve(strict=True)
    package = json.loads((package_dir / "package.json").read_text(encoding="utf-8"))
    if not isinstance(package, dict) or package.get("name") != "@anthropic-ai/claude-code":
        return None
    entry = package.get("bin")
    if isinstance(entry, dict):
        entry = entry.get("claude")
    if not isinstance(entry, str) or Path(entry).is_absolute():
        return None
    target = (package_dir / entry).resolve(strict=True)
    return target if target.is_relative_to(package_dir) else None


def _is_npm_cli(path: Path, header: bytes) -> bool:
    """Recognise the package's declared JS entry point, not arbitrary scripts."""
    if not re.match(rb"^#![^\n]*\b(node|nodejs|bun)(?:\s|$)", header):
        return False
    for parent in path.parents:
        if (parent / "package.json").is_file():
            return _npm_entry(parent) == path
    return False


def _is_npm_cmd(path: Path) -> bool:
    """Keep npm's Windows launcher for its declared native or JS entry point."""
    with path.open("r", encoding="utf-8") as stream:
        text = stream.read(65537)
    if len(text) > 65536 or re.search(r"\b(cswap|claude[-_]swap)\b", text, re.I):
        return False
    normalised = text.replace("\\", "/").lower()
    package_dir = path.parent / "node_modules" / "@anthropic-ai" / "claude-code"
    target = _npm_entry(package_dir)
    if target is None:
        return False
    entry = "node_modules/@anthropic-ai/claude-code/" + target.relative_to(package_dir.resolve()).as_posix().lower()
    if not any(f'"{prefix}/{entry}"' in normalised for prefix in ("%dp0%", "%~dp0")):
        return False
    with target.open("rb") as stream:
        header = stream.read(512)
    return header.startswith(_NATIVE_MAGIC) or _is_npm_cli(target, header)


def _is_claude_cli(path: Path) -> bool:
    try:
        if not path.is_file() or not os.access(path, os.X_OK):
            return False
        target = path.resolve(strict=True)
        with target.open("rb") as stream:
            header = stream.read(512)
        if header.startswith(_NATIVE_MAGIC):
            return True
        if target.suffix.lower() == ".cmd":
            return _is_npm_cmd(target)
        return _is_npm_cli(target, header)
    except (OSError, ValueError, RuntimeError):
        return False


def resolve_claude_binary() -> str:
    """Return an absolute installed CLI path, never a bare command name."""
    override = os.environ.get("CSWAP_CLAUDE_BIN")
    if override is not None:
        path = Path(override)
        if path.is_absolute() and _is_claude_cli(path):
            return str(path)
        raise SessionError(
            "CSWAP_CLAUDE_BIN must name an absolute, executable Claude Code CLI "
            "(not a cswap wrapper). No PATH fallback is used for an invalid override."
        )
    rejected: list[str] = []
    seen: set[Path] = set()
    directories = os.environ.get("PATH", os.defpath).split(os.pathsep)
    # The native installer uses this stable entry point (usually a symlink
    # into .local/share/claude/versions), even if a wrapper hides it on PATH.
    directories.append(str(Path.home() / ".local" / "bin"))
    for directory in directories:
        # An absolute command (not just path=directory) prevents Windows
        # which() from implicitly prepending cwd on every PATH iteration.
        candidate = shutil.which(os.path.join(os.path.abspath(directory or os.curdir), "claude"))
        if not candidate:
            continue
        path = Path(candidate)
        try:
            target = path.resolve(strict=True)
        except (OSError, RuntimeError):
            rejected.append(str(path))
            continue
        if target in seen:
            continue
        seen.add(target)
        if _is_claude_cli(path):
            return str(path)
        rejected.append(str(path))
    detail = f" Skipped wrappers or unrecognised launchers: {', '.join(rejected)}." if rejected else ""
    raise SessionError(
        "A safe 'claude' CLI was not found on PATH or in ~/.local/bin. "
        "Install Claude Code, or set CSWAP_CLAUDE_BIN to its absolute executable path."
        + detail
    )
