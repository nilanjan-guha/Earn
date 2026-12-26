# Earn Autopilot — Fresh Laptop / New Account Setup Guide

> **For AI coding assistants:** Follow every step below in order. Never commit or print `.env`, API keys, tokens, `*.db`, `agents/`, or `deliverables/`. Do **not** invent or hardcode real credentials; prompt the user to paste their own values into `.env` if missing.

---

## 1. Prerequisites

Install these tools first (verify versions in a terminal):

| Tool | Required Version | Purpose | Verify Command |
| :--- | :--- | :--- | :--- |
| **Python** | `3.11+` (tested on `3.13`) | FastAPI server & agents | `python --version` |
| **Git** | `2.30+` | Clone bounty repos & push fork branches | `git --version` |
| **Node.js** | `18+` (optional, recommended) | JS syntax checks (`node --check`) | `node --version` |
| **GitHub CLI (`gh`)** | `2.30+` (optional, needed for `1-Click PR & Claim`) | Fork repos & push branches under your account | `gh --version` |

---

## 2. Clone the Repository

```bash
git clone https://github.com/nilanjan-guha/Earn.git
cd Earn
```

*(If cloning to run under a different GitHub account, fork the repo on GitHub first or clone your fork URL instead.)*

---

## 3. Create a Virtual Environment & Install Dependencies

### Windows (PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

### macOS / Linux (bash/zsh)
```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

**Verify imports & syntax:**
```bash
python -m py_compile run.py app/config.py app/db.py app/ai_router.py app/scanner.py app/agent.py app/tracker.py app/main.py
node --check static/app.js
```

---

## 4. Configure `.env` (Never Commit This File!)

Copy `.env.example` to `.env`:

### Windows (PowerShell)
```powershell
Copy-Item .env.example .env
```

### macOS / Linux
```bash
cp .env.example .env
```

Open `.env` and fill in **at least one AI provider key** plus your **receive-only** payout details:

### A. AI Provider Keys (configure 1 or more; multi-provider failover is automatic)
- **Abliteration AI (flagship solver):** `ABLITERATION_API_KEY`, `ABLITERATION_MODEL=arlen-1`
- **Google Gemini (Critic + coding escalation + backup key):** `GEMINI_API_KEY`, optional `GEMINI_API_KEY_BACKUP`, `GEMINI_MODEL=gemini-helium`
- **Cloudflare Workers AI (fast triage):** `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_AI_MODEL=@cf/meta/llama-3.1-8b-instruct`
- **OpenRouter (fallback):** `OPENROUTER_API_KEY`, `OPENROUTER_MODEL=openrouter/free`
- **Local FreeLLMAPI (optional):** `FREELLMAPI_URL=http://127.0.0.1:3001/v1`, `FREELLMAPI_API_KEY`
- **GitHub Token (optional, recommended):** `GITHUB_TOKEN=` (raises GitHub Search/Issue API rate limits)

### B. Receive-Only Payout Details (NEVER enter private keys, seed phrases, OTPs, or UPI PINs)
- **INR (Direct UPI):** `USER_UPI_ID=yourname@upi`, `USER_PAYEE_NAME=Your Name`
- **Core Crypto Deposit Addresses (e.g., CoinDCX / exchange / wallet):**
  - `COINDCX_USDC_ERC20` / `COINDCX_USDC_BSC`
  - `COINDCX_USDT_ERC20` / `COINDCX_USDT_BSC`
  - `COINDCX_ETH_ERC20`
  - `COINDCX_BTC_ADDRESS`
- **Extra Network Deposit Addresses (optional — match exact chain!):**
  - `COINDCX_USDC_SOLANA`, `COINDCX_SOL_ADDRESS`
  - `COINDCX_USDC_POLYGON`, `COINDCX_USDT_POLYGON`
  - `COINDCX_USDT_TRC20`
  - `COINDCX_USDC_BASE`, `COINDCX_USDC_ARBITRUM`, `COINDCX_USDT_ARBITRUM`

### C. Scanner Settings
- `USER_SKILLS=python,javascript,react,web development,automation,ai,copywriting`
- `AUTO_SCAN_INTERVAL_SEC=90` (or `300` to be gentler on rate limits)
- `MANUAL_BUDGET_CAP_INR=1000`

---

## 5. Authenticate Git & GitHub CLI (for `1-Click PR & Claim`)

If you want the **`1-Click PR & Claim`** button to fork repos and push verified branches to your GitHub account:

```bash
git config --global user.name "Your Name"
git config --global user.email "your-email@example.com"
gh auth login
gh api user --jq .login
```

*(Note: The app pushes only to **your own fork** and pre-fills the GitHub Compare PR URL. You review the diff and click **Create pull request** yourself.)*

---

## 6. Start the Server

```bash
python run.py
```

Open **`http://127.0.0.1:8000`** in your browser.

- Bound strictly to `127.0.0.1:8000` (localhost only).
- SQLite DB (`earn_agent.db`), `agents/`, and `deliverables/` are created automatically on first launch and are gitignored.
- Click **Stop** in the top-right bar (or press `Ctrl+C`) to shut down cleanly.

---

## 7. Quick Sanity Checks After Starting

1. Click **`Sync`** in the top bar: verifies live read-only RPC tracking for **BTC, Ethereum, BSC, Polygon, Solana, and TRON (TRX + TRC-20 USDT)**.
2. Verify `/api/health` returns `{"ok": true, ...}`:
   ```bash
   curl http://127.0.0.1:8000/api/health
   ```
3. Check `.env` is ignored by Git before making any edits/commits:
   ```bash
   git status
   ```
   `.env`, `*.db`, `agents/`, and `deliverables/` must **never** appear as untracked/staged files.

---

## 8. Troubleshooting

| Issue | Fix |
| :--- | :--- |
| **`[WinError 10048]` / port 8000 already in use** | Server is already running. Open `http://127.0.0.1:8000` and click **Stop**, or close the other terminal. |
| **`gh auth` error when clicking `1-Click PR & Claim`** | Run `gh auth login` and verify `gh api user --jq .login` prints your username. |
| **GitHub Search rate limit reached** | Add a read-only `GITHUB_TOKEN` in `.env` and wait a minute (HTTP ETag caching reduces API hits automatically). |
| **ModuleNotFoundError (e.g., `fastapi`, `google.genai`, `PIL`)** | Activate `.venv` first and re-run `pip install -r requirements.txt`. |
| **Want to switch to a fresh queue / wallet baseline** | Stop the server, delete `earn_agent.db`, and run `python run.py` to recreate a clean database. |

---

## 9. Security Rules Built In

- Server binds to `127.0.0.1` only, rejects cross-origin `POST`/`PUT`/`PATCH`/`DELETE` requests (`403`), sets `nosniff` / `DENY` / `no-referrer` headers, blocks path traversal (`is_relative_to`), and validates `http(s)://` URLs.
- Before pushing any branch to your public fork, `app/agent.py` scans the patch and staged diff for leaked `.env` secrets, API/private keys, and destructive shell commands (`curl | sh`, `wget | bash`, `rm -rf /`), and blocks repos marked `HUMAN_ONLY` / `NO_AI_POLICY` or scoring `< 70`.
- Always verify bounty funding/escrow on GitHub and match the exact blockchain network before sharing a deposit address.
