"""Emergency UPS stop. Only dry-run leaves the Docker daemon untouched."""

import json
import logging
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from common import discover

logger = logging.getLogger()

# Ubuntu with uutils installs GNU coreutils under prefixed names.
TIMEOUT = "gnutimeout" if shutil.which("gnutimeout") else "timeout"
STACK_STOP_LIMIT = 80
SWEEP_LIMIT = 45
NOTIFY_LIMIT = 10

_DEFAULT_PAYLOAD = """{
    "username": "Server Bot",
    "embeds": [{
        "title": "⚠️  UPS Strømnedbrud ⚠️",
        "color": 16711680,
        "fields": [{
            "name": "Serverlukning",
            "value": "UPS har registreret et strømnedbrud. Serveren lukker nu ned for at beskytte data og hardware. Serveren skal tændes manuelt efter strømmen er tilbage."
        }]
    }]
}"""


def send_notification(webhook: str, payload_file: str) -> None:
    if not webhook:
        return
    # Keep the URL off the command line and suppress curl diagnostics containing it.
    payload = f"@{payload_file}" if payload_file else _DEFAULT_PAYLOAD
    try:
        _ = subprocess.run(
            [
                "curl",
                "-q",
                "-fs",
                "--connect-timeout",
                "5",
                "--max-time",
                str(NOTIFY_LIMIT),
                "-H",
                "Content-Type: application/json",
                "--data-binary",
                payload,
                "--config",
                "-",
            ],
            input=f"url = {json.dumps(webhook)}\n",
            encoding="utf-8",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=NOTIFY_LIMIT,
        )
    except OSError, ValueError, subprocess.SubprocessError:
        logger.warning("Failed to send Discord notification")


def _docker(*args: str, timeout: int = 10) -> list[str]:
    # Compose is a Docker CLI plugin. GNU timeout signals the process group,
    # including the plugin, before the final sweep starts.
    result = subprocess.run(
        [TIMEOUT, "--signal=KILL", str(timeout), "docker", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout + 2,
        check=True,
    )
    return result.stdout.splitlines()


def _stop(file: Path) -> None:
    started = time.monotonic()
    name = file.parent.name
    try:
        _ = _docker("compose", "-f", str(file), "stop", timeout=STACK_STOP_LIMIT)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(
            "FAILED to stop %s after %.1fs: %s", name, time.monotonic() - started, exc
        )
    else:
        logger.info("stopped %s (%.1fs)", name, time.monotonic() - started)


def stop_all_stacks(stacks: Path) -> None:
    files = discover(stacks)
    logger.info("Found %d compose file(s)", len(files))
    while files and files[-1].parent.name == "010-autoheal":
        _stop(files.pop())
    if files:
        with ThreadPoolExecutor(max_workers=len(files)) as workers:
            _ = list(workers.map(_stop, files))


def _preview(stacks: Path) -> None:
    logger.info("DRY RUN: nothing is stopped and no notification is sent.")
    files = discover(stacks)
    _ = _docker("info")
    logger.info("Would stop first:")
    while files and files[-1].parent.name == "010-autoheal":
        logger.info("  %s", files.pop().parent.name)
    logger.info("Would then stop together:")
    for file in files:
        ids = _docker("compose", "-f", str(file), "ps", "-q")
        logger.info("  %s (%d running)", file.parent.name, len(ids))
    logger.info("Containers running now: %d", len(_docker("ps", "-q")))


def _sweep() -> None:
    try:
        remaining = _docker("ps", "-q")
        if remaining:
            logger.info("Stopping %d remaining container(s)", len(remaining))
            _ = _docker("stop", *remaining, timeout=SWEEP_LIMIT)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not stop remaining containers: %s", exc)


def _stop_services(stacks: Path, webhook: str, payload_file: str) -> None:
    started = time.monotonic()
    logger.info("Starting server shutdown process...")
    with ThreadPoolExecutor(max_workers=1) as background:
        if webhook:
            try:
                _ = background.submit(send_notification, webhook, payload_file)
            except OSError, RuntimeError:
                logger.warning("Could not start Discord notification")
        try:
            stop_all_stacks(stacks)
        except (OSError, RuntimeError) as exc:
            logger.warning("Could not stop stacks: %s", exc)
        _sweep()

    try:
        remaining = _docker("ps", "-q")
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Cannot confirm that containers stopped") from exc
    if remaining:
        raise RuntimeError(f"{len(remaining)} container(s) still running")
    logger.info("All services stopped in %.1fs.", time.monotonic() - started)


def run(stacks: Path, mode: str, webhook: str, payload_file: str) -> None:
    if mode == "dry-run":
        _preview(stacks)
        return
    if mode not in ("shutdown", "no-shutdown"):
        raise ValueError(f"Unknown UPS mode: {mode}")

    try:
        _stop_services(stacks, webhook, payload_file)
    finally:
        # Low battery still requires poweroff if Docker fails or containers remain.
        if mode == "shutdown":
            logger.info("Shutting down now...")
            time.sleep(2)
            _ = subprocess.run(["/usr/sbin/shutdown", "now"], timeout=10, check=True)
