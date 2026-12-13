import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import override
from unittest.mock import Mock, patch

import lifecycle
from common import discover


class LifecycleTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.calls: list[str] = []
        self.ids: list[str] = []
        self.running: str = "caddy\ntautulli\nplex"
        self.owner: str = "test/app"
        self.config: str = (
            '{"name":"test","services":{"app":{"container_name":"named"},"db":{}}}'
        )
        self.fail_command: str = ""

    @override
    def setUp(self) -> None:
        marker = Path(self.enterContext(TemporaryDirectory())) / "ups"
        _ = self.enterContext(patch("lifecycle.UPS_MARKER", marker))
        _ = self.enterContext(patch("subprocess.run", new=self.command))
        _ = self.enterContext(patch("subprocess.Popen", new=self.launch))
        _ = self.enterContext(patch("time.sleep", new=self.sleep))

    def launch(self, args: list[str]) -> Mock:
        try:
            _ = self.command(args, check=True)
        except subprocess.CalledProcessError as exc:
            return Mock(wait=Mock(return_value=exc.returncode))
        return Mock(wait=Mock(return_value=0))

    def stacks(self, *names: str) -> Path:
        root = Path(self.enterContext(TemporaryDirectory()))
        for name in names:
            (root / name).mkdir()
            (root / name / "compose.yaml").touch()
        return root

    def sleep(self, seconds: int) -> None:
        self.calls.append(f"sleep {seconds}")

    def command(
        self,
        args: list[str],
        *,
        check: bool,
        capture_output: bool = False,
        text: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        self.assertTrue(check)
        if args[:3] == ["docker", "compose", "-f"]:
            call = " ".join([Path(args[3]).parent.name, *args[4:]])
        else:
            call = " ".join(args)
        self.calls.append(call)
        if call == self.fail_command:
            raise subprocess.CalledProcessError(1, args)
        output = ""
        if call.endswith("config --format json"):
            self.assertTrue(capture_output and text)
            output = self.config
        elif call == "docker ps -a --format {{.Names}}":
            output = "named"
        elif call.startswith("docker inspect "):
            self.assertEqual(args[-1], "named")
            output = self.owner
        elif call == "docker ps --format {{.Names}}":
            output = self.running
        elif call == "docker ps -aq":
            output = self.ids.pop(0)
        return subprocess.CompletedProcess(args, 0, output)

    def test_poweroff_order_and_auto_removal(self) -> None:
        self.ids = ["auto\nkeep", "keep", "", "late", "", ""]
        self.fail_command = "011-ente pull"
        stacks = self.stacks("010-autoheal", "011-ente")
        with (
            patch("lifecycle._preflight", return_value=discover(stacks)),
            self.assertLogs(level="WARNING"),
        ):
            lifecycle.run("shutdown-start", stacks)
        self.assertEqual(
            self.calls,
            [
                "011-ente pull",
                "sleep 2",
                "010-autoheal pull",
                "sleep 2",
                "apt update",
                "apt upgrade -y",
                "apt autoremove -y",
                "010-autoheal down --remove-orphans",
                "sleep 2",
                "011-ente down --remove-orphans",
                "sleep 2",
                "docker ps -aq",
                "docker stop auto keep",
                "docker ps -aq",
                "docker rm keep",
                "docker ps -aq",
                "sleep 10",
                "docker ps -aq",
                "docker stop late",
                "docker ps -aq",
                "docker ps -aq",
                "/usr/sbin/shutdown now",
            ],
        )

    def test_viewers_notified_once_immediately_before_plex_stops(self) -> None:
        self.ids = [""] * 4
        stacks = self.stacks("010-autoheal", "006-plex-media-server")
        lifecycle.run("reboot-start", stacks, lambda: self.calls.append("notify"))
        self.assertEqual(self.calls.count("notify"), 1)
        self.assertLess(
            self.calls.index("apt autoremove -y"),
            self.calls.index("010-autoheal down --remove-orphans"),
        )
        down = self.calls.index("006-plex-media-server down --remove-orphans")
        self.assertEqual(self.calls[down - 1], "notify")
        self.assertEqual(self.calls[-1], "/usr/sbin/reboot")

    def test_ups_during_countdown_cancels_reboot(self) -> None:
        self.ids = [""] * 4

        def outage(seconds: int) -> None:
            if seconds == 10:
                lifecycle.request_ups_stop()

        with (
            patch("time.sleep", outage),
            self.assertRaisesRegex(RuntimeError, "UPS shutdown requested"),
        ):
            lifecycle.run("reboot-start", self.stacks("app"))
        self.assertNotIn("/usr/sbin/reboot", self.calls)

    def test_ownership_conflict_before_shutdown(self) -> None:
        self.owner = "backup/app"
        with self.assertRaisesRegex(RuntimeError, "backup/app"):
            lifecycle.run("shutdown-start", self.stacks("app"))
        self.assertTrue(self.calls[-1].startswith("docker inspect "))

    def test_bad_config_aborts_before_startup_without_logging_contents(self) -> None:
        self.config = '{"name":"test","services":"sensitive-value"}'
        with (
            self.assertLogs(level="INFO") as logs,
            self.assertRaises(ValueError) as error,
        ):
            lifecycle.run("reboot-end", self.stacks("app"))
        self.assertNotIn("sensitive-value", str(error.exception))
        self.assertNotIn("sensitive-value", "".join(logs.output))
        self.assertEqual(self.calls[-1], "app config --format json")

    def test_backups_are_never_removed(self) -> None:
        stacks = self.stacks("app")
        backup = stacks / ".Backup-example"
        backup.mkdir()
        (backup / "compose.yaml").touch()
        with self.assertRaisesRegex(ValueError, "backup"):
            lifecycle.run("reboot-start", stacks)
        self.assertTrue(backup.is_dir())
        self.assertTrue((backup / "compose.yaml").is_file())
        (backup / "compose.yaml").unlink()
        backup.rmdir()
        file = stacks / "app" / "Compose.yaml.BAK2"
        file.touch()
        with self.assertRaisesRegex(ValueError, "backup"):
            lifecycle.run("reboot-start", stacks)
        self.assertTrue(file.is_file())
        self.assertEqual(self.calls, [])

    def test_nested_application_backups_are_not_stack_copies(self) -> None:
        stacks = self.stacks("app")
        data = stacks / "app" / "config" / "Backups"
        data.mkdir(parents=True)
        (data / "compose.yaml.bak").touch()
        lifecycle.run("reboot-end", stacks)
        self.assertIn("app up -d", self.calls)

    def test_empty_stacks(self) -> None:
        with self.assertRaisesRegex(ValueError, "No Compose"):
            lifecycle.run("reboot-start", self.stacks())
        self.assertEqual(self.calls, [])

    def test_command_failures_abort_poweroff(self) -> None:
        for failure in (
            "app down --remove-orphans",
            "docker stop one",
        ):
            with self.subTest(failure=failure):
                self.fail_command = failure
                self.ids = ["one"]
                with self.assertRaises(subprocess.CalledProcessError):
                    lifecycle.run("reboot-start", self.stacks("app"))
                self.assertEqual(self.calls[-1], failure)

    def test_failed_upgrade_leaves_stacks_and_viewers_alone(self) -> None:
        self.fail_command = "apt upgrade -y"
        with self.assertRaises(subprocess.CalledProcessError):
            lifecycle.run(
                "reboot-start",
                self.stacks("006-plex-media-server"),
                lambda: self.calls.append("notify"),
            )
        self.assertEqual(self.calls[-1], self.fail_command)
        self.assertNotIn("notify", self.calls)
        self.assertNotIn("006-plex-media-server down --remove-orphans", self.calls)

    def test_container_remaining_blocks_poweroff(self) -> None:
        self.ids = ["", "", "", "unexpected"]
        with self.assertRaisesRegex(RuntimeError, "Containers remain"):
            lifecycle.run("shutdown-start", self.stacks("app"))
        self.assertNotIn("/usr/sbin/shutdown now", self.calls)

    def test_startup_order_and_delays(self) -> None:
        stacks = self.stacks(
            "000-caddy",
            "005-misc-software",
            "008-plex-media-server",
            "010-autoheal",
            "011-ente",
        )
        lifecycle.run("reboot-end", stacks)
        self.assertEqual(self.calls[:2], ["sleep 30", "docker info"])
        wait = "docker ps --format {{.Names}}"
        self.assertEqual(
            self.calls[self.calls.index("000-caddy up -d") :],
            [
                "000-caddy up -d",
                wait,
                "sleep 10",
                "005-misc-software up -d tautulli",
                "sleep 15",
                wait,
                "sleep 10",
                "005-misc-software up -d tauticord",
                "sleep 15",
                "005-misc-software up -d",
                "sleep 15",
                "008-plex-media-server up -d",
                wait,
                "sleep 10",
                "011-ente up -d --wait --wait-timeout 180",
                "010-autoheal up -d",
                "sleep 5",
                "docker image prune -f",
            ],
        )

    def test_missing_dependency_aborts_startup(self) -> None:
        self.running = "other-tautulli"
        with self.assertRaisesRegex(RuntimeError, "tautulli"):
            lifecycle.run("reboot-end", self.stacks("005-misc-software"))
        self.assertEqual(self.calls.count("sleep 5"), 59)
        self.assertNotIn("005-misc-software up -d tauticord", self.calls)
        self.assertNotIn("docker image prune -f", self.calls)
