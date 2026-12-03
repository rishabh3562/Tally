"""Multi-provider LLM client: per-user access control + OpenRouter key/model rotation.

Every call is made ON BEHALF OF a user (``user_id`` is required — there is no
default, so a forgotten call site fails loudly in tests instead of silently
spending the owner's keys). Access is decided by ``app.core.rbac``:

  * owner  → OWNER key pool (OPENROUTER_API_KEY[S]; Gemini keys too), uncapped.
  * pro / admin → PRO key pool (PRO_OPENROUTER_API_KEYS), capped per day.
  * free   → no AI. ``is_available(user_id)`` is False, so every feature takes
             its existing deterministic fallback; ``complete`` raises
             ``AIAccessDenied`` (a subclass of ``LLMUnavailable``).

OpenRouter rotation (free models rate-limit constantly — our probe saw 3 of 6
upstream-429 at once):
  * Models are tried in the configured order (OPENROUTER_MODELS, owner can
    reorder at runtime). A model that 429s upstream, 404s, 5xx's, times out or
    returns empty content is cooled down and the next model is tried.
  * An ACCOUNT-level failure (401/402/403, or OpenRouter's own "Rate limit
    exceeded" — the per-key free quota) cools the KEY, and the next key is tried.
  * At most ``_MAX_ATTEMPTS`` HTTP calls per completion — a bad minute must not
    burn the 50/day free quota.

Callers keep using ``complete`` / ``complete_json`` / ``acomplete`` / ``acomplete_json``.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional

import requests

from app.core import rbac
from app.core.config import get_settings

logger = logging.getLogger("tally.llm")

# How long (seconds) to rest a Gemini key after it reports a quota/rate error.
_KEY_COOLDOWN_SECONDS = 60
_HTTP_TIMEOUT = 30
_MAX_ATTEMPTS = 4

# Cooldowns for the OpenRouter rotation (seconds).
_MODEL_RATE_LIMITED = 60      # upstream provider busy
_MODEL_FLAKY = 30             # 5xx / timeout / empty content
_MODEL_GONE = 3600            # 404 / "no endpoints" — slug retired
_KEY_RATE_LIMITED = 60        # account per-minute limit
_KEY_DAILY_EXHAUSTED = 3600   # account per-day free quota — re-check hourly
_KEY_BROKEN = 3600            # 401 / 402 / 403


class LLMUnavailable(Exception):
    """Raised when no provider could satisfy the request."""


class AIAccessDenied(LLMUnavailable):
    """The user isn't entitled to AI right now (plan, missing pool, daily cap)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# --------------------------------------------------------------------------- #
# Access decision
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Access:
    allowed: bool
    reason: str            # "ok" | "not_entitled" | "no_provider" | "daily_limit"
    role: str
    pool: Optional[str]    # "owner" | "pro" | None
    used_today: int = 0
    daily_limit: Optional[int] = None  # None = unlimited


_usage: dict[tuple[str, str], int] = {}
_usage_lock = threading.Lock()


def _today() -> str:
    return date.today().isoformat()


def usage_today(user_id: str) -> int:
    with _usage_lock:
        return _usage.get((str(user_id).lower(), _today()), 0)


def _count_call(user_id: str) -> None:
    key = (str(user_id).lower(), _today())
    with _usage_lock:
        # Drop other days' counters so the dict never grows unbounded.
        for k in [k for k in _usage if k[1] != key[1]]:
            del _usage[k]
        _usage[key] = _usage.get(key, 0) + 1


def access(user_id: Optional[str]) -> Access:
    """Can ``user_id`` use AI right now, and on which key pool."""
    principal = rbac.resolve(user_id)
    if not principal.can(rbac.AI_USE):
        return Access(False, "not_entitled", principal.role, None)

    settings = get_settings()
    if principal.can(rbac.AI_OWNER_KEYS):
        has_provider = bool(settings.owner_openrouter_keys) or bool(settings.gemini_keys_list)
        if not has_provider:
            return Access(False, "no_provider", principal.role, "owner")
        return Access(True, "ok", principal.role, "owner", usage_today(principal.user_id), None)

    limit = max(0, int(settings.llm_pro_daily_limit))
    used = usage_today(principal.user_id)
    if not settings.pro_openrouter_keys:
        return Access(False, "no_provider", principal.role, "pro", used, limit)
    if not principal.can(rbac.AI_UNLIMITED) and used >= limit:
        return Access(False, "daily_limit", principal.role, "pro", used, limit)
    return Access(True, "ok", principal.role, "pro", used, limit)


def is_available(user_id: Optional[str]) -> bool:
    """True if this user may use AI now and a provider is configured for them."""
    return access(user_id).allowed


# --------------------------------------------------------------------------- #
# Gemini (owner pool only)
# --------------------------------------------------------------------------- #
class _GeminiKeyPool:
    """Thread-safe round-robin over Gemini keys with per-key cooldowns."""

    def __init__(self, keys: list[str]):
        self._keys = keys
        self._cooldown_until: dict[str, float] = {}
        self._cycle = itertools.cycle(keys) if keys else None
        self._lock = threading.Lock()

    def has_keys(self) -> bool:
        return bool(self._keys)

    def next_available(self) -> Optional[str]:
        """Return a key that isn't cooling down, or None if all are resting."""
        if not self._keys:
            return None
        now = time.monotonic()
        with self._lock:
            for _ in range(len(self._keys)):
                key = next(self._cycle)
                if self._cooldown_until.get(key, 0) <= now:
                    return key
        return None

    def penalize(self, key: str) -> None:
        with self._lock:
            self._cooldown_until[key] = time.monotonic() + _KEY_COOLDOWN_SECONDS
        logger.warning("[llm] gemini key rate-limited; cooling down for %ss", _KEY_COOLDOWN_SECONDS)


# Built lazily so tests / imports don't require settings at import time.
_pool: Optional[_GeminiKeyPool] = None
_pool_lock = threading.Lock()


def _get_pool() -> _GeminiKeyPool:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = _GeminiKeyPool(get_settings().gemini_keys_list)
    return _pool


class _RateLimited(Exception):
    """Internal signal that a Gemini key hit its quota."""


def _call_gemini(key: str, prompt: str, max_tokens: int, temperature: float) -> str:
    settings = get_settings()
    url = f"{settings.gemini_api_url}/models/{settings.gemini_model}:generateContent"
    resp = requests.post(
        url,
        params={"key": key},
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "maxOutputTokens": max_tokens,
                "temperature": temperature,
            },
        },
        timeout=_HTTP_TIMEOUT,
    )
    if resp.status_code == 429 or (resp.status_code == 403 and "quota" in resp.text.lower()):
        raise _RateLimited()
    resp.raise_for_status()
    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        raise ValueError(f"gemini returned no candidates: {str(data)[:200]}")
    parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(p.get("text", "") for p in parts).strip()
    if not text:
        raise ValueError("gemini returned empty text")
    return text


def _gemini(prompt: str, max_tokens: int, temperature: float) -> str:
    pool = _get_pool()
    if not pool.has_keys():
        raise LLMUnavailable("no gemini keys configured")
    while True:
        key = pool.next_available()
        if key is None:
            raise LLMUnavailable("all gemini keys cooling down")
        try:
            return _call_gemini(key, prompt, max_tokens, temperature)
        except _RateLimited:
            pool.penalize(key)
            continue
        except Exception as e:
            raise LLMUnavailable(f"gemini failed: {e}") from e


# --------------------------------------------------------------------------- #
# OpenRouter rotation
# --------------------------------------------------------------------------- #
class _Cooldowns:
    """Per-name cooldowns plus simple health stats (thread-safe)."""

    def __init__(self) -> None:
        self._until: dict[str, float] = {}
        self._reason: dict[str, str] = {}
        self._stats: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def ready(self, names: list[str]) -> list[str]:
        now = time.monotonic()
        with self._lock:
            return [n for n in names if self._until.get(n, 0) <= now]

    def cool(self, name: str, seconds: float, reason: str) -> None:
        with self._lock:
            self._until[name] = time.monotonic() + seconds
            self._reason[name] = reason
            s = self._stats.setdefault(name, {"ok": 0, "failed": 0, "avg_ms": None, "last_error": None})
            s["failed"] += 1
            s["last_error"] = reason

    def ok(self, name: str, ms: float) -> None:
        with self._lock:
            self._until.pop(name, None)
            self._reason.pop(name, None)
            s = self._stats.setdefault(name, {"ok": 0, "failed": 0, "avg_ms": None, "last_error": None})
            s["ok"] += 1
            s["avg_ms"] = round(ms if s["avg_ms"] is None else 0.8 * s["avg_ms"] + 0.2 * ms)

    def snapshot(self, name: str) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            left = max(0.0, self._until.get(name, 0) - now)
            s = dict(self._stats.get(name, {"ok": 0, "failed": 0, "avg_ms": None, "last_error": None}))
            s["cooling_down_s"] = round(left)
            s["cooldown_reason"] = self._reason.get(name) if left else None
            return s

    def reset(self) -> None:
        with self._lock:
            self._until.clear()
            self._reason.clear()
            self._stats.clear()


_model_health = _Cooldowns()
_key_health = _Cooldowns()
_model_order_override: Optional[list[str]] = None
_order_lock = threading.Lock()


def model_order() -> list[str]:
    with _order_lock:
        if _model_order_override:
            return list(_model_order_override)
    # Config is filtered too: a paid slug in OPENROUTER_MODELS is ignored, not billed.
    return [m for m in get_settings().openrouter_models_list if is_free_model(m)]


def is_free_model(model: str) -> bool:
    """Only zero-cost slugs may enter the rotation — the keys carry real credit."""
    return model.endswith(":free") or model == "openrouter/free"


def set_model_order(models: Optional[list[str]]) -> list[str]:
    """Owner override of the rotation order (in-memory; None/[] = back to env).

    Raises ValueError if any model isn't a free slug.
    """
    global _model_order_override
    cleaned: list[str] = []
    for m in models or []:
        m = str(m).strip()
        if m and m not in cleaned:
            cleaned.append(m)
    paid = [m for m in cleaned if not is_free_model(m)]
    if paid:
        raise ValueError(f"only free models may be used: {', '.join(paid)}")
    with _order_lock:
        _model_order_override = cleaned or None
    return model_order()


def _mask(key: str) -> str:
    return f"{key[:9]}…{key[-3:]}" if len(key) > 14 else "…"


class _ModelFailed(Exception):
    def __init__(self, seconds: float, reason: str):
        super().__init__(reason)
        self.seconds, self.reason = seconds, reason


class _KeyFailed(Exception):
    def __init__(self, seconds: float, reason: str):
        super().__init__(reason)
        self.seconds, self.reason = seconds, reason


def _error_of(resp: requests.Response) -> tuple[str, str]:
    """(message, raw) from an OpenRouter error body, lower-cased."""
    try:
        err = (resp.json() or {}).get("error") or {}
    except ValueError:
        return resp.text[:300].lower(), ""
    meta = err.get("metadata") or {}
    return str(err.get("message", "")).lower(), str(meta.get("raw", "")).lower()


def _call_openrouter(key: str, model: str, prompt: str, max_tokens: int, temperature: float) -> str:
    settings = get_settings()
    try:
        resp = requests.post(
            f"{settings.openrouter_api_url}/chat/completions",
            headers={
                "Authorization": f"Bearer {key}",
                "X-Title": "Tally Personal Finance OS",
            },
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens,
                "temperature": temperature,
            },
            timeout=_HTTP_TIMEOUT,
        )
    except requests.RequestException as e:
        raise _ModelFailed(_MODEL_FLAKY, f"network: {type(e).__name__}") from e

    code = resp.status_code
    if code == 200:
        try:
            data = resp.json()
        except ValueError:
            raise _ModelFailed(_MODEL_FLAKY, "non-json 200")
        if data.get("error"):
            raise _ModelFailed(_MODEL_FLAKY, f"error in 200: {str(data['error'])[:120]}")
        choices = data.get("choices") or []
        content = ((choices[0].get("message") or {}).get("content") if choices else None) or ""
        content = content.strip()
        if not content:
            raise _ModelFailed(_MODEL_FLAKY, "empty content")
        return content

    message, raw = _error_of(resp)
    if code in (401, 402, 403):
        raise _KeyFailed(_KEY_BROKEN, f"http {code}: {message[:80]}")
    if code == 429:
        # Upstream (one model's provider is busy) vs. OUR account's quota.
        if "upstream" in message or "upstream" in raw or raw:
            raise _ModelFailed(_MODEL_RATE_LIMITED, "rate-limited upstream")
        if "per-day" in message or "per day" in message or "daily" in message:
            raise _KeyFailed(_KEY_DAILY_EXHAUSTED, "free daily quota used up")
        raise _KeyFailed(_KEY_RATE_LIMITED, "account rate limit")
    if code == 404 or "no endpoints" in message:
        raise _ModelFailed(_MODEL_GONE, f"model unavailable (http {code})")
    raise _ModelFailed(_MODEL_FLAKY, f"http {code}: {message[:80]}")


def _openrouter(keys: list[str], prompt: str, max_tokens: int, temperature: float) -> str:
    if not keys:
        raise LLMUnavailable("no openrouter keys for this pool")
    attempts = 0
    last = "no model available (all cooling down)"
    for key in _key_health.ready(keys):
        for model in _model_health.ready(model_order()):
            if attempts >= _MAX_ATTEMPTS:
                raise LLMUnavailable(f"gave up after {attempts} attempts: {last}")
            attempts += 1
            started = time.monotonic()
            try:
                text = _call_openrouter(key, model, prompt, max_tokens, temperature)
            except _ModelFailed as e:
                _model_health.cool(model, e.seconds, e.reason)
                last = f"{model}: {e.reason}"
                logger.warning("[llm] %s failed (%s); rotating model", model, e.reason)
                continue
            except _KeyFailed as e:
                _key_health.cool(key, e.seconds, e.reason)
                last = f"key {_mask(key)}: {e.reason}"
                logger.warning("[llm] key %s failed (%s); rotating key", _mask(key), e.reason)
                break  # next key, models start over
            _model_health.ok(model, (time.monotonic() - started) * 1000)
            _key_health.ok(key, 0)
            return text
        else:
            # Every model failed or is cooling for this key. Those are
            # model-side problems another key won't fix — stop here.
            break
    raise LLMUnavailable(f"openrouter unavailable: {last}")


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
def complete(prompt: str, max_tokens: int = 512, temperature: float = 0.0, *, user_id: str) -> str:
    """Get a completion on behalf of ``user_id``.

    Raises:
        AIAccessDenied: the user isn't entitled right now (plan / pool / cap).
        LLMUnavailable: entitled, but no provider produced a result.
    """
    acc = access(user_id)
    if not acc.allowed:
        raise AIAccessDenied(acc.reason)
    if acc.daily_limit is not None:
        _count_call(user_id)

    settings = get_settings()
    errors: list[str] = []
    for provider in settings.llm_provider_order_list:
        try:
            if provider == "openrouter":
                keys = settings.owner_openrouter_keys if acc.pool == "owner" else settings.pro_openrouter_keys
                return _openrouter(keys, prompt, max_tokens, temperature)
            if provider == "gemini" and acc.pool == "owner":
                return _gemini(prompt, max_tokens, temperature)
        except LLMUnavailable as e:
            errors.append(str(e))
            continue
    raise LLMUnavailable("all providers failed: " + "; ".join(errors or ["none configured"]))


def complete_json(prompt: str, max_tokens: int = 1024, temperature: float = 0.0, *, user_id: str) -> Any:
    """Like ``complete`` but parses the model output as JSON.

    Tolerates ```json fenced blocks. Raises ``LLMUnavailable`` on unparseable
    output so callers can degrade gracefully.
    """
    raw = complete(prompt, max_tokens=max_tokens, temperature=temperature, user_id=user_id)
    text = raw.strip()
    if text.startswith("```"):
        # Strip a leading ```json / ``` fence and the trailing ```.
        text = text.split("\n", 1)[-1] if "\n" in text else text
        if text.endswith("```"):
            text = text[: -3]
        text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Last resort: grab the outermost JSON object/array.
        for open_c, close_c in (("{", "}"), ("[", "]")):
            start, end = text.find(open_c), text.rfind(close_c)
            if start != -1 and end > start:
                try:
                    return json.loads(text[start : end + 1])
                except json.JSONDecodeError:
                    continue
        raise LLMUnavailable(f"could not parse JSON from model output: {raw[:200]}")


async def acomplete(prompt: str, max_tokens: int = 512, temperature: float = 0.0, *, user_id: str) -> str:
    """Async wrapper (runs the blocking HTTP call in a thread)."""
    return await asyncio.to_thread(
        lambda: complete(prompt, max_tokens, temperature, user_id=user_id)
    )


async def acomplete_json(prompt: str, max_tokens: int = 1024, temperature: float = 0.0, *, user_id: str) -> Any:
    """Async wrapper for ``complete_json``."""
    return await asyncio.to_thread(
        lambda: complete_json(prompt, max_tokens, temperature, user_id=user_id)
    )


# --------------------------------------------------------------------------- #
# Owner observability (used by /api/access/ai/*)
# --------------------------------------------------------------------------- #
def rotation_status() -> dict[str, Any]:
    settings = get_settings()
    return {
        "provider_order": settings.llm_provider_order_list,
        "models": [{"id": m, **_model_health.snapshot(m)} for m in model_order()],
        "order_overridden": _model_order_override is not None,
        "owner_keys": [{"key": _mask(k), **_key_health.snapshot(k)} for k in settings.owner_openrouter_keys],
        "pro_keys": [{"key": _mask(k), **_key_health.snapshot(k)} for k in settings.pro_openrouter_keys],
        "gemini_keys": len(settings.gemini_keys_list),
    }


def list_free_models() -> list[dict[str, Any]]:
    """Live list of OpenRouter models priced at zero (no auth needed)."""
    settings = get_settings()
    resp = requests.get(f"{settings.openrouter_api_url}/models", timeout=_HTTP_TIMEOUT)
    resp.raise_for_status()
    out = []
    for m in resp.json().get("data") or []:
        pricing = m.get("pricing") or {}
        try:
            free = float(pricing.get("prompt", 1)) == 0 and float(pricing.get("completion", 1)) == 0
        except (TypeError, ValueError):
            free = False
        if not (free and is_free_model(str(m.get("id", "")))):
            continue
        params = m.get("supported_parameters") or []
        out.append({
            "id": m.get("id"),
            "name": m.get("name"),
            "context_length": m.get("context_length"),
            "json_mode": "response_format" in params,
            "tools": "tools" in params,
        })
    out.sort(key=lambda x: -(x.get("context_length") or 0))
    return out


def owner_key_usage() -> list[dict[str, Any]]:
    """Per owner key: OpenRouter's own view of its limits / free daily counter."""
    settings = get_settings()
    out = []
    for k in settings.owner_openrouter_keys:
        try:
            r = requests.get(
                f"{settings.openrouter_api_url}/key",
                headers={"Authorization": f"Bearer {k}"},
                timeout=_HTTP_TIMEOUT,
            )
            r.raise_for_status()
            d = r.json().get("data") or {}
            out.append({
                "key": _mask(k),
                "is_free_tier": d.get("is_free_tier"),
                "usage": d.get("usage"),
                "limit": d.get("limit"),
                "limit_remaining": d.get("limit_remaining"),
                "free_model_daily_requests": d.get("free_model_daily_requests"),
            })
        except Exception as e:
            out.append({"key": _mask(k), "error": type(e).__name__})
    return out
