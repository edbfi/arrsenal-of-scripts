# Docker host power scripts

Use Python 3.15 and uv on a dedicated Linux Docker host. The scripts use the
standard library and call Docker Compose, GNU timeout, curl, apt and system power commands.
Review the scope of each action before scheduling it.

## Preview and configuration

From this directory, preview the UPS stop order with a local Docker daemon.

```sh
STACKS_DIR=/srv/stacks uv run --frozen src/power.py ups --dry-run
```

Set `STACKS_DIR` to an absolute path. Use one `compose.yaml` or `compose.yml`
per numbered subdirectory. Starts sort by path and defer `010-autoheal` until
last. Planned stops reverse that order. Check the special startup steps for
Caddy, Tautulli, Tauticord, Plex and Ente in [lifecycle.py](src/lifecycle.py).

For unattended jobs, put local settings in root-owned files in
`/etc/server-power/`. Each setting is a quoted TOML string, for example
`STACKS_DIR = "/srv/stacks"`. Files override environment variables of the
same name. Keep credentials and custom messages outside Git.

| File | Settings |
| --- | --- |
| `stacks.toml` | `STACKS_DIR` for planned and UPS actions |
| `ups.toml` | Optional `DISCORD_WEBHOOK_URL` and `DISCORD_PAYLOAD_FILE` for a custom JSON message |
| `sab.toml` | `SAB_API_URL` including the `/api` path and `SAB_API_KEY` |

Restrict the webhook and payload to root. Give the mover account read access
to `sab.toml`. Logs rotate at 10 MiB with five backups. Set `LOG_DIR` in
`stacks.toml` to change the default `/var/log/server-power`. In `sab.toml`
set `LOG_DIR` to a separate directory writable by the mover account.

## Plex playback notices

To enable notices, set `PLEX_PREFERENCES` in `stacks.toml` to the absolute
host path of the server's `Preferences.xml`. Set `PLEX_CONTAINER` if the
container name differs from `plex`. The container needs curl and the server
must allow playback termination. Keep the preferences file private.

After planned updates, immediately before stopping the
`plex-media-server` stack, the script requests that Plex end active playback.
On UPS shutdown it does so before parallel stops. The [Plex API](https://developer.plex.tv/pms/)
can show the supplied reason on supported clients. Playback ends immediately.
[The English and Danish messages](src/plex.py) distinguish maintenance,
shutdown and power loss. Failed requests do not block shutdown. The requests
share a ten-second budget for planned stops and three seconds for UPS.
Startup and dry-run never contact Plex.

## Commands

Pass one action to `uv run --frozen src/power.py`. Only `ups --dry-run` is
a preview. It queries Docker without sending notifications or stopping services.

- **`reboot-start` and `shutdown-start`** require root on a Debian or Ubuntu
  host. They pull images and run apt update, upgrade and autoremove before
  taking stacks down. A failed pull logs a warning. A failed apt command
  aborts before playback notices and Compose teardown. Package upgrades
  can still restart services. After one Compose down pass with orphan
  removal, the scripts **stop and remove every
  remaining container on the daemon**, including stopped containers outside
  the stacks directory. They repeat this check after ten seconds and refuse
  to reboot or shut down if containers remain. Container writable layers
  are lost. Volumes are retained. The scripts refuse to proceed if they find
  a discovered stack in a backup directory, a Compose backup alongside a
  discovered file, or conflicting container ownership. Application data
  directories below the discovery depth are ignored.
- **`reboot-end`** waits 30 seconds for system services, starts stacks and
  prunes dangling images. Schedule this separately at boot.
- **`ups`** requires root. It stops autoheal first, stops the other stacks in
  parallel, then tries to stop every remaining running container. It skips
  updates and removal. Once configuration passes validation, the default
  mode requests poweroff even when Docker stops fail.
  **`ups --no-shutdown`** leaves poweroff to the caller. Configure and verify
  `STACKS_DIR` in advance. Missing or invalid stack configuration aborts
  the job before it can stop containers or power off the host.
  Real UPS runs create `/run/server-power-ups`. Planned jobs check it before
  each change so they cannot resume startup or request reboot after a UPS stop.
  The marker clears on boot. If the host stays up after a cancelled poweroff,
  remove it manually only after confirming that power is stable.
- **`pause` and `resume`** control SABnzbd around an Unraid mover run.

## Unattended installation

Keep the checkout, runtime, configuration and Compose files protected from
untrusted writes. For the [entry point](src/power.py) to run directly, install
uv at `/opt/server-power/uv` and Python 3.15 at `/opt/server-power/python3.15`.
The shebang runs uv offline with that interpreter. Verify the preview under
the job account before enabling cron or UPS jobs.

Existing callers can use symlinks to the executable `src/power.py` under
`/opt/server-power/`. The names `rebootStart.sh`, `rebootEnd.sh`,
`shutdownStart.sh`, `shutdownUPS.sh`, `pauseSAB.sh`, `resumeSAB.sh` and
`ssh-gate.sh` select the corresponding Python actions. For example, root's
boot entry can be `@reboot /opt/server-power/rebootEnd.sh`.

The optional `ssh-gate` forced command accepts exact mover and UPS commands
using the install path or the legacy `$HOME/scripts/unraid` path. Unraid runs
`sudo /opt/server-power/shutdownUPS.sh --no-shutdown` then a separate
`sudo shutdown now`. The gate also permits `--dry-run`. Review the
[allowlist](src/unraid.py) and matching noninteractive sudo permissions
before enabling this key. It can power off the host.

## Checks

```sh
uv run --locked python ../../dev-tools/upkeep/tools/typing_gate.py --diff-ignores
uv run --locked --project ../../.github basedpyright -p pyproject.toml
PYTHONPATH=src uv run --locked python -m unittest discover -s tests
```

The tests use temporary directories and mock system commands.
