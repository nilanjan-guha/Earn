# Earn Autopilot — Multi-Agent Bounty Engineering System

A local-first multi-agent bounty scanner, repository patcher, security checker, and payout tracker built for real open-source and crypto/INR bounties.

> **Setting up on a new laptop or account?** Open **[SETUP.md](SETUP.md)** (you can hand that file directly to an AI coding assistant to install and configure everything step-by-step).

## Key Capabilities

- **Parallel Scout 3.0 (`app/scanner.py`):** Scans live public paid bounties concurrently with HTTP `ETag`/`304` caching across:
  - **GitHub Paid Code Bounties** (`USDC`/`USDT`, `ETH`/`BTC`, `algora.io`, `opire.dev`, `polar.sh`, `issuehunt.io`, `label:bounty`)
  - **Superteam Earn** (open crypto bounties with live submission counts and `agentAccess` policy flags)
  - **Authorized Bug Bounty Programs** (HackerOne + Bugcrowd open scopes)
  - **Devpost Online Cash Challenges** + custom RSS feeds
- **Noise Filtering & Claimed Detection (`app/scanner.py`, `app/tracker.py`, `app/agent.py`):**
  - Filters out unfunded `[Bounty Proposal]`, trailing `... proposal`, `[PAYOUT]`, `Ops digest`, `[Bounty Claim]`, and `0.0000...` noise.
  - Detects GitHub `assignees` and competing open PRs **before** spending AI tokens and marks them `CLAIMED`.
  - Tightened reward/title currency detection (`INR`, `USDC`, `USDT`, `SOL`, `BTC`, `ETH`, `USD`) with exact blockchain network matching (`ERC-20`, `BSC`, `Polygon`, `Solana`, `TRON TRC-20`, `Bitcoin Mainnet`, `Direct UPI`).
- **Self-Improving Multi-Agent Solver + Adaptive Model Router (`app/agent.py`, `app/ai_router.py`):**
  - Shallow-clones target GitHub repos into isolated `agents/<agent_id>/repo/` workspaces, reads `CONTRIBUTING.md`/PR templates (`NO_AI_POLICY` detection), and generates genuine `solution.patch` diffs.
  - Up to 3 escalating self-improvement rounds with non-executing syntax/stub/truncation/security checks (`Py`, `JS`, `TS`, `JSON`, `CSS`, `HTML`) and cross-model Critic scoring.
  - Adaptive telemetry routing promotes high-scoring models (`>= 70`) and demotes chronically weak ones (`< 45`).
- **Security Hardening & 1-Click PR Prep (`app/agent.py`, `app/main.py`):**
  - Scans generated patches and staged Git diffs for leaked `.env` secrets, API/private keys, and dangerous shell pipes before pushing to **your own** GitHub fork only.
  - Localhost-only binding (`127.0.0.1`), cross-origin CSRF guard (`403`), security headers, `is_relative_to` path checks, and `safeUrl()` link filtering.
  - **`1-Click PR & Claim`** pushes the verified branch to your fork, copies `PR_CLAIM_MESSAGE.md`, and opens GitHub's compare page with both title and body pre-filled (final **Create pull request** click and payout claims remain manual).
- **6-Chain Read-Only Wallet Tracker & Persistent Payment Alerts (`app/tracker.py`, `app/db.py`):**
  - Tracks live read-only balances on **BTC, Ethereum, BSC, Polygon (`POL`, `USDC`, `USDC.e`, `USDT`), Solana (`SOL`), and TRON (`TRX`, TRC-20 `USDT`)** via public RPCs and fires dismissible arrival alerts when balances rise above the SQLite baseline.
- **Minimal Clean UI (`static/`):** Low-clutter dashboard with `Ready` default view, slim KPI & 1-line wallet strip, collapsible logs/leaderboard, and compact 3-row bounty cards.

## Quick Start

See **[SETUP.md](SETUP.md)** for full instructions, or run:

```bash
pip install -r requirements.txt
cp .env.example .env   # Windows PowerShell: Copy-Item .env.example .env
# Edit .env with your API keys and receive-only UPI / deposit addresses
python run.py
```

Open `http://127.0.0.1:8000` in your browser.
