# ytdl

Python YouTube downloader for individual videos and accessible playlists. Choose video or audio, an available output format, and resolution or audio bitrate. Completed files are saved to `~/Downloads`.

## Install

Requires Python 3.11+, FFmpeg/ffprobe, and Deno. Python 3.14 is the tested version. For a new installation on macOS:

```sh
brew install python@3.14 ffmpeg deno
python3.14 -m venv .venv
.venv/bin/python -m pip install -e .
source .venv/bin/activate
```

If `.venv` already exists, reuse it instead of creating it again:

```sh
source .venv/bin/activate
python -m pip install -e .
```

Do not run a different Python version's `venv` command over an existing environment. An unversioned `python3` can change after a system upgrade. If an attempted recreation mixed Python versions, restore the environment using its original interpreter—for an environment originally created with Python 3.14:

```sh
python3.14 -m venv .venv
.venv/bin/python -m pip --version
```

This preserves the environment's installed packages; do not use `--clear`.

Other platforms: install Python 3.14, [FFmpeg and ffprobe](https://ffmpeg.org/download.html), and [Deno](https://docs.deno.com/runtime/getting_started/installation/), ensuring they are on `PATH`, then install the Python package as above using the platform's Python 3.14 command.

## Download

```sh
ytdl 'https://www.youtube.com/watch?v=<video-id>'
```

Select a numbered option or type its label. Downloading starts after the last selection; Ctrl-C cancels. Ongoing/upcoming live streams are unsupported. Watch URLs with a playlist parameter download only the specified video; use a `/playlist?list=...` URL for bulk downloading.

To download without any prompts, specify the format and its quality:

```sh
ytdl 'https://www.youtube.com/watch?v=<video-id>' --format=mp3 --bitrate=192
ytdl 'https://www.youtube.com/watch?v=<video-id>' --format=mp4 --resolution=1080
```

`--format` has the alias `-f`; `--bitrate` has the alias `-b`; `--resolution` has the alias `-r`. For example, use `-f mp3 -b 192` or `-f mp4 -r 1080`. Resolution values are positive numeric heights in pixels, such as `1080`, without a `p` suffix.

For no-prompt downloads with defaults:

```sh
ytdl 'https://www.youtube.com/watch?v=<video-id>' --audio
ytdl 'https://www.youtube.com/watch?v=<video-id>' --video
```

- `--audio`: MP3 audio only at 192 kbps. Override the bitrate with, for example, `--audio -b 256`.
- `--video`: MP4 at 1080 pixels, falling back to the highest available compatible resolution below 1080. If only higher resolutions exist, fail rather than upscale or select a higher resolution. Override with, for example, `--video -r 720`; an explicit resolution must be available exactly and never falls back.
- `--audio` and `--video` are mutually exclusive. A compatible `--format` may override the default container; incompatible media types are rejected. WAV and FLAC do not accept a bitrate.

Without a shortcut, `--format` still infers audio or video and disables all prompts. Lossy audio formats require a bitrate, and video formats require an exact resolution. WAV and FLAC need only `--format=wav` or `--format=flac`. Invalid combinations, unsupported bitrates, and unavailable formats or explicit resolutions fail with a nonzero exit status. Omit all these options to keep the interactive workflow.

- Video: MP4, WebM, or MKV when source codecs and installed tools are compatible. Only actual source resolutions are offered; video is not re-encoded or upscaled. Available source audio is retained.
- Audio: MP3, WAV, M4A, FLAC, or Opus when installed encoders support them. Lossy formats prompt for an encoding bitrate target; WAV and FLAC do not. Higher bitrates and lossless conversion cannot recover quality missing from the source.

Files use these names:

- Audio: `<artist> - <track title> - <video id>.<ext>`
- Video: `<channel> - <video title> - <video id>.<ext>`

Missing audio metadata falls back to channel/uploader and video title. Unsafe filename characters are replaced; existing files are preserved with numeric collision suffixes. Intermediate files are private and removed after completion or cancellation.

### Playlists

```sh
ytdl 'https://www.youtube.com/playlist?list=<playlist-id>' --audio
ytdl 'https://www.youtube.com/playlist?list=<playlist-id>' --video
```

Playlist access is checked before any item is downloaded. Public playlists and unlisted playlists accessible by URL are supported. Private or authentication-restricted playlists fail with:

```text
Youtube playlist is private access, make sure playlist is public
```

The same format, bitrate, and resolution options work for playlists. Without options, choose once using the first accessible video's available formats; those choices apply to all entries. An explicit resolution remains exact; `--video` chooses 1080 or the highest compatible lower resolution separately for each item.

Each playlist download creates a new `~/Downloads/<playlist-name>/` directory. Unsafe name characters are replaced; missing names fall back to the playlist ID. If the directory already exists, a numeric suffix such as ` (1)` is added without reusing or overwriting it. On full success, the final message is `Download complete, media stored at <directory-name>`, showing the full directory path. Partial downloads report their location separately without claiming full completion.

Entries are processed lazily with at most two download workers (one on a single-CPU machine), one fragment download per worker, and one single-threaded FFmpeg conversion at a time. Video streams are copied rather than re-encoded. The playlist is not loaded into memory in full.

Unavailable/private/deleted items and individual download errors are reported while remaining entries continue. The final summary reports downloads and failures; any failure returns a nonzero exit status. Completed files are preserved, and cancellation cleans up active jobs' temporary files.

Download only material you are authorized to save. The application does not bypass authentication, DRM, paywalls, or other access restrictions. YouTube can change or limit extraction; errors are reported rather than treated as successful downloads. Upgrade the extractor when needed with `.venv/bin/python -m pip install --upgrade 'yt-dlp[default]'`.

## Cooldown, shared logs, and resume

The application pauses new YouTube requests for **at least five minutes** after HTTP 429, three HTTP 403 responses within 60 seconds, or a confirmed CAPTCHA/bot check. A longer `Retry-After` value takes precedence. All workers and local users sharing the log database honor the same deadline. One recovery attempt is allowed per invocation; another block stops the run. Ctrl-C cancels the wait. This reduces traffic but cannot guarantee that YouTube will permit requests.

yt-dlp's default User-Agent and TLS behavior are preserved. The application does not rotate identities, cookies, proxies, or IP addresses, or solve CAPTCHA challenges. Media requiring an external network downloader is rejected rather than bypassing the coordinated request guard; local FFmpeg conversion is unaffected.

### One-time shared-log setup

Downloads require an administrator-provisioned SQLite file in the platform's shared log directory:

| Platform | Shared log file |
| --- | --- |
| macOS | `/Library/Logs/ytdl/ytdl.sqlite3` |
| Linux | `/var/log/ytdl/ytdl.sqlite3` |
| Windows | `%ProgramData%\ytdl\Logs\ytdl.sqlite3` |

The downloader never elevates privileges or silently falls back to a user-only log. Use a trusted `ytdl-users` group for participating local users. Do not make the log world-writable or run downloads as root. Existing databases must be preserved, not recreated or truncated.

On macOS, an administrator can provision the group, directory, and empty database:

```sh
# Create this group only if it does not already exist.
sudo dseditgroup -o create ytdl-users
sudo dseditgroup -o edit -a "$USER" -t user ytdl-users
sudo install -d -o root -g ytdl-users -m 2770 /Library/Logs/ytdl
sudo sh -c 'test ! -L /Library/Logs/ytdl/ytdl.sqlite3 && touch /Library/Logs/ytdl/ytdl.sqlite3 && chown root:ytdl-users /Library/Logs/ytdl/ytdl.sqlite3 && chmod 0660 /Library/Logs/ytdl/ytdl.sqlite3'
```

On Linux:

```sh
getent group ytdl-users >/dev/null || sudo groupadd --system ytdl-users
sudo usermod -aG ytdl-users "$USER"
sudo install -d -o root -g ytdl-users -m 2770 /var/log/ytdl
sudo sh -c 'test ! -L /var/log/ytdl/ytdl.sqlite3 && touch /var/log/ytdl/ytdl.sqlite3 && chown root:ytdl-users /var/log/ytdl/ytdl.sqlite3 && chmod 0660 /var/log/ytdl/ytdl.sqlite3'
```

Add each participating user to the group and log out/in after changing membership. Do not use an existing symlink/reparse-point directory or database.

On Windows, run this setup in an administrator PowerShell, substituting the intended local users as needed:

```powershell
if (-not (Get-LocalGroup -Name 'ytdl-users' -ErrorAction SilentlyContinue)) {
    New-LocalGroup -Name 'ytdl-users'
}
Add-LocalGroupMember -Group 'ytdl-users' -Member "$env:USERDOMAIN\$env:USERNAME"
$logDir = Join-Path $env:ProgramData 'ytdl\Logs'
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
if ((Get-Item $logDir).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw 'The log directory must not be a reparse point.'
}
icacls $logDir /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' 'ytdl-users:(OI)(CI)M'
$db = Join-Path $logDir 'ytdl.sqlite3'
if (-not (Test-Path $db)) {
    New-Item -ItemType File -Path $db | Out-Null
}
```

Normal application runs initialize the schema in the provisioned empty file. Shared logs contain failure categories, times, IDs, and user labels—not signed media URLs, credentials, response bodies, or local output paths. Private resume state stays in the current user's platform state directory.

### Resume an unfinished download

```sh
ytdl '<youtube-url>' --audio --resume
ytdl '<playlist-url>' --resume
```

`--resume` uses the latest matching unfinished job and its original output directory. Omit format/quality flags to reuse saved choices, or supply matching options. Existing completed files are skipped only if their recorded size and modification time still match; missing or modified files are downloaded again without overwriting existing files. A changed playlist position/video identity is not incorrectly skipped. Concurrent resumes of the same job are rejected. Normal invocations without `--resume` remain new downloads.

Completed files survive cancellation and errors. A crash between publishing a file and recording completion can leave an unrecorded file; resume preserves it and may create a numeric-suffix copy rather than guessing that it is complete.

### Inspect failures for a local calendar day

```sh
ytdl --failures
ytdl --failures 2026-01-15
```

The first command reports today. The second reports the supplied local date, including midnight through the end of the day; daylight-saving transitions are handled. Reports require no URL, FFmpeg, Deno, or network access. Request failures and failed items have separate counts. Cooldown deadlines persist across midnight independently of the date being inspected.

## Test

```sh
.venv/bin/python -m pip install -e '.[test]'
.venv/bin/python -m pytest -q tests/test_storage.py tests/test_cooldown.py tests/test_transport.py tests/test_resume.py tests/test_formats.py tests/test_naming.py tests/test_backend.py tests/test_playlists.py tests/test_cli.py tests/test_media_integration.py
```

Tests use synthetic metadata and short generated silent media served over loopback HTTP. Terminal integration exercises the installed command in a PTY, yt-dlp downloads, and FFmpeg/ffprobe without requiring YouTube access. The media tests require FFmpeg, ffprobe, Deno, and a POSIX PTY.
