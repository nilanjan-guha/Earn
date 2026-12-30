from __future__ import annotations

import re
import time
from typing import Any

import httpx

# Live read-only CoinDCX INR ticker (official public market endpoint, zero auth)
COINDCX_TICKER_URL = "https://api.coindcx.com/exchange/ticker"
# Public keyless CoinGecko INR fallback
COINGECKO_PRICE_URL = (
    "https://api.coingecko.com/api/v3/simple/price"
    "?ids=bitcoin,ethereum,solana,usd-coin,tether,binancecoin,polygon-ecosystem-token,tron"
    "&vs_currencies=inr,usd"
)

COINDCX_MARKET_MAP = {
    "BTCINR": "BTC",
    "ETHINR": "ETH",
    "SOLINR": "SOL",
    "USDCINR": "USDC",
    "USDTINR": "USDT",
    "BNBINR": "BNB",
    "POLINR": "POL",
    "MATICINR": "POL",
    "TRXINR": "TRX",
}

COINGECKO_ID_MAP = {
    "bitcoin": "BTC",
    "ethereum": "ETH",
    "solana": "SOL",
    "usd-coin": "USDC",
    "tether": "USDT",
    "binancecoin": "BNB",
    "polygon-ecosystem-token": "POL",
    "tron": "TRX",
}

_rates_cache: dict[str, Any] = {
    "rates_inr": {},
    "source": "uninitialized",
    "updated_at": 0,
}
_CACHE_TTL_SEC = 180.0

AMOUNT_TOKEN_RE = re.compile(
    r"(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d{1,2})?)|"
    r"\$\s*([\d,]+(?:\.\d{1,2})?)\s*(?:usd|usdc|usdt|usdg)?|"
    r"([\d,]+(?:\.\d{1,6})?)\s*(usdc|usdt|usdg|sol|eth|btc|bnb|pol|matic|trx|inr|usd)\b",
    re.IGNORECASE,
)


def get_cached_inr_rates() -> dict[str, Any]:
    """Non-blocking snapshot of the latest verified live INR exchange rates."""
    return {
        "rates_inr": dict(_rates_cache.get("rates_inr") or {}),
        "source": str(_rates_cache.get("source") or "uninitialized"),
        "updated_at": int(_rates_cache.get("updated_at") or 0),
    }


async def fetch_live_inr_rates(force: bool = False) -> dict[str, Any]:
    """
    Fetch real, live Crypto -> INR spot rates from CoinDCX public market ticker
    (with CoinGecko keyless API fallback). Never fabricates rates when offline.
    """
    now = time.time()
    if (
        not force
        and _rates_cache.get("rates_inr")
        and (now - float(_rates_cache.get("updated_at") or 0)) < _CACHE_TTL_SEC
    ):
        return get_cached_inr_rates()

    rates: dict[str, float] = {}
    source = ""

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0),
        headers={"User-Agent": "EarnPriceOracle/5.0"},
    ) as client:
        # 1. CoinDCX Public Market Ticker (exact exchange the user uses for INR settlement!)
        try:
            r = await client.get(COINDCX_TICKER_URL)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, list):
                    for row in data:
                        mkt = str(row.get("market") or "").upper()
                        sym = COINDCX_MARKET_MAP.get(mkt)
                        if not sym:
                            continue
                        try:
                            px = float(row.get("last_price") or 0)
                        except (TypeError, ValueError):
                            px = 0.0
                        if px > 0:
                            rates[sym] = round(px, 4)
                if rates:
                    source = "coindcx_live"
        except Exception:
            pass

        # 2. CoinGecko Public Fallback / Gap Filler (fills any missing symbol cleanly)
        needed = {"BTC", "ETH", "SOL", "USDC", "USDT", "BNB", "POL", "TRX"}
        if not needed.issubset(rates.keys()):
            try:
                r = await client.get(COINGECKO_PRICE_URL)
                if r.status_code == 200:
                    cg = r.json()
                    if isinstance(cg, dict):
                        filled = 0
                        for cid, sym in COINGECKO_ID_MAP.items():
                            if sym in rates:
                                continue
                            val = (cg.get(cid) or {}).get("inr")
                            try:
                                px = float(val or 0)
                            except (TypeError, ValueError):
                                px = 0.0
                            if px > 0:
                                rates[sym] = round(px, 4)
                                filled += 1
                        if filled:
                            source = f"{source}+coingecko" if source else "coingecko_live"
            except Exception:
                pass

    if rates:
        rates["INR"] = 1.0
        if "USDC" in rates:
            rates.setdefault("USDG", rates["USDC"])
            rates.setdefault("USDC.E", rates["USDC"])
            rates.setdefault("USD", rates["USDC"])
        elif "USDT" in rates:
            rates.setdefault("USDG", rates["USDT"])
            rates.setdefault("USDC.E", rates["USDT"])
            rates.setdefault("USD", rates["USDT"])
        _rates_cache["rates_inr"] = rates
        _rates_cache["source"] = source
        _rates_cache["updated_at"] = int(now)

    return get_cached_inr_rates()


def convert_to_inr(amount: float, symbol: str, rates_inr: dict[str, float] | None = None) -> float:
    """Convert a real crypto/fiat amount into INR using verified live rates. Returns 0.0 if rate unavailable."""
    try:
        amt = float(amount or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if amt <= 0:
        return 0.0
    sym = (symbol or "").upper().strip()
    if sym == "BTC_RX":
        sym = "BTC"
    if sym == "INR":
        return round(amt, 2)
    table = rates_inr if rates_inr is not None else (_rates_cache.get("rates_inr") or {})
    rate = float(table.get(sym) or 0.0)
    if rate <= 0 and sym in {"USDG", "USDC.E", "DAI", "USD"}:
        rate = float(table.get("USDC") or table.get("USDT") or 0.0)
    if rate <= 0:
        return 0.0
    return round(amt * rate, 2)


def estimate_bounty_inr(
    budget_text: str,
    currency: str = "",
    rates_inr: dict[str, float] | None = None,
    title_fallback: str = "",
) -> float:
    """Parse exact numeric reward from bounty budget text (or title fallback) and convert to real live INR."""
    cur_hint = (currency or "").upper().strip()
    for txt in ((budget_text or "").strip(), (title_fallback or "").strip()):
        if not txt:
            continue
        m = AMOUNT_TOKEN_RE.search(txt)
        if not m:
            continue
        try:
            if m.group(1):
                return round(float(m.group(1).replace(",", "")), 2)
            if m.group(2):
                amt = float(m.group(2).replace(",", ""))
                sym = cur_hint if cur_hint in {"USDC", "USDT", "USDG", "USD"} else "USDC"
                return convert_to_inr(amt, sym, rates_inr)
            if m.group(3):
                amt = float(m.group(3).replace(",", ""))
                sym = (m.group(4) or cur_hint or "USDC").upper()
                if sym == "MATIC":
                    sym = "POL"
                return convert_to_inr(amt, sym, rates_inr)
        except ValueError:
            continue
    return 0.0
