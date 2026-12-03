# yt-hop

A lightweight command-line YouTube and YouTube Music audio downloader with automatic YouTube CDN failover, full-speed chunked downloads, native M4A stream copy, and interactive metadata tagging.

## Why This Exists

`yt-dlp` does not natively fail over to YouTube's backup CDN hosts when the primary `googlevideo.com` edge/ISP cache node is unreachable or times out.

`yt-hop` solves this by using `yt-dlp` only for metadata and stream extraction, then deriving backup CDN URLs from the stream's `mn` and `fvip` query parameters and downloading the audio with `curl` over IPv4 using a 2-second connect timeout and automatic host failover.

## Features

- **Automatic CDN failover:** Parses `mn` and `fvip` from the stream URL to try alternate `googlevideo.com` nodes when the primary host fails to connect.
- **Full-speed chunked downloads:** Forwards `yt-dlp`'s `http_headers` and fetches streams in 10 MiB HTTP `Range` chunks (tracking `Content-Range`), avoiding YouTube's single-GET DASH throttling.
- **Fast extraction with fallback:** Queries YouTube's JS-less `visionos` client first to avoid JS challenge overhead, automatically falling back to default clients (`--js-runtimes <deno|node> --remote-components ejs:github`) for restricted or made-for-kids tracks.
- **Upfront dependency checks:** Probes required external tools (`yt-dlp`, `curl`, `ffmpeg`, and `deno` or `node`) before making network requests and reports any missing tools clearly.
- **Single tracks and playlists:** Accepts both individual video URLs and `/playlist` URLs (YouTube and YouTube Music), skipping unavailable tracks instead of aborting the batch.
- **Interactive metadata tagging:** Pre-fills title, artist (stripping `" - Topic"` suffixes), and album from YouTube metadata, with `readline` line editing and sticky artist/album defaults across playlist tracks.
- **Organized M4A output:** Stream-copies native YouTube AAC (`.m4a`) audio without re-encoding (`-c:a copy -movflags +faststart`), falling back to AAC 128 kbps transcoding (`-c:a aac -b:a 128k`) when no AAC stream is served, saved to `<BASE_DIR>/<Artist>/<Title>.m4a`.

## Requirements

- Linux or macOS
- Python 3.11+
- [`pipx`](https://pipx.pypa.io/) *(recommended for installation and managed `yt-dlp` updates)*
- `curl`
- `ffmpeg`
- `deno` or `node` *(JavaScript runtime auto-detected for `yt-dlp`, preferring `deno` when both are installed)*
- [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) *(installed automatically as `yt-dlp[default]` when using `pipx`; required on `PATH` only if running directly from a cloned repo without `pipx`)*

## Installation

### Recommended (`pipx`)

Install `yt-hop` (with an isolated, managed `yt-dlp[default]`) directly from GitHub:

```bash
pipx install git+https://github.com/Timpolik/yt-hop.git
```

#### Upgrading

Update `yt-hop` to the latest version from `main`:

```bash
pipx upgrade yt-hop
```

Refresh only the managed `yt-dlp` dependency inside the `pipx` environment (useful when YouTube updates extractors):

```bash
pipx runpip yt-hop install -U "yt-dlp[default]"
```

### Local Editable Install (Development)

From a cloned copy of the repository:

```bash
pipx install -e .
```

### Direct Execution Without `pipx`

You can also run `yt-hop` directly from a cloned repository without installing it, provided `yt-dlp` is available in your active Python environment or on `PATH`:

```bash
python3 -m yt_hop "https://www.youtube.com/watch?v=VIDEO_ID"
```

## Usage

Show CLI help and exit codes (works even if external tools are not installed):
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

### Interactive Metadata Prompts

After each track downloads, you will be prompted for **Song title**, **Artist**, and **Album**:
- Press **Enter** to keep the `[default]` value.
- Enter **`-`** to clear the field.
- On playlists, the **Artist** and **Album** you enter carry over as defaults for the next track.
- Press **`Ctrl+C`** at any time to cancel cleanly (exits with status code `130`).

## Configuration

Output directory and chunk size are configured at the top of `yt_hop/downloader.py`:

- `BASE_DIR` — Default output root (`~/Μουσική/Yt-Hop`). Files are saved to `<BASE_DIR>/<Artist>/<Title>.m4a`.
- `CHUNK_SIZE` — HTTP `Range` chunk size (`10 MiB`, matching `yt-dlp`).

Runtime tool resolution (`yt-dlp` from the active Python environment with `PATH` fallback, and automatic `deno`/`node` detection for `--js-runtimes`) is handled automatically in `yt_hop/deps.py`.

## How It Works

1. **Check dependencies:** Verifies `yt-dlp`, `curl`, `ffmpeg`, and a JS runtime (`deno` or `node`) are available before making any network requests.
2. **Extract:** Fetches best HTTPS AAC `.m4a` stream metadata (`-f ba[ext=m4a][acodec^=mp4a][protocol=https]/ba[protocol=https] -j`) via `yt-dlp` (trying `visionos` first, then default clients).
3. **Build CDN candidates:** Constructs fallback URLs by swapping the active `mn` node and `rr<fvip>---` prefix with `fallback_count=1`.
4. **Download:** Tries each candidate with `curl -4 --connect-timeout 2` in 10 MiB `Range` chunks until one succeeds.
5. **Tag & package:** Prompts for metadata, sanitizes folder/file names, and remuxes native AAC to `.m4a` (`-c:a copy -movflags +faststart`) — or transcodes non-AAC streams (such as Opus) to AAC 128 kbps (`-c:a aac -b:a 128k`) — with `ffmpeg`.
