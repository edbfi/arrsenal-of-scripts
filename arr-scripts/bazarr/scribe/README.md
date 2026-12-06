# Bazarr adapter for ElevenLabs Scribe v3

The adapter exposes a WhisperAI-compatible API for Bazarr and Bazarr4K. Bazarr extracts the selected audio track and sends raw mono 16 kHz signed 16-bit little-endian PCM. The adapter transcribes it with Scribe v3 and returns a validated UTF-8 SRT in the source language. Bazarr writes the language-tagged file and uses its configured Lingarr instance for translation.

## Linux Docker deployment

Build from this directory. Use one service instance shared by both Bazarr containers. Configure your own Compose project with the following settings.

| Setting | Contract |
| --- | --- |
| Identity | Run as UID/GID `1000:1000`, the Dockerfile default. Drop all capabilities and enable `no-new-privileges:true`. |
| Filesystem | Set `read_only: true`. Mount `/tmp` as tmpfs with `size=400m,mode=1777,noexec,nosuid,nodev` for upload spooling. |
| Persistent state | Bind a private Linux filesystem directory to `/state` read-write. Make it service-owned and mode 0700. Use storage that supports file locking, SQLite, and `posix_fallocate`. Keep sufficient capacity for the cache and retained responses. Each paid job reserves 32 MiB there before submission. |
| API key | Bind a regular file to `/run/secrets/elevenlabs_key` read-only. Make the source file mode 0600 and readable by the service UID. Use a scoped key with Speech to Text access and an operator-set credit cap. Use a long bind with `create_host_path: false` to fail on a missing key file. Recreate the container after replacing the file by rename so Docker mounts the new inode. |
| Network | Expose port 9000 on the private Docker network shared with both Bazarr instances. Use a stable service alias, for example `http://scribe:9000`. Allow outbound HTTPS to ElevenLabs. Run without published host ports or media mounts. |
| Resources and shutdown | Set `cpus: 2` and `mem_limit: 1g`. Allow a 35-minute stop grace period. When using autoheal, set its stop timeout to 2100 seconds. |

Check `/status` and `/healthz` from both Bazarr containers. Health checks local key readability and state-directory writability. ElevenLabs calls are made only during an armed transcription. Keep keys, state and media outside Git.

## Choose languages and subtitle style

Set `SCRIBE_LANGUAGES` in the adapter's environment. For example, `en:eng,da:dan,ur:urd,tr:tur,ja:jpn` enables English, Danish, Urdu, Turkish and Japanese. Each pair maps the language code Bazarr sends to the corresponding Scribe ISO 639-3 code. Use any source language supported by both services. The setting replaces the default list of English, Danish, Urdu and Turkish. Existing Turkish dialogue permits and cache entries continue to work. Without an explicit language configuration, old CLI commands that omit `--language` still select Turkish. [Bazarr WhisperAI language table](https://github.com/morpheus65535/bazarr/blob/master/custom_libs/subliminal_patch/providers/whisperai.py) · [ElevenLabs transcription parameters](https://elevenlabs.io/docs/api-reference/speech-to-text/convert)

| Operator choice | Result |
| --- | --- |
| `SCRIBE_CAPTIONS=false` (default) | Dialogue subtitles. |
| `SCRIBE_CAPTIONS=true` | Include timed sounds such as laughter and footsteps when Scribe returns them. Bazarr's built-in client uses this server setting. |
| Direct API clients | `/asr` accepts `output=srt` or `output=vtt` and an optional `captions=true\|false` override. Bazarr itself requests SRT. Both file formats use the same paid transcript for a given profile. |

Caption mode controls transcript content. Bazarr owns language suffixes and subtitle metadata. Its WhisperAI request carries no forced-track or hearing-impaired flag. Use the actual audio language for transcription and Bazarr's Translate action for a different language.

## Request a subtitle through Bazarr

1. Set each Bazarr WhisperAI provider's URL, enable **Pass video name** and keep automatic fallback off. Choose a language profile matching a tagged audio track and check for a suitable subtitle already on disk.
2. Set `video` to the exact absolute path shown in Bazarr, `language` to the source language code and `max_seconds` to the authorized duration with a small margin for audio offsets. Distinct media must have distinct Bazarr-visible paths across the two instances. Arm the matching language and caption style. A permit expires in 24 hours and allows at most three hours of audio. The adapter allows five minutes for Bazarr to upload the extracted audio. An upload timeout leaves the permit available.

   ```sh
   docker compose exec -T scribe /app/.venv/bin/python /app/app.py \
     --language "$language" --arm "$video" "$max_seconds"
   ```

3. In Bazarr Manual Search, choose WhisperAI for the source language. Review the SRT, then use Translate through the Lingarr instance associated with that Bazarr.

The CLI inherits the configured caption style. Use `--captions` or `--no-captions` to select a specific style when arming, importing or releasing a job. Pass `--language` when you configure multiple languages. Each new combination of source language and caption style needs its own permit and can incur a charge. Identical audio served under the same profile reuses the saved transcription across both Bazarr instances. A successful job permanently consumes its path permit for that profile. For replacement media at the same path, use another Bazarr subtitle provider or upload a verified subtitle.

## Recover a transcription

Find the private response named `<audio-sha256>.json` in the profile directory under `/state/review/`. Original Turkish dialogue responses remain directly under `/state/review/`. A complete response can also exist as `.<audio-sha256>.json.pending` if staging completed before publication. A complete file has mode 0600 and is owned by the service. Mode 0200 marks an incomplete pending file. Preserve these files and their permissions.

For a rejected or interrupted job with complete evidence, review the flagged audio and prepare a corrected UTF-8 SRT no larger than four MiB. Place it in the private state directory and import it while the adapter is idle using the original Bazarr path.

```sh
docker compose exec -T scribe /app/.venv/bin/python /app/app.py \
  --language "$language" --import-srt "$video" /state/review/corrected.srt
```

The import checks cue order, overlap and bounds against the original audio duration. Repeat the same Manual Search to retrieve the reviewed subtitles from cache.

A confirmed local preflight failure, such as a missing key, failed disk reservation or connection setup failure, clears the job and requires a fresh permit after the issue is fixed. An upstream timeout, incomplete response or HTTP error without complete evidence stays blocked. Check the ElevenLabs account before making a billing decision. Preserve the ledger and avoid another paid request for an ambiguous job.

If ElevenLabs confirms that this exact request was never charged and is no longer processing, correct the cause (such as an expired key). While idle, clear the failed job and consumed permit with:

```sh
docker compose exec -T scribe /app/.venv/bin/python /app/app.py --language "$language" --release "$video" --confirm-no-charge
```

Release applies to a failed job or an interrupted claim. After your no-charge confirmation, it archives a service-owned incomplete (0200) pending file in the same private directory as `.<audio-sha256>.json.incomplete-<id>`. Complete evidence stays available for import and blocks release. Release sends no audio. A new transcription requires a fresh permit and can incur a charge. If billing is uncertain, leave the job blocked and use Bazarr's existing subtitle providers or upload a verified SRT in the matching Bazarr instance.

If you removed a language or changed its mapping, run the recovery CLI with the **original** code pair and caption setting. For example, to import a French dialogue subtitle after removing French from the server configuration, use the following command. The override applies only to the recovery process. For a confirmed unbilled release, use the same override and profile flags with `--release "$video" --confirm-no-charge`. Use `--captions` for jobs that included sound labels.

```sh
docker compose exec -T -e SCRIBE_LANGUAGES=fr:fra scribe /app/.venv/bin/python /app/app.py \
  --language fr --no-captions --import-srt "$video" /state/review/corrected.srt
```

## Pause, upgrade and roll back

1. Record each Bazarr's provider settings, then disable WhisperAI and save in both instances. Keep Lingarr and existing subtitles.
2. Run `docker compose exec -T scribe flock -n /state/job.lock true`. Exit 0 means the worker is idle. If busy, wait and check again before stopping the service.
3. For an adapter rollback, restore the previous source, image and matching Compose configuration. Retain the state bind with its ledger, permits, cached subtitles and private response files.
4. For a return to the previous transcription provider, restore each Bazarr's saved settings. Enable that provider only when its use is intended. Leave WhisperAI disabled to pause transcription entirely.
5. Check `/status` and `/healthz` for the restored adapter from both Bazarr containers. Save and reopen the Bazarr provider pages to verify the URL and enable state. Use an already cached clip if an end-to-end check is required.

## Development checks

Run from this directory on Linux with uv installed. The tests use mock upstream responses. Use Linux for the filesystem and container checks.

```sh
uv run --locked python tools/typing_gate.py --diff-ignores
uv run --locked uvx basedpyright@latest -p pyproject.toml
PYTHONPATH=src uv run --locked python -m unittest discover -s tests
```
