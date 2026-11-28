"""Standalone CLIs that live in ~/.local/bin (or ~/.bun/bin).

Updates use each tool's own updater (``uv self update``, ``claude update``,
``codex update``, ``agy update``, ...) and only for a copy the native
installer put there (see `BinaryTask.probe`). ruff has no updater, so its
installer is re-run.

Busy policies follow how each vendor replaces its files:

* uv, ruff, prek (cargo-dist): the new binary is written beside the old one
  and ``mv``-ed over it. A running process keeps the old inode.
* claude: versions live in ~/.local/share/claude/versions/<v>; the launcher
  symlink is swapped. ``claude update`` keeps the two newest superseded
  versions, so the task removes them.
* codex: releases live in ~/.codex/packages/*/releases/<v>; ``current`` is
  swapped with an atomic ``mv -T`` of a symlink.
* agy: ``agy update`` renames the running binary to ``agy.<ts>.old``.
* bun: ``bun upgrade`` renames the new binary into place.

So all of them can update under a running session; the session keeps the
version it started with. Set ``when_busy = "skip"`` per task to be stricter.
"""

import contextlib
import fcntl
import os
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, override

from upkeep.config import BusyPolicy
from upkeep.model import TaskInfo
from upkeep.procs import ProcessTable, ProcMatcher, describe
from upkeep.tasks.base import VERSION, BinaryTask, TaskContext

if TYPE_CHECKING:
    from collections.abc import Generator

    from upkeep.host import Host

ATOMIC = "installer swaps files atomically; running sessions keep their version"
CARGO_DIST = frozenset({"cargo-dist"})  # shared receipt dir and ~/.local/bin/env
CARGO_DIST_DIRS = (".local/bin", ".cargo/bin")  # the latter when CARGO_HOME was set


class CargoDistTask(BinaryTask):
    """uv and prek: ``<tool> self update`` needs the receipt the installer
    wrote; without one, re-running the installer updates and restores it."""

    def receipt(self, host: Host) -> Path:
        return host.config_dir.parent / self.binary / f"{self.binary}-receipt.json"

    @override
    async def update(self, ctx: TaskContext) -> str | None:
        if not self.receipt(ctx.host).is_file():
            ctx.log(f"no install receipt at {self.receipt(ctx.host)}; re-running the installer")
            return await self.install(ctx)
        _ = await ctx.run(self.binary, "self", "update")
        return None


class Uv(CargoDistTask):
    def __init__(self) -> None:
        super().__init__(
            TaskInfo(
                id="uv",
                title="uv",
                summary="uv self update, then uv cache prune",
                resources=CARGO_DIST,
                when_busy=BusyPolicy.ALLOW,
                busy_note=ATOMIC,
            ),
            binary="uv",
            install_url="https://astral.sh/uv/install.sh",
            native_dirs=CARGO_DIST_DIRS,
        )

    @override
    async def update(self, ctx: TaskContext) -> str | None:
        message = await super().update(ctx)
        await self.prune_cache(ctx)
        return message

    async def prune_cache(self, ctx: TaskContext) -> None:
        """``uv cache prune``: drop cache entries nothing refers to any more.

        uv waits for every other uv process before it prunes, and upkeep runs
        under ``uv run``, so a plain prune would wait for upkeep itself. The
        in-use check is made here instead and the prune is forced.
        """
        listing = await ctx.query("uv", "cache", "dir")
        cache = Path(listing.text.strip())
        if not listing.ok or not cache.is_absolute():
            return
        matcher = ProcMatcher(names=frozenset({"uv", "uvx"}), dirs=(cache, cache.resolve()))
        users = ctx.processes().matching(matcher)
        if users:
            ctx.log(f"keeping the uv cache: in use by {describe(users)}")
            return
        _ = await ctx.run("uv", "cache", "prune", "--force", check=False)


class Ruff(BinaryTask):
    def __init__(self) -> None:
        super().__init__(
            TaskInfo(
                id="ruff",
                title="ruff",
                summary="re-run the standalone installer",
                resources=CARGO_DIST,
                when_busy=BusyPolicy.ALLOW,
                busy_note=ATOMIC,
            ),
            binary="ruff",
            install_url="https://astral.sh/ruff/install.sh",
            native_dirs=CARGO_DIST_DIRS,
        )

    @override
    async def update(self, ctx: TaskContext) -> str | None:
        return await self.install(ctx)


class Prek(CargoDistTask):
    def __init__(self) -> None:
        super().__init__(
            TaskInfo(
                id="prek",
                title="prek",
                summary="prek self update",
                after=("uv",),
                resources=CARGO_DIST,
                when_busy=BusyPolicy.ALLOW,
                busy_note=ATOMIC,
            ),
            binary="prek",
            install_url="https://github.com/j178/prek/releases/latest/download/prek-installer.sh",
            native_dirs=CARGO_DIST_DIRS,
        )


class Bun(BinaryTask):
    def __init__(self) -> None:
        super().__init__(
            TaskInfo(
                id="bun",
                title="bun",
                summary="bun upgrade",
                when_busy=BusyPolicy.ALLOW,
                busy_note="bun upgrade renames the new binary into place",
            ),
            binary="bun",
            install_url="https://bun.sh/install",
            interpreter="bash",
            native_dirs=(".bun/bin",),
        )

    @override
    async def update(self, ctx: TaskContext) -> str | None:
        _ = await ctx.run("bun", "upgrade")
        return None


# <version>.lock, or <version>#<pid>.lock for each running session.
CLAUDE_LOCK = re.compile(r"^(.+?)(?:#\d+)?\.lock$")


class Claude(BinaryTask):
    def __init__(self) -> None:
        super().__init__(
            TaskInfo(
                id="claude",
                title="claude",
                summary="claude update, then prune superseded versions",
                when_busy=BusyPolicy.ALLOW,
                busy_note="versions are side by side; the launcher symlink is swapped",
            ),
            binary="claude",
            install_url="https://claude.ai/install.sh",
            interpreter="bash",
            native_dirs=(".local/bin", ".local/share/claude"),
        )

    @override
    def busy_matcher(self, host: Host) -> ProcMatcher:
        # The exe is named after its version, so match on the versions dir too.
        return ProcMatcher(
            names=frozenset({"claude"}),
            dirs=(self.versions_dir(host),),
        )

    @override
    async def update(self, ctx: TaskContext) -> str | None:
        _ = await ctx.run("claude", "update")
        return self.prune(ctx)

    @staticmethod
    def versions_dir(host: Host) -> Path:
        return host.home / ".local" / "share" / "claude" / "versions"

    def prune(self, ctx: TaskContext) -> str | None:
        """Delete versions the launcher no longer links to, unless still in use.

        ``claude update`` keeps the two newest superseded versions (~400 MB
        each). Like Claude's own cleanup, this keeps what a lock file names:
        a session running that version, or an installer still activating it.
        """
        versions = self.versions_dir(ctx.host)
        launcher = ctx.host.local_bin / self.binary
        # In this order: a version installed meanwhile is locked until it is active.
        found = sorted(p for p in _children(versions) if VERSION.fullmatch(p.name))
        locks = _children(ctx.host.home / ".local" / "state" / "claude" / "locks")
        locked = {m.group(1) for p in locks if (m := CLAUDE_LOCK.match(p.name))}
        active = launcher.resolve()
        if not (launcher.is_symlink() and active.is_file() and active.parent == versions.resolve()):
            ctx.log(f"keeping old versions: {launcher} is not a link into {versions}")
            return None
        procs = ctx.processes()
        unplaced = [p for p in procs.matching(self.busy_matcher(ctx.host)) if not p.paths()]
        if unplaced:  # a claude we cannot tie to a version: it may run any of them
            ctx.log(f"keeping old versions: cannot tell which version {describe(unplaced)} runs")
            return None
        removed: list[str] = []
        for version in found:
            if version.is_symlink() or not version.is_file() or version.resolve() == active:
                continue
            if version.name in locked:
                ctx.log(f"keeping {version.name}: locked by a session or an installer")
                continue
            paths = {str(version), str(version.resolve())}
            if any(not paths.isdisjoint(p.paths()) for p in procs.procs):
                ctx.log(f"keeping {version.name}: still running")
                continue
            if ctx.dry_run:
                ctx.log(f"[dry-run] would remove version {version.name}")
                continue
            ctx.log(f"removing old version {version.name}")
            version.unlink(missing_ok=True)  # Claude's own cleanup may get there first
            removed.append(version.name)
        return f"pruned {len(removed)} old version(s)" if removed else None


def _children(directory: Path) -> list[Path]:
    try:
        return list(directory.iterdir())
    except OSError:
        return []


class Codex(BinaryTask):
    def __init__(self) -> None:
        super().__init__(
            TaskInfo(
                id="codex",
                title="codex",
                summary="codex update, then prune unused releases",
                when_busy=BusyPolicy.ALLOW,
                busy_note="releases are side by side; `current` is swapped atomically",
            ),
            binary="codex",
            install_url="https://chatgpt.com/codex/install.sh",
            native_dirs=(".local/bin", ".codex/packages"),
        )

    @staticmethod
    def packages_dir(host: Host) -> Path:
        return host.home / ".codex" / "packages"

    @override
    def busy_matcher(self, host: Host) -> ProcMatcher:
        return ProcMatcher(names=frozenset({"codex"}), dirs=(self.packages_dir(host),))

    @override
    async def update(self, ctx: TaskContext) -> str | None:
        _ = await ctx.run("codex", "update")
        return self.prune(ctx)

    def prune(self, ctx: TaskContext) -> str | None:
        """Delete releases `current` no longer points at, unless still running.

        The installer never prunes; each release is ~300 MB.
        """
        procs = ctx.processes()
        unplaced = [p for p in procs.matching(self.busy_matcher(ctx.host)) if not p.paths()]
        if unplaced:  # a codex we cannot tie to a release: it may use any of them
            ctx.log(f"keeping old releases: cannot tell which release {describe(unplaced)} runs")
            return None
        removed: list[str] = []
        for root in sorted(self.packages_dir(ctx.host).glob("*/")):
            current = root / "current"
            if not current.exists():
                continue
            with try_lock(root / "install.lock") as locked:
                if not locked:
                    ctx.log(f"keeping {root.name} releases: its installer is running")
                    continue
                removed += self._prune_root(ctx, root, procs)
        return f"pruned {len(removed)} old release(s)" if removed else None

    def _prune_root(self, ctx: TaskContext, root: Path, procs: ProcessTable) -> list[str]:
        removed: list[str] = []
        active = (root / "current").resolve()
        for release in sorted((root / "releases").glob("*/")):
            if release.resolve() == active:
                continue
            users = procs.matching(ProcMatcher(dirs=(release, release.resolve())))
            if users:
                ctx.log(f"keeping {root.name}/{release.name}: still running")
                continue
            if ctx.dry_run:
                ctx.log(f"[dry-run] would remove {root.name}/{release.name}")
                continue
            ctx.log(f"removing old {root.name} release {release.name}")
            shutil.rmtree(release)
            removed.append(release.name)
        return removed


@contextlib.contextmanager
def try_lock(path: Path) -> Generator[bool]:
    """Non-blocking flock on an installer's lock file; yields whether we got it."""
    if not path.exists():
        yield True
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


OLD_AGY = re.compile(r"^agy\.\d+\.old$")


class Agy(BinaryTask):
    def __init__(self) -> None:
        super().__init__(
            TaskInfo(
                id="agy",
                title="agy",
                summary="agy update, then remove superseded binaries",
                when_busy=BusyPolicy.ALLOW,
                busy_note="agy update renames the old binary aside",
            ),
            binary="agy",
            install_url="https://antigravity.google/cli/install.sh",
            interpreter="bash",
        )

    @override
    async def update(self, ctx: TaskContext) -> str | None:
        _ = await ctx.run("agy", "update")
        return self.prune(ctx)

    def prune(self, ctx: TaskContext) -> str | None:
        """Remove the ``agy.<ts>.old`` files ``agy update`` leaves behind.

        macOS reports a renamed binary by its original path, so an old file
        cannot be tied to a process; keep all of them while any agy runs.
        """
        binary = ctx.host.which("agy")
        if binary is None:
            return None
        stale = sorted(p for p in binary.parent.iterdir() if OLD_AGY.match(p.name))
        if not stale:
            return None
        if ctx.processes().matching(self.busy_matcher(ctx.host)):
            ctx.log(f"keeping {len(stale)} old agy binaries: agy is running")
            return None
        for path in stale:
            if ctx.dry_run:
                ctx.log(f"[dry-run] would remove {path}")
            else:
                ctx.log(f"removing {path}")
                path.unlink(missing_ok=True)
        noun = "binary" if len(stale) == 1 else "binaries"
        return f"{'would remove' if ctx.dry_run else 'removed'} {len(stale)} old {noun}"
