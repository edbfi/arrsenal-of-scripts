#!/usr/bin/env -S /opt/server-power/uv run --offline --no-config --no-project --python /opt/server-power/python3.15 python -BEs
"""Power management for a dedicated Linux Compose host."""

import fcntl
import logging
import os
import signal
import subprocess
import sys
import tomllib
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TextIO, override

import lifecycle
import plex
import unraid
import ups

logger = logging.getLogger()
# Existing cron entries, SSH jobs and manual invocations use these symlink names.
LEGACY = {
    "rebootStart.sh": "reboot-start",
    "rebootEnd.sh": "reboot-end",
    "shutdownStart.sh": "shutdown-start",
    "shutdownUPS.sh": "ups",
    "pauseSAB.sh": "pause",
    "resumeSAB.sh": "resume",
    "ssh-gate.sh": "ssh-gate",
}
CONFIG = Path("/etc/server-power")
USAGE = """Usage: power.py reboot-start | reboot-end | shutdown-start
       power.py ups [--no-shutdown | --dry-run]
       power.py pause | resume | ssh-gate"""


class Console(logging.StreamHandler[TextIO]):
    @override
    def handleError(self, record: logging.LogRecord) -> None:
        if isinstance(sys.exception(), BrokenPipeError):
            # A disconnected SSH caller must not turn a successful stop into
            # exit 120 when Python flushes stdout at interpreter shutdown.
            with open(os.devnull, "w") as sink:
                _ = os.dup2(sink.fileno(), self.stream.fileno())
        else:
            super().handleError(record)


def settings(name: str) -> dict[str, str]:
    path = CONFIG / f"{name}.toml"
    if not path.exists():
        return {}
    with path.open("rb") as stream:
        values: dict[str, object] = tomllib.load(stream)
    result: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(value, str):
            raise TypeError(f"Expected string settings in {path}")
        result[key] = value
    return result


def option(config: dict[str, str], key: str, default: str = "") -> str:
    return config.get(key, os.environ.get(key, default))


def log_to_file(config: dict[str, str], action: str) -> None:
    try:
        folder = Path(option(config, "LOG_DIR", "/var/log/server-power"))
        folder.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            folder / f"{action}.log", maxBytes=10 * 1024**2, backupCount=5
        )
    except OSError:
        logger.warning("File logging unavailable, continuing on the console")
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger().addHandler(handler)


def execute(action: str, mode: str) -> None:
    if action == "ssh-gate":
        unraid.gate(os.environ.get("SSH_ORIGINAL_COMMAND", ""))
    if action in ("pause", "resume"):
        config = settings("sab")
        log_to_file(config, action)
        unraid.mover(
            action, option(config, "SAB_API_URL"), option(config, "SAB_API_KEY")
        )
        return

    emergency = action == "ups"
    preview = emergency and mode == "dry-run"
    if not preview and action != "reboot-end" and os.geteuid() != 0:
        raise PermissionError("Run as root")
    if emergency and not preview:
        _ = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        _ = signal.signal(signal.SIGPIPE, signal.SIG_IGN)

    config = settings("stacks")
    stacks = Path(option(config, "STACKS_DIR"))
    if not stacks.is_absolute():
        raise ValueError("Set STACKS_DIR to an absolute path")
    if preview:
        ups.run(stacks, mode, "", "")
        return

    def tell_viewers() -> None:
        plex.notify(
            action,
            option(config, "PLEX_PREFERENCES"),
            option(config, "PLEX_CONTAINER", "plex"),
        )

    # UPS must be able to interrupt planned work during a power failure.
    with Path(ups.__file__ if emergency else lifecycle.__file__).open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another instance is running") from None
        log_to_file(config, action)
        if emergency:
            # Survive the gap between Unraid's stop-only and poweroff calls.
            try:
                lifecycle.request_ups_stop()
            except OSError:
                logger.warning("Cannot signal planned jobs to stop")
            tell_viewers()
            try:
                alerts = settings("ups")
            except OSError, TypeError, ValueError:
                logger.warning("Cannot load optional UPS notification settings")
                alerts = {}
            ups.run(
                stacks,
                mode,
                option(alerts, "DISCORD_WEBHOOK_URL"),
                option(alerts, "DISCORD_PAYLOAD_FILE"),
            )
        else:
            lifecycle.run(action, stacks, tell_viewers)


def main(args: list[str]) -> int:
    mode = "shutdown"
    match args:
        case ["--help"] | ["-h"]:
            print(USAGE)
            return 0
        case ["ups", "--no-shutdown" | "--dry-run" as flag]:
            mode = flag.removeprefix("--")
        case [
            "reboot-start"
            | "reboot-end"
            | "shutdown-start"
            | "ups"
            | "pause"
            | "resume"
            | "ssh-gate"
        ]:
            pass
        case _:
            print(USAGE, file=sys.stderr)
            return 2
    logging.basicConfig(
        level=logging.INFO, format="%(message)s", handlers=[Console(sys.stdout)]
    )
    try:
        execute(args[0], mode)
    except (
        OSError,
        TypeError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        logger.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    alias = LEGACY.get(Path(sys.argv[0]).name)
    sys.exit(main([alias, *sys.argv[1:]] if alias else sys.argv[1:]))
