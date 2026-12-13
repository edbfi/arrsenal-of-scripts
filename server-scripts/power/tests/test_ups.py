"""UPS behavior with mocked system commands only."""

import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

import ups


class UpsTests(unittest.TestCase):
    def stacks(self) -> Path:
        return Path(self.enterContext(TemporaryDirectory()))

    def stack(self, stacks: Path, name: str) -> str:
        file = stacks / name / "compose.yaml"
        file.parent.mkdir()
        file.touch()
        return str(file)

    def test_preview_only_queries_docker(self) -> None:
        stacks = self.stacks()
        app = self.stack(stacks, "001-app")
        _ = self.stack(stacks, "010-autoheal")
        with (
            patch(
                "ups.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "a\nb\n"),
            ) as run,
            self.assertLogs(level="INFO") as logs,
        ):
            ups.run(stacks, "dry-run", "https://example.invalid/", "custom.json")
        self.assertEqual(run.call_count, 3)
        run.assert_any_call(
            [ups.TIMEOUT, "--signal=KILL", "10", "docker", "info"],
            **run.call_args.kwargs,
        )
        run.assert_any_call(
            [
                ups.TIMEOUT,
                "--signal=KILL",
                "10",
                "docker",
                "compose",
                "-f",
                app,
                "ps",
                "-q",
            ],
            **run.call_args.kwargs,
        )
        run.assert_any_call(
            [ups.TIMEOUT, "--signal=KILL", "10", "docker", "ps", "-q"],
            **run.call_args.kwargs,
        )
        text = "\n".join(logs.output)
        self.assertIn("DRY RUN:", text)
        self.assertLess(text.index("010-autoheal"), text.index("001-app"))
        self.assertIn("Containers running now: 2", text)

    def test_parallel_stop_and_notification_then_sweep(self) -> None:
        stacks = self.stacks()
        first = self.stack(stacks, "010-autoheal")
        slow = self.stack(stacks, "001-slow")
        fast = self.stack(stacks, "002-fast")
        webhook = "https://example.invalid/private"
        together = Barrier(3, timeout=3)
        checks = iter(["a\nb\n", ""])
        docker: list[list[str]] = []
        notifications: list[str] = []

        def command(
            args: list[str], *, timeout: int, input: str = "", **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            if args[0] == "curl":
                _ = together.wait()
                self.assertNotIn(webhook, " ".join(args))
                self.assertIn("@/local/payload.json", args)
                self.assertEqual(timeout, 10)
                notifications.append(input)
                raise OSError(webhook)
            self.assertEqual(args[:3], [ups.TIMEOUT, "--signal=KILL", str(timeout - 2)])
            args = args[3:]
            docker.append(args)
            output = ""
            if args[1] == "compose":
                self.assertEqual(timeout, 82)
                if args[3] != first:
                    _ = together.wait()
                if args[3] == slow:
                    raise subprocess.TimeoutExpired(args, timeout)
            elif args[1] == "ps":
                output = next(checks)
            else:
                self.assertEqual(timeout, 47)
            return subprocess.CompletedProcess(args, 0, output)

        with (
            patch("ups.subprocess.run", command),
            self.assertLogs(level="INFO") as logs,
        ):
            ups.run(stacks, "no-shutdown", webhook, "/local/payload.json")
        self.assertEqual(notifications, [f'url = "{webhook}"\n'])
        text = "\n".join(logs.output)
        self.assertNotIn(webhook, text)
        self.assertIn("Failed to send Discord notification", text)
        self.assertIn("FAILED to stop 001-slow", text)
        self.assertIn("stopped 002-fast", text)
        self.assertEqual(docker[0], ["docker", "compose", "-f", first, "stop"])
        self.assertCountEqual(
            docker[1:3],
            [["docker", "compose", "-f", file, "stop"] for file in (slow, fast)],
        )
        self.assertEqual(
            docker[3:],
            [
                ["docker", "ps", "-q"],
                ["docker", "stop", "a", "b"],
                ["docker", "ps", "-q"],
            ],
        )

    def test_poweroff_even_if_stacks_missing_and_docker_unreachable(self) -> None:
        with (
            patch(
                "ups.subprocess.run", side_effect=[OSError(), OSError(), None]
            ) as run,
            patch("ups.time.sleep"),
            self.assertLogs(level="WARNING"),
            self.assertRaisesRegex(RuntimeError, "Cannot confirm"),
        ):
            ups.run(self.stacks() / "missing", "shutdown", "", "")
        run.assert_called_with(["/usr/sbin/shutdown", "now"], timeout=10, check=True)

    def test_remaining_containers_fail_stop_only(self) -> None:
        with (
            patch(
                "ups.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "a\n"),
            ) as run,
            self.assertRaisesRegex(RuntimeError, "1 container.*still running"),
        ):
            ups.run(self.stacks(), "no-shutdown", "", "")
        self.assertEqual(run.call_count, 3)

    def test_notification_start_failure_does_not_block_stops(self) -> None:
        stacks = self.stacks()
        autoheal = self.stack(stacks, "010-autoheal")
        with (
            patch("ups.ThreadPoolExecutor.submit", side_effect=RuntimeError),
            patch(
                "ups.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, ""),
            ) as run,
            self.assertLogs(level="WARNING"),
        ):
            ups.run(stacks, "no-shutdown", "https://example.invalid/", "")
        self.assertEqual(run.call_count, 3)
        self.assertEqual(
            run.call_args_list[0].args,
            (
                [
                    ups.TIMEOUT,
                    "--signal=KILL",
                    "80",
                    "docker",
                    "compose",
                    "-f",
                    autoheal,
                    "stop",
                ],
            ),
        )
