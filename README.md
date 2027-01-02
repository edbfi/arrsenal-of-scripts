<p align="center">
  <img src="assets/svg/arrsenal-of-scripts-logo.svg" alt="arrsenal-of-scripts logo" width="160" height="160">
</p>

<h1 align="center">arrsenal-of-scripts</h1>

<p align="center">
  <strong>Scripts for home servers, Sonarr and Radarr, and developer tools</strong>
</p>

<p align="center">
  <a href="https://github.com/edbfi/arrsenal-of-scripts/actions/workflows/ci.yml?query=branch%3Amain"><img src="https://img.shields.io/github/actions/workflow/status/edbfi/arrsenal-of-scripts/ci.yml?branch=main&amp;event=push&amp;label=CI&amp;style=flat" alt="CI on main"></a>
  <a href="https://github.com/python/cpython" title="CPython source"><img src="https://img.shields.io/badge/Python-3776AB?style=flat&amp;logo=python&amp;logoColor=white" alt="Python"></a>
  <a href="https://git.savannah.gnu.org/cgit/bash.git/" title="GNU Bash source"><img src="https://img.shields.io/badge/Bash-4EAA25?style=flat&amp;logo=gnubash&amp;logoColor=white" alt="Bash"></a>
  <a href="https://sourceforge.net/p/zsh/code/" title="Zsh source"><img src="https://img.shields.io/badge/Zsh-F15A24?style=flat&amp;logo=zsh&amp;logoColor=white" alt="Zsh"></a>
  <br>
  <a href="https://github.com/edbfi/arrsenal-of-scripts/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0--or--later-blue?style=flat" alt="License: AGPL-3.0-or-later"></a>
</p>

Scripts I wrote for my own servers and computers. Most work on their own, so take what you need and adapt it.

<p align="center">
  <img src="assets/readme/upkeep.gif" alt="Terminal running upkeep: it updates uv, ruff, bun, prek, codex and claude, several at a time, and shows each old and new version" width="720">
</p>

## Quick start

```sh
git clone https://github.com/edbfi/arrsenal-of-scripts.git
```

Pick a script below, read it, and replace the example paths, users and addresses with your own before you run it.

> [!WARNING]
> These scripts delete, overwrite, stop or upload things:
>
> - **Danish audio checks** delete the imported file if every audio track is tagged with a language other than Danish.
> - **power** removes every container on the host before a planned reboot or shutdown, including containers outside your stacks. Volumes are kept. It also removes unneeded system packages and untagged Docker images. In a power cut it stops them all and turns the host off.
> - **All three backup scripts** by default stop every running container, and delete old logs and [old backups](#old-backups). The tar version starts none of them again, the others only your Compose stacks. The Python version also deletes everything at the remote destination that is not in the local backup folder.
> - **rclone-sync-script** deletes files at the destination that are not in the source, and the oldest `.log` files in its log folder.
> - **upkeep** deletes old tool versions and download caches.
> - **hotio-migrate-script** and **modify-dashboard-icons-url** overwrite your Compose files, after making a backup and asking.
> - **hotio-support-script** uploads a container's logs and Compose settings, including any passwords in them, to logs.notifiarr.com for a year. The Python backup script uploads its log to PrivateBin if the `privatebin` command is installed.

## Developer tools

| Script | What it does |
| --- | --- |
| [upkeep](dev-tools/upkeep/README.md) | Keeps AI and developer command-line tools up to date on macOS and Linux, without disturbing running sessions. |
| [t3-antigravity-acp](dev-tools/t3-antigravity-acp/README.md) | Installs and updates the Antigravity agent for T3 Code, and can add a model picker for CLIProxyAPI. |
| [ai-agent-sudo](server-scripts/sudo/ai-agent-sudo.zsh) | Gives your user account, and so any AI agent you run, passwordless sudo for a limited time, by default for every command. |
| [claude-diag](miscellaneous/claude/claude-diag.py) | Writes a report on your Claude Code setup for troubleshooting, with known secret formats redacted. |

## Sonarr and Radarr

| Script | What it does |
| --- | --- |
| [Danish audio checks](arr-scripts/README.md) | Reject an import without Danish audio and mark the download as failed. |
| Modified time for [Sonarr](arr-scripts/sonarr/sonarr_touch_file_mtime.sh) and [Radarr](arr-scripts/radarr/radarr_touch_file_mtime.sh) | Set an imported file's date to now, so Plex sorts it as new. |

## Servers

| Script | What it does |
| --- | --- |
| [power](server-scripts/power/README.md) | Shuts Docker stacks down for a reboot, shutdown or power cut, and starts them again after a reboot. Installs system updates first, except in a power cut. |
| [7z-server-backup-script](server-scripts/backup/7z-server-backup-script.sh) | Backs up folders to an encrypted 7z archive. |
| [tar-server-backup-script](server-scripts/backup/tar-server-backup-script.sh) | Does the same with tar, gzip and OpenSSL. |
| [overengineered-backup-script](server-scripts/backup/python/overengineered-backup-script.py) | Makes backups encrypted with age, uploads them with rclone, and can restore them and report to Discord. |
| [rclone-sync-script](server-scripts/rclone/rclone-sync-script.sh) | Mirrors a folder to cloud storage and can report to Discord. |
| fail2ban-monitor for [Bash](server-scripts/fail2ban/fail2ban-monitor.sh) and [Zsh](server-scripts/fail2ban/fail2ban-monitor.zsh) | Shows banned IP addresses live in the terminal. The Zsh version covers only the `sshd` jail. |

### Old backups

The 7z and tar scripts keep the newest 5 backups, including the new one. Change `RETENTION_COUNT_BACKUPS` to keep more. The Python script keeps 3 by default, set with `backups` under `[retention]`.

> [!IMPORTANT]
> Earlier versions of the 7z and tar scripts never deleted old backups, so the first successful run can delete many. Run the script with `--dry-run` first to list them. They also gave incomplete backups the normal names, so check that the ones it keeps are good.

- Old backups are deleted only after the new one is made and verified without warnings. A missing source in 7z, or a file that changes while tar reads it, gives a warning.
- Only files directly in `BACKUP_ROOT_DIR` with the script's own names count: `2027-01-31_02-00-00-backup.7z` or `2027-01-31-02-00-00_backup.tar.gz.enc`.
- Give each server, and each copy of a script, its own folder, or they delete each other's backups. Move `.enc` backups made by old versions of the Python script too, as they have the same names as the tar script's.
- A failed run leaves a `.partial` file, and one with warnings a backup with `warnings` in its name. These are never counted or deleted, so remove them yourself.

## Docker and games

| Script | What it does |
| --- | --- |
| [hotio-support-script](miscellaneous/hotio/hotio-support-script.sh) | Prepares a support post for a container, with links to its logs and Compose settings. |
| [hotio-migrate-script](miscellaneous/hotio/hotio-migrate-script.sh) | Updates the VPN and DNS settings of `hotio/` and `engels74/` images in your Compose files. |
| [modify-dashboard-icons-url](miscellaneous/dashboard-icons-script/modify-dashboard-icons-url.sh) | Points old Dashboard Icons links in your Compose files to the project's new address and WebP format. |
| [valheim-mod-update-checker](game-servers-script/valheim/valheim-mod-update-checker.sh) | Compares your Valheim mods with the latest versions on Thunderstore. |

## License

[AGPL-3.0-or-later](LICENSE), unless a file says otherwise. Third-party material keeps its own license and notices.
