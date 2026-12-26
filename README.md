# Earn — Multi-Agent Bounty Factory

A local multi-agent web application that continuously scans public paid coding bounties, authorized HackerOne bug bounty programs, and online Devpost cash challenges, then dynamically spawns dedicated specialist solver agents inside `agents/<agent_id>/` to generate real solution code, submission guides, downloadable ZIP bundles, and offline UPI settlement invoices.

## Architecture

- **Scout Agent (`app/scanner.py`):** Continuously monitors live public paid bounties:
  - GitHub Paid Code Bounties (`algora.io`, `label:bounty`, `💎 Bounty`, USD bounties)
  - Official Authorized Paid HackerOne Bug Bounty Programs (with published in-scope assets)
  - Devpost Online Cash Coding Challenges
  - Custom public bounty RSS feeds
- **5-Provider Precision AI Router (`app/ai_router.py`):**
  - **Abliteration AI** (dynamically discovers all models on `/v1/models`, e.g., `arlen-1`, `abliterated-model-large-flash-v2`)
  - **Google Gemini** (`google-genai` Interactions API with primary + backup key failover)
  - **Cloudflare Workers AI** (fast free-tier architecting & triage)
  - **OpenRouter** (`openrouter/free` and specialist coding models)
  - **Local FreeLLMAPI** (`http://127.0.0.1:3001/v1` when running locally)
- **Dynamic Specialist Agent Spawner (`app/agent.py`):**
  - Creates a dedicated folder per bounty in `agents/<agent_id>/` containing `agent_spec.json`, standalone `agent_runner.py`, real generated code files in `solution/`, `SUBMISSION_GUIDE.md`, and `solution_bundle.zip`.
- **Direct UPI Settlement Kit & Ledger:**
  - Uses receive-only `USER_UPI_ID` from `.env` to generate offline scannable NPCI UPI QR codes and printable HTML invoices.

## Setup

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and fill in your API keys and receive-only `USER_UPI_ID` (never commit `.env` or store UPI PINs/OTPs):
   ```bash
   cp .env.example .env
   ```
3. Run the local control center:
   ```bash
   python run.py
   ```
4. Open `http://127.0.0.1:8000` in your browser.
