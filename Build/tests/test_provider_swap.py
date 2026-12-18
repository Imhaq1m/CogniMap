"""S2i provider tests: mixed chain, OpenCode Go primary, DeepSeek backup.

Keyless CI stays green: nothing here touches the network — the OpenAI-
compatible transport (both providers share it) is faked at httpx.Client and
chain tests monkeypatch the wrappers. Covers (S2i): the Go-primary mixed
default chain, per-link routing BY MODEL ID (muse-ember-* -> opencode;
deepseek-* -> DeepSeek; anything else raises -> chain advances), key gating
per link, request shapes + content-only reading + json_mode flag, primary
429 fall-through to the backup live link, HTTP/empty failures on every
attempted link -> mode=unavailable fail-closed (no pass), keyless -> stub,
and list-shape fixes. Groq/qwen have no routing left and
their stale env names + ids cannot 400 or route the chain.
Isolated DB pattern mirrors tests/test_locks.py:14.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid

_DB = os.path.join(tempfile.gettempdir(), f"cognimap_test_{os.getpid()}.db")
os.environ.setdefault("COGNIMAP_DB", _DB)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import httpx
import pytest

from app import config, llm, store


def mk_user(prefix="pb"):
    return store.get_or_create_user(f"{prefix}-{uuid.uuid4().hex[:6]}")


def mk_session(uid):
    return store.create_session(uid, "document.pdf")


def main_row(cid="m1"):
    return {
        "concept_id": cid,
        "title": f"T-{cid}",
        "kind": "main",
        "parent_id": None,
        "source": "extracted",
        "explanation_type": "definition",
        "explanation_text": f"stored explanation for {cid}",
        "explanation_source": "extracted",
        "pages": [5],
        "diagram_refs": [],
        "diagram_description": "",
    }


PRIMARY = "muse-ember-1.1"
BACKUP = "deepseek-flash"


def clear_links(monkeypatch):
    """No keys, no base URLs, no chain override."""
    for k in ("OPENCODE_API_KEY", "DEEPSEEK_API_KEY", "OPENCODE_BASE_URL",
              "OPENCODE_SESSION_ID", "DEEPSEEK_BASE_URL", "LLM_MODELS",
              "GROQ_API_KEY", "GROQ_BASE_URL"):
        monkeypatch.delenv(k, raising=False)


def opencode_env(monkeypatch):
    clear_links(monkeypatch)
    monkeypatch.setenv("OPENCODE_API_KEY", "dummy-key-not-logged")


def deepseek_env(monkeypatch):
    clear_links(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dummy-key-not-logged")


def both_env(monkeypatch):
    opencode_env(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dummy-key-not-logged")


def live_json():
    return json.dumps({
        "passed": True, "accuracy": "Accurate", "originality": "Own words",
        "feedback": "Core meaning captured in your own words.", "hint": "",
    })


class _Resp:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload


def fake_http(monkeypatch, status=200, payload=None, text="", raise_exc=None,
              responses=None):
    """Fake httpx.Client so the OpenAI-compatible transport runs offline."""
    calls: list[dict] = []
    seq = [dict(r) for r in (responses or [])]

    class _Client:
        def __init__(self, timeout=None, **kw):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None, headers=None):
            calls.append({"url": url, "json": json, "headers": headers,
                          "timeout": self.timeout})
            if seq:
                item = seq.pop(0)
                if item.get("raise_exc") is not None:
                    raise item["raise_exc"]
                return _Resp(item.get("status", status),
                             item.get("payload", payload),
                             item.get("text", text))
            if raise_exc is not None:
                raise raise_exc
            return _Resp(status, payload, text)

    monkeypatch.setattr(httpx, "Client", _Client)
    return calls


# ---- config: Go-primary mixed chain + per-link gating + stale-id guard ----

def test_default_chain_go_primary_p2_and_p1_share_one_order(monkeypatch):
    clear_links(monkeypatch)
    assert config.get_llm_models() == [PRIMARY, BACKUP]
    monkeypatch.setenv("LLM_MODELS", f"{BACKUP},{PRIMARY}")
    assert config.get_llm_models() == [BACKUP, PRIMARY]
    monkeypatch.setenv("LLM_MODELS", "muse-spark-1.2-contributor")
    assert config.get_llm_models() == ["muse-spark-1.2-contributor"]
    for stale, expected in (
        ("google/gemma-4-26b-a4b-qat", [PRIMARY, BACKUP]),
        ("nvidia-nemotron-3.5-lightning-30b-a3b", [PRIMARY, BACKUP]),
        ("gemini-3.8-flash", [PRIMARY, BACKUP]),
        ("glm-4.7-flash", [PRIMARY, BACKUP]),
        ("deepseek-chat", [PRIMARY, BACKUP]),
        ("qwen/qwen3.8-27b", [PRIMARY, BACKUP]),
        ("qwen/qwen3-32b", [PRIMARY, BACKUP]),
        (f"{PRIMARY},glm-4.7-flash", [PRIMARY]),
        (f"{BACKUP},deepseek-chat", [BACKUP]),
        (f"{PRIMARY},qwen/qwen3.8-27b", [PRIMARY]),
    ):
        monkeypatch.setenv("LLM_MODELS", stale)
        assert config.get_llm_models() == expected


def test_model_provider_resolution(monkeypatch):
    assert config.model_provider(PRIMARY) == "opencode"
    assert config.model_provider("Muse-Ember-1.1") == "opencode"
    # Legacy Spark ids stay routable to Go (upstream 410 -> chain advances).
    assert config.model_provider("Muse-Spark-1.2-Contributor") == "opencode"
    assert config.model_provider("deepseek-flash") == "deepseek"
    assert config.model_provider("deepseek-v4-pro") == "deepseek"
    assert config.model_provider("glm-4.7-flash") is None
    assert config.model_provider("qwen/qwen3.8-27b") is None
    assert config.model_provider("mystery-model") is None
    assert config.model_provider("") is None


def test_llm_provider_env_is_removed(monkeypatch):
    clear_links(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "mystery")
    assert not hasattr(config, "get_llm_provider")
    assert config.is_llm_live() is False
    assert config.llm_status() == {"llm": "stub", "llm_model": "stub"}


def test_chain_gating_first_keyed_link_reported(monkeypatch):
    clear_links(monkeypatch)
    monkeypatch.setenv("OPENCODE_API_KEY", "g")
    assert config.is_llm_live() is True
    assert config.llm_status() == {"llm": "live", "llm_model": PRIMARY}
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d")
    assert config.is_llm_live() is True
    assert config.llm_status() == {"llm": "live", "llm_model": BACKUP}
    monkeypatch.setenv("OPENCODE_API_KEY", "g")
    assert config.llm_status() == {"llm": "live", "llm_model": PRIMARY}
    for k in ("OPENCODE_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert config.is_llm_live() is False
    assert config.llm_status() == {"llm": "stub", "llm_model": "stub"}
    for key in ("GLM_API_KEY", "LMSTUDIO_API_KEY", "GOOGLE_API_KEY",
                "GEMINI_API_KEY", "GROQ_API_KEY"):
        monkeypatch.setenv(key, "z")
        assert config.is_llm_live() is False


def test_max_tokens_caps_default_shapes(monkeypatch):
    clear_links(monkeypatch)
    # Agnostic map keeps DeepSeek-parity values.
    assert llm._max_tokens(extract=True) == llm.DEEPSEEK_MAX_TOKENS_EXTRACT == 2000
    assert llm._max_tokens() == llm.DEEPSEEK_MAX_TOKENS == 200
    assert llm._max_tokens(shape="p3") == llm.DEEPSEEK_MAX_TOKENS_SCENARIO == 350
    assert llm._max_tokens(shape="p4") == llm.DEEPSEEK_MAX_TOKENS_EVAL == 450
    assert llm._max_tokens(shape="p5") == llm.DEEPSEEK_MAX_TOKENS_PROBE == 400
    # Go primary gets reasoning headroom (~2x) via per-link override.
    assert llm._max_tokens_for_model("p1", BACKUP) == 2000
    assert llm._max_tokens_for_model("p1", PRIMARY) == 12000
    assert llm._max_tokens_for_model("p2", BACKUP) == 200
    assert llm._max_tokens_for_model("p2", PRIMARY) == llm.OPENCODE_MAX_TOKENS == 2000
    assert llm._max_tokens_for_model("p3", PRIMARY) == llm.OPENCODE_MAX_TOKENS_SCENARIO == 4000
    assert llm._max_tokens_for_model("p4", PRIMARY) == llm.OPENCODE_MAX_TOKENS_EVAL == 6000
    assert llm._max_tokens_for_model("p5", PRIMARY) == llm.OPENCODE_MAX_TOKENS_PROBE == 6000
    assert llm._max_tokens_for_model("p3", BACKUP) == 350


# ---- dispatcher: routing by model id; unroutable ids raise ----

def test_dispatcher_routes_by_id_and_raises_otherwise(monkeypatch):
    both_env(monkeypatch)
    seen: list[str] = []
    monkeypatch.setattr(llm, "_opencode_generate", lambda *a, **k: seen.append("opencode") or "{}")
    monkeypatch.setattr(llm, "_deepseek_generate",
                        lambda *a, **k: seen.append("deepseek") or "{}")
    assert llm._llm_generate(PRIMARY, "s", "u", "k", 5) == "{}"
    llm._llm_generate(BACKUP, "s", "u", "k", 5, json_mode=False,
                      max_tokens=llm.OPENCODE_MAX_TOKENS_EXTRACT)
    assert seen == ["opencode", "deepseek"]
    for model in ("glm-4.7-flash", "gemini-3.8-flash", "deepseek-chat",
                  "qwen/qwen3.8-27b", "mystery-model"):
        with pytest.raises(ValueError, match="unroutable"):
            llm._llm_generate(model, "s", "u", "k", 5)


def test_dispatcher_forwards_json_mode(monkeypatch):
    opencode_env(monkeypatch)
    seen: list[dict] = []
    monkeypatch.setattr(llm, "_opencode_generate", lambda *a, **k: seen.append(k) or "{}")
    llm._llm_generate(PRIMARY, "s", "u", "k", 5, json_mode=False)
    assert seen == [{"json_mode": False, "max_tokens": None}]
    llm._llm_generate(PRIMARY, "s", "u", "k", 5, json_mode=False,
                      max_tokens=llm.OPENCODE_MAX_TOKENS_EXTRACT)
    assert seen[-1] == {"json_mode": False,
                        "max_tokens": llm.OPENCODE_MAX_TOKENS_EXTRACT}


# ---- OpenCode transport: request shape, content-only reading, failures ----

def test_opencode_generate_request_shape_and_content_only(monkeypatch):
    opencode_env(monkeypatch)
    answer = live_json()
    calls = fake_http(monkeypatch, payload={
        "choices": [{"message": {
            "content": answer,
            "reasoning": "any reasoning field (must be ignored)",
        }}]
    })
    out = llm._opencode_generate(PRIMARY, "SYS", "USER", "secret-key", 7)
    assert out == answer
    assert len(calls) == 1
    c = calls[0]
    assert c["url"] == "https://opencode.ai/inference/go/openai/v1/chat/completions"
    assert c["headers"]["Authorization"] == "Bearer secret-key"
    assert c["headers"]["x-opencode-session"] == "cognimap-live-v1"
    assert c["headers"]["User-Agent"] == "cognimap-live/1.0"
    assert c["timeout"] == 7.0
    body = c["json"]
    assert body["model"] == PRIMARY
    assert body["response_format"] == {"type": "json_object"}
    assert body["temperature"] == 0.2
    assert body["max_tokens"] == llm.OPENCODE_MAX_TOKENS == 2000
    assert body["reasoning_effort"] == "xhigh"
    assert "thinking" not in body
    assert body["messages"][0] == {"role": "system", "content": "SYS"}
    assert body["messages"][1] == {"role": "user", "content": "USER"}


def test_opencode_generate_failures_raise(monkeypatch):
    opencode_env(monkeypatch)
    fake_http(monkeypatch, status=429, payload={"error": "quota"},
              text="rate limited")
    with pytest.raises(RuntimeError, match="429"):
        llm._opencode_generate(PRIMARY, "S", "U", "k", 5)
    fake_http(monkeypatch, status=500, payload={"error": "boom"}, text="boom")
    with pytest.raises(RuntimeError, match="500"):
        llm._opencode_generate(PRIMARY, "S", "U", "k", 5)
    fake_http(monkeypatch, payload={"choices": [{"message": {"content": ""}}]})
    with pytest.raises(ValueError, match="empty"):
        llm._opencode_generate(PRIMARY, "S", "U", "k", 5)
    fake_http(monkeypatch, raise_exc=httpx.ConnectError("down"))
    with pytest.raises(httpx.ConnectError):
        llm._opencode_generate(PRIMARY, "S", "U", "k", 5)


# ---- DeepSeek transport (backup): shape identical to Go's ----

def test_deepseek_generate_request_shape_and_content_only(monkeypatch):
    deepseek_env(monkeypatch)
    answer = live_json()
    calls = fake_http(monkeypatch, payload={
        "choices": [{"message": {
            "content": answer,
            "reasoning_content": "any reasoning field (must be ignored)",
        }}]
    })
    out = llm._deepseek_generate(BACKUP, "SYS", "USER", "secret-key", 7)
    assert out == answer
    assert len(calls) == 1
    c = calls[0]
    assert c["url"] == "https://api.deepseek.com/chat/completions"
    assert c["headers"]["Authorization"] == "Bearer secret-key"
    assert c["timeout"] == 7.0
    body = c["json"]
    assert body["model"] == BACKUP
    assert body["response_format"] == {"type": "json_object"}
    assert body["temperature"] == 0.2
    assert body["max_tokens"] == llm.DEEPSEEK_MAX_TOKENS
    assert body["thinking"] == {"type": "disabled"}
    assert "effort" not in body
    assert "reasoning_effort" not in body
    assert body["messages"][0] == {"role": "system", "content": "SYS"}
    assert body["messages"][1] == {"role": "user", "content": "USER"}


# ---- headline S2i invariant: primary stumble -> backup answers live ----

def test_p2_primary_429_falls_through_to_backup_live(monkeypatch):
    u = mk_user("mixf")
    s = mk_session(u["id"])
    store.confirm_selection(s["id"], u["id"], [main_row("m1")])
    both_env(monkeypatch)
    live = {"choices": [{"message": {"content": live_json()}}]}
    calls = fake_http(monkeypatch, responses=[
        {"status": 429, "payload": {"error": "quota"}, "text": "rate limited"},
        {"payload": live},
    ])
    st = llm.evaluate_paraphrase_with_status(
        s["id"], "m1", "my own words", user_id=u["id"]
    )
    assert st["mode"] == "live" and st["model"] == BACKUP
    assert st["fallback_reason"] == ""
    assert st["evaluation"]["passed"] is True
    assert len(calls) == 2
    assert calls[0]["url"] == "https://opencode.ai/inference/go/openai/v1/chat/completions"
    assert calls[0]["json"]["model"] == PRIMARY
    assert calls[1]["url"] == "https://api.deepseek.com/chat/completions"
    assert calls[1]["json"]["model"] == BACKUP
    assert calls[1]["json"]["thinking"] == {"type": "disabled"}


# ---- outage fail-closed vs keyless stub: all attempted links fail / keys absent ----

def test_deepseek_http_429_unavailable_no_pass(monkeypatch):
    u = mk_user("dstub")
    s = mk_session(u["id"])
    store.confirm_selection(s["id"], u["id"], [main_row("m1")])
    deepseek_env(monkeypatch)
    fake_http(monkeypatch, status=429, payload={"error": "quota"},
              text="rate limited")
    st = llm.evaluate_paraphrase_with_status(
        s["id"], "m1", "my own words", user_id=u["id"]
    )
    # Attempted-but-exhausted chain: fail closed, never a stub pass.
    assert st["mode"] == "unavailable" and st["model"] == "unavailable"
    assert "429" in st["fallback_reason"]
    assert st["evaluation"]["passed"] is False
    assert st["evaluation"]["feedback"] == llm.AI_DOWN_MESSAGE


def test_opencode_http_503_unavailable_no_pass(monkeypatch):
    u = mk_user()
    s = mk_session(u["id"])
    store.confirm_selection(s["id"], u["id"], [main_row("m1")])
    opencode_env(monkeypatch)
    fake_http(monkeypatch, status=503, payload={"error": "busy"},
              text="unavailable")
    st = llm.evaluate_paraphrase_with_status(
        s["id"], "m1", "my own words", user_id=u["id"]
    )
    assert st["mode"] == "unavailable" and st["model"] == "unavailable"
    assert "503" in st["fallback_reason"]
    assert st["evaluation"]["passed"] is False
    assert st["evaluation"]["feedback"] == llm.AI_DOWN_MESSAGE


def test_unkeyed_links_skipped_without_burning_attempts(monkeypatch):
    """A link without a provider key is skipped (no sold attempt, no 401)."""
    u = mk_user("noskip")
    s = mk_session(u["id"])
    store.confirm_selection(s["id"], u["id"], [main_row("m1")])
    deepseek_env(monkeypatch)  # only the backup link keyed
    def boom(*a, **k):
        raise AssertionError("unkeyed link must never be attempted")
    monkeypatch.setattr(llm, "_opencode_generate", boom)
    calls = fake_http(monkeypatch, payload={
        "choices": [{"message": {"content": live_json()}}]
    })
    st = llm.evaluate_paraphrase_with_status(
        s["id"], "m1", "my own words", user_id=u["id"]
    )
    assert st["mode"] == "live" and st["model"] == BACKUP
    assert len(calls) == 1


@pytest.mark.parametrize("stale_key,stale_value", [
    ("LMSTUDIO_API_KEY", "lm-studio"),
    ("GOOGLE_API_KEY", "dummy-google-key"),
    ("GLM_API_KEY", "old-glm-key"),
    ("GROQ_API_KEY", "old-groq-key"),
])
def test_removed_providers_fall_to_labelled_stub(monkeypatch, stale_key,
                                                 stale_value):
    """Removed providers have no routing; their old keys gate nothing."""
    u = mk_user("rmp")
    s = mk_session(u["id"])
    store.confirm_selection(s["id"], u["id"], [main_row("m1")])
    clear_links(monkeypatch)
    monkeypatch.setenv(stale_key, stale_value)
    st = llm.evaluate_paraphrase_with_status(
        s["id"], "m1", "my own words", user_id=u["id"]
    )
    assert st["mode"] == "stub" and st["model"] == "stub"
    assert "no key on any chain link" in st["fallback_reason"]
    assert st["evaluation"]["passed"] is True


# ---- P1 (list-shaped): no object mode; known source conflation coerced ----

def test_p1_chain_list_mode_and_source_coercion(monkeypatch):
    opencode_env(monkeypatch)
    row = main_row("m1")
    row["source"] = "generated"
    calls = fake_http(monkeypatch, payload={
        "choices": [{"message": {
            "content": "```json\n" + json.dumps([row]) + "\n```",
        }}]
    })
    st = llm.extract_concepts_with_status("Some parsed markdown about ML.")
    assert st["mode"] == "live" and st["model"] == PRIMARY
    assert st["fallback_reason"] == ""
    assert "response_format" not in calls[0]["json"]
    assert calls[0]["json"]["max_tokens"] == llm.OPENCODE_MAX_TOKENS_EXTRACT
    assert st["concepts"][0]["source"] == "extracted"


def test_p1_falls_backup_link_when_primary_stumbles(monkeypatch):
    u = mk_user()
    both_env(monkeypatch)
    row = main_row("m1")
    live_p1 = ["```json\n" + json.dumps([row]) + "\n```"]
    calls = fake_http(monkeypatch, responses=[
        {"status": 429, "payload": {"error": "quota"}, "text": "rate limited"},
        {"payload": {"choices": [{"message": {"content": live_p1[0]}}]}},
    ])
    st = llm.extract_concepts_with_status("Some parsed markdown about ML.")
    assert st["mode"] == "live" and st["model"] == BACKUP
    assert st["concepts"][0]["source"] == "extracted"
    assert len(calls) == 2
    assert calls[1]["url"] == "https://api.deepseek.com/chat/completions"
    assert calls[1]["json"]["thinking"] == {"type": "disabled"}


def test_caps_parity():
    assert 0 < llm.OPENCODE_MAX_TOKENS <= llm.OPENCODE_MAX_TOKENS_EXTRACT
    assert 0 < llm.DEEPSEEK_MAX_TOKENS <= llm.DEEPSEEK_MAX_TOKENS_EXTRACT


def test_p1_empty_list_unavailable_reason_is_clean(monkeypatch):
    opencode_env(monkeypatch)
    fake_http(monkeypatch, payload={
        "choices": [{"message": {"content": "[]"}}]
    })
    st = llm.extract_concepts_with_status("")
    # Attempted chain exhausted (valid-but-empty): fail closed, no seed backup.
    assert st["mode"] == "unavailable" and st["model"] == "unavailable"
    assert st["concepts"] == []
    assert "no concepts" in st["fallback_reason"]
    assert "validation failed" not in st["fallback_reason"]


def test_validator_coerces_generated_source_only():
    row = main_row("m1")
    row["source"] = "generated"
    out = llm.validate_extract_shape([row])
    assert out[0]["source"] == "extracted"
    tomorrow = main_row("m2")
    tomorrow["source"] = "Machine Learning"
    out = llm.validate_extract_shape([tomorrow])
    assert out[0]["source"] == "extracted"
    omitted = main_row("m3")
    omitted.pop("source")
    out = llm.validate_extract_shape([omitted])
    assert out[0]["source"] == "extracted"
    bad = main_row("m4")
    bad["source"] = "user_added"
    with pytest.raises(ValueError, match="extracted only"):
        llm.validate_extract_shape([bad])


def test_primary_default_path_live_eval(monkeypatch):
    u = mk_user("agr")
    s = mk_session(u["id"])
    store.confirm_selection(s["id"], u["id"], [main_row("m1")])
    opencode_env(monkeypatch)
    monkeypatch.setattr(llm, "_opencode_generate", lambda *a, **k: live_json())
    st = llm.evaluate_paraphrase_with_status(
        s["id"], "m1", "my own words", user_id=u["id"]
    )
    assert st["mode"] == "live" and st["model"] == PRIMARY
    assert st["fallback_reason"] == ""
    assert st["evaluation"]["passed"] is True
