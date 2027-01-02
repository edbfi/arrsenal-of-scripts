# arr-danish-audio-check

This project contains scripts for Radarr and Sonarr to check if the imported file has a Danish audio track. If every audio track is tagged with another language, the script deletes the imported file and marks the download as failed. A file imported without a download ID, such as a manual import, is deleted without marking any download.

The file is kept if the script can't tell: `ffprobe` is missing or can't read the file, there is no audio, or no track is tagged as Danish and at least one has no clear language code. `ffprobe` reports some tracks without a usable language as English, mainly in Matroska files, so those count as tagged. The reason is in the script's output, which Radarr and Sonarr write to their log at the Debug level.

## Scripts

### Radarr Script: `radarr-check-for-danish-audio.sh`

This script checks for a Danish audio track in files managed by Radarr. If every audio track is tagged with another language, it deletes the movie file and marks the download as failed.

#### Usage

1. The path to `ffprobe` is set by default to `/app/bin/ffprobe`, which is used by hotio Docker images. You can modify this path if needed:
    ```bash
    FFPROBE="/app/bin/ffprobe"
    RADARR_API_URL="http://localhost:7878/api/v3"
    RADARR_API_KEY="your_api_key_here"
    ```

2. Ensure the script has executable permissions:
    ```bash
    chmod +x radarr/radarr-check-for-danish-audio.sh
    ```

3. Configure Radarr to execute the script after a download is completed:
    - Go to Radarr Settings.
    - Navigate to `Connect` -> `Connections`.
    - Click on `+` to add a new connection.
    - Choose `Custom Script`.
    - Fill in the required fields:
      - Name: `Danish Audio Check`
      - Path: `/path/to/radarr/radarr-check-for-danish-audio.sh`
      - Select "On Import" and "On Upgrade" in "Notification Triggers".
    - Save the connection.

### Sonarr Script: `sonarr-check-for-danish-audio.sh`

This script checks for a Danish audio track in files managed by Sonarr. If every audio track is tagged with another language, it deletes the episode file and marks the download as failed.

#### Usage

1. The path to `ffprobe` is set by default to `/app/bin/ffprobe`, which is used by hotio Docker images. You can modify this path if needed:
    ```bash
    FFPROBE="/app/bin/ffprobe"
    SONARR_API_URL="http://localhost:8989/api/v3"
    SONARR_API_KEY="your_api_key_here"
    ```

2. Ensure the script has executable permissions:
    ```bash
    chmod +x sonarr/sonarr-check-for-danish-audio.sh
    ```

3. Configure Sonarr to execute the script after a download is completed:
    - Go to Sonarr Settings.
    - Navigate to `Connect` -> `Connections`.
    - Click on `+` to add a new connection.
    - Choose `Custom Script`.
    - Fill in the required fields:
      - Name: `Danish Audio Check`
      - Path: `/path/to/sonarr/sonarr-check-for-danish-audio.sh`
      - Select "On Import" and "On Upgrade" in "Notification Triggers".
    - Save the connection.

## Log Functions

Both scripts include log functions to provide debug and informational messages with timestamps:
- `log_debug()`
- `log_info()`

## License

The original code is licensed under the GNU Affero General Public License, version 3
or (at your option) any later version (`AGPL-3.0-or-later`). See the
[project license notice](../README.md) and [LICENSE](../LICENSE) for details.
