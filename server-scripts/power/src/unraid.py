"""Unraid mover and forced-command handlers."""

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Never, cast

logger = logging.getLogger()


def mover(mode: str, url: str, key: str) -> None:
    if not url or not key or mode not in ("pause", "resume"):
        raise ValueError("Configure SAB_API_URL and SAB_API_KEY for mover jobs")
    try:
        # Keep the API key out of argv and out of any failure message.
        response = subprocess.run(
            [
                "curl",
                "-q",
                "-fsG",
                "--data-urlencode",
                "apikey@-",
                "--data",
                f"mode={mode}&output=json",
                "--url",
                url,
            ],
            input=key,
            text=True,
            capture_output=True,
            timeout=15,
            check=True,
        )
        result = cast("object", json.loads(response.stdout))
    except OSError, ValueError, subprocess.SubprocessError:
        raise RuntimeError(f"SABnzbd {mode} request failed") from None
    match result:
        case {"status": True}:
            logger.info("SABnzbd %s succeeded", mode)
        case _:
            raise RuntimeError(f"SABnzbd rejected the {mode} request")


def gate(command: str) -> Never:
    """Map exact SSH requests to fixed local commands, never a shell."""
    installed = Path("/opt/server-power")
    sudo = "/usr/bin/sudo"
    for base in (installed, Path.home() / "scripts/unraid"):
        for name in ("pauseSAB.sh", "resumeSAB.sh"):
            if command == str(base / name):
                os.execv(installed / name, [str(installed / name)])
        for flag in ("--dry-run", "--no-shutdown"):
            if command == f"sudo {base}/shutdownUPS.sh {flag}":
                os.execv(sudo, [sudo, "-n", str(installed / "shutdownUPS.sh"), flag])
    if command == "sudo shutdown now":
        os.execv(sudo, [sudo, "-n", "/usr/sbin/shutdown", "now"])
    raise SystemExit(126)
