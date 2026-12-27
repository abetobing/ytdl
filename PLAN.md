# ytdl Application Plan

## Objective

Build a Python command-line application named `ytdl` that downloads a YouTube video as either a video file or an audio file through an interactive workflow.

## Invocation

```sh
ytdl <youtube-url>
```

The command accepts one YouTube video or playlist URL. Validate the URL and retrieve metadata before presenting download choices. A watch URL containing both a video ID and a playlist parameter still selects only that video; use a `/playlist?list=...` URL to download the whole playlist.

## Playlist Downloads

- Check that a playlist is publicly accessible before downloading any entries. Accessible unlisted playlists are supported without authentication.
- For private or authentication-restricted playlists, show exactly: `Youtube playlist is private access, make sure playlist is public`.
- Apply the requested audio/video format and quality to every entry. In interactive mode, prompt once using the first accessible video's formats.
- Resolve each video's actual source formats independently. Explicit resolutions remain exact; the `--video` shortcut defaults to MP4 at 1080 pixels and falls back to the highest compatible lower resolution per item.
- Process the playlist lazily with at most two active download workers, reduced to one on a single-CPU machine. Use one fragment download per worker and serialize single-threaded FFmpeg conversion to minimize CPU and memory usage.
- Continue after individual inaccessible/deleted videos or download failures, report each failure, and show a final success/failure summary. Return a nonzero exit status if any item or playlist page fails.
- On cancellation, stop pending work, clean up active temporary files, and preserve completed downloads.
- Create a fresh `~/Downloads/<playlist-name>/` directory after validating access. Sanitize the name, fall back to the playlist ID when needed, and append a numeric suffix if the directory already exists.
- After every entry downloads successfully, print `Download complete, media stored at <directory-name>` with the full destination path. Keep partial-failure summaries distinct from full completion.

## Cooldown and Durable Recovery

- Keep yt-dlp's default User-Agent; do not rotate request identities or bypass challenges.
- Pause YouTube requests across workers and participating local users for at least five minutes on HTTP 429, three HTTP 403 responses within 60 seconds, or confirmed CAPTCHA/bot-check responses. Honor longer `Retry-After` delays, retry interrupted work once, and stop on recurrent blocking.
- Store transactional shared coordination and failure history in SQLite under the platform's system log directory: `/Library/Logs/ytdl` on macOS, `/var/log/ytdl` on Linux, or `%ProgramData%\ytdl\Logs` on Windows. Require administrator-provisioned group/ACL access; never run the downloader as root or silently use a per-user substitute.
- Keep private resumable job state in the current user's state directory. `--resume` reuses the original directory and matching saved preferences, skips only verified completed files, and preserves existing media on interruption.
- `--failures [YYYY-MM-DD]` inspects shared failures for the supplied local calendar day, defaulting to today, without a URL, network access, or media-tool dependencies.
- Keep SQLite locks short, streaming requests guarded, and existing download/conversion resource limits intact. Reject external network downloader paths that cannot enforce the shared cooldown.

## Interactive Workflow

1. **Choose media type:** prompt the user to select `video` or `audio`.
2. **Choose output format:**
   - For video, offer MP4 and other formats supported by the available streams and installed processing tools, such as WebM or MKV.
   - For audio, offer MP3, WAV, M4A, and other formats supported by the installed processing tools.
   - Show only options that the application can actually produce. Explain any required conversion.
3. **Choose quality:**
   - For video, list the available resolutions compatible with the selected output format, such as 360p, 720p, or 1080p. Do not offer resolutions above the source resolution or upscale the source.
   - For audio formats supporting a target encoding bitrate, prompt for bitrate in kbps, such as 128, 192, 256, or 320, restricted to values supported by the selected encoder.
   - For formats without a meaningful selectable encoding bitrate, such as uncompressed WAV, explain that bitrate selection does not apply and preserve source quality as far as the output format permits.
   - Explain that choosing a higher audio bitrate cannot restore quality absent from the source.
4. **Start downloading:** after collecting valid choices, display the output format, quality, and destination, then begin downloading automatically. Do not require an additional confirmation prompt.
5. **Process the media:** merge video and audio streams or convert audio when required to produce the selected output.
6. **Report completion:** show the final saved file path. On failure, show a useful error and return a nonzero exit status.

Video output must include audio when the source provides it. Audio output must contain no video track.

## Save Location

Save completed files to `~/Downloads` by default, resolving `~` to the current user's home directory. Create the directory if it does not exist.

## File Naming

Use these exact naming patterns:

- **Audio:** `<artist-name> - <song title> - <youtube video id>.<ext>`
- **Video:** `<channel name> - <video title> - <youtube video id>.<ext>`

Metadata rules:

- For audio, use artist and track-title metadata when available. Fall back to the channel name or uploader for the artist, and the video title for the song title.
- For video, use the channel name, falling back to the uploader if needed, and use the video title.
- If artist/channel metadata is absent, use `Unknown Artist` for audio or `Unknown Channel` for video. If title metadata is absent, use the video ID as the title.
- Preserve Unicode where supported. Replace characters that are unsafe in filenames, prevent path traversal, and keep the file inside the destination directory.
- The extension must match the actual output format.
- Never overwrite an existing file silently. Append a numeric suffix to the filename stem when needed, preserving the video ID.

## Implementation Requirements

- Use Python and provide an installable `ytdl` console command, with dependencies and the supported Python version declared in `pyproject.toml`.
- Use `yt-dlp` for YouTube metadata extraction and downloading instead of implementing a custom extractor.
- Use FFmpeg for merging, remuxing, and audio conversion where required. Check required tools before downloading and provide actionable installation guidance when they are missing.
- Prefer compatible source streams and avoid unnecessary re-encoding. Convert only when needed for the chosen output format or audio bitrate.
- Keep command-line interaction, format/quality selection, download processing, and filename generation separate enough to test independently.
- Display download and processing progress where available.
- Re-prompt after invalid interactive selections. Handle invalid URLs, unavailable videos, network failures, missing dependencies, processing errors, and unwritable destinations without an unhandled traceback during normal use.
- Handle cancellation cleanly, return a nonzero exit status, and never report an incomplete download as successful.
- Do not bypass authentication, DRM, paywalls, or other access restrictions. Users are responsible for downloading only material they are authorized to save.

## Acceptance Criteria

- `ytdl <youtube-url>` follows the media-type → format → quality → download workflow.
- Video downloads use the chosen container and resolution and include available source audio.
- Audio downloads use the chosen format and, when applicable, the chosen encoding bitrate.
- Format and quality choices reflect source availability and installed tool capabilities.
- Completed files are saved under `~/Downloads` using the specified naming conventions and metadata fallbacks.
- Existing files are not silently overwritten, and unsafe metadata cannot escape the destination directory.
- Automated tests cover selection behavior, quality constraints, filename generation and fallbacks, filename collisions, invalid input, dependency failures, and download/processing failures. Mock external services for deterministic tests.
- Verify the installed command end to end with authorized sample material, covering one video download and one audio download, and confirm each output's format, quality, filename, and destination.
