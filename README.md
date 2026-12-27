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

## Test

```sh
.venv/bin/python -m pip install -e '.[test]'
.venv/bin/python -m pytest -q tests/test_formats.py tests/test_naming.py tests/test_backend.py tests/test_playlists.py tests/test_cli.py tests/test_media_integration.py
```

Tests use synthetic metadata and short generated silent media served over loopback HTTP. Terminal integration exercises the installed command in a PTY, yt-dlp downloads, and FFmpeg/ffprobe without requiring YouTube access. The media tests require FFmpeg, ffprobe, Deno, and a POSIX PTY.
