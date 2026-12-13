"""Tell Plex viewers why playback is ending before the server stops."""

import logging
import subprocess
import time
from pathlib import Path
from urllib.parse import urlencode
from xml.etree import ElementTree

logger = logging.getLogger(__name__)
MESSAGES = {
    "reboot-start": (
        "Plex is restarting for maintenance. Please try again in a few minutes.\n"
        "Plex genstarter på grund af vedligeholdelse. Prøv igen om et par minutter."
    ),
    "shutdown-start": (
        "Plex is shutting down for maintenance. Please try again later.\n"
        "Plex lukker ned på grund af vedligeholdelse. Prøv igen senere."
    ),
    "ups": (
        "Power outage. Plex is shutting down. Please try again later.\n"
        "Strømsvigt. Plex lukker ned. Prøv igen senere."
    ),
}


def _request(container: str, token: str, deadline: float, query: str = "") -> str:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    endpoint = "http://127.0.0.1:32400/status/sessions"
    if query:
        endpoint += "/terminate?" + query
    # Plex shares another container's network. Use its own loopback interface
    # without publishing a port or putting the token on the command line.
    return subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            container,
            "curl",
            "-q",
            "-fs",
            "--noproxy",
            "*",
            "--max-time",
            "2",
            "--header",
            "@-",
            "--request",
            "POST" if query else "GET",
            endpoint,
        ],
        input=f"X-Plex-Token: {token}\n",
        text=True,
        capture_output=True,
        timeout=min(remaining, 2),
        check=True,
    ).stdout


def notify(action: str, preferences: str, container: str) -> None:
    if not preferences:
        return
    deadline = time.monotonic() + (3 if action == "ups" else 10)
    try:
        token = ElementTree.parse(Path(preferences)).getroot().get("PlexOnlineToken")
        if not token:
            logger.warning("Plex notification skipped: no token configured")
            return
        listing = ElementTree.fromstring(_request(container, token, deadline))
    except OSError, ValueError, ElementTree.ParseError, subprocess.SubprocessError:
        logger.warning("Could not list Plex sessions, continuing shutdown")
        return

    sessions = {node.get("id") for node in listing.iter("Session") if node.get("id")}
    sent = 0
    for session in sessions:
        if time.monotonic() >= deadline:
            break
        query = urlencode({"sessionId": session, "reason": MESSAGES[action]})
        try:
            _ = _request(container, token, deadline, query)
            sent += 1
        except OSError, ValueError, subprocess.SubprocessError:
            continue
    logger.info("Plex accepted %d of %d playback stop requests", sent, len(sessions))
