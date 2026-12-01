# yt-hop

A lightweight command-line YouTube and YouTube Music audio downloader with automatic YouTube CDN failover, full-speed chunked downloads, native M4A stream copy, and interactive metadata tagging.

## Why This Exists

`yt-dlp` does not natively fail over to YouTube's backup CDN hosts when the primary `googlevideo.com` edge/ISP cache node is unreachable or times out.

`yt-hop.py` solves this by using `yt-dlp` only for metadata and stream extraction, then deriving backup CDN URLs from the stream's `mn` and `fvip` query parameters and downloading the audio with `curl` over IPv4 using a 2-second connect timeout and automatic host failover.

## Features

- **Automatic CDN failover:** Parses `mn` and `fvip` from the stream URL to try alternate `googlevideo.com` nodes when the primary host fails to connect.
- **Full-speed chunked downloads:** Forwards `yt-dlp`'s `http_headers` and fetches streams in 10 MiB HTTP `Range` chunks (tracking `Content-Range`), avoiding YouTube's single-GET DASH throttling.
- **Fast extraction with fallback:** Queries YouTube's JS-less `visionos` client first to avoid JS challenge overhead, automatically falling back to default clients (`--js-runtimes node --remote-components ejs:github`) for restricted or made-for-kids tracks.
- **Single tracks and playlists:** Accepts both individual video URLs and `/playlist` URLs (YouTube and YouTube Music), skipping unavailable tracks instead of aborting the batch.
- **Interactive metadata tagging:** Pre-fills title, artist (stripping `" - Topic"` suffixes), and album from YouTube metadata, with `readline` line editing and sticky artist/album defaults across playlist tracks.
- **Organized M4A output:** Stream-copies native YouTube AAC (`.m4a`) audio without re-encoding (`-c:a copy -movflags +faststart`), falling back to AAC 128 kbps transcoding (`-c:a aac -b:a 128k`) when no AAC stream is served, saved to `<BASE_DIR>/<Artist>/<Title>.m4a`.

## Requirements

- Linux / Unix-like environment
- Python 3.10+
- [`yt-dlp`](https://github.com/yt-dlp/yt-dlp)
- `curl`
- `ffmpeg`
- `node` (Node.js, used by `yt-dlp` when falling back to JS-challenged clients)

## Installation

1. Ensure the script is executable:
   ```bash
   chmod +x yt-hop.py
   ```
2. *(Optional)* Symlink it into `~/.local/bin` (make sure `~/.local/bin` is in your `PATH`) to run it from anywhere as `yt-hop`:
   ```bash
   ln -s "/path/to/yt-hop/yt-hop.py" ~/.local/bin/yt-hop
   ```

## Usage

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
- Press **`Ctrl+C`** at any time to cancel cleanly.

## Configuration

Output directory and chunk size are configured at the top of `yt-hop.py`:

- `BASE_DIR` — Default output root (`~/Μουσική/Yt-Hop`). Files are saved to `<BASE_DIR>/<Artist>/<Title>.m4a`.
- `CHUNK_SIZE` — HTTP `Range` chunk size (`10 MiB`, matching `yt-dlp`).
- `YT_DLP_CMD` — Base `yt-dlp` command and flags (`--js-runtimes node`, `--remote-components ejs:github`).

## How It Works

1. **Extract:** Fetches best HTTPS AAC `.m4a` stream metadata (`-f ba[ext=m4a][acodec^=mp4a][protocol=https]/ba[protocol=https] -j`) via `yt-dlp` (trying `visionos` first, then default clients).
2. **Build CDN candidates:** Constructs fallback URLs by swapping the active `mn` node and `rr<fvip>---` prefix with `fallback_count=1`.
3. **Download:** Tries each candidate with `curl -4 --connect-timeout 2` in 10 MiB `Range` chunks until one succeeds.
4. **Tag & package:** Prompts for metadata, sanitizes folder/file names, and remuxes native AAC to `.m4a` (`-c:a copy -movflags +faststart`) — or transcodes non-AAC streams (such as Opus) to AAC 128 kbps (`-c:a aac -b:a 128k`) — with `ffmpeg`.
