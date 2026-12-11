"""Wrapper-first PATH must never hand a launch or an auth probe back to cswap."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_swap.claude_binary import resolve_claude_binary
from claude_swap.exceptions import SessionError
from claude_swap.session import session_dir_for
from tests.test_session import (  # noqa: F401 - pytest fixtures
    ACCOUNT_EMAIL, ACCOUNT_NUM, ORG_UUID, CREDS, CONFIG,
    macos_platform, manager, seeded_switcher,
)


def native_cli(path: Path) -> Path:
    """A native-format fixture, never executed (the OS boundary is intercepted)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x7fELF" + b"\0" * 60)
    path.chmod(0o755)
    return path


@pytest.fixture
def wrapper_path(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("bounded recursion fixture uses /bin/sh; Windows shims tested separately")
    wrappers = tmp_path / "wrappers"
    wrappers.mkdir()
    wrapper = wrappers / "claude"
    cswap = wrappers / "cswap"
    trace = tmp_path / "recursion.log"
    wrapper.write_text('#!/bin/sh\nexec cswap run 10 -- "$@"\n')
    # A stub, NOT the real cswap: even the unfixed code can only re-enter 3 times.
    cswap.write_text(
        '#!/bin/sh\n'
        'echo cswap >> "$RECURSION_TRACE"\n'
        'depth=${RECURSION_DEPTH:-0}\n'
        '[ "$depth" -lt 2 ] || exit 79\n'
        'export RECURSION_DEPTH=$((depth + 1))\n'
        'exec claude "$@"\n'
    )
    wrapper.chmod(0o755)
    cswap.chmod(0o755)
    real = native_cli(tmp_path / "installed" / "claude")
    monkeypatch.delenv("CSWAP_CLAUDE_BIN", raising=False)
    monkeypatch.setenv("PATH", os.pathsep.join([str(wrappers), str(real.parent)]))
    monkeypatch.setenv("RECURSION_TRACE", str(trace))
    return wrapper, real, trace


@pytest.fixture
def signed_in_profile(manager):
    profile = session_dir_for(manager.switcher.backup_dir, ACCOUNT_NUM, ACCOUNT_EMAIL)
    profile.mkdir(parents=True)
    (profile / ".credentials.json").write_text(CREDS)
    (profile / ".claude.json").write_text(CONFIG)
    return profile


def signed_in_result():
    return SimpleNamespace(returncode=0, stdout=json.dumps({
        "loggedIn": True, "authMethod": "claude.ai",
        "email": ACCOUNT_EMAIL, "orgId": ORG_UUID,
    }))


class Handoff(Exception):
    def __init__(self, binary, argv, env):
        self.binary, self.argv, self.env = binary, argv, env


def test_default_launch_skips_bounded_recursive_wrapper(manager, wrapper_path, monkeypatch):
    wrapper, real, trace = wrapper_path

    def exec_at_os_boundary(binary, argv, env):
        if binary == str(wrapper):
            result = subprocess.run(argv, env=env, timeout=3)
            assert result.returncode == 79
        raise Handoff(binary, argv, env)

    monkeypatch.setattr(os, "execvpe", exec_at_os_boundary)
    with pytest.raises(Handoff) as caught:
        manager.exec_default(["--resume"])
    assert caught.value.binary == str(real)
    assert caught.value.argv == [str(real), "--resume"]
    assert not trace.exists(), "cswap-calling wrapper was executed"


def test_session_launch_skips_bounded_recursive_wrapper(
    manager, signed_in_profile, wrapper_path, monkeypatch,
):
    wrapper, real, trace = wrapper_path
    real_run = subprocess.run

    def exec_at_os_boundary(binary, argv, env):
        if binary == str(wrapper):
            assert real_run(argv, env=env, timeout=3).returncode == 79
        raise Handoff(binary, argv, env)

    monkeypatch.setattr(os, "execvpe", exec_at_os_boundary)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: signed_in_result())
    with pytest.raises(Handoff) as caught:
        manager.run("2", ["--resume"], share=False)
    assert caught.value.binary == str(real)
    assert caught.value.argv == [str(real), "--resume"]
    assert caught.value.env["CLAUDE_CONFIG_DIR"] == str(signed_in_profile)
    assert not trace.exists(), "cswap-calling wrapper was executed"


def test_probe_skips_bounded_recursive_wrapper(
    manager, signed_in_profile, wrapper_path, monkeypatch,
):
    wrapper, real, trace = wrapper_path
    real_run = subprocess.run

    def probe_at_os_boundary(argv, **kwargs):
        if argv[0] == str(wrapper):
            return real_run(argv, **{**kwargs, "timeout": 3})
        assert argv == [str(real), "auth", "status", "--json"]
        assert kwargs["env"]["CLAUDE_CONFIG_DIR"] == str(signed_in_profile)
        return signed_in_result()

    monkeypatch.setattr(subprocess, "run", probe_at_os_boundary)
    assert manager._session_validity(signed_in_profile, ACCOUNT_EMAIL, ORG_UUID) == "valid"
    assert not trace.exists(), "cswap-calling wrapper was executed by probe"


def npm_cli(root: Path) -> Path:
    package = root / "node_modules" / "@anthropic-ai" / "claude-code"
    package.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({
        "name": "@anthropic-ai/claude-code", "bin": {"claude": "cli.js"},
    }))
    cli = package / "cli.js"
    cli.write_text('#!/usr/bin/env node\nconsole.log("Claude Code");\n')
    cli.chmod(0o755)
    return cli


@pytest.mark.skipif(os.name == "nt", reason="POSIX npm symlink; Windows uses .cmd")
def test_npm_javascript_install_is_kept_but_unidentified_script_is_skipped(tmp_path, monkeypatch):
    cli = npm_cli(tmp_path / "npm")
    bindir = tmp_path / "npm" / "bin"
    bindir.mkdir()
    launcher = bindir / "claude"
    launcher.symlink_to(cli)
    monkeypatch.setenv("PATH", str(bindir))
    assert resolve_claude_binary() == str(launcher)
    (cli.parent / "package.json").write_text('{"name": "other-package"}')
    with pytest.raises(SessionError, match="safe.*claude"):
        resolve_claude_binary()


def test_windows_npm_cmd_shim_is_kept_and_cswap_cmd_is_rejected(tmp_path, monkeypatch):
    cli = npm_cli(tmp_path / "npm")
    launcher = tmp_path / "npm" / "claude.cmd"
    launcher.write_text(
        '@ECHO off\n'
        'SET dp0=%~dp0\n'
        '"%dp0%\\node.exe" "%dp0%\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*\n'
    )
    launcher.chmod(0o755)
    monkeypatch.setenv("CSWAP_CLAUDE_BIN", str(launcher))
    assert resolve_claude_binary() == str(launcher)
    launcher.write_text(launcher.read_text() + '\ncswap run 10 -- %*\n')
    with pytest.raises(SessionError, match="CSWAP_CLAUDE_BIN"):
        resolve_claude_binary()
    launcher.write_text('@echo off\ncswap run 10 -- %*\n')
    with pytest.raises(SessionError):
        resolve_claude_binary()
    assert cli.exists()


@pytest.mark.parametrize("route", ["session", "default", "probe"])
def test_only_wrapper_refuses_without_spawning_or_damaging_profile(
    manager, signed_in_profile, wrapper_path, monkeypatch, route,
):
    wrapper, real, trace = wrapper_path
    real.unlink()
    before = {p.name: p.read_bytes() for p in signed_in_profile.iterdir()}

    def forbidden_spawn(*a, **k):
        pytest.fail("no executable is safe; nothing may be spawned")

    monkeypatch.setattr(subprocess, "run", forbidden_spawn)
    monkeypatch.setattr(os, "execvpe", forbidden_spawn)
    if route == "probe":
        assert manager._session_validity(signed_in_profile, ACCOUNT_EMAIL, ORG_UUID) == "unreachable"
    else:
        with pytest.raises(SessionError, match="CSWAP_CLAUDE_BIN") as caught:
            if route == "session":
                manager.run("2", [])
            else:
                manager.exec_default([])
        assert str(wrapper) in str(caught.value)
    assert {p.name: p.read_bytes() for p in signed_in_profile.iterdir()} == before
    assert not trace.exists()


def test_native_installer_symlink_is_found_even_when_not_on_path(tmp_path, monkeypatch):
    target = native_cli(Path.home() / ".local" / "share" / "claude" / "versions" / "2.1.175")
    launcher = Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(target)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert resolve_claude_binary() == str(launcher)


@pytest.mark.parametrize("magic", [b"\x7fELF", b"MZ", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"])
def test_native_platform_formats_and_relative_path_entries(tmp_path, monkeypatch, magic):
    cli = native_cli(tmp_path / "bin" / ("claude.exe" if os.name == "nt" else "claude"))
    cli.write_bytes(magic + b"\0" * 60)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "bin")
    assert resolve_claude_binary() == str(cli)


@pytest.mark.parametrize("route", ["session", "default", "probe"])
def test_override_is_shared_by_all_launches_and_probe(
    manager, signed_in_profile, wrapper_path, monkeypatch, route,
):
    _, real, _ = wrapper_path
    pinned = native_cli(real.parent / "pinned")
    monkeypatch.setenv("CSWAP_CLAUDE_BIN", str(pinned))

    def exec_at_os_boundary(binary, argv, env):
        raise Handoff(binary, argv, env)

    def probe_at_os_boundary(argv, **kwargs):
        assert argv[0] == str(pinned)
        return signed_in_result()

    monkeypatch.setattr(os, "execvpe", exec_at_os_boundary)
    monkeypatch.setattr(subprocess, "run", probe_at_os_boundary)
    if route == "probe":
        assert manager._session_validity(signed_in_profile, ACCOUNT_EMAIL, ORG_UUID) == "valid"
    else:
        with pytest.raises(Handoff) as caught:
            if route == "session":
                manager.run("2", [], share=False)
            else:
                manager.exec_default([])
        assert caught.value.binary == str(pinned)


def test_absolute_override_wins_and_invalid_override_never_falls_back(wrapper_path, monkeypatch):
    wrapper, real, _ = wrapper_path
    override = native_cli(real.parent / "pinned-claude")
    monkeypatch.setenv("CSWAP_CLAUDE_BIN", str(override))
    assert resolve_claude_binary() == str(override)
    for invalid in (str(wrapper), "claude", "", str(real.parent / "missing")):
        monkeypatch.setenv("CSWAP_CLAUDE_BIN", invalid)
        with pytest.raises(SessionError, match="CSWAP_CLAUDE_BIN"):
            resolve_claude_binary()
