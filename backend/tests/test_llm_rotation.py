"""OpenRouter key + model rotation. No network: requests.post is faked.

Free models rate-limit constantly (a live probe saw 3 of 6 upstream-429 at
once), so the client must hop models on model-side failures, hop keys on
account-side failures, and stop early instead of burning the daily quota.
"""

import pytest

from app.core.config import get_settings
from app.services import llm_client as lc


class _Resp:
    def __init__(self, code, body):
        self.status_code = code
        self._body = body
        self.text = str(body)

    def json(self):
        return self._body


def _ok(text):
    return _Resp(200, {"choices": [{"message": {"content": text}}]})


def _upstream429(model):
    return _Resp(429, {"error": {"code": 429, "message": "Provider returned error",
                                 "metadata": {"raw": f"{model} is temporarily rate-limited upstream."}}})


ACCOUNT_429 = _Resp(429, {"error": {"code": 429, "message": "Rate limit exceeded",
                                    "metadata": {"error_type": "rate_limit_exceeded"}}})
DAILY_429 = _Resp(429, {"error": {"code": 429, "message": "Rate limit exceeded: free-models-per-day"}})


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "openrouter_models", "m/a:free,m/b:free,m/c:free")
    lc._model_health.reset()
    lc._key_health.reset()
    lc.set_model_order(None)
    yield
    lc._model_health.reset()
    lc._key_health.reset()
    lc.set_model_order(None)


def _script(monkeypatch, responder):
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None, **k):
        key = headers["Authorization"].split()[-1]
        calls.append((key, json["model"]))
        return responder(key, json["model"], len(calls))

    monkeypatch.setattr(lc.requests, "post", fake_post)
    return calls


def test_upstream_429_rotates_to_next_model_and_cools_the_first(monkeypatch):
    calls = _script(monkeypatch, lambda k, m, n: _upstream429(m) if m == "m/a:free" else _ok("hi"))
    assert lc._openrouter(["k1"], "p", 10, 0) == "hi"
    assert calls == [("k1", "m/a:free"), ("k1", "m/b:free")]
    # Next call skips the cooling model entirely.
    calls.clear()
    lc._openrouter(["k1"], "p", 10, 0)
    assert calls == [("k1", "m/b:free")]


def test_empty_or_null_content_rotates(monkeypatch):
    def r(k, m, n):
        if m == "m/a:free":
            return _Resp(200, {"choices": [{"message": {"content": None}}]})
        if m == "m/b:free":
            return _Resp(200, {"choices": [{"message": {"content": "   "}}]})
        return _ok("third time")
    _script(monkeypatch, r)
    assert lc._openrouter(["k1"], "p", 10, 0) == "third time"


def test_account_limit_rotates_key_not_model(monkeypatch):
    calls = _script(monkeypatch, lambda k, m, n: ACCOUNT_429 if k == "k1" else _ok("from k2"))
    assert lc._openrouter(["k1", "k2"], "p", 10, 0) == "from k2"
    assert calls == [("k1", "m/a:free"), ("k2", "m/a:free")]
    assert lc._model_health.snapshot("m/a:free")["cooling_down_s"] == 0
    assert lc._key_health.snapshot("k1")["cooling_down_s"] > 0


def test_daily_quota_cools_key_for_long(monkeypatch):
    _script(monkeypatch, lambda k, m, n: DAILY_429)
    with pytest.raises(lc.LLMUnavailable):
        lc._openrouter(["k1"], "p", 10, 0)
    assert lc._key_health.snapshot("k1")["cooling_down_s"] > 600


def test_all_models_failing_stops_and_does_not_retry_other_keys(monkeypatch):
    calls = _script(monkeypatch, lambda k, m, n: _upstream429(m))
    with pytest.raises(lc.LLMUnavailable):
        lc._openrouter(["k1", "k2"], "p", 10, 0)
    assert [c[0] for c in calls] == ["k1", "k1", "k1"]  # model-side → no key hopping


def test_attempts_are_capped(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "openrouter_models", ",".join(f"m/{i}:free" for i in range(10)))
    calls = _script(monkeypatch, lambda k, m, n: _Resp(503, {"error": {"message": "down"}}))
    with pytest.raises(lc.LLMUnavailable):
        lc._openrouter(["k1"], "p", 10, 0)
    assert len(calls) == lc._MAX_ATTEMPTS


def test_404_retires_model_for_an_hour(monkeypatch):
    _script(monkeypatch, lambda k, m, n: _Resp(404, {"error": {"message": "No endpoints found"}})
            if m == "m/a:free" else _ok("x"))
    lc._openrouter(["k1"], "p", 10, 0)
    assert lc._model_health.snapshot("m/a:free")["cooling_down_s"] > 1000


def test_owner_can_reorder_rotation(monkeypatch):
    calls = _script(monkeypatch, lambda k, m, n: _ok("x"))
    lc.set_model_order(["m/c:free", "m/a:free", "m/c:free", " "])
    assert lc.model_order() == ["m/c:free", "m/a:free"]
    lc._openrouter(["k1"], "p", 10, 0)
    assert calls == [("k1", "m/c:free")]
    lc.set_model_order([])
    assert lc.model_order() == ["m/a:free", "m/b:free", "m/c:free"]


def test_status_never_exposes_full_keys(monkeypatch):
    s = get_settings()
    secret = "sk-or-v1-abcdefghijklmnopqrstuvwxyz0123456789"
    monkeypatch.setattr(s, "openrouter_api_key", secret)
    monkeypatch.setattr(s, "openrouter_api_keys", "")
    st = lc.rotation_status()
    assert secret not in str(st)


def test_rotation_refuses_paid_models():
    with pytest.raises(ValueError):
        lc.set_model_order(["m/a:free", "openai/gpt-5.2"])
    assert lc.model_order() == ["m/a:free", "m/b:free", "m/c:free"]  # unchanged
    assert lc.set_model_order(["openrouter/free", "m/b:free"]) == ["openrouter/free", "m/b:free"]
