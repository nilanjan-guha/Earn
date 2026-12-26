# Earn Autopilot — Multi-Agent Bounty Engineering System

An automated local bounty discovery, repository patching, cross-model review, and payout-routing system built for real open-source and crypto/INR bounties.

## Key Capabilities

- **Scout 2.0 (`app/scanner.py`):** Continuously monitors live public paid bounties across:
  - **GitHub Paid Code Bounties** (`USDC`/`USDT`, `ETH`/`BTC`, `algora.io`, `opire.dev`, `polar.sh`, `issuehunt.io`, `label:bounty`)
  - **Superteam Earn** (live open crypto coding, writing, and research bounties with live submission counts)
  - **Authorized Bug Bounty Programs** (HackerOne + Bugcrowd paid open scopes)
  - **Devpost Online Cash Challenges**
- **Winnability & Competition Ranking (`app/db.py`, `app/scanner.py`):** Scores every bounty 0–99 based on collectibility, low competition (few/zero comments or submissions), freshness, and realistic solve scope.
- **Blockchain Network Safety Guard:** Detects exact currency and chain (`ERC-20`, `BSC`, `Bitcoin`, `Solana`, `Base`, `Arbitrum`, `Polygon`, `Direct UPI`, `USD`) and shows an explicit **Chain Mismatch Warning** whenever a bounty chain does not match your configured deposit addresses.
- **Real GitHub Repo Cloning + Cross-Model Critic + Self-Repair (`app/agent.py`):**
  1. Shallow-clones the target GitHub bounty repository into an isolated `agents/<agent_id>/repo/` workspace and reads real source files + issue comments.
  2. Spawns a dedicated specialist agent (`agent_spec.json`, standalone `agent_runner.py`), patches real repo files, and generates a genuine `solution.patch` (`git diff`).
  3. Runs safe non-executing static syntax checks (`py_compile`, `node --check`, JSON validation).
  4. Audits the patch with an **independent second AI provider** (e.g., Gemini reviewing Abliteration) and triggers an automatic **Self-Repair pass** escalated to a frontier coding model if syntax fails or Critic score < 78.
  5. Packages `solution.patch`, modified files, and `PR_CLAIM_MESSAGE.md` into `solution_bundle.zip`.
- **Minimal Single-Screen Approval Bar (`static/`):**
  - Inline `Inspect Patch` viewer, `ZIP` download, Critic/Syntax quality badges, network-safe `Copy Address`, **1-Click Fork & Push Branch (PR)** (strictly human-triggered & gated behind Critic score ≥ 70 + clean syntax), and live earnings ledger.

## Quick Start

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and fill in your API keys and receive-only UPI / CoinDCX deposit addresses (never commit `.env` or store private keys/PINs/OTPs).
3. Run locally:
   ```bash
   python run.py
   ```
4. Open `http://127.0.0.1:8000` in your browser.
