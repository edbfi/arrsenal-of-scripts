#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14"
# ///
"""Tests for 7z-server-backup-script.sh and tar-server-backup-script.sh.

Each test runs a copy of the script with its settings pointed at a temporary
directory, Docker turned off and the root check removed.
"""

import getpass
import grp
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent.parent


def _gnu_find() -> bool:
    result = subprocess.run(["find", "--version"], capture_output=True, text=True)
    return "GNU" in result.stdout


class ShellBackupCases:
    """Shared by both scripts; not a TestCase itself, so it is not run alone."""

    script: str
    old_name: str  # has a {day} field
    failing_tool: str

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="shell-backup-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # Folder names with spaces, as unquoted paths once made the scripts delete other files.
        self.backups = self.tmp / "my backups"
        self.logs = self.tmp / "server logs"
        self.source = self.tmp / "source"
        self.bin = self.tmp / "bin"
        for directory in (self.backups, self.logs, self.source, self.bin):
            directory.mkdir()
        (self.source / "file.txt").write_text("made-up data\n")
        # Skip the 30 second wait between attempts.
        self._fake("sleep", "exit 0")

    def _fake(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def _old_backups(self, count: int) -> list[str]:
        names = [self.old_name.format(day=day) for day in range(1, count + 1)]
        for name in names:
            (self.backups / name).write_text("old")
        return names

    def _run(self, *args: str, source: Path | None = None) -> subprocess.CompletedProcess[str]:
        text = (SCRIPT_DIR / self.script).read_text()
        settings = {
            "BACKUP_USER": getpass.getuser(),
            "BACKUP_GROUP": grp.getgrgid(os.getgid()).gr_name,
            "BACKUP_ROOT_DIR": str(self.backups),
            "LOG_ROOT_DIR": str(self.logs),
            "BACKUP_PASSWORD": "made-up",
            "RETENTION_COUNT_BACKUPS": "3",
            "RETENTION_COUNT_LOGS": "2",
            "DOCKER_ENABLE_STOP_BEFORE_BACKUP": "false",
            "DOCKER_ENABLE_START_AFTER_BACKUP": "false",
        }
        for name, value in settings.items():
            text, count = re.subn(rf"^{name}=.*$", f'{name}="{value}"', text, flags=re.M)
            self.assertEqual(count, 1, name)
        text, count = re.subn(
            r"^BACKUP_DIRS=\(.*?^\)", f'BACKUP_DIRS=("{source or self.source}")', text, flags=re.M | re.S
        )
        self.assertEqual(count, 1)
        text, count = re.subn(r"^check_root$", "", text, flags=re.M)
        self.assertEqual(count, 1)
        copy = self.tmp / f"{self.tmp.name}.sh"
        copy.write_text(text)
        copy.chmod(0o755)
        env = os.environ | {"PATH": f"{self.bin}:{os.environ['PATH']}"}
        return subprocess.run(
            ["bash", str(copy), *args], capture_output=True, text=True, env=env, timeout=120
        )

    def _names(self) -> set[str]:
        return {path.name for path in self.backups.iterdir()}

    def _assert_kept_with_warnings(self, old: list[str]) -> None:
        """All old backups remain, and the new name isn't counted by a later run."""
        self.assertLessEqual(set(old), self._names())
        (new,) = self._names() - set(old)
        self.assertIn("warnings", new)
        # Date it between the old backups and the next run, which may start in the same second.
        (self.backups / new).rename(self.backups / f"2021{new[4:]}")
        listed = re.findall(r"Would delete old backup: (.*)", self._run("--dry-run").stdout)
        self.assertEqual(sorted(listed), old[:3])

    def test_keeps_the_newest_backups_and_other_files(self):
        old = self._old_backups(5)
        others = {
            "notes.txt",
            f"my-{old[0]}",
            f"{old[0]}.sha256",
            f"{old[0]}.partial",
            "2020-01-01-backup.7z",
            "backup-2020-01-01.7z",
        }
        for name in others:
            (self.backups / name).write_text("keep")
        nested = self.backups / "archive"
        nested.mkdir()
        (nested / old[0]).write_text("keep")

        result = self._run()

        self.assertEqual(result.returncode, 0, result.stdout)
        new = self._names() - set(old) - others - {"archive"}
        self.assertEqual(len(new), 1, new)
        self.assertRegex(new.pop(), r"^\d{4}-.*backup\.(7z|tar\.gz\.enc)$")
        self.assertEqual(self._names() & set(old), set(old[-2:]))
        self.assertLessEqual(others, self._names())
        self.assertTrue((nested / old[0]).exists())

    def test_failed_backup_deletes_nothing(self):
        old = self._old_backups(5)
        self._fake(self.failing_tool, "exit 2")
        result = self._run()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertLessEqual(set(old), self._names())
        self.assertTrue(all(n.endswith(".partial") for n in self._names() - set(old)))

    def test_log_cleanup_deletes_only_old_logs(self):
        other = self.tmp / "server"
        other.write_text("keep")
        logs = [self.logs / f"{name}-backupScript.log" for name in ("1", "2 two", "3\nthree", "4")]
        for day, log in enumerate(logs, start=1):
            log.write_text("old")
            os.utime(log, (day, day))
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue(other.exists())
        # The run's own log is the newest, but may not exist yet when old ones are deleted.
        self.assertEqual([log.exists() for log in logs[:2]], [False, False])
        self.assertTrue(logs[3].exists())

    def test_dry_run_lists_but_deletes_nothing(self):
        old = self._old_backups(5)
        logs = [self.logs / f"2020-01-0{day}_02-00-00-backupScript.log" for day in range(1, 6)]
        for day, log in enumerate(logs, start=1):
            log.write_text("old")
            os.utime(log, (day, day))
        result = self._run("--dry-run")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self._names(), set(old))
        self.assertTrue(all(log.exists() for log in logs))
        listed = re.findall(r"Would delete old backup: (.*)", result.stdout)
        self.assertEqual(sorted(listed), old[:3])
        self.assertIn(f"Would delete old log: {logs[0]}", result.stdout)

    def test_example_paths_stop_the_script(self):
        result = self._run(source=Path("/path/to/scripts"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("'/path/to/scripts' is an example", result.stdout)
        self.assertEqual(self._names(), set())


@unittest.skipUnless(shutil.which("7z") and _gnu_find(), "needs 7z and GNU find")
class TestSevenZip(ShellBackupCases, unittest.TestCase):
    script = "7z-server-backup-script.sh"
    old_name = "2020-01-0{day}_02-00-00-backup.7z"
    failing_tool = "7z"

    def test_warnings_never_replace_good_backups(self):
        old = self._old_backups(5)
        result = self._run(source=self.tmp / "absent")
        self.assertEqual(result.returncode, 0, result.stdout)
        self._assert_kept_with_warnings(old)


@unittest.skipUnless(shutil.which("openssl") and _gnu_find(), "needs openssl and GNU find")
class TestTar(ShellBackupCases, unittest.TestCase):
    script = "tar-server-backup-script.sh"
    old_name = "2020-01-0{day}-02-00-00_backup.tar.gz.enc"
    failing_tool = "tar"

    def test_missing_source_is_a_failed_backup(self):
        old = self._old_backups(5)
        result = self._run(source=self.tmp / "absent")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertLessEqual(set(old), self._names())

    def test_warnings_never_replace_good_backups(self):
        old = self._old_backups(5)
        tar = shutil.which("tar")
        self._fake("tar", f'{tar} "$@" || exit; case "$1" in -cf) exit 1 ;; esac')
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout)
        self._assert_kept_with_warnings(old)


if __name__ == "__main__":
    _ = unittest.main()
