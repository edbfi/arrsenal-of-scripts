import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import plex


class PlexTests(unittest.TestCase):
    def preferences(self) -> str:
        path = Path(self.enterContext(TemporaryDirectory())) / "Preferences.xml"
        _ = path.write_text('<Preferences PlexOnlineToken="sample-token" />')
        return str(path)

    def test_uses_session_ids_and_bilingual_reasons(self) -> None:
        listing = '<MediaContainer><Video sessionKey="wrong"><Session id="one" /></Video><Track><Session id="two" /></Track></MediaContainer>'
        for action, phrase in (
            ("reboot-start", "genstarter"),
            ("shutdown-start", "lukker ned"),
            ("ups", "Strømsvigt"),
        ):
            calls: list[str] = []

            def request(
                cmd: list[str],
                *,
                input: str,
                calls: list[str] = calls,
                **_kwargs: object,
            ) -> subprocess.CompletedProcess[str]:
                self.assertNotIn("sample-token", " ".join(cmd))
                self.assertEqual(input, "X-Plex-Token: sample-token\n")
                calls.append(cmd[-1])
                if len(calls) == 1:
                    self.assertEqual(cmd[-2], "GET")
                    return subprocess.CompletedProcess(cmd, 0, listing)
                self.assertEqual(cmd[-2], "POST")
                if len(calls) == 2:
                    raise subprocess.CalledProcessError(404, cmd)
                return subprocess.CompletedProcess(cmd, 0, "")

            with patch("plex.subprocess.run", request):
                plex.notify(action, self.preferences(), "plex")
            self.assertTrue(calls[0].endswith("/status/sessions"))
            queries = [parse_qs(urlsplit(url).query) for url in calls[1:]]
            self.assertCountEqual([q["sessionId"][0] for q in queries], ["one", "two"])
            for query in queries:
                reason = query["reason"][0]
                self.assertIn("Please try again", reason)
                self.assertIn(phrase, reason)

    def test_ups_has_one_shared_deadline(self) -> None:
        with (
            patch("plex.time.monotonic", side_effect=[0, 0, 3.1]),
            patch(
                "plex.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    [], 0, '<MediaContainer><Session id="one" /></MediaContainer>'
                ),
            ) as run,
        ):
            plex.notify("ups", self.preferences(), "plex")
            self.assertEqual(run.call_count, 1)
