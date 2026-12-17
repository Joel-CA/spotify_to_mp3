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

### Step 3: Download playlists visually in your browser

You have two options right inside the web app—**no manual `.env` file editing required**:

1. **Easiest (Free or Premium Spotify — Zero API Setup):**
   - Click **[Open Exportify](https://exportify.net/)** inside the web app, sign in with Spotify, and click **Export** next to any playlist to save a `.csv` file.
   - Drag and drop that `.csv` file into the web app and click **Import & Download**.
2. **Direct Spotify Login / Playlist Links (Requires Spotify Premium for Developer App):**
   - Click **Settings & Credentials** in the top-right of the web app.
   - Paste your **Spotify Client ID** and **Client Secret** from the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) (set Redirect URI to `http://127.0.0.1:8000/auth/callback` using the in-app copy button) and click **Save Settings**.
   - Click **Log in with Spotify** to browse your public/private playlists and Liked Songs.

---

## What Changed in v2.0
- **Quota-free YouTube lookup**: Replaced the YouTube Data API v3 (`search.list`, 100 units/song) with `ytmusicapi` + `yt-dlp` `ytsearch` fallback, duration-aware track scoring, and a local SQLite match cache.
- **Garmin/MP3-player ready**: Outputs sanitized `Artist - Title.mp3` filenames with embedded ID3v2.3 tags (title, artist, album, track number, year, and cover art) and skips already-downloaded files on re-runs.
- **2026 Spotify & `yt-dlp` compliance**: Upgraded to `spotipy>=2.26.0`, Authorization Code + PKCE OAuth (`http://127.0.0.1:8000/auth/callback`), `GET /me/playlists`, and `yt-dlp[default]` with Deno/Node JS runtime support.
- **Visual browser setup**: Configure Spotify credentials, download folder, MP3 bitrate, and browser cookies directly in the web UI (saved automatically to `.env`), download individual Spotify songs or multiple playlists concurrently, and open your downloads folder or export as a ZIP.
- **Looking for the original v1 codebase?** It is preserved on the [`v1` branch](https://github.com/Joel-CA/spotify_to_mp3/tree/v1) and [`v1.0.0` tag](https://github.com/Joel-CA/spotify_to_mp3/releases/tag/v1.0.0).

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
spotify-to-mp3 import my_playlist.csv --output downloads

# Download from a Spotify song or playlist URL, URI, or ID
spotify-to-mp3 download "https://open.spotify.com/playlist/3HvgaZeBWbr7UjFeicPFRI"
spotify-to-mp3 download "https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b"

# Legacy syntax also still works
python main.py 3HvgaZeBWbr7UjFeicPFRI --playlist_name "Garmin Running" --max_results 3
```

### Self-Hosted via Docker Compose
Bundles Python 3.11, FFmpeg, and Deno with zero local tool installs:
```bash
docker compose up --build
```
Then open `http://127.0.0.1:8000`. Downloaded MP3s are saved to `./downloads`.

## Note on Public Hosting
This project targets **local / self-hosted deployment** rather than a public multi-user web service:
- Spotify's 2026 Development Mode caps apps at 5 test users, Extended Quota Mode is limited to registered businesses, and Spotify's Developer Terms prohibit audio-ripping services.
- Cloud/datacenter IPs are heavily rate-limited by YouTube's bot defenses.

## Tests
```bash
python -m unittest discover -s tests -v
```
