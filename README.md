# Spotify to MP3 (v2.0)

Download your Spotify playlists as ID3-tagged MP3 files (with album artwork) via YouTube Music / `yt-dlp` — with **no YouTube API key**, **no 100-song daily quota**, **one-command launch**, and **visual setup inside the browser**.

---

## Quick Start (Recommended — Minimal Terminal Use)

### Step 1: Install the one-time system prerequisites

Before launching the app for the first time, install **Python 3.11+**, **FFmpeg** (for MP3 conversion), and **Deno** or **Node.js 20+** (required by `yt-dlp` for YouTube). You only need to do this once per computer—skip any tool you already have installed.

**Windows (PowerShell):**
```powershell
winget install --id Python.Python.3.12 -e
winget install --id Gyan.FFmpeg -e
winget install --id DenoLand.Deno -e
```
*(Already have Node.js 20+ installed? You can skip `DenoLand.Deno`. After installing on Windows, close and re-open PowerShell so `PATH` refreshes.)*

**macOS (Terminal with Homebrew):**
```bash
brew install python@3.12 ffmpeg deno
```

**Ubuntu / Debian Linux:**
```bash
sudo apt update && sudo apt install -y python3 python3-venv python3-pip ffmpeg
curl -fsSL https://deno.land/install.sh | sh
```

### Step 2: Set up & launch the app

After completing Step 1, open a terminal inside the project folder and run **`start.py`**:

- **Windows (PowerShell):**
  ```powershell
  py start.py
  ```
- **macOS / Linux:**
  ```bash
  python3 start.py
  ```

On the first run, `start.py` creates `.venv` and installs the app's Python packages; on future runs, skip Step 1 and just run Step 2 to launch **`http://127.0.0.1:8000`** in your browser.

> **Which launcher should I use (`start.py` vs. `start.bat` vs. `start.sh`)?**
> All three scripts do the **exact same thing**—**pick only one**, do not run more than one:
> - **`start.py` (Recommended):** Works on every OS. Avoids Windows 11 Smart App Control blocking downloaded `.bat` files and works on macOS/Linux without `chmod +x`.
> - **`start.bat` (Optional Windows shortcut):** Same setup/launcher if you prefer double-clicking on Windows. *(If Windows 11 blocks it after extracting a downloaded `.zip`, use `py start.py` instead, or right-click the `.zip` → **Properties** → check **Unblock** → **Apply** before extracting.)*
> - **`start.sh` (Optional macOS / Linux shortcut):** Same setup/launcher if you prefer a Bash script (`bash start.sh`, or `chmod +x start.sh && ./start.sh`) over `python3 start.py`.

### Step 3: Download playlists or single songs visually in your browser

No Spotify Developer App or `.env` editing is required—works with any **free or Premium** Spotify account:

- **Playlists (`Spotify Playlist Download` tab):**
  1. Click **[Open Exportify](https://exportify.net/)** inside the web app, sign in with Spotify, and click **Export** next to any playlist to save a `.csv` file.
  2. Drag and drop that `.csv` file into the web app and click **Import & Download**.
- **Individual songs (`Single Song Download` tab):**
  - Switch to the **Single Song Download** tab, enter a song title (and artist, recommended), and click **Download Song** (saved to `downloads/Singles` by default).

Track progress across concurrent downloads, open your local downloads folder with **Open Downloads Folder**, or save directly via **Download** (single songs) / **Download as ZIP** (playlists).

---

## What Changed in v2
- **Zero-setup Exportify workflow**: Import `.csv` (or `.json`) playlist exports from [Exportify.net](https://exportify.net/) directly in the web UI or CLI—no Spotify API keys or YouTube API keys needed.
- **Quota-free YouTube lookup**: Replaced the YouTube Data API v3 (`search.list`, 100 units/song) with `ytmusicapi` + `yt-dlp` `ytsearch` fallback, duration-aware track scoring, and a local SQLite match cache.
- **Garmin/MP3-player ready**: Outputs sanitized `Artist - Title.mp3` filenames with embedded ID3v2.3 tags (title, artist, album, track number, year, and cover art) and skips already-downloaded files on re-runs.
- **Visual browser setup & concurrent downloads**: Configure download folder, MP3 bitrate, worker concurrency, and browser cookies directly in the web UI (saved automatically to `.env`), run multiple playlist downloads in parallel with per-playlist progress bars, and open your downloads folder or export as a ZIP.
- **Archived integrations & earlier versions**:
  - **Spotify Login / Client API / Developer Dashboard support** has been archived so the app relies solely on Exportify for now, and remains accessible in the initial [`v2.0.0` release](https://github.com/Joel-CA/spotify_to_mp3/releases/tag/v2.0.0) ([`v2.0.0` tree](https://github.com/Joel-CA/spotify_to_mp3/tree/v2.0.0)).
  - **Original `v1` codebase** is preserved on the [`v1` branch](https://github.com/Joel-CA/spotify_to_mp3/tree/v1) and [`v1.0.0` tag](https://github.com/Joel-CA/spotify_to_mp3/releases/tag/v1.0.0).

---

## Settings & Configuration

Click **Settings** in the top-right corner of the web app to configure how downloads behave. Changes are saved automatically to your local `.env` file and take effect immediately—no manual file editing required.

| Setting | `.env` Key | Default | What it does |
| --- | --- | --- | --- |
| **Download Folder** | `OUTPUT_DIR` | `downloads` | Base folder where playlists are saved (each playlist gets its own subfolder, e.g. `downloads/My Playlist/Artist - Title.mp3`). Accepts relative or full paths (such as a mounted USB/Garmin drive). |
| **MP3 Audio Quality** | `AUDIO_BITRATE` | `192` | Target MP3 bitrate used when FFmpeg converts audio: `128` (smaller files), `192` (balanced), `256` (high quality), or `320` kbps (maximum MP3 quality). |
| **Concurrent Downloads** | `MAX_WORKERS` | `3` | How many tracks to download in parallel per playlist (`1`–`6`). **Keep at `1`–`3`**; setting this higher than `3` increases the risk of YouTube flagging your IP (see warning below). |
| **Browser Cookies** | `COOKIES_FROM_BROWSER` | *(None)* | Optional browser (`chrome`, `edge`, `firefox`, `brave`, `safari`) for `yt-dlp` to read YouTube login cookies from. Leave as **None** unless YouTube blocks downloads (see below). |

> [!WARNING]
> **Avoid setting Concurrent Downloads above `3`:** Higher concurrency (e.g., `4`–`6`) fires many simultaneous requests from the same IP address in a short burst. YouTube's anti-bot defenses frequently treat that burstiness as automated scraping and put your IP into a temporary bot-check cooldown (often lasting several hours) with *"Sign in to confirm you're not a bot"*—blocking even tracks that downloaded cleanly earlier until the cooldown expires, you switch networks/VPN, or you pass valid YouTube cookies.

### What is "Browser Cookies" and when should I use it?
YouTube sometimes blocks anonymous automated downloads with errors like *"Sign in to confirm you're not a bot"* or *"age-restricted"*. When you choose a browser under **Browser Cookies**, `yt-dlp` reads your active YouTube session cookies from that browser on your computer so downloads run as your signed-in YouTube session instead of an anonymous client.

- **Leave it on `None (default)`** if your downloads are already working.
- **Turn it on** only if you see bot-check or age-restriction failures in a download log (make sure you are signed into YouTube in the browser you select).
- **Windows tip:** Chrome, Edge, and Brave sometimes lock their cookie database while open. If `yt-dlp` reports it cannot read cookies on Windows, either close that browser while downloading or sign into YouTube in **Firefox** and select `Mozilla Firefox`. *(In Docker, the container cannot access your host browser's profile, so leave this set to `None`.)*

### Advanced `.env` Options (Optional)
These extra variables can be added to `.env` manually if needed:
- `CACHE_DB_PATH` (default: `.spotify_to_mp3_cache.sqlite3`): Path to the local SQLite cache storing resolved YouTube video IDs per track.
- `MAX_RESULTS` (default: `3`): Maximum YouTube candidates tried per song before marking a track as failed.
- `MAX_DURATION_DELTA_SEC` (default: `20.0`): Maximum difference in seconds allowed between Spotify's track duration and a YouTube candidate (filters out 1-hour loops, intros, and clips).
- `REQUEST_JITTER_SEC` (default: `0.4`): Maximum random delay (in seconds) between track lookups to avoid bursty traffic to YouTube.

---

## Optional: Manual CLI & Docker Usage

### Manual Virtual Environment Setup
Run from inside the folder containing `pyproject.toml`:

```powershell
# Windows PowerShell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
spotify-to-mp3 serve
```

```bash
# macOS / Linux
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
spotify-to-mp3 serve
```

### CLI Commands
```bash
# Download from Exportify CSV or JSON (no Spotify API needed)
spotify-to-mp3 import my_playlist.csv --output downloads --playlist_name "Garmin Running" --max_results 3

# Launch the local web UI
spotify-to-mp3 serve

# Or run via main.py directly
python main.py import my_playlist.csv --output downloads
```

### Self-Hosted Online Service (Docker Compose + Oracle Cloud Free Tier)

`docker-compose.yml` packages the web app (`HOSTED_MODE=true`), FFmpeg, Deno, a **Caddy** reverse proxy (ports `80`/`443` with unbuffered SSE streaming), and a **`bgutil-ytdlp-pot-provider`** PO-token sidecar (ARM64 + AMD64 compatible) for YouTube datacenter bot mitigation.

In `HOSTED_MODE=true`:
- Each visitor gets an anonymous `HttpOnly` session cookie and isolated temporary job folder (users only see and download their own jobs).
- Server-wide **Settings** and **Open Downloads Folder** are disabled; visitors choose per-download bitrate (`128`–`320` kbps) right on each form.
- Up to **2 jobs** run concurrently (`1,000` tracks max per CSV, `1` active/queued job per visitor), extra jobs queue in FIFO order, ZIP archives stream from disk rather than RAM, and job files auto-delete after **45 minutes** (`JOB_TTL_MINUTES`).

#### Quick Deploy (Oracle Cloud Always Free ARM VM / Any Linux VPS)
1. Provision an **Ubuntu ARM (`VM.Standard.A1.Flex`, Always Free)** or x64 Docker host and open inbound TCP ports **80** and **443** in your Oracle VCN Security List and VM firewall (`ufw allow 80,443/tcp`).
2. Clone the repository and (optionally) create `.env` from `.env.example` to set a persistent `SESSION_SECRET` and any YouTube fallbacks:
   ```bash
   cp .env.example .env
   ```
3. **HTTP on raw public IP vs. Auto-HTTPS Domain:**
   - Leave `APP_SITE_ADDRESS` unset in `.env` to test immediately over `http://<YOUR_SERVER_IP>` (`:80`).
   - Point a domain (e.g., DuckDNS or a custom subdomain) to your server IP and set `APP_SITE_ADDRESS="music.yourdomain.com"` in `.env` so Caddy automatically provisions and renews Let's Encrypt HTTPS.
4. Build and start the stack:
   ```bash
   docker compose up -d --build
   ```
5. **If YouTube flags your server IP:** Keep `POT_PROVIDER_URL=http://bgutil-provider:4416` active, keep `MAX_WORKERS=1` or `2`, and optionally mount a Netscape-format YouTube `cookies.txt` into `./data/cookies.txt` (`COOKIES_FILE=/data/cookies.txt`) or configure round-robin outbound proxies via `YTDLP_PROXY` / `YTDLP_PROXY_LIST`.

## Tests
```bash
python -m unittest discover -s tests -v
```
