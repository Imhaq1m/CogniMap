"""CogniMap integration config (S1, additive).

Centralises all env handling for LLM / LlamaParse live paths.
Keyless runs stay stub; live APIs behind env flags; supervisor demo never breaks.

S2f (Oct 2026): the archived Gemini + LM Studio paths are REMOVED entirely per
user instruction ("remove gemini api and lm studio api") — the same treatment
as the S2c GLM removal. Removed env names are no longer honoured
(LMSTUDIO_API_KEY / LMSTUDIO_BASE_URL / GOOGLE_API_KEY / GEMINI_API_KEY); the
LLM_MODELS stale-name guard still drops ids from removed providers (glm*,
gemini*, google/gemma-*, nvidia-nemotron-*, qwen*, groq*) so old .env lines
cannot 400 the remaining chain. History: Gemini (S1, 429/503) -> GLM (S2b,
removed S2c) -> Groq (S2c) -> LM Studio (S2d) -> Groq (S2e) -> Gemini + LM
Studio removed (S2f) -> DeepSeek added selectable (S2g) -> Groq removed,
OpenCode Go primary (S2i).

S2g (Oct 2026): DeepSeek added as a selectable provider per user instruction
("Add this deepseek api and test with it") — an OpenAI-compatible commercial
endpoint (base https://api.deepseek.com, chat/completions), model
deepseek-chat on the same shared transport and prompts (both P2 and P1 text
already contain the word "JSON", satisfying DeepSeek's response_format
restriction that messages mention json for json_object mode).

S2g+ (same session): the DeepSeek chain is pinned to deepseek-flash
(DeepSeek-V4.1-Flash) with thinking explicitly disabled via the extra
thinking {"type": "disabled"} payload field. Probed live: deepseek-flash
THINKS by default (reasoning tokens count inside max_tokens -> empty
content), the effort knob low|high|max does not disable thinking, whereas
thinking {"type": "disabled"} (and reasoning_effort "none") produce clean
runs. The earlier deepseek-chat alias is served by the same flash model with
thinking off server-side; the alias id is now treated as stale so the
chain names what actually serves.

S2h (2026-10-23, grill G-Route): routing moved to a MIXED CHAIN — the
LLM_MODELS list may combine provider ids and every chain link resolves its
provider by model id, one attempt per link; exhausted chain -> unavailable
fail-closed when links were attempted (route 503), labelled stub only when
keyless/demo-forced (nothing attempted).
LLM_PROVIDER is REMOVED (a global selector contradicts per-activity chain
order).

S2i (2026-11-26): Groq REMOVED entirely per user instruction ("Remove qwen
entirely") — qwen/* ids and GROQ_* env are unroutable stale, same treatment
as S2c/S2f. Chain then (primary -> backup): muse-spark-1.3-contributor
(OpenCode Go, https://opencode.ai/inference/go/openai/v1/chat/completions,
Bearer OPENCODE_API_KEY, x-opencode-session + custom User-Agent required) ->
deepseek-flash (paid backup, thinking off).

S2j (2026-12-17): muse-spark-1.3-contributor DEPRECATED upstream — the Go
endpoint now returns HTTP 410 ModelDeprecated for it (replacement:
muse-ember-1.1). Primary is therefore muse-ember-1.1 (OpenCode Go, same
endpoint/headers/transport; probed live 2026-12-17, HTTP 200 on the shared
chat-completions shape) -> deepseek-flash backup unchanged. Console
translates every text model across APIs, so the shared transport works
unchanged (content-only read, json object mode for P2-P5, list mode for P1).
The Go catalog lists muse-ember-1.1 with training=False (the old Spark
Contributor tier trained on prompts, hence its Privacy toggle).

Env names locked (Integration_Tracker; S2f purge -> S2g/S2g+ -> S2h chain -> S2i/S2j Go primary):
  LLAMA_CLOUD_API_KEY
  OPENCODE_API_KEY
  OPENCODE_BASE_URL (default https://opencode.ai/inference/go/openai/v1)
  OPENCODE_SESSION_ID (default cognimap-live-v1, stable x-opencode-session)
  DEEPSEEK_API_KEY
  DEEPSEEK_BASE_URL (default https://api.deepseek.com)
  LLM_MODELS=mixed chain (default muse-ember-1.1,deepseek-flash; Go primary)
  LLAMA_TIER (agentic|agentic_plus, default agentic)
  COGNIMAP_MODE (demo|auto, default auto — grill 2026-10-29: `demo`
    forces the stub engine even when keys are present, so the supervisor
    demo never needs keys or network; `auto` is today's key-detection
    behaviour unchanged)
S2h purge: LLM_PROVIDER is no longer honoured (chain routes by model id).

Limits (S6, decided here so parse + routes share them):
  MAX_PDF_BYTES = 20 MiB
  PAGE_CAP for agentic_plus escalation hint = 50 pages (manual flag wins)
  LLM_TIMEOUT_S per chain link = 30s
  PARSE_TIMEOUT_S = 120s

os.environ only, .env via python-dotenv (gitignored). No keys ever logged.
"""
from __future__ import annotations

import os

try:
    from dotenv import load_dotenv  # type: ignore

    load_dotenv()
except Exception:
    # dotenv is optional at runtime (hard dep in requirements for prod);
    # os.environ still works without it so keyless CI stays green.
    pass

DEFAULT_OPENCODE_MODELS = ["muse-ember-1.1"]
DEFAULT_DEEPSEEK_MODELS = ["deepseek-flash"]
# S2i: Go primary -> DeepSeek backup. The chain order IS the routing policy.
DEFAULT_LLM_MODELS = DEFAULT_OPENCODE_MODELS + DEFAULT_DEEPSEEK_MODELS
DEFAULT_LLM_CHAIN = DEFAULT_LLM_MODELS  # backwards-compatible alias
# Stale-id guard (S2i): ids from removed providers (glm*, gemini-*,
# google/gemma-*, nvidia-nemotron-*, qwen*, groq*) and the opaque S2g-era
# deepseek-chat alias are dropped wherever they appear in LLM_MODELS.
_STALE_ID_PREFIXES = ("gemini", "glm", "google/gemma", "nvidia-nemotron",
                      "deepseek-chat", "qwen", "groq")


def model_provider(model: str) -> str | None:
    """Chain link id -> provider name (S2j Go-primary chain).

    muse-ember-* ids run on OpenCode Go (subscription, 1M ctx); legacy
    muse-spark-* ids stay routable to Go so a stale env value still attempts
    the Go link (upstream 410 ModelDeprecated since S2j) and then advances
    the chain instead of going unroutable. deepseek-* ids run on DeepSeek
    (pay-as-you-go backup) EXCEPT the opaque deepseek-chat alias — S2g+
    pinned deepseek-flash and the router enforces the pin by id.
    Removed qwen/groq ids return None. Unknown/unroutable ids return None —
    the provider dispatcher raises and the chain advances.
    """
    mid = (model or "").strip().lower()
    if mid == "deepseek-chat":
        return None
    if mid.startswith(("muse-ember-", "muse-spark-")):
        return "opencode"
    if mid.startswith("deepseek-"):
        return "deepseek"
    return None

MAX_PDF_BYTES = int(os.environ.get("MAX_PDF_BYTES", str(20 * 1024 * 1024)))
LLAMA_PAGE_CAP = int(os.environ.get("LLAMA_PAGE_CAP", "50"))
LLM_TIMEOUT_S = int(os.environ.get("LLM_TIMEOUT_S", "30"))
PARSE_TIMEOUT_S = int(os.environ.get("PARSE_TIMEOUT_S", "120"))


def get_llama_key() -> str | None:
    v = (os.environ.get("LLAMA_CLOUD_API_KEY") or "").strip()
    return v or None


def get_opencode_key() -> str | None:
    v = (os.environ.get("OPENCODE_API_KEY") or "").strip()
    return v or None


def get_opencode_base_url() -> str:
    raw = (os.environ.get("OPENCODE_BASE_URL") or "").strip()
    return (raw or "https://opencode.ai/inference/go/openai/v1").rstrip("/")


def get_opencode_session_id() -> str:
    raw = (os.environ.get("OPENCODE_SESSION_ID") or "").strip()
    return raw or "cognimap-live-v1"


def get_deepseek_key() -> str | None:
    v = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    return v or None


def get_deepseek_base_url() -> str:
    raw = (os.environ.get("DEEPSEEK_BASE_URL") or "").strip()
    return (raw or "https://api.deepseek.com").rstrip("/")


def get_llm_models() -> list[str]:
    """The mixed LLM chain, in try-order (S2h; G3 free-first by default)."""
    raw = (os.environ.get("LLM_MODELS") or "").strip()
    if raw:
        out = [m.strip() for m in raw.split(",") if m.strip()]
        # Stale-id guard: removed-provider ids and the opaque deepseek-chat
        # alias would 400 (or silently reroute) a chain link — drop them and
        # fall back to the default when nothing routable remains.
        out = [m for m in out if not m.lower().startswith(_STALE_ID_PREFIXES)]
        if out:
            return out
    return list(DEFAULT_LLM_MODELS)


def get_llama_tier() -> str:
    t = (os.environ.get("LLAMA_TIER") or "agentic").strip().lower()
    if t in ("agentic_plus", "agentic-plus", "agenticplus"):
        return "agentic_plus"
    return "agentic"


def get_data_mode() -> str:
    """Run-mode selector (grill 2026-10-29: demo toggle).

    `demo` forces the stub engine even when live keys are present (demo
    presenting without keys/network); anything else (incl. unset) is `auto`
    — today's key-detection behaviour, unchanged. Read live from the
    environment (never a module constant) so tests can monkeypatch it and
    a launch-time value always wins.
    """
    v = (os.environ.get("COGNIMAP_MODE") or "auto").strip().lower()
    return "demo" if v == "demo" else "auto"


def is_demo_forced() -> bool:
    """True when COGNIMAP_MODE=demo pins the stub engine."""
    return get_data_mode() == "demo"


def stub_default_reason() -> str:
    """Label for the default (keyless-or-forced) stub path.

    Distinguishes demo-forced stubs from truly keyless ones in logs and
    fallback_reason — a forced stub with keys present is not a missing-key
    situation, so it must not say so.
    """
    if is_demo_forced():
        return "demo-forced (COGNIMAP_MODE=demo)"
    return "stub-default (no key on any chain link)"


def is_llama_live() -> bool:
    if is_demo_forced():
        return False
    return bool(get_llama_key())


def get_llm_key(model: str) -> str | None:
    """Live key for the provider serving `model` (None when not configured).

    S2i: per-LINK resolution by model id.
    """
    provider = model_provider(model)
    if provider == "opencode":
        return get_opencode_key()
    if provider == "deepseek":
        return get_deepseek_key()
    return None


def is_llm_live() -> bool:
    """True when at least one chain link has its provider key configured."""
    if is_demo_forced():
        return False
    return any(get_llm_key(m) for m in get_llm_models())


def llm_status() -> dict:
    """Additive health payload fragment: {llm: live|stub, llm_model}.

    S2i chain: llm_model reports the first KEYED link — the one a
    normal click would hit next (DeepSeek backup only fires after a
    stumble). stub only when every link lacks a key.
    """
    if is_demo_forced():
        return {"llm": "stub", "llm_model": "stub"}
    for model in get_llm_models():
        if get_llm_key(model):
            return {"llm": "live", "llm_model": model}
    return {"llm": "stub", "llm_model": "stub"}


def llama_status() -> dict:
    if is_demo_forced():
        return {"llama": "stub"}
    if is_llama_live():
        return {"llama": "live"}
    return {"llama": "stub"}


def upload_root() -> str:
    # Build/uploads/{sid}/{filename} (disk only, no store schema change).
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(here, "..", "uploads"))


def diagram_root() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(here, "..", "static", "diagrams"))


def parse_cache_root() -> str:
    """Content-addressed parse cache: Build/uploads/.parse_cache/.

    Keyed by sha256(pdf_bytes) + tier, so the same PDF in ANY session or
    profile reuses one LlamaParse result (no re-spend). Dot-dir so it never
    collides with per-session Build/uploads/{sid}/ dirs. Disk only, no
    store schema change; ignored by git via Build/uploads/.
    Overridable via COGNIMAP_PARSE_CACHE_DIR (tests).
    """
    raw = (os.environ.get("COGNIMAP_PARSE_CACHE_DIR") or "").strip()
    if raw:
        return os.path.normpath(raw)
    return os.path.normpath(os.path.join(upload_root(), ".parse_cache"))
