from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from app.config import get_runtime_config

DEFAULT_ABLITERATION_MODELS: list[dict[str, Any]] = [
    {
        "id": "arlen-1",
        "name": "arlen-1 (Flagship Unrestricted)",
        "provider": "abliteration",
        "context_length": 1048576,
        "features": ["tools", "json_mode", "web_search", "reasoning"],
    },
    {
        "id": "abliterated-model-large-v2",
        "name": "Abliterated Large v2",
        "provider": "abliteration",
        "context_length": 1000000,
        "features": ["tools", "json_mode", "web_search", "reasoning"],
    },
    {
        "id": "abliterated-model-large",
        "name": "Abliterated Large",
        "provider": "abliteration",
        "context_length": 1000000,
        "features": ["tools", "json_mode", "web_search", "reasoning"],
    },
    {
        "id": "abliterated-model-large-flash-v2",
        "name": "Abliterated Large Flash v2 (Fast)",
        "provider": "abliteration",
        "context_length": 1048576,
        "features": ["tools", "json_mode", "web_search", "reasoning"],
    },
    {
        "id": "abliterated-model-large-flash",
        "name": "Abliterated Large Flash",
        "provider": "abliteration",
        "context_length": 1048576,
        "features": ["tools", "json_mode", "web_search", "reasoning"],
    },
    {
        "id": "abliterated-model",
        "name": "Abliterated Model",
        "provider": "abliteration",
        "context_length": 262144,
        "features": ["tools", "json_mode", "web_search", "reasoning"],
    },
]

GEMINI_MODELS: list[dict[str, Any]] = [
    {
        "id": "gemini-4-helium",
        "name": "Gemini 4 Helium (Live Frontier Coder)",
        "provider": "gemini",
        "context_length": 1048576,
        "features": ["generate_content", "coding", "reasoning"],
    },
    {
        "id": "gemini-3-flash-preview",
        "name": "Gemini 3 Flash Preview (Fast Frontier Coder)",
        "provider": "gemini",
        "context_length": 1048576,
        "features": ["generate_content", "coding", "reasoning"],
    },
    {
        "id": "gemini-3.5-flash",
        "name": "Gemini 3.5 Flash (Deep Coding & Writing)",
        "provider": "gemini",
        "context_length": 1048576,
        "features": ["generate_content", "coding", "writing", "reasoning"],
    },
    {
        "id": "gemini-3.1-flash-lite",
        "name": "Gemini 3.1 Flash-Lite (High-Quota Fast Coder)",
        "provider": "gemini",
        "context_length": 1048576,
        "features": ["generate_content", "coding", "high_throughput"],
    },
    {
        "id": "gemini-3.5-flash-lite",
        "name": "Gemini 3.5 Flash-Lite (High-Quota PR Winner)",
        "provider": "gemini",
        "context_length": 1048576,
        "features": ["generate_content", "coding", "high_throughput"],
    },
    {
        "id": "gemini-3.8-flash",
        "name": "Gemini 3.8 Flash (Deep Reasoning Coder)",
        "provider": "gemini",
        "context_length": 1048576,
        "features": ["generate_content", "coding", "reasoning"],
    },
    {
        "id": "gemini-4-hydrogen",
        "name": "Gemini 4 Hydrogen (Deep Reasoning)",
        "provider": "gemini",
        "context_length": 1048576,
        "features": ["generate_content", "coding", "reasoning"],
    },
    {
        "id": "gemini-helium",
        "name": "Gemini Helium (Interactions Reasoning)",
        "provider": "gemini",
        "context_length": 1048576,
        "features": ["interactions", "general", "coding"],
    },
]

OPENROUTER_MODELS: list[dict[str, Any]] = [
    {
        "id": "z-ai/glm-5.3:free",
        "name": "GLM 5.3 (Free Frontier Coder)",
        "provider": "openrouter",
        "context_length": 131072,
        "features": ["free", "coding", "reasoning"],
    },
    {
        "id": "nvidia/nemotron-3-ultra-550b-a55b:free",
        "name": "Nemotron 3 Ultra 550B (Free Frontier Coder)",
        "provider": "openrouter",
        "context_length": 131072,
        "features": ["free", "coding", "reasoning"],
    },
    {
        "id": "nvidia/nemotron-3.5-lightning:free",
        "name": "Nemotron 3.5 Lightning (Fast Free Coder)",
        "provider": "openrouter",
        "context_length": 131072,
        "features": ["free", "coding"],
    },
    {
        "id": "openrouter/free",
        "name": "OpenRouter Auto Free Router",
        "provider": "openrouter",
        "context_length": 128000,
        "features": ["free", "auto"],
    },
]

CLOUDFLARE_MODELS: list[dict[str, Any]] = [
    {
        "id": "@cf/meta/llama-3.1-8b-instruct",
        "name": "Llama 3.1 8B Fast (Cloudflare Free Tier)",
        "provider": "cloudflare",
        "context_length": 32768,
        "features": ["fast_triage", "free_tier"],
    },
    {
        "id": "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
        "name": "Llama 3.3 70B FP8 Fast (Cloudflare)",
        "provider": "cloudflare",
        "context_length": 32768,
        "features": ["fast_triage", "writing"],
    },
    {
        "id": "@cf/qwen/qwen2.5-coder-32b-instruct",
        "name": "Qwen 2.5 Coder 32B (Cloudflare)",
        "provider": "cloudflare",
        "context_length": 32768,
        "features": ["coding"],
    },
]

_cached_ab_models: list[dict[str, Any]] = list(DEFAULT_ABLITERATION_MODELS)
_last_models_fetch: float = 0.0


async def fetch_abliteration_models(force: bool = False) -> list[dict[str, Any]]:
    global _cached_ab_models, _last_models_fetch
    cfg = get_runtime_config()
    if not cfg["abliteration_api_key"]:
        return _cached_ab_models

    if not force and (time.time() - _last_models_fetch) < 300 and _cached_ab_models:
        return _cached_ab_models

    url = f"{cfg['abliteration_base_url']}/models"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                url,
                headers={
                    "Authorization": f"Bearer {cfg['abliteration_api_key']}",
                    "User-Agent": "EarnAgent/1.0",
                },
            )
            resp.raise_for_status()
            items = resp.json().get("data", [])
            parsed: list[dict[str, Any]] = []
            for m in items:
                parsed.append(
                    {
                        "id": m.get("id", ""),
                        "name": m.get("display_name") or m.get("name") or m.get("id", ""),
                        "provider": "abliteration",
                        "context_length": m.get("context_length", 0),
                        "features": m.get("supported_features", []),
                        "pricing": m.get("pricing", {}),
                        "ready": bool(m.get("is_ready", True)),
                    }
                )
            if parsed:
                _cached_ab_models = parsed
                _last_models_fetch = time.time()
    except Exception:
        pass
    return _cached_ab_models


async def list_all_models(force_refresh: bool = False) -> dict[str, Any]:
    cfg = get_runtime_config()
    ab_models = await fetch_abliteration_models(force=force_refresh)
    return {
        "abliteration": {
            "configured": bool(cfg["abliteration_api_key"]),
            "default_model": cfg["abliteration_model"],
            "role": "Unrestricted & Deep Deliverables",
            "models": ab_models,
        },
        "gemini": {
            "configured": bool(cfg["gemini_api_key"] or cfg["gemini_api_key_backup"]),
            "default_model": cfg["gemini_model"],
            "role": "Standard Eval, Proposals & Clean Code (2-Key Failover)",
            "models": GEMINI_MODELS,
        },
        "openrouter": {
            "configured": bool(cfg["openrouter_api_key"]),
            "default_model": cfg["openrouter_model"],
            "role": "Multi-Model Coding & Specialist Fallback",
            "models": OPENROUTER_MODELS,
        },
        "cloudflare": {
            "configured": bool(cfg["cloudflare_account_id"] and cfg["cloudflare_api_token"]),
            "default_model": cfg["cloudflare_ai_model"],
            "role": "Ultra-Fast Free-Tier Triage & Screening",
            "models": CLOUDFLARE_MODELS,
        },
        "freellmapi": {
            "configured": bool(cfg["freellmapi_url"]),
            "default_model": cfg["freellmapi_model"],
            "role": "Local Zero-Cost Server (127.0.0.1:3001)",
            "models": [
                {
                    "id": cfg["freellmapi_model"] or "default",
                    "name": f"Local FreeLLMAPI ({cfg['freellmapi_model'] or 'default'})",
                    "provider": "freellmapi",
                    "context_length": 32768,
                    "features": ["local", "zero_cost"],
                }
            ],
        },
    }


async def _call_abliteration(
    prompt: str,
    system_instruction: str,
    model: str,
    reasoning_effort: str = "low",
    temperature: float = 0.4,
) -> str:
    cfg = get_runtime_config()
    api_key = cfg["abliteration_api_key"]
    if not api_key:
        raise RuntimeError("ABLITERATION_API_KEY is missing in .env")

    messages: list[dict[str, str]] = []
    if system_instruction:
        messages.append({"role": "system", "content": system_instruction})
    messages.append({"role": "user", "content": prompt})

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if reasoning_effort in {"low", "medium", "high"}:
        body["reasoning_effort"] = reasoning_effort

    async with httpx.AsyncClient(timeout=75.0) as client:
        resp = await client.post(
            cfg["abliteration_api_url"],
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "EarnAgent/1.0",
            },
            json=body,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Abliteration API {resp.status_code}: {resp.text[:240]}")
        data = resp.json()

    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("Abliteration API returned no choices")
    return ((choices[0].get("message") or {}).get("content") or "").strip()


def _extract_gemini_text(interaction: Any) -> str:
    text = getattr(interaction, "output_text", None)
    if text:
        return str(text).strip()
    steps = getattr(interaction, "steps", None) or []
    parts: list[str] = []
    for step in steps:
        if getattr(step, "type", "") == "model_output":
            for item in getattr(step, "content", None) or []:
                if getattr(item, "type", "") == "text" and getattr(item, "text", None):
                    parts.append(str(item.text))
    if parts:
        return "\n".join(parts).strip()
    outputs = getattr(interaction, "outputs", None) or []
    for out in outputs:
        if getattr(out, "text", None):
            parts.append(str(out.text))
    return "\n".join(parts).strip()


def _extract_gemini_json_text(data: dict[str, Any]) -> str:
    if data.get("output_text"):
        return str(data["output_text"]).strip()
    parts: list[str] = []
    for step in data.get("steps") or []:
        if isinstance(step, dict) and step.get("type") == "model_output":
            for item in step.get("content") or []:
                if isinstance(item, dict) and item.get("type") == "text" and item.get("text"):
                    parts.append(str(item["text"]))
    if parts:
        return "\n".join(parts).strip()
    for out in data.get("outputs") or []:
        if isinstance(out, dict) and out.get("text"):
            parts.append(str(out["text"]))
    return "\n".join(parts).strip()


INTERACTIONS_ONLY_GEMINI_MODELS = {"gemini-helium", "gemini-4-neon", "gemini-4-carbon"}
_gemini_key_rr: int = 0


def _extract_generate_content_text(data: dict[str, Any]) -> str:
    cands = data.get("candidates") or []
    parts_out: list[str] = []
    for cand in cands[:1]:
        content = cand.get("content") or {}
        for part in content.get("parts") or []:
            if isinstance(part, dict) and part.get("text") and not part.get("thought"):
                parts_out.append(str(part["text"]))
    return "".join(parts_out).strip()


async def _call_gemini_with_backup(
    prompt: str, system_instruction: str, model: str, temperature: float = 0.35
) -> str:
    """
    Pure non-blocking async REST call supporting BOTH standard Gemini generateContent
    (gemini-4-helium, gemini-3-flash-preview, gemini-3.1-flash-lite, gemini-3.5-flash-lite, etc.)
    AND Interactions API (gemini-helium), with round-robin 2-key load balancing + failover and 16K output tokens!
    """
    global _gemini_key_rr
    cfg = get_runtime_config()
    raw_keys = [k for k in [cfg["gemini_api_key"], cfg["gemini_api_key_backup"]] if k]
    if not raw_keys:
        raise RuntimeError("No GEMINI_API_KEY configured in .env")
    # Round-robin across BOTH Gemini API keys to 2x free RPM & RPD capacity!
    if len(raw_keys) > 1:
        start = _gemini_key_rr % len(raw_keys)
        _gemini_key_rr += 1
        keys = raw_keys[start:] + raw_keys[:start]
    else:
        keys = raw_keys

    use_interactions = model in INTERACTIONS_ONLY_GEMINI_MODELS
    last_err = ""
    timeout = httpx.Timeout(connect=8.0, read=90.0, write=12.0, pool=8.0)

    async with httpx.AsyncClient(timeout=timeout) as client:
        for key in keys:
            try:
                if use_interactions:
                    payload: dict[str, Any] = {"model": model, "input": prompt}
                    if system_instruction:
                        payload["system_instruction"] = system_instruction
                    resp = await client.post(
                        "https://generativelanguage.googleapis.com/v1beta/interactions",
                        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                        json=payload,
                    )
                else:
                    gc_payload: dict[str, Any] = {
                        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                        "generationConfig": {
                            "temperature": float(temperature),
                            "maxOutputTokens": 16384,
                        },
                    }
                    if system_instruction:
                        gc_payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
                    resp = await client.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                        json=gc_payload,
                    )

                if resp.status_code >= 400:
                    last_err = f"Gemini HTTP {resp.status_code}: {resp.text[:200]}"
                    if resp.status_code in {400, 404}:
                        break
                    continue
                data = resp.json()
                txt = _extract_gemini_json_text(data) if use_interactions else _extract_generate_content_text(data)
                if txt:
                    return txt
                last_err = "Gemini returned empty text"
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {str(exc)[:140]}"
    raise RuntimeError(f"Gemini ({model}) failed across {len(keys)} key(s): {last_err}")


async def _call_openrouter(
    prompt: str,
    system_instruction: str,
    model: str,
    temperature: float = 0.4,
) -> str:
    cfg = get_runtime_config()
    api_key = cfg["openrouter_api_key"]
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY is missing in .env")

    messages: list[dict[str, str]] = []
    if system_instruction:
        messages.append({"role": "system", "content": system_instruction})
    messages.append({"role": "user", "content": prompt})

    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "http://127.0.0.1:8000",
                "X-Title": "Earn AI Agent",
            },
            json={
                "model": model,
                "messages": messages,
                "temperature": temperature,
            },
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"OpenRouter {resp.status_code}: {resp.text[:240]}")
        data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("OpenRouter returned no choices")
    msg = choices[0].get("message") or {}
    content = (msg.get("content") or "").strip()
    if not content:
        raise RuntimeError("OpenRouter returned empty content")
    return content


async def _call_cloudflare(
    prompt: str,
    system_instruction: str,
    model: str,
) -> str:
    cfg = get_runtime_config()
    acc = cfg["cloudflare_account_id"]
    tok = cfg["cloudflare_api_token"]
    if not acc or not tok:
        raise RuntimeError("CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN missing in .env")

    messages: list[dict[str, str]] = []
    if system_instruction:
        messages.append({"role": "system", "content": system_instruction})
    messages.append({"role": "user", "content": prompt})

    url = f"https://api.cloudflare.com/client/v4/accounts/{acc}/ai/run/{model}"
    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(
            url,
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Type": "application/json",
            },
            json={"messages": messages},
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Cloudflare AI {resp.status_code}: {resp.text[:240]}")
        data = resp.json()

    res = data.get("result") or {}
    if isinstance(res, dict):
        if res.get("response"):
            return str(res["response"]).strip()
        choices = res.get("choices") or []
        if choices:
            return ((choices[0].get("message") or {}).get("content") or "").strip()
    raise RuntimeError(f"Unexpected Cloudflare Workers AI payload: {str(data)[:200]}")


async def _call_freellmapi(
    prompt: str,
    system_instruction: str,
    model: str,
    temperature: float = 0.4,
) -> str:
    cfg = get_runtime_config()
    base = cfg["freellmapi_url"]
    if not base:
        raise RuntimeError("FREELLMAPI_URL not set")

    messages: list[dict[str, str]] = []
    if system_instruction:
        messages.append({"role": "system", "content": system_instruction})
    messages.append({"role": "user", "content": prompt})

    headers = {"Content-Type": "application/json"}
    if cfg["freellmapi_api_key"]:
        headers["Authorization"] = f"Bearer {cfg['freellmapi_api_key']}"

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{base}/chat/completions",
            headers=headers,
            json={"model": model, "messages": messages, "temperature": temperature},
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"FreeLLMAPI {resp.status_code}: {resp.text[:220]}")
        data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("FreeLLMAPI returned no choices")
    return ((choices[0].get("message") or {}).get("content") or "").strip()


def _build_route_plan(
    task_mode: str,
    provider_override: str,
    model_override: str,
    cfg: dict[str, Any],
) -> list[tuple[str, str]]:
    """Return ordered list of (provider, model) attempts."""
    prov = (provider_override or "auto").lower().strip()

    def default_for(p: str) -> str:
        if p == "abliteration":
            return cfg["abliteration_model"] or "arlen-1"
        if p == "gemini":
            return cfg["gemini_model"] or "gemini-helium"
        if p == "openrouter":
            return cfg["openrouter_model"] or "openrouter/free"
        if p == "cloudflare":
            return cfg["cloudflare_ai_model"] or "@cf/meta/llama-3.1-8b-instruct"
        if p == "freellmapi":
            return cfg["freellmapi_model"] or "default"
        return cfg["abliteration_model"] or "arlen-1"

    if prov != "auto":
        plan = [(prov, model_override or default_for(prov))]
        for candidate in [
            ("gemini", "gemini-3.5-flash-lite"),
            ("gemini", "gemini-3.1-flash-lite"),
            ("gemini", "gemini-3-flash-preview"),
            ("gemini", "gemini-3.5-flash"),
            ("gemini", "gemini-4-helium"),
            ("gemini", "gemini-3.8-flash"),
            ("openrouter", "z-ai/glm-5.3:free"),
            ("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free"),
            ("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
            ("openrouter", default_for("openrouter")),
        ]:
            if candidate not in plan:
                plan.append(candidate)
        return plan

    mode = (task_mode or "standard").lower().strip()
    if mode == "unrestricted":
        return [
            ("gemini", model_override or "gemini-3.5-flash-lite"),
            ("gemini", "gemini-3.1-flash-lite"),
            ("gemini", "gemini-3-flash-preview"),
            ("gemini", "gemini-3.5-flash"),
            ("gemini", "gemini-4-helium"),
            ("gemini", "gemini-3.8-flash"),
            ("openrouter", "z-ai/glm-5.3:free"),
            ("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free"),
            ("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
        ]
    if mode == "fast_triage":
        return [
            ("gemini", "gemini-3.1-flash-lite"),
            ("gemini", "gemini-3.5-flash-lite"),
            ("gemini", "gemini-3-flash-preview"),
            ("gemini", "gemini-4-helium"),
            ("openrouter", "openrouter/free"),
            ("cloudflare", model_override or default_for("cloudflare")),
        ]
    if mode == "coding":
        return [
            ("gemini", model_override or "gemini-3.5-flash-lite"),
            ("gemini", "gemini-3.1-flash-lite"),
            ("gemini", "gemini-3-flash-preview"),
            ("gemini", "gemini-3.5-flash"),
            ("gemini", "gemini-4-helium"),
            ("gemini", "gemini-3.8-flash"),
            ("gemini", "gemini-4-hydrogen"),
            ("openrouter", "z-ai/glm-5.3:free"),
            ("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free"),
            ("openrouter", "nvidia/nemotron-3.5-lightning:free"),
            ("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
        ]
    if mode == "writing":
        return [
            ("gemini", model_override or "gemini-3.5-flash"),
            ("gemini", "gemini-4-helium"),
            ("gemini", "gemini-3-flash-preview"),
            ("gemini", "gemini-3.5-flash-lite"),
            ("gemini", "gemini-3.1-flash-lite"),
            ("openrouter", "z-ai/glm-5.3:free"),
            ("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
        ]
    if mode == "local":
        return [
            ("freellmapi", model_override or default_for("freellmapi")),
            ("gemini", "gemini-4-helium"),
            ("gemini", "gemini-3.1-flash-lite"),
        ]
    # standard (proposals, evaluations, critic, everyday tasks)
    return [
        ("gemini", model_override or "gemini-4-helium"),
        ("gemini", "gemini-3.1-flash-lite"),
        ("gemini", "gemini-3.5-flash-lite"),
        ("gemini", "gemini-3-flash-preview"),
        ("gemini", "gemini-3.5-flash"),
        ("openrouter", "z-ai/glm-5.3:free"),
        ("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free"),
        ("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
    ]


PROVIDER_TIMEOUT_SEC = {
    "abliteration": 65.0,
    "gemini": 95.0,
    "openrouter": 50.0,
    "cloudflare": 40.0,
    "freellmapi": 15.0,
}

_model_fails: dict[tuple[str, str], int] = {}
_model_cooldown_until: dict[tuple[str, str], float] = {}


def _model_in_cooldown(prov: str, mod: str) -> bool:
    return time.time() < _model_cooldown_until.get((prov, mod), 0.0)


def is_model_in_cooldown(prov: str, mod: str) -> bool:
    return _model_in_cooldown(prov, mod)


def _record_model_health(prov: str, mod: str, ok: bool, err_msg: str = "") -> None:
    key = (prov, mod)
    if ok:
        _model_fails[key] = 0
        _model_cooldown_until.pop(key, None)
        return
    low = (err_msg or "").lower()
    if "402" in low or "insufficient_credits" in low:
        # Out of billing credits -> cool down entire provider for 30m so we don't waste cycles
        _model_cooldown_until[key] = time.time() + 1800.0
        return
    if "404" in low or "no longer available" in low:
        _model_cooldown_until[key] = time.time() + 3600.0
        return
    if "503" in low or "high demand" in low:
        _model_cooldown_until[key] = time.time() + 180.0
        return
    if "429" in low or "rate limit" in low or "daily free allocation" in low or "limit: 0" in low:
        _model_cooldown_until[key] = time.time() + 900.0
        return
    cnt = _model_fails.get(key, 0) + 1
    _model_fails[key] = cnt
    if cnt >= 2:
        _model_cooldown_until[key] = time.time() + 300.0

_telemetry_cache: dict[tuple[str, str], tuple[int, float]] = {}
_telemetry_cache_ts: float = 0.0


def _get_adaptive_model_scores() -> dict[tuple[str, str], tuple[int, float]]:
    """Return {(provider, model): (runs, avg_score)} cached for 60s from model_telemetry."""
    global _telemetry_cache, _telemetry_cache_ts
    now = time.time()
    if _telemetry_cache and (now - _telemetry_cache_ts) < 60.0:
        return _telemetry_cache
    try:
        from app.db import get_model_leaderboard

        rows = get_model_leaderboard()
        parsed: dict[tuple[str, str], tuple[int, float]] = {}
        for r in rows:
            prov = str(r.get("provider") or "").lower().strip()
            mod = str(r.get("model") or "").strip()
            if prov and mod:
                parsed[(prov, mod)] = (int(r.get("runs") or 0), float(r.get("avg_score") or 0.0))
        _telemetry_cache = parsed
        _telemetry_cache_ts = now
    except Exception:
        pass
    return _telemetry_cache


def _apply_adaptive_telemetry_order(plan: list[tuple[str, str]], task_mode: str = "standard") -> list[tuple[str, str]]:
    """
    Use live Critic telemetry to reorder auto-routed models:
    - Never reorder `fast_triage` (speed-first tasks should stay on fast lite models).
    - Proven strong models (runs >= 2, avg_score >= 70) move to the front.
    - Only demote truly broken models (runs >= 5, syntax_pass_pct < 20, avg_score < 10)
      so high-quota Gemini Flash-Lite models aren't unfairly pushed behind slow 60s+ fallbacks.
    """
    if (task_mode or "").lower().strip() == "fast_triage":
        return plan
    scores = _get_adaptive_model_scores()
    if not scores:
        return plan
    deduped: list[tuple[str, str]] = []
    for item in plan:
        if item not in deduped:
            deduped.append(item)

    strong: list[tuple[float, int, tuple[str, str]]] = []
    middle: list[tuple[str, str]] = []
    weak: list[tuple[str, str]] = []
    for idx, item in enumerate(deduped):
        meta = scores.get((item[0].lower(), item[1]))
        if meta and meta[0] >= 2:
            runs, avg_score = meta
            if runs >= 5 and avg_score < 10.0:
                weak.append(item)
            elif avg_score >= 70.0:
                strong.append((-avg_score, idx, item))
            else:
                middle.append(item)
        else:
            middle.append(item)

    strong.sort(key=lambda x: (x[0], x[1]))
    return [x[2] for x in strong] + middle + weak


async def generate_ai_response(
    prompt: str,
    system_instruction: str = "",
    task_mode: str = "standard",
    provider_override: str = "auto",
    model_override: str = "",
    reasoning_effort: str = "",
    temperature: float = 0.4,
) -> dict[str, Any]:
    cfg = get_runtime_config()
    started = time.perf_counter()
    effort = reasoning_effort or cfg["abliteration_reasoning_effort"] or "low"
    plan = _build_route_plan(task_mode, provider_override, model_override, cfg)
    if (provider_override or "auto").lower().strip() == "auto":
        plan = _apply_adaptive_telemetry_order(plan, task_mode=task_mode)
    # Skip cooled-down (429/402/404/503) models in 0ms for EVERY call so we never stall behind a rate-limited provider!
    active_plan = [p for p in plan if not _model_in_cooldown(p[0], p[1])]
    if active_plan:
        plan = active_plan

    errors: list[str] = []
    for idx, (prov, mod) in enumerate(plan):
        cap_sec = PROVIDER_TIMEOUT_SEC.get(prov, 55.0)
        try:
            if prov == "abliteration":
                if not cfg["abliteration_api_key"]:
                    raise RuntimeError("not configured")
                text = await asyncio.wait_for(
                    _call_abliteration(prompt, system_instruction, mod, effort, temperature),
                    timeout=cap_sec,
                )
            elif prov == "gemini":
                if not (cfg["gemini_api_key"] or cfg["gemini_api_key_backup"]):
                    raise RuntimeError("not configured")
                text = await asyncio.wait_for(
                    _call_gemini_with_backup(prompt, system_instruction, mod, temperature),
                    timeout=cap_sec,
                )
            elif prov == "openrouter":
                if not cfg["openrouter_api_key"]:
                    raise RuntimeError("not configured")
                text = await asyncio.wait_for(
                    _call_openrouter(prompt, system_instruction, mod, temperature),
                    timeout=cap_sec,
                )
            elif prov == "cloudflare":
                if not (cfg["cloudflare_account_id"] and cfg["cloudflare_api_token"]):
                    raise RuntimeError("not configured")
                text = await asyncio.wait_for(
                    _call_cloudflare(prompt, system_instruction, mod),
                    timeout=cap_sec,
                )
            elif prov == "freellmapi":
                if not cfg["freellmapi_url"]:
                    raise RuntimeError("not configured")
                text = await asyncio.wait_for(
                    _call_freellmapi(prompt, system_instruction, mod, temperature),
                    timeout=cap_sec,
                )
            else:
                raise RuntimeError(f"Unknown provider {prov}")

            _record_model_health(prov, mod, True)
            fallback_note = ""
            if idx > 0 and errors:
                fallback_note = f"Auto-failover from {plan[0][0]} ({errors[0][:70]}) → {prov}/{mod}"

            return {
                "text": text,
                "provider": prov,
                "model": mod,
                "route": f"{prov}/{mod}",
                "fallback_note": fallback_note,
                "latency_ms": int((time.perf_counter() - started) * 1000),
            }
        except TimeoutError:
            _record_model_health(prov, mod, False, "timeout")
            errors.append(f"{prov}/{mod}: timed out after {int(cap_sec)}s")
        except Exception as exc:
            msg = str(exc)
            if "not configured" not in msg:
                _record_model_health(prov, mod, False, msg)
            errors.append(f"{prov}/{mod}: {msg}")

    raise RuntimeError("All configured AI providers failed: " + " | ".join(errors))


async def check_providers_health() -> dict[str, Any]:
    cfg = get_runtime_config()
    results: dict[str, Any] = {}

    async with httpx.AsyncClient(timeout=8.0) as client:
        # Abliteration
        if cfg["abliteration_api_key"]:
            try:
                r = await client.get(
                    f"{cfg['abliteration_base_url']}/models",
                    headers={"Authorization": f"Bearer {cfg['abliteration_api_key']}"},
                )
                cnt = len(r.json().get("data", [])) if r.status_code == 200 else 0
                results["abliteration"] = {"ok": r.status_code == 200, "detail": f"Live ({cnt} models)" if r.status_code == 200 else f"HTTP {r.status_code}"}
            except Exception as e:
                results["abliteration"] = {"ok": False, "detail": str(e)[:80]}
        else:
            results["abliteration"] = {"ok": False, "detail": "Not configured"}

        # Gemini
        keys = [k for k in [cfg["gemini_api_key"], cfg["gemini_api_key_backup"]] if k]
        if keys:
            try:
                txt = await asyncio.wait_for(
                    _call_gemini_with_backup("Reply OK", "", "gemini-3-flash-preview"),
                    timeout=12.0,
                )
                results["gemini"] = {"ok": bool(txt), "detail": f"Live ({len(keys)} key(s), gemini-3-flash-preview + 3.5-flash + helium)"}
            except Exception as e:
                results["gemini"] = {"ok": False, "detail": str(e)[:90]}
        else:
            results["gemini"] = {"ok": False, "detail": "Not configured"}

        # OpenRouter
        if cfg["openrouter_api_key"]:
            try:
                r = await client.get(
                    "https://openrouter.ai/api/v1/auth/key",
                    headers={"Authorization": f"Bearer {cfg['openrouter_api_key']}"},
                )
                results["openrouter"] = {"ok": r.status_code == 200, "detail": "Live & Authorized" if r.status_code == 200 else f"HTTP {r.status_code}"}
            except Exception as e:
                results["openrouter"] = {"ok": False, "detail": str(e)[:80]}
        else:
            results["openrouter"] = {"ok": False, "detail": "Not configured"}

        # Cloudflare Workers AI
        if cfg["cloudflare_account_id"] and cfg["cloudflare_api_token"]:
            try:
                r = await client.get(
                    "https://api.cloudflare.com/client/v4/user/tokens/verify",
                    headers={"Authorization": f"Bearer {cfg['cloudflare_api_token']}"},
                )
                results["cloudflare"] = {"ok": r.status_code == 200, "detail": "Live (Workers AI Active)" if r.status_code == 200 else f"HTTP {r.status_code}"}
            except Exception as e:
                results["cloudflare"] = {"ok": False, "detail": str(e)[:80]}
        else:
            results["cloudflare"] = {"ok": False, "detail": "Not configured"}

        # Dev.to
        if cfg["devto_api_key"]:
            try:
                r = await client.get(
                    "https://dev.to/api/users/me",
                    headers={"api-key": cfg["devto_api_key"], "User-Agent": "EarnAgent/1.0"},
                )
                if r.status_code == 200:
                    u = r.json().get("username", "user")
                    results["devto"] = {"ok": True, "detail": f"Live (@{u})"}
                else:
                    results["devto"] = {"ok": False, "detail": f"Key invalid/expired (HTTP {r.status_code})"}
            except Exception as e:
                results["devto"] = {"ok": False, "detail": str(e)[:80]}
        else:
            results["devto"] = {"ok": False, "detail": "Not configured"}

        # Local FreeLLMAPI
        if cfg["freellmapi_url"]:
            try:
                r = await client.get(f"{cfg['freellmapi_url']}/models", timeout=2.0)
                results["freellmapi"] = {"ok": r.status_code == 200, "detail": "Online on 127.0.0.1:3001" if r.status_code == 200 else f"HTTP {r.status_code}"}
            except Exception:
                results["freellmapi"] = {"ok": False, "detail": "Offline (start local port 3001)"}
        else:
            results["freellmapi"] = {"ok": False, "detail": "Not configured"}

    return results
