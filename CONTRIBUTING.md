# Contributing to Local Media & Audio Downloader

Thank you for considering contributing to **Local Media & Audio Downloader** (`lossless_download`)! We welcome bug fixes, feature enhancements, documentation improvements, and security hardening PRs from the community.

---

## 📋 Table of Contents

- [Project Structure](#project-structure)
- [Development Setup](#development-setup)
- [Running Tests & Local Checks](#running-tests--local-checks)
- [Pull Request Workflow](#pull-request-workflow)
- [Automated CI & Security Gates](#automated-ci--security-gates)
- [Coding & Security Guidelines](#coding--security-guidelines)
- [Reporting Security Issues](#reporting-security-issues)

---

## 🗂️ Project Structure

```text
├── app.py                  # FastAPI server, REST/WebSocket routes, download worker
├── core/
│   ├── database.py         # Async SQLite (WAL) persistence for jobs, history, proxies, settings
│   ├── extractor.py        # Non-blocking yt-dlp wrapper & error taxonomy
│   ├── proxy_manager.py    # Proxy parser, canary probing, 4-state circuit breaker, leasing
│   └── workspace.py        # Isolated per-job staging sandboxes & Windows lock-safe moves
├── models/                 # Pydantic schemas (job, history, proxy)
├── templates/
│   └── index.html          # Studio console frontend (Obsidian Telemetry UI)
├── tests/                  # Pytest suite (API, DB, extractor, proxy, security, WebSocket)
├── Dockerfile              # Non-root hardened Python 3.11 + FFmpeg image
├── docker-compose.yml      # Localhost-bound, capability-dropped Compose service
└── .github/workflows/      # CI Integrity & Security Scan workflows
```

---

## 🛠️ Development Setup

### Prerequisites
- **Python 3.11+**
- **FFmpeg** installed and available on `PATH`
- **Git**

### Local Setup
1. **Fork and clone** the repository:
   ```bash
   git clone https://github.com/<your-username>/lossless_download.git
   cd lossless_download
   ```

2. **Create and activate a virtual environment**:
   - Windows (PowerShell):
     ```powershell
     python -m venv venv
     .\venv\Scripts\Activate.ps1
     ```
   - Linux / macOS:
     ```bash
     python3 -m venv venv
     source venv/bin/activate
     ```

3. **Install runtime and test dependencies**:
   ```bash
   pip install --upgrade pip
   pip install -r requirements.txt
   pip install pytest pytest-asyncio
   ```

4. **Start the local server**:
   ```bash
   python app.py
   ```
   Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser.

---

## 🧪 Running Tests & Local Checks

Run the full test suite before opening a PR:

```bash
python -m pytest -v
```

Optional local security checks (mirroring CI):

```bash
pip install bandit pip-audit
bandit -r app.py core models -ll -ii
pip-audit -r requirements.txt
```

> **Cross-platform note:** This project runs on both **Linux** and **Windows**. Avoid OS-specific assumptions in paths (`pathlib.Path` / `os.path`) and ensure tests work on both POSIX and Windows.

---

## 🚀 Pull Request Workflow

1. **Create a feature branch** from `main`:
   ```bash
   git checkout -b feat/your-feature-name
   ```
   Suggested prefixes: `feat/`, `fix/`, `docs/`, `test/`, `security/`, `chore/`.

2. **Keep changes focused and well-tested**:
   - Add or update unit/integration tests in `tests/` for any new behavior or bug fix.
   - Update `README.md` if you change user-facing configuration, endpoints, or Docker usage.

3. **Commit with clear messages** (Conventional Commits style is preferred, e.g., `feat: ...`, `fix: ...`, `security: ...`).

4. **Open a Pull Request** targeting `main` and fill in:
   - What changed and why
   - How it was tested (including OS / Python version)
   - Screenshots if your change affects `templates/index.html`

---

## 🛡️ Automated CI & Security Gates

Every pull request to `main` is automatically verified by GitHub Actions. **High/Critical findings or failing tests will block merging:**

- **CI Integrity & Build** (`.github/workflows/ci-tests.yml`):
  - `Test Suite (ubuntu-latest)` & `Test Suite (windows-latest)` (`python -m pytest -v` + `pip check`)
  - `Docker Container Integrity` (`docker build` check)
- **Security & Supply Chain Scan** (`.github/workflows/security-scan.yml`):
  - `SAST (Bandit High/Critical)` (`bandit -r app.py core models -ll -ii`)
  - `Dependency Vulnerability Audit (pip-audit)`
  - `Secret Detection (Gitleaks)`
  - `PR Dependency Review` (`fail-on-severity: high`)
- **CodeQL** static analysis for Python security alerts.

---

## 🔒 Coding & Security Guidelines

- **Never commit secrets or user state:** Do not commit `cookies.txt`, `proxies.txt`, `settings.json`, `history.txt`, `local_downloader.db`, or `.yt_profile/`.
- **Prevent XSS:** Always pass dynamic or external strings (video titles, channels, errors, proxy URLs) through `escapeHtml()` before rendering into `innerHTML` in `templates/index.html`.
- **Prevent Injection & SSRF:**
  - Use parameterized `?` SQL queries in `core/database.py`.
  - Never use `shell=True` in `subprocess` calls; pass argument lists.
  - Validate user-supplied URLs with `validate_media_url()` and file paths with `is_safe_managed_file()` / `os.path.commonpath()` containment checks.
- **Preserve Documentation:** Keep existing docstrings and comments intact unless your change modifies that behavior.

---

## 🚨 Reporting Security Issues

If you discover a security vulnerability, **please do not open a public GitHub issue**. Instead, report it privately via **GitHub Security Advisories** (`Security → Advisories → Report a vulnerability` on the repository) with steps to reproduce and potential impact.

---

## 📄 License

By contributing to this repository, you agree that your contributions will be licensed under the **MIT License** ([LICENSE](LICENSE)).
