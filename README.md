# yt-hop

A lightweight command-line YouTube and YouTube Music audio downloader with automatic YouTube CDN failover, full-speed chunked downloads, native stream copy, configurable output formats, and interactive metadata tagging.

## Why This Exists

`yt-dlp` does not natively fail over to YouTube's backup CDN hosts when the primary `googlevideo.com` edge/ISP cache node is unreachable or times out.

`yt-hop` solves this by using `yt-dlp` only for metadata and stream extraction, then deriving backup CDN URLs from the stream's `mn` and `fvip` query parameters and downloading the audio with `curl` over IPv4 using a configurable connect timeout (default: 2 seconds) and automatic host failover.

## Features

- **Automatic CDN failover:** Parses `mn` and `fvip` from the stream URL to try alternate `googlevideo.com` nodes when the primary host fails to connect.
- **Full-speed chunked downloads:** Forwards `yt-dlp`'s `http_headers` and fetches streams in configurable HTTP `Range` chunks (default: `10 MiB`), validating HTTP status, `Content-Range` spans, and total byte length across chunks so truncated or malformed responses cleanly fail over to backup CDN hosts while avoiding YouTube's single-GET DASH throttling.
- **Fast extraction with fallback:** Queries YouTube's JS-less `visionos` client first to avoid JS challenge overhead, automatically falling back to default clients (`--js-runtimes <deno|node> --remote-components ejs:github`) for tracks unsupported by `visionos`.
- **Upfront dependency checks:** Probes required external tools (`yt-dlp`, `curl`, `ffmpeg`, and `deno` or `node`) before making network requests and reports any missing tools clearly.
- **Single tracks and playlists:** Accepts both individual video URLs and `/playlist` URLs (YouTube and YouTube Music), skipping unavailable tracks instead of aborting the batch.
- **Interactive metadata tagging:** Pre-fills title, artist (stripping `" - Topic"` suffixes), and album from YouTube metadata, with `readline` line editing and sticky artist/album defaults across playlist tracks.
- **Flexible output formats & smart bitrate handling:** Defaults to lossless native AAC `.m4a` copy (`-c:a copy -movflags +faststart`), with full support for `m4a`, `mp3`, and `opus` plus target bitrate control. Matching native streams are copied when target >= source (notifying you if the source is below a requested target) and re-encoded only when converting formats or targeting a lower bitrate.
- **External configuration & CLI overrides:** Zero-setup built-in defaults (`~/Music/Yt-Hop`), XDG TOML config file (`sshd_config`-style commented defaults), dedicated `yt-hop config` subcommands, and one-time CLI override flags.

## Requirements

- Linux or macOS
- Python 3.11+
- [`pipx`](https://pipx.pypa.io/) *(recommended for installation and managed `yt-dlp` updates)*
- [`curl`](https://curl.se/)
- [`ffmpeg`](https://ffmpeg.org/)
- [`deno`](https://deno.com/) or [`node`](https://nodejs.org/) *(JavaScript runtime auto-detected for `yt-dlp`, preferring `deno` when both are installed)*
- [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) *(installed automatically as `yt-dlp[default]` meeting the minimum version floor in [`pyproject.toml`](pyproject.toml) when using `pipx`; required in the active Python environment or on `PATH` only if running directly from a cloned repo without `pipx`)*

## Installation

### Recommended (`pipx`)

Install `yt-hop` (with an isolated, managed `yt-dlp[default]`) directly from GitHub:

```bash
pipx install git+https://github.com/Timpolik/yt-hop.git
```

#### Upgrading

Update `yt-hop` to the latest version from `main` (automatically upgrades the managed `yt-dlp[default]` dependency whenever a release raises the minimum version floor in [`pyproject.toml`](pyproject.toml)):

```bash
pipx upgrade yt-hop
```

Refresh only the managed `yt-dlp` dependency inside the `pipx` environment between `yt-hop` releases (useful when YouTube updates extractors; `yt-hop` sets no upper version cap):

```bash
pipx runpip yt-hop install -U "yt-dlp[default]"
```

### Local Editable Install (Development)

From a cloned copy of the repository:

```bash
pipx install -e .
```

### Direct Execution Without `pipx`

You can also run `yt-hop` directly from a cloned repository without installing it, provided a compatible `yt-dlp` (at or above the floor in [`pyproject.toml`](pyproject.toml)) is available in your active Python environment or on `PATH`:

```bash
python3 -m yt_hop "https://www.youtube.com/watch?v=VIDEO_ID"
```

## Usage

Show CLI help, flags, config subcommands, and exit codes (works even if external tools are not installed):
```bash
yt-hop --help
```

Show installed version:
```bash
yt-hop --version
```

Download a single track:
```bash
yt-hop "https://www.youtube.com/watch?v=VIDEO_ID"
```

Download a playlist (YouTube or YouTube Music):
```bash
yt-hop "https://music.youtube.com/playlist?list=PLAYLIST_ID"
```

### One-Time CLI Overrides

Override key settings for a single run without modifying `config.toml` (precedence: **CLI flags > `config.toml` > built-in defaults**):

```bash
# Save to a different root folder for this run
yt-hop -o ~/Music/Temp "https://www.youtube.com/watch?v=VIDEO_ID"

# Download as 320 kbps MP3
yt-hop -f mp3 -b 320k "https://www.youtube.com/watch?v=VIDEO_ID"

# Download native Opus (or cap bitrate down to 96k)
yt-hop -f opus "https://www.youtube.com/watch?v=VIDEO_ID"
yt-hop -f m4a -b 96k "https://www.youtube.com/watch?v=VIDEO_ID"

# Read browser cookies for authenticated YouTube sessions
yt-hop --cookies-from-browser firefox "https://music.youtube.com/playlist?list=PLAYLIST_ID"

# Use an alternate configuration file for this run
yt-hop --config ~/custom-yt-hop.toml "https://www.youtube.com/watch?v=VIDEO_ID"
```

### Interactive Metadata Prompts

After each track downloads, you will be prompted for **Song title**, **Artist**, and **Album**:
- Press **Enter** to keep the `[default]` value.
- Enter **`-`** to clear the field.
- On playlists, the **Artist** and **Album** you enter carry over as defaults for the next track.
- Derived folder and file names (`<Artist>/<Title>.<ext>`) clean ASCII control characters and ANSI escape sequences, replace invalid path characters (`\ / : * ? " < > |`) with `_`, strip leading and trailing dots and whitespace (keeping internal dots and spaces), cap each path component at 255 UTF-8 bytes (preferring a nearby word boundary when cutting mid-word, reserving space for `.<ext>`, re-trimming any newly exposed trailing punctuation or whitespace, and printing a notice when truncated), and fall back to `Unknown Artist` / `Unknown Title` if nothing remains. Embedded audio metadata tags keep the full untruncated cleaned values you entered (without path-character replacement).
- Press **`Ctrl+C`** (or **`Ctrl+D`**) at any time to cancel cleanly (exits with status code `130`).

## Configuration

`yt-hop` works out of the box with zero setup using locale-neutral built-in defaults (`~/Music/Yt-Hop`). To persist custom settings, `yt-hop` reads TOML configuration from:

- `$XDG_CONFIG_HOME/yt-hop/config.toml` *(when `XDG_CONFIG_HOME` is an absolute path)*
- `~/.config/yt-hop/config.toml` *(default)*

See [config.example.toml](config.example.toml) for a commented template. Files generated by `yt-hop config set` / `unset` follow the same `sshd_config` style: active overrides are uncommented (`key = value`), while keys using built-in defaults stay commented (`# key = default`) so you can easily edit them by hand.

### Managing Config via CLI

All `yt-hop config` subcommands run without requiring download dependencies (`yt-dlp`, `curl`, `ffmpeg`, or a JS runtime):

```bash
# Show all supported keys, active values, sources ([default] vs [config]), and descriptions
yt-hop config list

# Read a single active value
yt-hop config get output_dir

# Validate and persist settings (creates parent directories and config.toml automatically)
yt-hop config set output_dir "~/Music/Library"
yt-hop config set output_format opus
yt-hop config set audio_bitrate 192k
yt-hop config set cookies_from_browser firefox
yt-hop config set yt_dlp_args "--proxy socks5://127.0.0.1:1080"

# Remove a persisted override and revert to its built-in default
yt-hop config unset output_format

# Inspect all valid keys and usage
yt-hop config --help
```

Pass `--config PATH` before or after `config` (e.g. `yt-hop --config /path/to/config.toml config list`) to inspect or edit an alternate config file.

### Supported Configuration Keys

| Key | Type | Default | One-Time CLI Flag | Description |
| --- | --- | --- | --- | --- |
| `output_dir` | string | `"~/Music/Yt-Hop"` | `-o`, `--output-dir` | Root directory for saved `<Artist>/<Title>.<ext>` files (`~` expanded) |
| `output_format` | string | `"m4a"` | `-f`, `--format` | Output audio format: `m4a`, `mp3`, or `opus` |
| `audio_bitrate` | string | `"auto"` | `-b`, `--bitrate` | Target bitrate (`"auto"` or e.g. `"96k"`, `"128k"`, `"192k"`, `"256k"`, `"320k"`) |
| `cookies_from_browser` | string | `""` | `--cookies-from-browser` | Browser (or `browser:profile`) to read YouTube cookies from (`""` disables) |
| `connect_timeout` | int | `2` | — | Per-host `curl` connection timeout in seconds (`>= 1`) |
| `chunk_size_mib` | int | `10` | — | HTTP `Range` download chunk size in MiB (`>= 1`) |
| `yt_dlp_args` | list of strings | `[]` | — | Extra advanced CLI arguments passed to `yt-dlp` |

#### Output Format & Bitrate Behavior

- **`auto` (default):** Stream-copies native matching audio untouched (`m4a` ← AAC, `opus` ← Opus). When transcoding is needed (different format or non-matching fallback stream), uses `128k` AAC for `m4a`, `192k` `libmp3lame` (ID3v2.3) for `mp3`, and `160k` `libopus` for `opus`.
- **Explicit bitrate (e.g. `96k`, `128k`, `256k`, `320k`):**
  - **Different format** (or non-matching fallback stream): transcodes to the requested bitrate.
  - **Same native format:** copies the native stream whenever the target bitrate is equal to or higher than the source (within ±8% VBR tolerance, so nominal ~129 kbps `itag 140` AAC copies cleanly at `128k`), and prints a clear notice whenever the source bitrate is below the requested target instead of performing a lossy upsample. Re-encodes down only when the target bitrate is strictly lower than the source. If `yt-dlp` omits bitrate metadata, `yt-hop` probes the downloaded temporary file (`ffprobe` if installed, else `ffmpeg -i`) before deciding.
  - **Opus limits:** when transcoding to `opus`, bitrates above `libopus`'s `256 kbps` per-channel limit (capped at 8 channels) are automatically clamped—probing the downloaded file's channel count if needed—and surround channel layouts are normalized for `libopus`.

#### `yt-dlp` Overrides

`yt-hop` automatically resolves `yt-dlp` (preferring the active Python environment with `PATH` fallback) and detects `deno` or `node` for `--js-runtimes` in `yt_hop/deps.py`. Custom `yt_dlp_args` are appended without breaking automatic runtime resolution (passing `--` inside `yt_dlp_args` is rejected because `yt-hop` appends extraction flags and `--` before the URL):
- If you supply `--js-runtimes` or `--no-js-runtimes`, `yt-hop` respects your setting and skips requiring `deno` or `node` during startup dependency checks.
- If you supply `--remote-components` or `--no-remote-components`, `yt-hop` leaves it untouched instead of injecting `ejs:github`.
- If you supply `youtube:` `--extractor-args` or active cookies (`--cookies-from-browser` / `--cookies`), `yt-hop` skips the `visionos` attempt and queries default clients directly.
- If `--proxy` is present in `yt_dlp_args`, `yt-hop` also forwards it to `curl` so IP-signed stream downloads use the same proxy.

## How It Works

1. **Load config & check dependencies:** Loads `config.toml` (if present), applies any one-time CLI overrides, validates all values upfront, and verifies `yt-dlp`, `curl`, `ffmpeg`, and a JS runtime (`deno` or `node`, unless overridden in `yt_dlp_args`) are available before making any network requests.
2. **Extract:** Fetches best HTTPS audio stream metadata matching the chosen `output_format` via `yt-dlp` (trying `visionos` first, then default clients).
3. **Build CDN candidates:** Constructs fallback URLs by swapping the active `mn` node and `rr<fvip>---` prefix with `fallback_count=1`.
4. **Download:** Tries each candidate with `curl -4 -fLg --connect-timeout <connect_timeout>` (passing `--` before the stream URL to disable URL globbing and option parsing) in `<chunk_size_mib>` MiB `Range` chunks, validating HTTP status, `Content-Range` byte spans, and total byte length across chunks until one succeeds.
5. **Tag & package:** Prompts for metadata, sanitizes folder/file names, and writes `<output_dir>/<Artist>/<Title>.<ext>` via `ffmpeg` (lossless stream copy when format and bitrate permit, otherwise transcoding to the target format/bitrate with metadata tags).

## Project Structure & Development

`yt-hop` uses only the Python 3.11+ standard library at runtime alongside `yt-dlp[default]`:

```text
yt-hop/
├── yt_hop/
│   ├── __init__.py      # Package version metadata
│   ├── __main__.py      # `python3 -m yt_hop` entry point
│   ├── audio.py         # Codec matching, encoding policy/plan, ffmpeg commands & atomic writes
│   ├── cli.py           # Main CLI parser, override/output-dir validation & track orchestration
│   ├── config.py        # Config schema, XDG path resolution, TOML validation & atomic persistence
│   ├── config_cli.py    # `yt-hop config` subcommand parser, routing & output formatting
│   ├── deps.py          # Upfront dependency probing & `--`-aware yt-dlp flag helpers
│   ├── downloader.py    # CDN failover, chunked curl downloads & track orchestration
│   ├── extract.py       # Playlist expansion & yt-dlp stream metadata extraction
│   ├── metadata.py      # Default tag extraction, filename sanitization & interactive prompts
│   └── probe.py         # Single-pass ffprobe and fallback ffmpeg -i audio probing
├── tests/               # Standard-library unittest suite mirroring each module
├── config.example.toml  # Commented default configuration template
├── LICENSE              # PolyForm Noncommercial License 1.0.0
└── pyproject.toml       # Package metadata and `yt-hop` console script entry point
```

Run syntax checks and the unit test suite from the repository root:

```bash
python3 -m py_compile yt_hop/*.py tests/*.py
python3 -m unittest discover -s tests -v
```

## Contributing

Bug reports and feature ideas are welcome via [GitHub Issues](https://github.com/Timpolik/yt-hop/issues). External pull requests are not currently accepted, as `yt-hop` is maintained as a personal project.

## Disclaimer

`yt-hop` is intended strictly for personal, noncommercial, and lawful use — such as downloading content you own, have permission to download, or that is in the public domain or freely licensed. `yt-hop` does not circumvent DRM or access controls. Users are solely responsible for complying with applicable copyright laws and platform Terms of Service.

## License

`yt-hop` is licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE) — free to use, modify, and share for personal and noncommercial purposes; commercial use is not permitted.

> Required Notice: Copyright (c) 2026 Timpolik (https://github.com/Timpolik/yt-hop)

This license applies strictly to `yt-hop`. External dependencies and tools installed separately via `pipx`, `pip`, or your system package manager (`yt-dlp`, `curl`, `ffmpeg`, `deno`, `node`, and `pipx`) are not bundled in this repository and remain governed by their own respective licenses.
