# Local Media & Audio Downloader (4K / Hi-Res)

A high-fidelity, local-first web application for downloading high-definition video (up to 4K Ultra HD) and studio-grade audio from YouTube, Soundcloud, and Spotify. Built to be resilient, stealthy, and highly controllable, this downloader features a **production-grade IP/Proxy Rotation Subsystem**, asynchronous SQLite persistence, in-browser media playback, and automated anti-bot protections.

---

## 🌟 Key Features

### 🛡️ Resilient Real-World IP/Proxy Rotation Subsystem
- **Universal Multi-Source Support**:
  - Free & Datacenter lists (`host:port` in `proxies.txt` or UI import).
  - Authenticated private proxies (`user:pass@host:port` or `host:port:user:pass`).
  - SOCKS4, SOCKS5, and `socks5h://` (remote DNS resolution preventing local DNS leaks).
  - Commercial rotating gateways (Webshare, BrightData, Smartproxy) with dynamic per-session parameter injection (`user-session_<uuid>:pass@gateway:port`).
- **Dual-Tier Live Canary Health Checks**:
  - *Tier 1 (Universal Ping)*: `cloudflare.com/cdn-cgi/trace` verifies socket connectivity, proxy authentication, and retrieves the verified public exit IP.
  - *Tier 2 (Target Domain Canary)*: `youtube.com/generate_204` verifies YouTube accessibility, detects HTTP 429/403/CAPTCHA blocks, and measures rolling TTFB latency (EWMA).
- **4-State Circuit Breaker Finite State Machine**:
  - `CLOSED` (Healthy, low latency, available for job leasing).
  - `DEGRADED` (Transient high latency; deprioritized).
  - `OPEN` (Quarantined with exponential backoff cooldown: $120s \to 1800s$).
  - `HALF-OPEN` (Automated probe recovery after cooldown expiration).
- **Track-Sticky (Job-Sticky) Proxy Leasing**:
  - Solves the YouTube `googlevideo.com &ip=` cryptographic token trap by locking one verified proxy to a single job across metadata extraction, fragment downloads, and post-processing.
- **Zero-Leak Auto-Switching Failover**:
  - Automatically swaps proxies and retries downloads up to 3 times on transient network drops or blocks.
  - Multi-tier fallback hierarchy: Primary Pool $\to$ Secondary Gateway $\to$ Direct Local IP (if enabled) $\to$ Safe Queue Pause (guarantees zero real IP leaks if direct fallback is disabled).
- **Interactive Proxy Dashboard**:
  - Real-time latency badges (<300ms Green, 300–800ms Amber, >800ms Orange, Dead Red).
  - Direct connection fallback toggle switch (`allow_direct_fallback`).
  - One-click batch import modal with auto-format detection.
  - On-demand canary connectivity tests.

### 🎬 Dual Video & Audio Download Pipelines
- **4K Ultra HD & 1080p Video**:
  - Select video quality (Best Available, 4K 2160p, 2K 1440p, Full HD 1080p, HD 720p, 480p).
  - Container choices: MP4 (Universal), MKV (Matroska with multiple subtitle/audio stream support), or WebM.
  - Automatic thumbnail embedding and video metadata tagging.
- **Hi-Res Audio Pipeline**:
  - Lossless & High-bitrate audio in MP3, FLAC, AAC (M4A), Opus, Ogg Vorbis, ALAC, WAV, and AIFF.
  - Bitrate, sample rate (44.1 kHz to 192 kHz), and bit depth (16-bit, 24-bit, 32-bit, Float32) controls.
  - Automatic 1:1 square album art cropping and ID3v2 metadata embedding.
- **Turbo Speed Acceleration**:
  - Native 4x concurrent fragment downloading (`concurrent_fragment_downloads = 4`) for 3x–5x faster DASH/HLS streaming.

### 📋 Pre-Download Playlist Inspector & Track Picker
- **Inspect Before Queueing**:
  - Click "Inspect / Pick Tracks" or enter a playlist URL to inspect metadata before queueing.
  - Multi-select checklist with "Select All" / "Deselect All" to download only desired tracks from large playlists.
  - Pre-checks history to display "Downloaded" badges on already completed media.

### 🎧 In-Browser Media Library & Streaming Player
- **Integrated Media Library**:
  - Dedicated "Library" tab to browse, search, and manage downloaded music and videos.
  - Displays file size, duration, format badge, and download timestamp.
- **Instant In-Browser Streaming (HTTP 206 Partial Content)**:
  - Built-in HTML5 player for seamless audio and video streaming.
  - Native Range support allows scrubbing and seeking forward/backward without waiting for the full file to download.
- **Library Management**:
  - One-click file deletion from disk and download history.

### 🍪 Stealth Anti-Bot & Cookie Management
- **Native Browser Cookie Extraction**:
  - Instant one-click extraction directly from your installed browser (Google Chrome, Microsoft Edge, Mozilla Firefox, Brave, or Opera) using `--cookies-from-browser`, bypassing heavy Selenium Chrome automation.
- **Persistent Profile & Selenium Fallback**:
  - Supports persistent login state via `.yt_profile` for manual login when required.
- **One-Click Engine Updater**:
  - Web UI button to check and upgrade `yt-dlp` to the latest release (`POST /api/engine/update`).

### 💾 Robust Persistence & Windows Concurrency Safety
- **SQLite WAL Database (`local_downloader.db`)**:
  - Full asynchronous persistence via `aiosqlite` with connection pooling and crash recovery. All jobs, queue states, and download history survive server restarts.
- **Windows File Lock Mitigation (`WinError 32`)**:
  - Per-job isolated staging sandboxes (`downloads/.tmp_{job_id}/`) with NTFS path sanitization and exponential backoff file moves.
- **Non-Blocking Architecture**:
  - Offloads all synchronous `yt-dlp` extractions to thread pools (`AsyncExtractor`), keeping the FastAPI event loop, WebSockets, and UI responsive.

---

## 🚀 Setup Instructions

### Option 1: Quick Start from GitHub Release (Windows)
1. Download the latest `lossless_download-v*.zip` from [GitHub Releases](https://github.com/Byakuya3456/lossless_download/releases) and extract it.
2. Double-click **`run.bat`** (requires Python 3.11+ on `PATH`; `ffmpeg` is already bundled in `bin/`).
   - On first launch, `run.bat` creates `venv`, installs dependencies from `requirements.txt` once, starts the server on `http://127.0.0.1:8000`, and opens your browser.
   - Subsequent launches skip dependency installation unless `requirements.txt` changes.

---

### Option 2: Run with Docker (Out-of-the-Box)

The container image bundles Python 3.11, `ffmpeg`, `nodejs` (for `yt-dlp` YouTube JS challenges), and all dependencies, and runs hardened as a non-root user (`appuser`) bound strictly to `127.0.0.1:8000`.

#### Using Docker Compose
```bash
git clone https://github.com/Byakuya3456/lossless_download.git
cd lossless_download
docker compose up -d --build
```
Open [http://localhost:8000](http://localhost:8000) in your browser. Downloaded files are saved to `./downloads`.

To stop the container:
```bash
docker compose down
```

#### Using Standalone Docker CLI
```bash
docker build -t local-downloader .
docker run -d \
  --name local-downloader \
  --init \
  -p 127.0.0.1:8000:8000 \
  --cap-drop=ALL \
  --security-opt=no-new-privileges:true \
  -v "$(pwd)/downloads:/app/downloads" \
  local-downloader
```
> **Optional Database & Settings Persistence:** To persist SQLite history/proxies across container rebuilds, create the files on the host first (`touch local_downloader.db && echo '{}' > settings.json`) and mount `-v "$(pwd)/local_downloader.db:/app/local_downloader.db" -v "$(pwd)/settings.json:/app/settings.json"`.
>
> **Session Cookies in Docker:** Host browsers are isolated from the container, so open **Settings, Storage & Session Cookies** in the UI and use **Import `cookies.txt`** to upload an exported Netscape `cookies.txt` file directly.

---

### Option 3: Manual Local Setup (Python Virtual Environment)

1. **Clone the Repository**:
   ```bash
   git clone https://github.com/Byakuya3456/lossless_download.git
   cd lossless_download
   ```

2. **Create & Activate a Virtual Environment**:
   - Windows PowerShell:
     ```powershell
     python -m venv venv
     .\venv\Scripts\Activate.ps1
     ```
   - Linux / macOS:
     ```bash
     python3 -m venv venv
     source venv/bin/activate
     ```
   *(On Linux/macOS, ensure `ffmpeg` is installed via your package manager, e.g. `sudo apt install ffmpeg` or `brew install ffmpeg`.)*

3. **Install Dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

4. **Run the Test Suite (123 Tests)**:
   ```bash
   python -m pytest
   ```

5. **Start the Application**:
   ```bash
   python app.py
   ```

6. **Open the Web Dashboard**:
   Navigate to [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser. Optional folder, `yt-dlp` update, and cookie controls are available under **Settings, Storage & Session Cookies**.

---

## 📡 API Reference Summary

| Endpoint | Method | Description |
|:---|:---:|:---|
| `/` | `GET` | Main interactive web dashboard |
| `/api/download` | `POST` | Queue a media download (audio or video, with proxy leasing) |
| `/api/inspect` | `POST` | Non-blocking pre-download inspection for single items & playlists |
| `/api/library` | `GET` | List downloaded media library with disk file validation |
| `/api/stream/{video_id}` | `GET` | Stream media with HTTP 206 Partial Content Range support |
| `/api/library` | `DELETE` | Clear all media from library and optionally delete files |
| `/api/library/{video_id}` | `DELETE` | Remove media from library and optionally delete file |
| `/api/proxies` | `GET` | List all managed proxies with live latency and circuit states |
| `/api/proxies` | `POST` | Batch import proxies (auto-detects formats & triggers canaries) |
| `/api/proxies/{proxy_id}` | `DELETE` | Remove a proxy from the pool and SQLite database |
| `/api/proxies/test` | `POST` | Trigger on-demand canary check (all or specific proxy) |
| `/api/proxies/config` | `GET / POST`| View or update proxy rotation strategy and fallback policy |
| `/api/cookies/browsers` | `GET` | List browsers supported for native cookie extraction |
| `/api/cookies/extract` | `POST` | Extract cookies from Chrome, Edge, Firefox, Brave, or Opera |
| `/api/engine/update` | `POST` | Upgrade `yt-dlp` to the latest upstream release |
| `/ws/jobs` | `WebSocket` | Real-time stream of job progress, queue states, and proxy telemetry |

---

## 📄 License
MIT License
