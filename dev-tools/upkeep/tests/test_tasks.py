"""The tasks that delete files or hold packages back, against a fake host."""

import asyncio
import fcntl
import json
import os
import tomllib
from dataclasses import replace
from typing import TYPE_CHECKING, override

import pytest

from upkeep import layout
from upkeep.config import TaskSettings, parse
from upkeep.execute import CommandResult
from upkeep.model import Presence, Skip, TaskFailed
from upkeep.procs import Proc, ProcessTable
from upkeep.tasks import builtin_tasks, check_config, is_enabled
from upkeep.tasks.base import TaskContext
from upkeep.tasks.brew import Brew
from upkeep.tasks.bun import DEFAULT_GLOBALS, BunGlobals
from upkeep.tasks.extras import (
    USABLE_PYTHON,
    AgentBrowser,
    T3AntigravityAcp,
    T3AntigravityAcpGateway,
)
from upkeep.tasks.standalone import Agy, Claude, Codex, Uv

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from upkeep.host import Host


class FakeContext(TaskContext):
    """Records commands instead of running them; queries get canned output."""

    lines: list[str]
    commands: list[tuple[str, ...]]
    replies: dict[tuple[str, ...], str]
    table: ProcessTable

    def __init__(
        self,
        host: Host,
        *,
        procs: Sequence[Proc] = (),
        dry_run: bool = False,
        force: bool = False,
        replies: Mapping[tuple[str, ...], str] | None = None,
    ) -> None:
        self.lines = []
        self.commands = []
        self.replies = dict(replies or {})
        self.table = ProcessTable(tuple(procs))
        super().__init__(
            host=host,
            env={},
            settings=TaskSettings(),
            dry_run=dry_run,
            force=force,
            sink=self.lines.append,
            snapshot=lambda: self.table,
        )

    @override
    async def run(
        self,
        *argv: str | Path,
        check: bool = True,
        mutates: bool = True,
        extra_env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
    ) -> CommandResult:
        args = tuple(str(a) for a in argv)
        self.commands.append(args)
        return CommandResult(args, 0, ())

    @override
    async def query(self, *argv: str | Path) -> CommandResult:
        args = tuple(str(a) for a in argv)
        return CommandResult(args, 0, tuple(self.replies.get(args, "").splitlines()))


def running(exe: Path) -> Proc:
    return Proc.create(pid=4242, ppid=1, exe=str(exe), argv=(str(exe),))


# ------------------------------------------------------------------ codex


def codex_root(host: Host, *releases: str, current: str) -> Path:
    root = Codex.packages_dir(host) / "standalone"
    for name in releases:
        (root / "releases" / name / "bin").mkdir(parents=True)
        _ = (root / "releases" / name / "bin" / "codex").write_text("")
    (root / "current").symlink_to(root / "releases" / current)
    return root


def remaining(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "releases").iterdir())


def test_codex_prune_keeps_current_and_releases_in_use(host: Host) -> None:
    root = codex_root(host, "0.1", "0.2", "0.3", current="0.3")
    ctx = FakeContext(host, procs=[running(root / "releases/0.2/bin/codex")])
    assert Codex().prune(ctx) == "pruned 1 old release(s)"
    assert remaining(root) == ["0.2", "0.3"]


def test_codex_prune_dry_run_removes_nothing(host: Host) -> None:
    root = codex_root(host, "0.1", "0.2", current="0.2")
    ctx = FakeContext(host, dry_run=True)
    assert Codex().prune(ctx) is None
    assert remaining(root) == ["0.1", "0.2"]
    assert any("would remove standalone/0.1" in line for line in ctx.lines)


def test_codex_prune_waits_for_an_unplaced_codex(host: Host) -> None:
    root = codex_root(host, "0.1", "0.2", current="0.2")
    pathless = Proc(pid=4242, ppid=1, exe="", argv=("codex",))  # no path to tie it to
    assert Codex().prune(FakeContext(host, procs=[pathless])) is None
    assert remaining(root) == ["0.1", "0.2"]


def test_codex_prune_skips_a_root_whose_installer_runs(host: Host) -> None:
    root = codex_root(host, "0.1", "0.2", current="0.2")
    lock = root / "install.lock"
    _ = lock.write_text("")
    fd = os.open(lock, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert Codex().prune(FakeContext(host)) is None
    finally:
        os.close(fd)
    assert remaining(root) == ["0.1", "0.2"]
    assert Codex().prune(FakeContext(host)) == "pruned 1 old release(s)"


# ----------------------------------------------------------------- claude


def claude_home(host: Host, *versions: str, active: str) -> Path:
    root = Claude.versions_dir(host)
    root.mkdir(parents=True)
    for name in versions:
        _ = (root / name).write_text("binary")
        (root / name).chmod(0o755)
    host.local_bin.mkdir(parents=True)
    (host.local_bin / "claude").symlink_to(root / active)
    return root


def names(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


def test_claude_update_prunes_all_but_the_launcher_target_and_versions_in_use(host: Host) -> None:
    root = claude_home(host, "2.1.329", "2.1.330", "2.1.331", "2.1.332", active="2.1.331")
    _ = (root / "2.1.333.tmp.4242.1795889828723").write_text("")  # an install in flight
    ctx = FakeContext(host, procs=[running(root / "2.1.330")])
    assert asyncio.run(Claude().update(ctx)) == "pruned 2 old version(s)"
    assert ctx.commands == [("claude", "update")]
    assert names(root) == ["2.1.330", "2.1.331", "2.1.333.tmp.4242.1795889828723"]
    assert any("keeping 2.1.330: still running" in line for line in ctx.lines)


def test_claude_prune_keeps_versions_a_lock_file_names(host: Host) -> None:
    root = claude_home(host, "2.1.330", "2.1.331", "2.1.332", active="2.1.332")
    locks = host.home / ".local" / "state" / "claude" / "locks"
    locks.mkdir(parents=True)
    _ = (locks / "2.1.330.lock").write_text("{}")  # an installer, or the first session
    _ = (locks / "2.1.331#4242.lock").write_text("{}")  # one session's own lock
    assert Claude().prune(FakeContext(host)) is None
    assert names(root) == ["2.1.330", "2.1.331", "2.1.332"]
    (locks / "2.1.330.lock").unlink()
    assert Claude().prune(FakeContext(host)) == "pruned 1 old version(s)"
    assert names(root) == ["2.1.331", "2.1.332"]


def test_claude_prune_dry_run_removes_nothing(host: Host) -> None:
    root = claude_home(host, "2.1.331", "2.1.332", active="2.1.332")
    ctx = FakeContext(host, dry_run=True)
    assert Claude().prune(ctx) is None
    assert names(root) == ["2.1.331", "2.1.332"]
    assert any("would remove version 2.1.331" in line for line in ctx.lines)


def test_claude_prune_needs_a_launcher_that_links_into_versions(host: Host) -> None:
    root = claude_home(host, "2.1.331", "2.1.332", active="2.1.332")
    launcher = host.local_bin / "claude"
    for replacement in ("wrapper", "elsewhere", "dangling"):
        launcher.unlink()
        if replacement == "wrapper":  # someone else's script: Claude skips its cleanup too
            _ = launcher.write_text("#!/bin/sh\n")
        elif replacement == "elsewhere":
            _ = (host.home / "claude-copy").write_text("binary")
            launcher.symlink_to(host.home / "claude-copy")
        else:
            launcher.symlink_to(root / "2.1.999")
        ctx = FakeContext(host)
        assert Claude().prune(ctx) is None
        assert any("is not a link into" in line for line in ctx.lines)
        assert names(root) == ["2.1.331", "2.1.332"]


def test_claude_prune_waits_for_an_unplaced_claude(host: Host) -> None:
    root = claude_home(host, "2.1.331", "2.1.332", active="2.1.332")
    pathless = Proc(pid=4242, ppid=1, exe="", argv=("claude",))  # no path to tie it to
    assert Claude().prune(FakeContext(host, procs=[pathless])) is None
    assert names(root) == ["2.1.331", "2.1.332"]


# ---------------------------------------------------------- agent-browser


def browser_builds(host: Host, *builds: str, empty: Sequence[str] = ()) -> Path:
    root = AgentBrowser.browsers_dir(host)
    for name in (*builds, *empty):
        (root / name).mkdir(parents=True)
        if name not in empty:
            _ = (root / name / "chrome").write_text("")
    return root


def test_agent_browser_update_prunes_all_but_the_newest_build_and_builds_in_use(
    host: Host,
) -> None:
    # .88 sorts above .136 by name, which is how the CLI picks; .136 is the newer one.
    root = browser_builds(
        host,
        "chrome-158.0.8127.36",
        "chrome-158.0.8127.88",
        "chrome-158.0.8127.136",
        "chrome-99.0.1.1",
    )
    (root / "chrome-notes").mkdir()
    ctx = FakeContext(host, procs=[running(root / "chrome-158.0.8127.36" / "chrome")])
    assert asyncio.run(AgentBrowser().update(ctx)) == "pruned 2 old build(s)"
    assert ctx.commands == [("agent-browser", "install")]
    assert names(root) == ["chrome-158.0.8127.136", "chrome-158.0.8127.36", "chrome-notes"]


def test_agent_browser_prune_keeps_everything_while_the_newest_build_is_incomplete(
    host: Host,
) -> None:
    root = browser_builds(host, "chrome-158.0.8127.88", empty=["chrome-159.0.8200.10"])
    ctx = FakeContext(host)
    assert AgentBrowser().prune(ctx) is None
    assert names(root) == ["chrome-158.0.8127.88", "chrome-159.0.8200.10"]
    assert any("chrome-159.0.8200.10 holds no browser" in line for line in ctx.lines)


def test_agent_browser_prune_dry_run_removes_nothing(host: Host) -> None:
    root = browser_builds(host, "chrome-158.0.8127.36", "chrome-158.0.8127.88")
    ctx = FakeContext(host, dry_run=True)
    assert AgentBrowser().prune(ctx) is None
    assert names(root) == ["chrome-158.0.8127.36", "chrome-158.0.8127.88"]
    assert any("would remove chrome-158.0.8127.36" in line for line in ctx.lines)


# ----------------------------------------------------------- antigravity acp


def acp_root(host: Host, *releases: str, current: str, previous: str) -> Path:
    root = T3AntigravityAcp.install_root(host)
    for name in releases:
        (root / "releases" / name).mkdir(parents=True)
        _ = (root / "releases" / name / "agy_acp_server.par").write_text("")
    (root / "releases" / ".staging-1.6.0-abc").mkdir()
    (root / "antigravity-acp-current").symlink_to(f"releases/{current}")
    (root / "antigravity-acp-previous").symlink_to(f"releases/{previous}")
    return root


def test_acp_prune_keeps_only_current_running_and_staging(host: Host) -> None:
    root = acp_root(
        host, "1.3.0-x", "1.4.0-x", "1.4.1-x", "1.5.0-x", current="1.5.0-x", previous="1.4.1-x"
    )
    ctx = FakeContext(host, procs=[running(root / "releases/1.4.0-x/agy_acp_server.par")])
    assert T3AntigravityAcp().prune(ctx) == "pruned 2 old release(s)"
    assert remaining(root) == [".staging-1.6.0-abc", "1.4.0-x", "1.5.0-x"]
    # The rollback link went with its release instead of dangling.
    assert not (root / "antigravity-acp-previous").is_symlink()
    assert (root / "antigravity-acp-current").resolve() == root / "releases" / "1.5.0-x"


def test_acp_prune_keeps_a_previous_release_that_still_runs(host: Host) -> None:
    root = acp_root(host, "1.4.1-x", "1.5.0-x", current="1.5.0-x", previous="1.4.1-x")
    ctx = FakeContext(host, procs=[running(root / "releases/1.4.1-x/agy_acp_server.par")])
    assert T3AntigravityAcp().prune(ctx) is None
    assert remaining(root) == [".staging-1.6.0-abc", "1.4.1-x", "1.5.0-x"]
    assert (root / "antigravity-acp-previous").resolve() == root / "releases" / "1.4.1-x"
    dry = FakeContext(host, procs=ctx.table.procs, dry_run=True)
    assert T3AntigravityAcp().prune(dry) is None
    assert not any("antigravity-acp-previous" in line for line in dry.lines)


def test_acp_prune_keeps_everything_without_an_active_release(host: Host) -> None:
    root = acp_root(host, "1.4.0-x", "1.5.0-x", current="1.5.0-x", previous="1.4.0-x")
    (root / "releases" / "1.3.0-x").symlink_to(root / "releases" / "1.4.0-x")
    (root / "antigravity-acp-current").unlink()
    (root / "antigravity-acp-current").symlink_to("releases/gone")
    assert T3AntigravityAcp().prune(FakeContext(host)) is None
    assert remaining(root) == [".staging-1.6.0-abc", "1.3.0-x", "1.4.0-x", "1.5.0-x"]
    (root / "antigravity-acp-current").unlink()
    (root / "antigravity-acp-current").symlink_to("releases/1.4.0-x")
    assert T3AntigravityAcp().prune(FakeContext(host)) == "pruned 1 old release(s)"
    assert remaining(root) == [".staging-1.6.0-abc", "1.3.0-x", "1.4.0-x"]


def test_acp_prune_waits_for_a_running_updater(host: Host) -> None:
    root = acp_root(host, "1.4.0-x", "1.4.1-x", "1.5.0-x", current="1.5.0-x", previous="1.4.1-x")
    fd = os.open(root / ".antigravity-acp.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert T3AntigravityAcp().prune(FakeContext(host)) is None
    finally:
        os.close(fd)
    assert "1.4.0-x" in remaining(root)
    ctx = FakeContext(host, dry_run=True)
    assert T3AntigravityAcp().prune(ctx) is None
    assert any("would remove 1.4.0-x" in line for line in ctx.lines)
    assert any("would remove 1.4.1-x" in line for line in ctx.lines)
    assert "[dry-run] would remove antigravity-acp-previous" in ctx.lines
    assert remaining(root) == [".staging-1.6.0-abc", "1.4.0-x", "1.4.1-x", "1.5.0-x"]
    assert (root / "antigravity-acp-previous").is_symlink()


# -------------------------------------------------------------------- agy


def agy_bin(host: Host) -> Path:
    host.local_bin.mkdir(parents=True)
    agy = host.local_bin / "agy"
    _ = agy.write_text("#!/bin/sh\n")
    agy.chmod(0o755)
    for name in ("agy.1761000000.old", "agy.1762000000.old", "agy.notes"):
        _ = (host.local_bin / name).write_text("")
    return agy


def test_agy_prune_removes_only_old_binaries(host: Host) -> None:
    agy = agy_bin(host)
    assert Agy().prune(FakeContext(host)) == "removed 2 old binaries"
    assert sorted(p.name for p in agy.parent.iterdir()) == ["agy", "agy.notes"]


def test_agy_prune_keeps_everything_while_agy_runs(host: Host) -> None:
    agy = agy_bin(host)
    assert Agy().prune(FakeContext(host, procs=[running(agy)])) is None
    assert Agy().prune(FakeContext(host, dry_run=True)) == "would remove 2 old binaries"
    assert len(list(agy.parent.glob("agy.*.old"))) == 2


# ------------------------------------------------------------------- brew

OUTDATED = json.dumps(
    {
        "formulae": [
            {"name": n, "installed_versions": ["1"], "current_version": "2", "pinned": False}
            for n in ("busy", "idle")
        ],
        "casks": [],
    }
)


def brew_context(host: Host, tmp_path: Path, *, force: bool = False) -> FakeContext:
    prefix = tmp_path / "brew"
    exe = prefix / "Cellar" / "busy" / "1" / "bin" / "busy"
    exe.parent.mkdir(parents=True)
    return FakeContext(
        replace(host, brew_prefix=prefix),
        procs=[running(exe)],
        force=force,
        replies={("brew", "outdated", "--json=v2"): OUTDATED},
    )


def test_brew_holds_back_packages_in_use(host: Host, tmp_path: Path) -> None:
    ctx = brew_context(host, tmp_path)
    summary = asyncio.run(Brew().update(ctx))
    assert ctx.commands == [
        ("brew", "update"),
        ("brew", "upgrade", "--formula", "idle"),
        ("brew", "cleanup", "idle"),
    ]
    assert summary == "upgraded 1: idle 1 → 2; held back (in use): busy"


def test_brew_force_upgrades_packages_in_use(host: Host, tmp_path: Path) -> None:
    ctx = brew_context(host, tmp_path, force=True)
    _ = asyncio.run(Brew().update(ctx))
    assert ("brew", "upgrade", "--formula", "busy", "idle") in ctx.commands


UP_TO_DATE = json.dumps({"formulae": [], "casks": []})


def brew_cache(host: Host, tmp_path: Path, *, procs: Sequence[Proc] = ()) -> FakeContext:
    """A Homebrew cache holding one bottle, one cask, and things that are not downloads."""
    cache = tmp_path / "cache"
    (cache / "downloads").mkdir(parents=True)
    (cache / "Cask").mkdir()
    (cache / "api").mkdir()
    _ = (cache / "api" / "formula.jws.json").write_text("{}")
    _ = (cache / "downloads" / "abc--jq--1.8.bottle.tar.gz").write_text("bottle")
    _ = (cache / "downloads" / "def--app.dmg").write_text("cask")
    (cache / "jq--1.8").symlink_to("downloads/abc--jq--1.8.bottle.tar.gz")
    (cache / "Cask" / "app--2").symlink_to("../downloads/def--app.dmg")
    return FakeContext(
        replace(host, brew_prefix=tmp_path / "brew"),
        procs=procs,
        replies={("brew", "outdated", "--json=v2"): UP_TO_DATE, ("brew", "--cache"): str(cache)},
    )


def test_brew_clears_downloads_and_their_links_but_no_old_kegs(host: Host, tmp_path: Path) -> None:
    ctx = brew_cache(host, tmp_path)
    assert asyncio.run(Brew().update(ctx)) == "everything up to date"
    assert ctx.commands == [("brew", "update")]  # no blanket `brew cleanup`
    cache = tmp_path / "cache"
    assert names(cache) == ["Cask", "api", "downloads"]
    assert names(cache / "downloads") == []
    assert names(cache / "Cask") == []
    assert names(cache / "api") == ["formula.jws.json"]


def test_brew_keeps_downloads_while_another_brew_runs_and_in_a_dry_run(
    host: Host, tmp_path: Path
) -> None:
    ruby = tmp_path / "brew/Homebrew/Library/Homebrew/vendor/portable-ruby/current/bin/ruby"
    ctx = brew_cache(host, tmp_path, procs=[running(ruby)])
    _ = asyncio.run(Brew().update(ctx))
    assert any("keeping the download cache: brew is running" in line for line in ctx.lines)
    ctx = FakeContext(ctx.host, dry_run=True, replies=ctx.replies)
    _ = asyncio.run(Brew().update(ctx))
    assert any("would remove 2 cached download(s)" in line for line in ctx.lines)
    assert names(tmp_path / "cache") == ["Cask", "api", "downloads", "jq--1.8"]
    assert len(names(tmp_path / "cache" / "downloads")) == 2


# -------------------------------------------------------------------- bun


def test_bun_globals_clears_the_cache_after_updating(host: Host) -> None:
    cache = host.home / ".bun" / "install" / "cache"
    ctx = FakeContext(host, replies={("bun", "pm", "cache"): str(cache)})
    _ = asyncio.run(BunGlobals().update(ctx))
    assert ctx.commands == [
        ("bun", "add", "-g", *DEFAULT_GLOBALS),
        ("bun", "update", "-g", "--latest"),
        ("bun", "pm", "cache", "rm"),
    ]
    unknown = FakeContext(host)  # bun cannot say where the cache is, so nothing checks its users
    _ = asyncio.run(BunGlobals().update(unknown))
    assert ("bun", "pm", "cache", "rm") not in unknown.commands
    # `bunx skills` fills the same cache from inside this run, where no process check sees it.
    assert "skills" in BunGlobals().info.after


def test_bun_globals_keeps_the_cache_while_bun_runs(host: Host) -> None:
    cache = host.home / ".bun" / "install" / "cache"
    bun = host.home / ".bun" / "bin" / "bun"
    installing = Proc.create(pid=4242, ppid=1, exe=str(bun), argv=("bun", "install"))
    # What `bunx serve` starts: node, running from inside the cache.
    tool = Proc.create(
        pid=4243,
        ppid=1,
        exe="/usr/bin/node",
        argv=("node", str(cache / ".bunx-1000" / "serve@14" / "node_modules" / ".bin" / "serve")),
    )
    for proc in (installing, tool):
        ctx = FakeContext(host, procs=[proc], replies={("bun", "pm", "cache"): str(cache)})
        _ = asyncio.run(BunGlobals().update(ctx))
        assert ("bun", "pm", "cache", "rm") not in ctx.commands
        assert any("keeping the bun cache: in use by" in line for line in ctx.lines)


# --------------------------------------------------------------------- uv


def uv_context(host: Host, *, procs: Sequence[Proc] = ()) -> FakeContext:
    receipt = Uv().receipt(host)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    _ = receipt.write_text("{}")
    cache = host.home / ".cache" / "uv"
    return FakeContext(host, procs=procs, replies={("uv", "cache", "dir"): str(cache)})


def test_uv_prunes_its_cache_after_updating(host: Host) -> None:
    ctx = uv_context(host)
    _ = asyncio.run(Uv().update(ctx))
    # --force: upkeep's own `uv run` holds the cache lock a plain prune waits for.
    assert ctx.commands == [("uv", "self", "update"), ("uv", "cache", "prune", "--force")]


def test_uv_keeps_its_cache_while_another_uv_runs(host: Host) -> None:
    uv = host.local_bin / "uv"
    session = Proc.create(pid=4242, ppid=1, exe=str(uv), argv=("uv", "run", "pytest"))
    # A tool `uvx` started, running from an environment inside the cache.
    tool = running(host.home / ".cache" / "uv" / "environments-v2" / "abc" / "bin" / "python")
    for proc in (session, tool):
        ctx = uv_context(host, procs=[proc])
        _ = asyncio.run(Uv().update(ctx))
        assert ctx.commands == [("uv", "self", "update")]
        assert any("keeping the uv cache: in use by" in line for line in ctx.lines)


# ------------------------------------------------------- antigravity gateway

SHIM_BODY = "print('shim v2')\n"
PYTHON = "/opt/python/bin/python3"


@pytest.fixture
def shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The checkout's copy of the gateway shim."""
    source = tmp_path / "antigravity_acp_gateway.py"
    _ = source.write_text("#!/usr/bin/env python3\n" + SHIM_BODY)
    monkeypatch.setattr(layout, "ACP_GATEWAY", source)
    return source


def gateway_host(host: Host, *, installed: str | None = None) -> Path:
    """An ACP install root, optionally with a shim already installed."""
    root = T3AntigravityAcp.install_root(host)
    root.mkdir(parents=True)
    _ = (root / "antigravity-acp").write_text("#!/bin/sh\n")
    if installed is not None:
        _ = (root / "antigravity-acp-gateway").write_text(installed)
    return root


def gateway_context(host: Host, *usable: str, python: str | None = None) -> FakeContext:
    ctx = FakeContext(host, replies={(p, "-c", USABLE_PYTHON): "True" for p in usable})
    if python is not None:
        ctx.settings = TaskSettings(extra={"python": python})
    return ctx


def install_command(source: Path, root: Path, python: str) -> tuple[str, ...]:
    return (python, "-I", str(source), "--install", "--python", python, "--install-root", str(root))


def test_gateway_probe_reports_each_missing_piece(host: Host, shim: Path) -> None:
    task = T3AntigravityAcpGateway()
    assert "ACP launcher" in task.probe(host).note
    root = gateway_host(host)
    probe = task.probe(host)
    assert probe.presence is Presence.MISSING
    assert "upkeep install t3-antigravity-acp-gateway" in probe.note
    _ = (root / "antigravity-acp-gateway").write_text("#!/x\n")
    assert task.probe(host).presence is Presence.INSTALLED
    shim.unlink()
    assert "shim not found" in task.probe(host).note


def test_gateway_installs_with_the_configured_python(host: Host, shim: Path) -> None:
    root = gateway_host(host)
    ctx = gateway_context(host, PYTHON, python=PYTHON)
    _ = asyncio.run(T3AntigravityAcpGateway().install(ctx))
    assert ctx.commands == [install_command(shim, root, PYTHON)]


@pytest.mark.usefixtures("shim")
def test_gateway_skips_reinstall_when_current(host: Host) -> None:
    _ = gateway_host(host, installed=f"#!{PYTHON} -I\n{SHIM_BODY}")
    ctx = gateway_context(host, PYTHON)
    _ = asyncio.run(T3AntigravityAcpGateway().update(ctx))
    assert ctx.commands == []


def test_gateway_reinstalls_when_the_checkout_changed(host: Host, shim: Path) -> None:
    root = gateway_host(host, installed=f"#!{PYTHON} -I\nprint('shim v1')\n")
    ctx = gateway_context(host, PYTHON)
    _ = asyncio.run(T3AntigravityAcpGateway().update(ctx))
    assert ctx.commands == [install_command(shim, root, PYTHON)]


def test_gateway_reinstalls_when_the_configured_python_changed(host: Host, shim: Path) -> None:
    root = gateway_host(host, installed=f"#!{PYTHON} -I\n{SHIM_BODY}")
    ctx = gateway_context(host, PYTHON, "/usr/bin/python3", python="/usr/bin/python3")
    _ = asyncio.run(T3AntigravityAcpGateway().update(ctx))
    assert ctx.commands == [install_command(shim, root, "/usr/bin/python3")]


@pytest.mark.usefixtures("shim")
def test_gateway_resolves_a_bare_configured_name(host: Host) -> None:
    host.local_bin.mkdir(parents=True)
    python = host.local_bin / "python3"
    _ = python.write_text("#!/bin/sh\n")
    python.chmod(0o755)
    _ = gateway_host(host, installed=f"#!{python} -I\n{SHIM_BODY}")
    ctx = gateway_context(host, str(python), python="python3")
    _ = asyncio.run(T3AntigravityAcpGateway().update(ctx))
    assert ctx.commands == []


def test_gateway_version_changes_with_the_interpreter(host: Host) -> None:
    root = gateway_host(host, installed=f"#!{PYTHON} -I\n{SHIM_BODY}")
    task, ctx = T3AntigravityAcpGateway(), FakeContext(host)
    before = asyncio.run(task.version(ctx))
    _ = (root / "antigravity-acp-gateway").write_text(f"#!/usr/bin/python3 -I\n{SHIM_BODY}")
    after = asyncio.run(task.version(ctx))
    assert before is not None
    assert after is not None
    assert before != after


@pytest.mark.usefixtures("shim")
def test_gateway_fails_without_a_usable_python(host: Host) -> None:
    _ = gateway_host(host, installed=f"#!{PYTHON} -I\nold\n")
    ctx = gateway_context(host)  # nothing answers as a 3.11+ non-venv Python
    with pytest.raises(TaskFailed, match=r"set tasks\.t3-antigravity-acp-gateway\.python"):
        _ = asyncio.run(T3AntigravityAcpGateway().update(ctx))
    assert ctx.commands == []


@pytest.mark.usefixtures("shim")
def test_gateway_install_needs_the_acp_launcher(host: Host) -> None:
    with pytest.raises(Skip, match="install t3-antigravity-acp first"):
        _ = asyncio.run(
            T3AntigravityAcpGateway().install(gateway_context(host, PYTHON, python=PYTHON))
        )


def test_gateway_is_off_by_default_and_takes_a_python_option() -> None:
    task = next(t for t in builtin_tasks() if t.info.id == "t3-antigravity-acp-gateway")
    assert not is_enabled(task, parse({}))
    config = parse(
        tomllib.loads(
            '[tasks.t3-antigravity-acp-gateway]\nenabled = true\npython = "/usr/bin/python3"'
        )
    )
    check_config(config)
    assert is_enabled(task, config)
    assert config.task("t3-antigravity-acp-gateway").string("python") == "/usr/bin/python3"
