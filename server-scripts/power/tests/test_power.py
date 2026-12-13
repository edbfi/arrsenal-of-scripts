"""Protect the UPS preview and the Unraid command boundary."""

import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import power
import unraid


class PowerTests(unittest.TestCase):
    def test_bad_arguments_never_run_a_power_action(self) -> None:
        with patch("power.execute") as execute, patch("sys.stderr"):
            for args in (
                ["ups", "--dry"],
                ["reboot-start", "--dry-run"],
                ["ups", "--dry-run", "--no-shutdown"],
                [],
            ):
                self.assertEqual(power.main(args), 2)
            execute.assert_not_called()

    def test_preview_ignores_alerts_and_needs_no_privileges(self) -> None:
        with (
            patch(
                "power.settings", return_value={"STACKS_DIR": "/example"}
            ) as settings,
            patch("power.os.geteuid", return_value=1000),
            patch("power.ups.run") as run,
        ):
            self.assertEqual(power.main(["ups", "--dry-run"]), 0)
            settings.assert_called_once_with("stacks")
            run.assert_called_once_with(Path("/example"), "dry-run", "", "")

    def test_ups_notifies_before_stopping_and_never_during_preview(self) -> None:
        order: list[str] = []
        marker = Path(self.enterContext(TemporaryDirectory())) / "ups"

        def notify(action: str, preferences: str, container: str) -> None:
            self.assertEqual(
                (action, preferences, container),
                ("ups", "/example/preferences", "plex"),
            )
            order.append("notify")

        def stop(_path: Path, mode: str, _hook: str, _payload: str) -> None:
            order.append(mode)

        with (
            patch(
                "power.settings",
                return_value={
                    "STACKS_DIR": "/example",
                    "PLEX_PREFERENCES": "/example/preferences",
                    "PLEX_CONTAINER": "plex",
                },
            ),
            patch("power.os.geteuid", return_value=0),
            patch("power.lifecycle.UPS_MARKER", marker),
            patch("power.log_to_file"),
            patch("power.signal.signal"),
            patch("power.plex.notify", notify),
            patch("power.ups.run", stop),
        ):
            power.execute("ups", "dry-run")
            self.assertFalse(marker.exists())
            power.execute("ups", "no-shutdown")
            self.assertTrue(marker.exists())
            with self.assertRaisesRegex(RuntimeError, "UPS shutdown requested"):
                power.execute("reboot-end", "shutdown")
        self.assertEqual(order, ["dry-run", "notify", "no-shutdown"])

    def test_gate_maps_only_exact_commands(self) -> None:
        with patch("unraid.os.execv", side_effect=SystemExit(0)) as invoke:
            for path in ("/opt/server-power", f"{Path.home()}/scripts/unraid"):
                with self.assertRaises(SystemExit) as result:
                    unraid.gate(f"sudo {path}/shutdownUPS.sh --no-shutdown")
                self.assertEqual(result.exception.code, 0)
                invoke.assert_called_with(
                    "/usr/bin/sudo",
                    [
                        "/usr/bin/sudo",
                        "-n",
                        "/opt/server-power/shutdownUPS.sh",
                        "--no-shutdown",
                    ],
                )
            invoke.reset_mock()
            for command in (
                "",
                "sudo /opt/server-power/shutdownUPS.sh",
                "sudo shutdown now extra",
            ):
                with self.assertRaises(SystemExit) as result:
                    unraid.gate(command)
                self.assertEqual(result.exception.code, 126)
            invoke.assert_not_called()

    def test_sab_rejection_is_a_failure_even_on_http_success(self) -> None:
        reply = subprocess.CompletedProcess(["curl"], 0, '{"status":false}')
        with (
            patch("unraid.subprocess.run", return_value=reply),
            self.assertRaisesRegex(RuntimeError, "rejected"),
        ):
            unraid.mover("pause", "https://example.invalid/api", "test")
