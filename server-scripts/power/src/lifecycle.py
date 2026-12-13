"""Planned Docker host shutdown, reboot and startup."""

import fcntl
import json
import logging
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeIs, cast

import common
from common import discover

log = logging.getLogger()
UPS_MARKER = Path("/run/server-power-ups")


def check_power() -> None:
    if UPS_MARKER.exists():
        raise RuntimeError(
            f"UPS shutdown requested, planned work cancelled ({UPS_MARKER})"
        )


def request_ups_stop() -> None:
    # Serialize the marker with launch only. A stalled launch must not
    # indefinitely delay an emergency stop.
    with Path(common.__file__).open("rb") as guard:
        deadline = time.monotonic() + 1
        while True:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
        UPS_MARKER.touch()


def _command(*args: str) -> None:
    log.info("Running %s", " ".join(args))
    with Path(common.__file__).open("rb") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        check_power()
        process = subprocess.Popen(list(args))
    status = process.wait()
    if status:
        raise subprocess.CalledProcessError(status, args)


def _query(*args: str) -> str:
    # Rendered Compose configuration can include credentials. Keep it out of logs.
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True
    ).stdout


def _check_backups(files: list[Path]) -> None:
    # Only inspect locations where discovery found a runnable Compose file.
    for directory in {file.parent for file in files}:
        if "backup" in directory.name.lower():
            raise ValueError(
                f"Move backup directory outside the stacks tree: {directory}"
            )
        for path in directory.iterdir():
            name = path.name.lower()
            if (
                "compose" in name
                and (
                    "backup" in name
                    or ".bak" in name
                    or ".old" in name
                    or name.endswith((".orig", "~"))
                )
                and path.is_file()
            ):
                raise ValueError(f"Move Compose backup outside the stacks tree: {path}")


def _json_object(value: object) -> TypeIs[dict[str, object]]:
    # json.loads always produces string keys for JSON objects.
    return isinstance(value, dict)


def _check_owners(file: Path, containers: set[str]) -> None:
    raw = _query("compose", "-f", str(file), "config", "--format", "json")
    config = cast("object", json.loads(raw))
    if not _json_object(config):
        raise ValueError(f"Invalid Compose configuration for {file}")
    project, services = config.get("name"), config.get("services")
    if not isinstance(project, str) or not project or not _json_object(services):
        raise ValueError(f"Invalid Compose project or services for {file}")

    for service, spec in services.items():
        if not _json_object(spec):
            raise ValueError(f"Invalid Compose service in {file}")
        name = spec.get("container_name")
        if name is None:
            continue
        if not isinstance(name, str) or not name:
            raise ValueError(f"Invalid container name in {file}")
        if name in containers:
            labels = (
                '{{index .Config.Labels "com.docker.compose.project"}}/'
                '{{index .Config.Labels "com.docker.compose.service"}}'
            )
            actual = _query("inspect", "--format", labels, name).strip()
            if actual != f"{project}/{service}":
                raise RuntimeError(
                    f"{name} belongs to {actual}, but {file} expects {project}/{service}"
                )


def _preflight(stacks: Path) -> list[Path]:
    files = discover(stacks)
    _check_backups(files)
    if not files:
        raise ValueError(f"No Compose files found in {stacks}")
    _ = _query("info")
    containers = set(_query("ps", "-a", "--format", "{{.Names}}").splitlines())
    for file in files:
        _check_owners(file, containers)
    return files


def _wait_for(name: str) -> None:
    log.info("Waiting for %s to start", name)
    for attempt in range(60):
        if attempt:
            time.sleep(5)
        if name in _query("ps", "--format", "{{.Names}}").splitlines():
            time.sleep(10)  # Allow the running service to initialize.
            return
    raise RuntimeError(f"{name} did not start in time")


def _start(file: Path) -> None:
    stack = file.parent.name
    up = ["docker", "compose", "-f", str(file), "up", "-d"]
    if "000-caddy" in stack:
        _command(*up)
        _wait_for("caddy")
    elif "005-misc-software" in stack:
        _command(*up, "tautulli")
        time.sleep(15)
        _wait_for("tautulli")
        _command(*up, "tauticord")
        time.sleep(15)
        _command(*up)
        time.sleep(15)
    elif "plex-media-server" in stack:
        _command(*up)
        _wait_for("plex")
    elif stack == "011-ente":
        _command(*up, "--wait", "--wait-timeout", "180")
    else:
        _command(*up)
        time.sleep(5)


def _down(files: list[Path], before_plex: Callable[[], None] | None = None) -> None:
    for file in reversed(files):
        if before_plex is not None and "plex-media-server" in file.parent.name:
            check_power()
            before_plex()
            before_plex = None
        _command("docker", "compose", "-f", str(file), "down", "--remove-orphans")
        time.sleep(2)


def _teardown() -> None:
    # This dedicated host removes all containers, including stopped leftovers.
    ids = _query("ps", "-aq").split()
    if ids:
        _command("docker", "stop", *ids)
        # Containers launched with --rm disappear automatically when stopped.
        ids = _query("ps", "-aq").split()
        if ids:
            _command("docker", "rm", *ids)
    if _query("ps", "-aq").strip():
        raise RuntimeError("Containers remain, refusing to power off")


def run(
    action: str, stacks: Path, before_stop: Callable[[], None] | None = None
) -> None:
    check_power()
    if action == "reboot-end":
        log.info("Waiting 30 seconds for system services to initialize")
        time.sleep(30)
        for file in _preflight(stacks):
            _start(file)
        _command("docker", "image", "prune", "-f")
        return

    if action not in ("reboot-start", "shutdown-start"):
        raise ValueError(f"Unknown power action: {action}")
    files = _preflight(stacks)
    _down(files, before_stop)
    for file in files:
        try:
            _command("docker", "compose", "-f", str(file), "pull")
        except subprocess.CalledProcessError:
            log.warning("Failed to pull images for %s", file)
        time.sleep(2)

    _command("apt", "update")
    _command("apt", "upgrade", "-y")
    _command("apt", "autoremove", "-y")
    _down(files)  # Package upgrades may have restarted services.
    _teardown()
    log.info("Waiting 10 seconds before the final container check")
    time.sleep(10)
    _teardown()
    if action == "reboot-start":
        _command("/usr/sbin/reboot")
    else:
        _command("/usr/sbin/shutdown", "now")
