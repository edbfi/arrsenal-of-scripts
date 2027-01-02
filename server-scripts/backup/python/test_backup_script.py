#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14"
# ///
"""Tests for overengineered-backup-script.py.

Stdlib-only (unittest), so this runs with a plain `python test_backup_script.py`
(Python 3.14+) or `uv run test_backup_script.py`. Tests that need external
tools (age, GNU tar) skip themselves when the tool is unavailable.
"""

import importlib.util
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).parent / "overengineered-backup-script.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("backup_script", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mod = _load_script()

AGE = mod.find_command("age")
AGE_KEYGEN = mod.find_command("age-keygen")


def _tar_is_gnu() -> bool:
    return mod.tar_is_gnu(mod.resolve_tar())


def _age_supports_pq() -> bool:
    """True if the installed age-keygen can mint post-quantum (-pq) keys."""
    if not AGE_KEYGEN:
        return False
    try:
        result = subprocess.run([AGE_KEYGEN, "-pq"], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and b"AGE-SECRET-KEY-PQ-" in result.stdout


def setUpModule() -> None:
    logging.disable(logging.CRITICAL)


def tearDownModule() -> None:
    logging.disable(logging.NOTSET)


class ScriptTestCase(unittest.TestCase):
    """Base: isolates the module globals each test mutates."""

    def setUp(self) -> None:
        mod.config = mod.Config()
        mod.dry_run_mode = False
        mod.backup_state = mod.BackupState()
        mod._lock_owned = False
        self.tmp = Path(tempfile.mkdtemp(prefix="backup-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)


class TestFormatHelpers(ScriptTestCase):
    def test_format_bytes(self):
        self.assertEqual(mod.format_bytes(None), "0 B")
        self.assertEqual(mod.format_bytes(0), "0 B")
        self.assertEqual(mod.format_bytes(512), "512.00 B")
        self.assertEqual(mod.format_bytes(2048), "2.00 KB")
        self.assertEqual(mod.format_bytes(5 * 1024**3), "5.00 GB")
        self.assertEqual(mod.format_bytes(3 * 1024**4), "3.00 TB")

    def test_format_duration(self):
        self.assertEqual(mod.format_duration(0), "0h:0m:0s")
        self.assertEqual(mod.format_duration(3723), "1h:2m:3s")
        self.assertEqual(mod.format_duration(59.9), "0h:0m:59s")


class TestPathHelpers(ScriptTestCase):
    def test_existing_dir_returns_itself(self):
        self.assertEqual(mod.nearest_existing_dir(self.tmp), self.tmp)

    def test_missing_dir_returns_existing_ancestor(self):
        self.assertEqual(
            mod.nearest_existing_dir(self.tmp / "not" / "yet" / "created"), self.tmp
        )

    def test_tar_is_gnu_rejects_missing_binary(self):
        self.assertFalse(mod.tar_is_gnu("/nonexistent/definitely-not-tar"))


class TestPipelineSpawnFailure(ScriptTestCase):
    def test_failed_spawn_kills_earlier_stages(self):
        stages = [
            ("cat", ["/bin/cat"]),
            ("missing", ["/nonexistent/definitely-not-a-binary"]),
        ]
        with open(os.devnull, "rb") as devnull:
            with self.assertRaises(OSError):
                mod.run_pipeline(stages, timeout=10, stdin_first=devnull)
        # The already-started stage must be killed and untracked.
        self.assertEqual(len(mod._active_processes), 0)


class TestRcloneLogProcessing(ScriptTestCase):
    def test_parses_stats_and_errors_and_cleans_up(self):
        rclone_log = self.tmp / "run.rclone.log"
        rclone_log.write_text(
            'not json\n'
            '{"level": "error", "msg": "upload failed once"}\n'
            '{"stats": {"transfers": 2, "bytes": 1024, "errors": 1, "checks": 3, "totalBytes": 4096}}\n'
        )
        main_log = self.tmp / "main.log"
        main_log.write_text("existing\n")
        stats, errors = mod._process_rclone_log(rclone_log, main_log)
        self.assertEqual(stats["transfers"], 2)
        self.assertEqual(errors, ["upload failed once"])
        self.assertIn("--- Rclone Log ---", main_log.read_text())
        self.assertFalse(rclone_log.exists())

    def test_missing_log_returns_empty(self):
        stats, errors = mod._process_rclone_log(self.tmp / "absent.log", None)
        self.assertEqual(stats, {})
        self.assertEqual(errors, [])

    def test_filesystem_error_does_not_raise(self):
        # A directory triggers IsADirectoryError on open() - the helper must
        # contain it so a log-processing hiccup cannot fail the sync attempt.
        as_directory = self.tmp / "log-is-a-dir"
        as_directory.mkdir()
        stats, errors = mod._process_rclone_log(as_directory, None)
        self.assertEqual(stats, {})
        self.assertEqual(errors, [])


class TestDockerQueryFailure(ScriptTestCase):
    def test_query_error_returns_none_not_empty(self):
        # An unreachable Docker daemon must be distinguishable from
        # "zero containers running".
        original = mod.run_command

        def boom(*_args: object, **_kwargs: object) -> object:
            raise OSError("docker unreachable")

        mod.run_command = boom
        self.addCleanup(setattr, mod, "run_command", original)
        self.assertIsNone(mod.get_running_container_ids())


class TestContainerFinalization(ScriptTestCase):
    def test_starts_all_services_through_ordered_recovery(self):
        plex_compose = self.tmp / "plex.yaml"
        other_compose = self.tmp / "caddy.yaml"
        calls: list[tuple[list[Path], str]] = []

        def manage(compose_files: list[Path], action: str) -> bool:
            calls.append((compose_files, action))
            return True

        replacements = {
            "get_docker_compose_files": lambda: ([plex_compose], [other_compose]),
            "manage_docker_services": manage,
            "get_running_container_ids": lambda: ["container-id"],
            "get_running_container_names": lambda: [],
            "send_final_status_notification": lambda *_args: None,
        }
        originals = {name: getattr(mod, name) for name in replacements}
        for name, replacement in replacements.items():
            setattr(mod, name, replacement)
            self.addCleanup(setattr, mod, name, originals[name])
        original_sleep = mod.time.sleep
        mod.time.sleep = lambda _seconds: None
        self.addCleanup(setattr, mod.time, "sleep", original_sleep)

        mod._finalize_run(True, None)

        self.assertEqual(calls, [([plex_compose, other_compose], "start")])
        self.assertTrue(mod.backup_state.plex_started)
        self.assertTrue(mod.backup_state.other_services_started)

    def test_failed_recovery_is_reported_as_failure(self):
        notifications: list[bool] = []
        replacements = {
            "get_docker_compose_files": lambda: ([self.tmp / "plex.yaml"], []),
            "manage_docker_services": lambda *_args: False,
            "get_running_container_ids": lambda: ["container-id"],
            "get_running_container_names": lambda: [],
            "send_final_status_notification": lambda success, _log: notifications.append(success),
        }
        originals = {name: getattr(mod, name) for name in replacements}
        for name, replacement in replacements.items():
            setattr(mod, name, replacement)
            self.addCleanup(setattr, mod, name, originals[name])
        original_sleep = mod.time.sleep
        mod.time.sleep = lambda _seconds: None
        self.addCleanup(setattr, mod.time, "sleep", original_sleep)

        self.assertFalse(mod._finalize_run(True, None))
        self.assertEqual(notifications, [False])


class TestComposeDependencyOrdering(ScriptTestCase):
    def test_parses_container_names_and_real_network_names(self):
        compose = self.tmp / "compose.yaml"
        compose.touch()
        payload = {
            "services": {
                "vpn": {"container_name": "gluetun", "networks": {"proxy": {}}},
                "app": {"network_mode": "container:gluetun"},
            },
            "networks": {
                "proxy": {"name": "shared_proxy", "external": True},
            },
        }
        original = mod.run_command
        mod.run_command = lambda *_args, **_kwargs: subprocess.CompletedProcess(
            [], 0, json.dumps(payload), ""
        )
        self.addCleanup(setattr, mod, "run_command", original)

        info = mod._compose_info(compose)

        self.assertIsNotNone(info)
        assert info is not None
        self.assertIn("gluetun", info.container_names)
        self.assertIn("shared_proxy", info.networks)
        self.assertIn("shared_proxy", info.external_networks)
        self.assertIn("gluetun", info.container_peers)

    def test_namespace_peer_and_static_network_owner_start_first(self):
        caddy = self.tmp / "000-caddy.yaml"
        plex = self.tmp / "006-plex.yaml"
        sab = self.tmp / "002-download.yaml"
        arr = self.tmp / "003-prowlarr.yaml"
        infos = {
            caddy: mod.ComposeInfo(caddy, services={"caddy"}, networks={"caddy_backbone", "download_network"}),
            plex: mod.ComposeInfo(plex, services={"plex"}, container_peers={"caddy"}, networks={"caddy_backbone"}),
            sab: mod.ComposeInfo(sab, services={"sabnzbd"}, networks={"download_network"}, static_networks={"download_network"}),
            arr: mod.ComposeInfo(arr, services={"prowlarr"}, networks={"arr_network"}),
        }
        original = mod._compose_info
        mod._compose_info = lambda file: infos[file]
        self.addCleanup(setattr, mod, "_compose_info", original)

        waves = mod._compose_start_waves([plex, caddy, sab, arr])

        caddy_wave = next(i for i, wave in enumerate(waves) if caddy in wave)
        sab_wave = next(i for i, wave in enumerate(waves) if sab in wave)
        plex_wave = next(i for i, wave in enumerate(waves) if plex in wave)
        self.assertLess(caddy_wave, plex_wave)
        self.assertLess(sab_wave, plex_wave)

    def test_failed_wave_blocks_dependents(self):
        first = self.tmp / "first.yaml"
        dependent = self.tmp / "dependent.yaml"
        independent = self.tmp / "independent.yaml"
        first.touch()
        dependent.touch()
        independent.touch()
        original_waves = mod._compose_start_waves
        original_dependencies = mod._compose_dependencies
        original_action = mod._compose_action
        mod._compose_start_waves = lambda *_args: [[first], [dependent, independent]]
        mod._compose_dependencies = lambda _files: {
            first: set(), dependent: {first}, independent: set()
        }
        calls: list[Path] = []

        def fail_first(file: Path, _action: str, *, wait: bool = False) -> bool:
            calls.append(file)
            return False

        mod._compose_action = fail_first
        self.addCleanup(setattr, mod, "_compose_start_waves", original_waves)
        self.addCleanup(setattr, mod, "_compose_dependencies", original_dependencies)
        self.addCleanup(setattr, mod, "_compose_action", original_action)
        original_sleep = mod.time.sleep
        mod.time.sleep = lambda _seconds: None
        self.addCleanup(setattr, mod.time, "sleep", original_sleep)

        self.assertFalse(mod.manage_docker_services([first, dependent, independent], "start"))
        self.assertEqual(calls, [first, independent])


class TestPreFlightDryRun(ScriptTestCase):
    def test_invalid_compression_tool_is_aggregated_not_raised(self):
        mod.dry_run_mode = True
        mod.config.compression_tool = "zstd"
        mod.pre_flight_checks()  # must not raise in dry-run mode
        self.assertTrue(mod.backup_state.errors)
        self.assertIn("Invalid compression_tool", mod.backup_state.errors[0])

    def test_invalid_shutdown_method_is_aggregated_not_raised(self):
        mod.dry_run_mode = True
        mod.config.docker_shutdown_method = "dwn"
        mod.pre_flight_checks()  # must not raise in dry-run mode
        self.assertTrue(mod.backup_state.errors)
        self.assertIn("Invalid docker shutdown_method", mod.backup_state.errors[0])

    def test_mixed_identity_is_aggregated_not_raised(self):
        # A post-quantum + classic mix makes age refuse to encrypt (incompatible
        # recipients), so pre-flight must fail fast rather than warn-and-continue.
        identity = self.tmp / "mixed.txt"
        identity.write_text(
            "AGE-SECRET-KEY-PQ-1EXAMPLEEXAMPLEEXAMPLE\n"
            "AGE-SECRET-KEY-1EXAMPLEEXAMPLEEXAMPLE\n"
        )
        mod.config.age_identity_file = identity
        mod.dry_run_mode = True
        mod.pre_flight_checks()  # must not raise in dry-run mode
        self.assertTrue(mod.backup_state.errors)
        self.assertIn("mixes post-quantum and classic", mod.backup_state.errors[0])

    def test_unreadable_identity_is_aggregated_not_raised(self):
        # If the identity exists and is non-empty but can't be read (OSError ->
        # _scan_identity_key_types returns None), pre-flight must fail fast
        # instead of silently skipping the key-type check and only failing later
        # in the age pipeline. Patch the scanner to force the None branch (the
        # OSError -> None mapping itself is covered by
        # TestIdentityClassification.test_unknown_when_unreadable), keeping this
        # test deterministic whether or not it runs as root.
        identity = self.tmp / "present-but-unreadable.txt"
        identity.write_text("AGE-SECRET-KEY-PQ-1EXAMPLEEXAMPLEEXAMPLE\n")
        original = mod._scan_identity_key_types
        mod._scan_identity_key_types = lambda _identity: None
        self.addCleanup(setattr, mod, "_scan_identity_key_types", original)
        mod.config.age_identity_file = identity
        mod.dry_run_mode = True
        mod.pre_flight_checks()  # must not raise in dry-run mode
        self.assertTrue(mod.backup_state.errors)
        self.assertIn("could not be read", mod.backup_state.errors[0])

    def test_placeholders_are_reported_until_set(self):
        mod.dry_run_mode = True
        mod.pre_flight_checks()
        self.assertIn("[backup] sources, [backup] owner_user", mod.backup_state.errors[0])
        # Uptime Kuma is optional: without a password it is only turned off.
        self.assertNotIn("[uptime_kuma] url", mod.backup_state.errors[0])

        mod.config = mod.Config(
            backup_sources=[self.tmp], backup_user="root", backup_group="root"
        )
        self.assertEqual(mod._unset_placeholders(), ["[rclone] remote_dest"])
        mod.config.rclone_remote_dest = "made-up:backups"
        self.assertEqual(mod._unset_placeholders(), [])
        mod.config.uptime_kuma_password = "made-up"
        self.assertEqual(
            mod._unset_placeholders(), ["[uptime_kuma] url", "[uptime_kuma] username"]
        )

    def test_dry_run_problems_are_recorded_as_errors(self):
        # On any non-root test machine at least the root check fails, so the
        # dry run must record an error (=> non-zero exit) instead of only
        # logging warnings.
        if os.geteuid() == 0:
            self.skipTest("running as root; no guaranteed pre-flight problem")
        mod.dry_run_mode = True
        mod.pre_flight_checks()
        self.assertTrue(mod.backup_state.has_critical_errors)


class TestRcloneRetryClassification(ScriptTestCase):
    def test_non_retryable_codes(self):
        for code in (1, 3, 4, 7):
            self.assertFalse(mod._is_retryable_rclone_error(code), code)

    def test_retryable_codes(self):
        for code in (2, 5, 6, 8, 9):
            self.assertTrue(mod._is_retryable_rclone_error(code), code)


class TestDetermineFinalStatus(ScriptTestCase):
    def test_failure_wins(self):
        status, color, _ = mod.determine_final_status(False, ["a warning"])
        self.assertEqual(status, "Failed")
        self.assertEqual(color, mod.COLOR_RED)

    def test_success_with_warnings_is_yellow(self):
        status, color, _ = mod.determine_final_status(True, ["a warning"])
        self.assertEqual(status, "Completed with Warnings")
        self.assertEqual(color, mod.COLOR_YELLOW)

    def test_clean_success_is_green(self):
        status, color, _ = mod.determine_final_status(True, [])
        self.assertEqual(status, "Success")
        self.assertEqual(color, mod.COLOR_GREEN)


class TestConfigLoading(ScriptTestCase):
    def _write(self, content: str) -> Path:
        path = self.tmp / "config.toml"
        path.write_text(content)
        return path

    def test_missing_default_path_uses_defaults(self):
        # Point the default path into the temp dir so the test does not pick
        # up a real /etc/backup-script.toml on machines that have one.
        original = mod.DEFAULT_CONFIG_PATH
        mod.DEFAULT_CONFIG_PATH = self.tmp / "absent.toml"
        self.addCleanup(setattr, mod, "DEFAULT_CONFIG_PATH", original)
        cfg = mod.load_config(None)
        self.assertEqual(cfg, mod.Config())

    def test_missing_explicit_path_is_error(self):
        with self.assertRaises(mod.ConfigError):
            mod.load_config(self.tmp / "nope.toml")

    def test_values_override_defaults(self):
        path = self._write(
            """
[retention]
backups = 9

[backup]
sources = ["/a", "/b"]
compression_tool = "gzip"

[docker]
enabled = false

[paths]
backup_root_dir = "/custom/backups"
"""
        )
        cfg = mod.load_config(path)
        self.assertEqual(cfg.retention_backups, 9)
        self.assertEqual(cfg.backup_sources, [Path("/a"), Path("/b")])
        self.assertEqual(cfg.compression_tool, "gzip")
        self.assertFalse(cfg.docker_enabled)
        self.assertEqual(cfg.backup_root_dir, Path("/custom/backups"))
        # Untouched settings keep their defaults.
        self.assertEqual(cfg.retention_logs, mod.Config().retention_logs)

    def test_unknown_section_rejected(self):
        path = self._write("[typo_section]\nfoo = 1\n")
        with self.assertRaises(mod.ConfigError):
            mod.load_config(path)

    def test_unknown_key_rejected(self):
        path = self._write("[retention]\nbackupz = 3\n")
        with self.assertRaises(mod.ConfigError):
            mod.load_config(path)

    def test_removed_legacy_password_file_gives_upgrade_hint(self):
        # A stale config with the dropped [encryption] legacy_password_file key
        # must fail with an actionable message, not the bare "unknown key" one.
        path = self._write('[encryption]\nlegacy_password_file = "/root/.key"\n')
        with self.assertRaises(mod.ConfigError) as ctx:
            mod.load_config(path)
        message = str(ctx.exception)
        self.assertIn("legacy openssl", message)
        self.assertIn("Delete it", message)

    def test_unknown_encryption_key_still_generic(self):
        # A genuinely-unknown key must keep the generic error - the removed-key
        # special case must not swallow every unknown key in the section.
        path = self._write('[encryption]\nbogus_key = "x"\n')
        with self.assertRaises(mod.ConfigError) as ctx:
            mod.load_config(path)
        self.assertIn("unknown key", str(ctx.exception))

    def test_wrong_type_rejected(self):
        path = self._write('[retention]\nbackups = "three"\n')
        with self.assertRaises(mod.ConfigError):
            mod.load_config(path)
        path = self._write("[docker]\nenabled = 1\n")
        with self.assertRaises(mod.ConfigError):
            mod.load_config(path)

    def test_negative_retention_rejected(self):
        path = self._write("[retention]\nbackups = -1\n")
        with self.assertRaises(mod.ConfigError):
            mod.load_config(path)
        path = self._write("[retention]\nlogs = -3\n")
        with self.assertRaises(mod.ConfigError):
            mod.load_config(path)

    def test_env_overrides_secrets(self):
        path = self._write('[uptime_kuma]\npassword = "from-file"\n')
        os.environ[mod.ENV_UPTIME_KUMA_PASSWORD] = "from-env"
        os.environ[mod.ENV_DISCORD_WEBHOOK_URL] = "https://discord.example/hook"
        self.addCleanup(os.environ.pop, mod.ENV_UPTIME_KUMA_PASSWORD, None)
        self.addCleanup(os.environ.pop, mod.ENV_DISCORD_WEBHOOK_URL, None)
        cfg = mod.load_config(path)
        self.assertEqual(cfg.uptime_kuma_password, "from-env")
        self.assertEqual(cfg.discord_webhook_url, "https://discord.example/hook")

    def test_default_config_toml_round_trips_to_defaults(self):
        # The generated example config must parse and reproduce the defaults
        # exactly - this keeps --print-default-config in sync with Config.
        for env in (mod.ENV_UPTIME_KUMA_PASSWORD, mod.ENV_DISCORD_WEBHOOK_URL):
            os.environ.pop(env, None)
        path = self._write(mod.default_config_toml())
        cfg = mod.load_config(path)
        self.assertEqual(cfg, mod.Config())


class TestRotation(ScriptTestCase):
    def _make_files(self, names: list[str]) -> list[Path]:
        paths = []
        for i, name in enumerate(names):
            p = self.tmp / name
            p.write_text("x")
            # Deterministic mtimes: later in the list = newer.
            ts = time.time() - (len(names) - i) * 60
            os.utime(p, (ts, ts))
            paths.append(p)
        return paths

    def test_keeps_newest_n(self):
        files = self._make_files([f"{i}_backup.tar.gz.age" for i in range(5)])
        removed = mod.rotate_items(self.tmp, "*.tar.gz.age", 2)
        self.assertEqual(sorted(p.name for p in removed), sorted(p.name for p in files[:3]))
        remaining = sorted(p.name for p in self.tmp.glob("*.age"))
        self.assertEqual(remaining, sorted(p.name for p in files[3:]))

    def test_multiple_patterns_rotate_together(self):
        # rotate_items accepts a list of globs and rotates their union as one
        # pool, keeping the newest retention_count across all patterns.
        old = self._make_files(["old1_backup.tar.gz.age", "old2.log"])
        new = self._make_files(["new1_backup.tar.gz.age", "new2.log"])
        # old files were created first but _make_files re-bases mtimes per
        # call; force the old files to be oldest explicitly.
        for p in old:
            os.utime(p, (time.time() - 10_000, time.time() - 10_000))
        removed = mod.rotate_items(self.tmp, ["*.tar.gz.age", "*.log"], 2)
        self.assertEqual(sorted(p.name for p in removed), sorted(p.name for p in old))
        self.assertTrue(all(p.exists() for p in new))

    def test_dry_run_removes_nothing(self):
        files = self._make_files([f"{i}_backup.tar.gz.age" for i in range(4)])
        mod.dry_run_mode = True
        removed = mod.rotate_items(self.tmp, "*.tar.gz.age", 1)
        self.assertEqual(len(removed), 3)
        self.assertTrue(all(p.exists() for p in files))

    def test_directories_are_ignored(self):
        (self.tmp / "dir_backup.tar.gz.age").mkdir()
        removed = mod.rotate_items(self.tmp, "*.tar.gz.age", 0)
        self.assertEqual(removed, [])
        self.assertTrue((self.tmp / "dir_backup.tar.gz.age").is_dir())

    def test_orphan_manifest_cleanup(self):
        backup = self.tmp / "a_backup.tar.gz.age"
        backup.write_text("x")
        kept = self.tmp / "a_backup.tar.gz.age.sha256"
        kept.write_text("y")
        orphan = self.tmp / "gone_backup.tar.gz.age.sha256"
        orphan.write_text("z")
        mod.cleanup_orphan_manifests(self.tmp)
        self.assertTrue(kept.exists())
        self.assertFalse(orphan.exists())


class TestLocking(ScriptTestCase):
    def setUp(self):
        super().setUp()
        self.lock_path = self.tmp / "test.lock"

    def test_acquire_writes_pid_and_cleans_up(self):
        with mod.acquire_lock(self.lock_path):
            self.assertTrue(self.lock_path.exists())
            self.assertEqual(int(self.lock_path.read_text()), os.getpid())
        self.assertFalse(self.lock_path.exists())

    def test_contention_does_not_delete_winners_lock(self):
        # Simulate another *live* process holding the lock. PID 1 always
        # exists and os.kill(1, 0) raises PermissionError => "alive".
        self.lock_path.write_text("1")
        ctx = mod.acquire_lock(self.lock_path)
        with self.assertRaises(FileExistsError):
            ctx.__enter__()
        # The critical regression check: the loser must NOT have removed
        # the winner's lock file on its way out.
        self.assertTrue(self.lock_path.exists())
        self.assertEqual(self.lock_path.read_text(), "1")

    def test_stale_lock_is_taken_over(self):
        # A PID that cannot exist on any sane system.
        self.lock_path.write_text("99999999")
        with mod.acquire_lock(self.lock_path):
            self.assertEqual(int(self.lock_path.read_text()), os.getpid())
        self.assertFalse(self.lock_path.exists())

    def test_lock_without_pid_uses_age(self):
        self.lock_path.write_text("")
        # Fresh empty lock: not stale.
        self.assertFalse(mod.is_stale_lock(self.lock_path))
        # Ancient empty lock: stale.
        old = time.time() - mod.config.script_overall_timeout - 100
        os.utime(self.lock_path, (old, old))
        self.assertTrue(mod.is_stale_lock(self.lock_path))


class TestSha256Manifest(ScriptTestCase):
    def test_manifest_content(self):
        import hashlib

        backup = self.tmp / "b_backup.tar.gz.age"
        backup.write_bytes(b"some backup bytes")
        manifest = mod.write_sha256_manifest(backup)
        self.assertIsNotNone(manifest)
        digest, name = manifest.read_text().split()
        self.assertEqual(digest, hashlib.sha256(b"some backup bytes").hexdigest())
        self.assertEqual(name, backup.name)

    def test_dry_run_writes_nothing(self):
        mod.dry_run_mode = True
        backup = self.tmp / "b_backup.tar.gz.age"
        backup.write_bytes(b"x")
        self.assertIsNone(mod.write_sha256_manifest(backup))
        self.assertFalse(Path(str(backup) + ".sha256").exists())


@unittest.skipUnless(AGE and AGE_KEYGEN, "age/age-keygen not installed")
class TestRestoreRoundTrip(ScriptTestCase):
    """Round-trip through verify_backup and run_restore using an archive
    built with plain tar flags (works with both GNU tar and bsdtar)."""

    def setUp(self):
        super().setUp()
        self.identity = self.tmp / "key.txt"
        subprocess.run(
            [AGE_KEYGEN, "-o", str(self.identity)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        self.identity.chmod(0o600)

        self.src = self.tmp / "src"
        (self.src / "sub").mkdir(parents=True)
        (self.src / "hello.txt").write_text("hello world\n")
        (self.src / "sub" / "nested.txt").write_text("nested content\n")

        # Build fixture archive: tar | gzip | age (no GNU-only flags).
        self.backup_file = self.tmp / "fixture_backup.tar.gz.age"
        tar = subprocess.Popen(
            [mod.resolve_tar(), "-cf", "-", "-C", str(self.tmp), "src"],
            stdout=subprocess.PIPE,
        )
        gz = subprocess.Popen(
            ["gzip", "-3"], stdin=tar.stdout, stdout=subprocess.PIPE
        )
        age = subprocess.Popen(
            [AGE, "-e", "-i", str(self.identity), "-o", str(self.backup_file)],
            stdin=gz.stdout,
        )
        tar.stdout.close()
        gz.stdout.close()
        self.assertEqual(age.wait(timeout=60), 0)
        self.assertEqual(gz.wait(timeout=10), 0)
        self.assertEqual(tar.wait(timeout=10), 0)

        mod.config.age_identity_file = self.identity
        mod.config.compression_tool = "gzip"

    def test_verify_backup_succeeds(self):
        self.assertTrue(mod.verify_backup(self.backup_file))

    def test_verify_backup_detects_corruption(self):
        corrupted = self.tmp / "corrupt_backup.tar.gz.age"
        data = bytearray(self.backup_file.read_bytes())
        data[len(data) // 2] ^= 0xFF
        corrupted.write_bytes(bytes(data))
        with self.assertRaises(mod.BackupVerificationError):
            mod.verify_backup(corrupted)

    def test_restore_list(self):
        rc = mod.run_restore(
            backup_file=self.backup_file,
            output_dir=None,
            list_only=True,
            force=False,
            identity=self.identity,        )
        self.assertEqual(rc, 0)

    def test_restore_extract_and_compare(self):
        out = self.tmp / "restored"
        rc = mod.run_restore(
            backup_file=self.backup_file,
            output_dir=out,
            list_only=False,
            force=False,
            identity=self.identity,        )
        self.assertEqual(rc, 0)
        self.assertEqual((out / "src" / "hello.txt").read_text(), "hello world\n")
        self.assertEqual(
            (out / "src" / "sub" / "nested.txt").read_text(), "nested content\n"
        )

    def test_restore_refuses_nonempty_output_dir(self):
        out = self.tmp / "occupied"
        out.mkdir()
        (out / "existing.txt").write_text("do not clobber")
        rc = mod.run_restore(
            backup_file=self.backup_file,
            output_dir=out,
            list_only=False,
            force=False,
            identity=self.identity,        )
        self.assertEqual(rc, 1)
        self.assertEqual((out / "existing.txt").read_text(), "do not clobber")

    def test_restore_rejects_unknown_format(self):
        weird = self.tmp / "backup.tar.zst"
        weird.write_bytes(b"x")
        rc = mod.run_restore(
            backup_file=weird,
            output_dir=None,
            list_only=True,
            force=False,
            identity=self.identity,        )
        self.assertEqual(rc, 1)


@unittest.skipUnless(
    AGE and AGE_KEYGEN and _tar_is_gnu(), "age and GNU tar required"
)
class TestCreateBackupEndToEnd(ScriptTestCase):
    """Full create_backup -> verify_backup -> restore cycle. Needs GNU tar
    (the streaming pipeline uses GNU-only flags), so this runs on the server
    and on machines with brew's gnu-tar, and skips elsewhere."""

    def test_create_verify_restore(self):
        identity = self.tmp / "key.txt"
        subprocess.run(
            [AGE_KEYGEN, "-o", str(identity)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        identity.chmod(0o600)

        src = self.tmp / "data"
        src.mkdir()
        (src / "a.txt").write_text("alpha")
        excluded = src / "excluded"
        excluded.mkdir()
        (excluded / "b.txt").write_text("should not appear")

        mod.config.age_identity_file = identity
        mod.config.compression_tool = "gzip"
        mod.config.backup_sources = [src]
        mod.config.backup_exclusions = [excluded]
        mod.config.plex_data_dir = self.tmp / "no-plex-here"

        backup_file = self.tmp / "e2e_backup.tar.gz.age"
        self.assertTrue(mod.create_backup(backup_file))
        self.assertTrue(mod.verify_backup(backup_file))

        out = self.tmp / "restored"
        rc = mod.run_restore(
            backup_file=backup_file,
            output_dir=out,
            list_only=False,
            force=False,
            identity=identity,        )
        self.assertEqual(rc, 0)
        restored_root = out / str(src.resolve()).lstrip("/")
        self.assertEqual((restored_root / "a.txt").read_text(), "alpha")
        self.assertFalse((restored_root / "excluded").exists())


class TestIdentityClassification(ScriptTestCase):
    """_identity_is_post_quantum classifies an age identity by key prefix."""

    def test_detects_post_quantum_key(self):
        key = self.tmp / "pq.txt"
        key.write_text(
            "# created: 2025-01-01T00:00:00Z\n"
            "# public key: age1pq1abc\n"
            "AGE-SECRET-KEY-PQ-1EXAMPLEEXAMPLEEXAMPLE\n"
        )
        self.assertIs(mod._identity_is_post_quantum(key), True)

    def test_detects_classic_key(self):
        key = self.tmp / "classic.txt"
        key.write_text(
            "# created: 2025-01-01T00:00:00Z\n"
            "# public key: age1abc\n"
            "AGE-SECRET-KEY-1EXAMPLEEXAMPLEEXAMPLE\n"
        )
        self.assertIs(mod._identity_is_post_quantum(key), False)

    def test_unknown_when_unreadable(self):
        self.assertIsNone(mod._identity_is_post_quantum(self.tmp / "missing.txt"))

    def test_detects_mixed_keys(self):
        key = self.tmp / "mixed.txt"
        key.write_text(
            "AGE-SECRET-KEY-PQ-1EXAMPLEEXAMPLEEXAMPLE\n"
            "AGE-SECRET-KEY-1EXAMPLEEXAMPLEEXAMPLE\n"
        )
        # A mixed file is flagged distinctly (age refuses to encrypt to both),
        # while the ternary classifier still reports True (a PQ key is present).
        self.assertEqual(mod._scan_identity_key_types(key), (True, True))
        self.assertIs(mod._identity_is_post_quantum(key), True)


class TestAgeVersionSupportsPq(ScriptTestCase):
    """_age_version_supports_pq gates the post-quantum pre-flight check: True
    for age >= 1.3.0, False for older, None when the version is undeterminable
    (so pre-flight fails open rather than blocking an oddly-versioned age).
    Stubs run_command so no real age binary is needed."""

    def _stub_version(self, *, stdout="", stderr="", returncode=0):
        result = subprocess.CompletedProcess(
            ["age", "--version"], returncode, stdout, stderr
        )
        original = mod.run_command
        mod.run_command = lambda *_a, **_k: result
        self.addCleanup(setattr, mod, "run_command", original)

    def test_newer_patch_supported(self):
        self._stub_version(stdout="v1.3.1\n")
        self.assertIs(mod._age_version_supports_pq("age"), True)

    def test_exact_threshold_supported(self):
        self._stub_version(stdout="v1.3.0\n")
        self.assertIs(mod._age_version_supports_pq("age"), True)

    def test_older_minor_unsupported(self):
        self._stub_version(stdout="v1.2.9\n")
        self.assertIs(mod._age_version_supports_pq("age"), False)

    def test_much_older_unsupported(self):
        self._stub_version(stdout="v1.2.0\n")
        self.assertIs(mod._age_version_supports_pq("age"), False)

    def test_unparseable_version_is_none(self):
        self._stub_version(stdout="(devel)\n")
        self.assertIsNone(mod._age_version_supports_pq("age"))

    def test_nonzero_returncode_is_none(self):
        self._stub_version(stdout="v1.3.1\n", returncode=1)
        self.assertIsNone(mod._age_version_supports_pq("age"))

    def test_version_read_from_stderr_when_stdout_empty(self):
        self._stub_version(stdout="", stderr="v1.3.1\n")
        self.assertIs(mod._age_version_supports_pq("age"), True)

    def test_command_error_is_none(self):
        original = mod.run_command

        def boom(*_a: object, **_k: object) -> object:
            raise OSError("age missing")

        mod.run_command = boom
        self.addCleanup(setattr, mod, "run_command", original)
        self.assertIsNone(mod._age_version_supports_pq("age"))


@unittest.skipUnless(
    _age_supports_pq() and AGE, "age + age-keygen -pq (age >= 1.3.0) required"
)
class TestPostQuantumRoundTrip(ScriptTestCase):
    """Confirm the encrypt/verify/restore round-trip works with a post-quantum
    (-pq) age identity - the recipient type the backup pipeline relies on."""

    def test_pq_verify_and_restore(self):
        identity = self.tmp / "pqkey.txt"
        subprocess.run(
            [AGE_KEYGEN, "-pq", "-o", str(identity)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        identity.chmod(0o600)
        # Sanity: the generated key really is post-quantum.
        self.assertIs(mod._identity_is_post_quantum(identity), True)

        src = self.tmp / "src"
        (src / "sub").mkdir(parents=True)
        (src / "hello.txt").write_text("pq hello\n")

        # Build fixture archive: tar | gzip | age (no GNU-only flags).
        backup_file = self.tmp / "pq_backup.tar.gz.age"
        tar = subprocess.Popen(
            [mod.resolve_tar(), "-cf", "-", "-C", str(self.tmp), "src"],
            stdout=subprocess.PIPE,
        )
        gz = subprocess.Popen(
            ["gzip", "-3"], stdin=tar.stdout, stdout=subprocess.PIPE
        )
        age = subprocess.Popen(
            [AGE, "-e", "-i", str(identity), "-o", str(backup_file)],
            stdin=gz.stdout,
        )
        tar.stdout.close()
        gz.stdout.close()
        self.assertEqual(age.wait(timeout=60), 0)
        self.assertEqual(gz.wait(timeout=10), 0)
        self.assertEqual(tar.wait(timeout=10), 0)

        mod.config.age_identity_file = identity
        mod.config.compression_tool = "gzip"

        self.assertTrue(mod.verify_backup(backup_file))

        out = self.tmp / "restored"
        rc = mod.run_restore(
            backup_file=backup_file,
            output_dir=out,
            list_only=False,
            force=False,
            identity=identity,
        )
        self.assertEqual(rc, 0)
        self.assertEqual((out / "src" / "hello.txt").read_text(), "pq hello\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
