# yt-mp3

A lightweight command-line YouTube and YouTube Music to MP3 downloader with automatic YouTube CDN failover, full-speed chunked downloads, and interactive ID3 metadata tagging.

## Why This Exists

`yt-dlp` does not natively fail over to YouTube's backup CDN hosts when the primary `googlevideo.com` edge/ISP cache node is unreachable or times out.

`yt-mp3.py` solves this by using `yt-dlp` only for metadata and stream extraction, then deriving backup CDN URLs from the stream's `mn` and `fvip` query parameters and downloading the audio with `curl` over IPv4 using a 2-second connect timeout and automatic host failover.

## Features

- **Automatic CDN failover:** Parses `mn` and `fvip` from the stream URL to try alternate `googlevideo.com` nodes when the primary host fails to connect.
- **Full-speed chunked downloads:** Forwards `yt-dlp`'s `http_headers` and fetches streams in 10 MiB HTTP `Range` chunks (tracking `Content-Range`), avoiding YouTube's single-GET DASH throttling.
- **Fast extraction with fallback:** Queries YouTube's JS-less `visionos` client first to avoid JS challenge overhead, automatically falling back to default clients (`--js-runtimes node --remote-components ejs:github`) for restricted or made-for-kids tracks.
- **Single tracks and playlists:** Accepts both individual video URLs and `/playlist` URLs (YouTube and YouTube Music), skipping unavailable tracks instead of aborting the batch.
- **Interactive ID3v2.3 tagging:** Pre-fills title, artist (stripping `" - Topic"` suffixes), and album from YouTube metadata, with `readline` line editing and sticky artist/album defaults across playlist tracks.
- **Organized MP3 output:** Encodes audio with `ffmpeg` (`libmp3lame`, VBR `-q:a 2`, ID3v2.3) into `<BASE_DIR>/<Artist>/<Title>.mp3`.

## Requirements

- Linux / Unix-like environment
- Python 3.10+
- [`yt-dlp`](https://github.com/yt-dlp/yt-dlp)
- `curl`
- `ffmpeg` (built with `libmp3lame`)
- `node` (Node.js, used by `yt-dlp` when falling back to JS-challenged clients)

## Installation

1. Ensure the script is executable:
   ```bash
   chmod +x yt-mp3.py
   ```
2. *(Optional)* Symlink it into `~/.local/bin` (make sure `~/.local/bin` is in your `PATH`) to run it from anywhere as `yt-mp3`:
   ```bash
   ln -s "/path/to/yt-mp3/yt-mp3.py" ~/.local/bin/yt-mp3
   ```

## Usage

Download a single track:
```bash
yt-mp3 "https://www.youtube.com/watch?v=VIDEO_ID"
```

Download a playlist (YouTube or YouTube Music):
```bash
yt-mp3 "https://music.youtube.com/playlist?list=PLAYLIST_ID"
```

### Interactive Metadata Prompts

After each track downloads, you will be prompted for **Song title**, **Artist**, and **Album**:
- Press **Enter** to keep the `[default]` value.
- Enter **`-`** to clear the field.
- On playlists, the **Artist** and **Album** you enter carry over as defaults for the next track.
- Press **`Ctrl+C`** at any time to cancel cleanly.

## Configuration

Output directory and chunk size are configured at the top of `yt-mp3.py`:

- `BASE_DIR` — Default output root (`~/Μουσική/clipgrab`). Files are saved to `<BASE_DIR>/<Artist>/<Title>.mp3`.
- `CHUNK_SIZE` — HTTP `Range` chunk size (`10 MiB`, matching `yt-dlp`).
- `YT_DLP_CMD` — Base `yt-dlp` command and flags (`--js-runtimes node`, `--remote-components ejs:github`).

## How It Works

1. **Extract:** Fetches best HTTPS audio stream metadata (`-f ba[protocol=https] -j`) via `yt-dlp` (trying `visionos` first, then default clients).
2. **Build CDN candidates:** Constructs fallback URLs by swapping the active `mn` node and `rr<fvip>---` prefix with `fallback_count=1`.
3. **Download:** Tries each candidate with `curl -4 --connect-timeout 2` in 10 MiB `Range` chunks until one succeeds.
4. **Tag & encode:** Prompts for metadata, sanitizes folder/file names, and transcodes to MP3 (`-c:a libmp3lame -q:a 2 -id3v2_version 3`) with `ffmpeg`.
