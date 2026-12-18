"""CogniMap — model-agnostic LLM interfaces (Locks §8) + stub fallbacks.

Locked signatures (Locks §8 — stubs MUST keep these so a model swap needs no
UI change):
  parse_pdf(file) -> {markdown, figures[]}  # alias to parse.parse_pdf
  extract_concepts(markdown, figures) -> ConceptsJSON
  evaluate_paraphrase(session_id, concept_id, paraphrase)
  generate_scenario(chunk_ids 1-3, context_markdown)
  evaluate_scenario(session_id, scenario_id, selections)
  probe_link(session_id, link_id, why_answer, fail_answer)

Server-side resolution: stubs resolve explanation/scenario/edge from the
session store by owned (session_id, concept/link/scenario_id) — never raw
client text. Route-level ownership (sessions.user_id == requesting user,
see main._owned + store.require_owned_session) runs before every call, so the
session_id arriving here is already an owned session; resolvers below then
scope all reads to that session (multi-session isolation, doc-scope
grounding). Real model implementations MUST repeat the ownership check
first (see Steps_Locks §8).

S1 live (additive): extract_concepts tries the mixed LLM chain behind env
flags (S2j: links routed BY MODEL ID — muse-ember-* -> OpenCode Go primary,
deepseek-* -> paid DeepSeek backup with thinking disabled; Groq removed
entirely in S2i and unroutable links raise, falling through to the next link
or the labelled stub). Keyless stays stub.
List return shape frozen; mode/model/fallback_reason travel out-of-band via
extract_concepts_with_status (routes use it for labelling; outage -> 503).
S2 live (additive): evaluate_paraphrase uses the same chain with a balanced
rubric (accuracy + originality both pass; minor omissions allowed; hint is
one nudge, never the answer). Blue user_added rows stay a no-LLM bypass.
Result shape frozen; mode/model/fallback_reason travel out-of-band via
evaluate_paraphrase_with_status.
S3 live (additive): generate_scenario (P3) + evaluate_scenario (P4) join the
chain. P3 verbalizes ONLY the app-partitioned chunk — ids echoed unchanged
(validated) and titles never copied verbatim into the text. P4 grades a
submit in ONE merged call per submit: tier-1 wrong picks, empty
justifications and omissions are rule-based BEFORE the chain (G4/G7 —
retries never re-spend tokens); blue user_added selections JOIN the call as
lanes (G2'/G8, amending the S2h no-LLM carry: ground = the user's own saved
user's own saved explanation, lenient-consistency rubric, "user-defined —
plausibility check, not doc-cited" prefix enforced app-side, never
page-cited). A valid live fail stays live; mode=rules labels pure
rule-based submits; strict clear math stays app-side.
Prompt texts live in app.prompts for the FYP write-up (S7); this module
imports them, so llm.P*_SYSTEM keeps resolving.

Outage fail-closed (2026-12-18, user request): when live mode was actually
attempted (>=1 keyed link tried) and every attempted link failed, the
*_with_status functions return mode="unavailable" (model="unavailable")
instead of the lenient stub pass — graders return passed=False with
feedback AI_DOWN_MESSAGE, extract returns [], scenario returns the message
as its text. Routes translate mode="unavailable" to HTTP 503 with
AI_DOWN_MESSAGE *before* any persistence (no trail rows, no scenario row,
no link brightening, no stage advance). Keyless/demo-forced grader stubs
are unchanged: nothing attempted -> stub (the stub engines above remain the
keyless path, and their lenient passes only ever fire there).

Demo seed removed (2026-12-18, user request): seed.json, load_seed_concepts,
GET /api/seed and POST .../seed-load are gone. The keyless/demo extract stub
now returns [] — concepts come only from a live extract or from headings the
user adds manually at Confirm.
"""
from __future__ import annotations

import json
import logging
import os
import re

from . import config, store
from .prompts import (
    P1_RULES,
    P1_SYSTEM,
    P2_ACCURACY_BANDS,
    P2_ORIGINALITY_BANDS,
    P2_RULES,
    P2_SYSTEM,
    P3_RULES,
    P3_SYSTEM,
    P4_BLUE_PREFIX,
    P4_RULES,
    P4_SYSTEM,
    P5_RULES,
    P5_SYSTEM,
)

log = logging.getLogger("cognimap.llm")

# Exact user-facing message when every attempted live link failed (outage).
# Routes surface it as the HTTP 503 detail; graders also carry it as feedback
# so direct (§8 frozen-signature) callers fail closed with passed=False.
AI_DOWN_MESSAGE = "AI providers down, try again later."

# P1 input windows (chars of collapsed markdown, not raw).
# OpenCode Go Muse Ember 1.1 has 1M ctx, so the primary link takes up to 100k
# chars; DeepSeek backup stays at 24k (pay-as-you-go).
P1_OPENCODE_WINDOW = 100000
P1_DEEPSEEK_WINDOW = 24000
P1_TABLE_CAP = 1500
P1_TABLE_KEEP_ROWS = 3


def _collapse_tables_for_prompt(markdown: str) -> str:
    """Collapse oversized HTML tables for the P1 prompt copy only.

    LlamaParse serializes dense figures (e.g. scatter-matrix histograms) as
    hundreds of <tr> bin-count rows — page 11 of the supervised-learning deck
    is ~21.9k chars alone. That junk fills the head-only window and blinds
    later pages. Tables over P1_TABLE_CAP keep the header + first
    P1_TABLE_KEEP_ROWS rows plus an omission note; everything else passes
    through untouched. Raw markdown on disk is never modified.
    """
    src = markdown or ""
    if "<table" not in src.lower():
        return src

    def _collapse_one(m: re.Match) -> str:
        full = m.group(0)
        if len(full) <= P1_TABLE_CAP:
            return full
        rows = re.findall(r"<tr.*?</tr>", full, flags=re.DOTALL | re.IGNORECASE)
        n_rows = max(len(rows), full.lower().count("<tr"))
        if rows:
            kept = "".join(rows[:P1_TABLE_KEEP_ROWS])
            try:
                prefix = full[:full.lower().find(rows[0].lower()[:20])]
            except Exception:
                prefix = "<table>"
            collapsed = (
                f"{prefix}{kept}\n"
                f"[table collapsed for prompt: {n_rows} rows / "
                f"{len(full)} chars -> kept {len(kept)} chars; "
                f"full markdown retained on disk]</table>"
            )
            return collapsed
        return (
            f"{full[:500]}\n[table collapsed for prompt: "
            f"{len(full)} chars -> 500 chars; full markdown retained on disk]"
            f"</table>"
        )

    try:
        return re.sub(
            r"<table.*?</table>", _collapse_one, src,
            flags=re.DOTALL | re.IGNORECASE,
        )
    except Exception:
        return src


def _p1_window_for_model(model: str) -> int:
    """Per-link P1 window: OpenCode links get 100k, DeepSeek links get 24k."""
    try:
        if config.model_provider(model) == "deepseek":
            return P1_DEEPSEEK_WINDOW
    except Exception:
        pass
    return P1_OPENCODE_WINDOW


def build_p1_user(
    markdown: str, figures: list[dict] | None, max_chars: int = P1_OPENCODE_WINDOW
) -> str:
    figs = figures or []
    # Large-doc update: tables collapse BEFORE truncation, and OpenCode links
    # pass up to 100k chars (1M ctx); DeepSeek backup links pass 24k.
    # Default is the OpenCode window so existing callers pin the primary.
    collapsed = _collapse_tables_for_prompt(markdown or "")
    try:
        window = int(max_chars or P1_OPENCODE_WINDOW)
    except Exception:
        window = P1_OPENCODE_WINDOW
    md = collapsed[:window]
    try:
        figs_json = json.dumps(
            [
                {
                    "diagram_id": f.get("diagram_id"),
                    "page": f.get("page"),
                    "caption": (f.get("caption") or "")[:300],
                }
                for f in figs
            ][:20]
        )
    except Exception:
        figs_json = "[]"
    return f"{P1_RULES}\n\nMARKDOWN:\n{md}\n\nFIGURES_JSON:\n{figs_json}"


def _clip(value: object, limit: int) -> str:
    return str(value or "")[:limit]


def build_p2_user(concept: dict, paraphrase: str) -> str:
    """Build P2 user prompt from the server-resolved concept row.

    Grounding (§8): the caller must pass a row fetched by owned
    (session_id, concept_id). The only client-supplied text is the student
    paraphrase being graded.
    """
    pages = concept.get("pages") or []
    try:
        pages_json = json.dumps(pages)
    except Exception:
        pages_json = "[]"
    return (
        f"{P2_RULES}\n\n"
        f"REFERENCE_TITLE: {_clip(concept.get('title'), 300)}\n"
        f"REFERENCE_TYPE: {_clip(concept.get('explanation_type') or 'definition', 80)}\n"
        f"REFERENCE_SOURCE: {_clip(concept.get('explanation_source') or 'generated', 40)}\n"
        f"REFERENCE_PAGES: {_clip(pages_json, 300)}\n"
        f"REFERENCE_DIAGRAM: {_clip(concept.get('diagram_description'), 600)}\n"
        f"REFERENCE_EXPLANATION:\n{_clip(concept.get('explanation_text'), 4000)}\n\n"
        f"STUDENT_PARAPHRASE:\n{_clip(paraphrase, 4000)}"
    )


def _lane_line(concept: dict, concept_id: str) -> str:
    """One grounded P3/P4 REFERENCE lane from a server-resolved store row.

    Store rows carry parsed lists for pages (store.list_concepts json-decodes
    them), so values are normalised defensively in case a raw row slips in.
    """
    c = concept or {}
    pages = c.get("pages")
    if isinstance(pages, str):
        try:
            pages = json.loads(pages)
        except Exception:
            pages = []
    return (
        f"- {concept_id} | {_clip(c.get('title'), 300)} | "
        f"{_clip(c.get('explanation_type') or 'definition', 80)} | "
        f"pages {_clip(json.dumps(pages or []), 120)} | "
        f"{_clip(c.get('explanation_text'), 1000)} | "
        f"{_clip(c.get('diagram_description'), 300)}"
    )


def build_p3_user(chunk_ids: list[str], chunk_rows: list[dict] | None = None,
                  mains_rows: list[dict] | None = None) -> str:
    """P3 user prompt: RULES, then CHUNK_IDS + the app-owned chunk lanes.

    Grounding (§8): every lane is a server-resolved store row passed by the
    route (api_l3_generate) — no client text is involved at all. mains_rows
    (Phase 2) ride along as display-only background; mains are never
    chunked, never pooled, never in concept_ids (Locks §3+§7).
    """
    rows = {str((r or {}).get("id") or ""): r for r in (chunk_rows or [])}
    lines = [
        _lane_line(rows.get(cid) or {}, cid) for cid in (chunk_ids or [])
    ]
    out = (
        f"{P3_RULES}\n\n"
        f"CHUNK_IDS: {json.dumps(list(chunk_ids or []))}\n\n"
        "CHUNK_CONCEPTS (id | title | type | pages | explanation | diagram):\n"
        + "\n".join(lines)
    )
    if mains_rows:
        bg = [
            f"- {_clip(c.get('id'), 60)} | {_clip(c.get('title'), 200)} | "
            f"{_clip(c.get('explanation_text'), 240)}"
            for c in list(mains_rows)[:12]
        ]
        out += (
            "\n\nMAINS_BACKGROUND (display-only background; never part of "
            "concept_ids):\n" + "\n".join(bg)
        )
    return out


def build_p4_user(scenario_text: str, lanes: list[dict]) -> str:
    """P4 user prompt for the ONE merged grading call per submit.

    Grounding (§8): `lanes` are built by the caller from server-resolved
    rows — every lane {concept_id, blue, justification, concept}. The only
    client text in the whole prompt is each lane's justification. Blue lanes
    carry the user's own saved explanation as ground (G2'/G8) with a BLUE
    marker; the model is told not to cite pages for that row.
    """
    ref_lines: list[str] = []
    just_lines: list[str] = []
    for lane in lanes:
        cid = str(lane.get("concept_id", ""))
        c = lane.get("concept") or {}
        if lane.get("blue"):
            pages_field = "pages user-defined"
            blue_note = (
                " [BLUE: user_added — ground is the USER TEXT, not the doc; "
                "never cite pages for this row]"
            )
            text = _clip(c.get("explanation_text"), 4000)
        else:
            pages = c.get("pages")
            if isinstance(pages, str):
                try:
                    pages = json.loads(pages)
                except Exception:
                    pages = []
            pages_field = f"pages {_clip(json.dumps(pages or []), 120)}"
            blue_note = ""
            text = _clip(c.get("explanation_text"), 4000)
        ref_lines.append(
            f"- {cid} | {_clip(c.get('title'), 300)} | "
            f"{_clip(c.get('explanation_type') or 'definition', 80)} | "
            f"{pages_field} | {text} | "
            f"{_clip(c.get('diagram_description'), 300)}{blue_note}"
        )
        just_lines.append(
            f"- concept_id: {cid} | justification: "
            f"{_clip(lane.get('justification'), 1200)}"
        )
    return (
        f"{P4_RULES}\n\n"
        f"SCENARIO:\n{_clip(scenario_text, 1200)}\n\n"
        "REFERENCE_CONCEPTS (id | title | type | pages | explanation | diagram):\n"
        + "\n".join(ref_lines)
        + "\n\nJUSTIFIED_CONCEPTS:\n" + "\n".join(just_lines)
    )


# ---- P3/P4 strict validation (live JSON) ----

def validate_scenario_text_shape(data: object, chunk_ids: list[str]) -> str:
    """Strict P3 shape check (S3 grill G1; supervisor-demo strictness).

    Must be an object (an optional {"scenario": {...}} wrapper tolerated)
    with non-empty text and concept_ids that EQUAL the app-owned chunk
    (same set, same length, no duplicates). Returns the clipped text. The
    app keeps its own chunk order at store time regardless; the echo check
    proves the model verbalized the right chunk and invented nothing.
    Raises ValueError(reason) -> caller advances the chain (never 502).
    """
    if not isinstance(data, dict):
        raise ValueError("live JSON must be an object")
    inner = data.get("scenario")
    if isinstance(inner, dict):
        data = inner
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("missing scenario text")
    ids = data.get("concept_ids")
    if not isinstance(ids, list) or not ids:
        raise ValueError("concept_ids must be a non-empty list")
    clean = [str(i) for i in ids]
    if any(not i.strip() for i in clean):
        raise ValueError("concept_ids entries must be non-empty strings")
    if len(set(clean)) != len(clean):
        raise ValueError("duplicate concept id in concept_ids")
    chunk = [str(i) for i in (chunk_ids or [])]
    if set(clean) != set(chunk) or len(clean) != len(chunk):
        raise ValueError("concept_ids must equal the app-owned chunk")
    return text.strip()[:2000]


def _as_bool(value: object) -> bool:
    """Model verdict coercion: real bool, or true/false-style strings.

    Unknown string verdicts fail closed (safe direction: the student gets a
    nudge instead of a free pass).
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "1", "yes", "y", "pass", "passed", "correct"):
            return True
        if v in ("false", "0", "no", "n", "fail", "failed"):
            return False
    return False


_L3_GENERIC_HINT = "Tie your justification to specific scenario facts."
_L3_MISSING_FEEDBACK_FAIL = (
    "Explain how this concept applies to the scenario facts."
)
_L3_MISSING_FEEDBACK_PASS = (
    "Applies here — justification supported by the scenario facts."
)


def _coerced_missing_entry(cid: str) -> dict:
    """Split-stay coercion: a dropped live entry still answers honestly."""
    return {"concept_id": cid, "passed": False,
            "feedback": _L3_MISSING_FEEDBACK_FAIL, "hint": _L3_GENERIC_HINT}


def validate_eval_results_shape(data: object, lane_ids: list[str],
                                grounds: dict[str, str] | None = None) -> list[dict]:
    """Strict P4 shape check + stay-live coercions (S3 grill G3/G6/G8).

    Returns exactly ONE entry per lane id, in lane order. Structural
    garbage raises ValueError -> the caller advances the chain. Per-entry
    problems coerce and stay live (a valid read is never thrown away):
    missing entry -> generic fail + nudge; unknown / duplicated / extra
    ids dropped; string verdicts coerced; pass forces hint ''; failed
    missing hint -> one generic nudge; a fail hint that echoes the
    reference answer is replaced (S2 hint guardrail mirrors here).
    """
    if not isinstance(data, dict):
        raise ValueError("live JSON must be an object")
    raw = data.get("results")
    if not isinstance(raw, list):
        raise ValueError("results must be a list")
    want = [str(cid) for cid in (lane_ids or [])]
    by_id: dict[str, dict] = {}
    for r in raw:
        if not isinstance(r, dict):
            continue
        cid = str(r.get("concept_id") or "").strip()
        if not cid or cid not in want or cid in by_id:
            continue  # unknown / extra / duplicated ids dropped
        by_id[cid] = r
    out: list[dict] = []
    for cid in want:
        r = by_id.get(cid)
        if r is None:
            out.append(_coerced_missing_entry(cid))
            continue
        passed = _as_bool(r.get("passed"))
        feedback = r.get("feedback")
        if not isinstance(feedback, str) or not feedback.strip():
            feedback = _L3_MISSING_FEEDBACK_PASS if passed else _L3_MISSING_FEEDBACK_FAIL
        else:
            feedback = feedback.strip()[:800]
        hint = r.get("hint")
        hint = hint.strip()[:300] if isinstance(hint, str) else ""
        if passed:
            hint = ""
        elif not hint:
            hint = _L3_GENERIC_HINT
        ref = str((grounds or {}).get(cid) or "").strip()
        if not passed and len(ref) >= 24 and ref.lower() in hint.lower():
            # Guardrail (S2 carry): a hint must never be the reference answer.
            hint = _L3_GENERIC_HINT
        out.append({"concept_id": cid, "passed": passed,
                    "feedback": feedback, "hint": hint})
    return out


# ---------------------------------------------------------------------------
# Stub core (frozen behaviour; demo seed removed 2026-12-18).
# ---------------------------------------------------------------------------

def _stub_extract_concepts(markdown: str, figures: list[dict] | None = None) -> list[dict]:
    """Keyless/demo extract stub: no concepts (demo seed removed).

    There is no seed data to fall back to, so without a live provider the
    extractor returns [] — the UI then offers manual heading entry at
    Confirm, and blue user_added rows are created there (Phase-1) /
    Phase-2 Confirm, never by an extractor. Figure linking
    (diagram_refs/diagram_description) is a live-extractor behaviour.
    """
    _ = (markdown, figures)
    return []


# ---------------------------------------------------------------------------
# S1 validation (strict shape check on live JSON).
# ---------------------------------------------------------------------------

_VALID_KINDS = {"main", "sub"}
_VALID_EXP_TYPES = {"definition", "procedure", "framework", "principle"}
_VALID_EXP_SRC = {"extracted", "generated"}


def validate_extract_shape(concepts: object) -> list[dict]:
    """Strict shape check (per supervisor-demo decision).

    Rules: list, ids unique non-empty, kind main|sub, parent integrity
    (main parent None, sub parent is a selected main), source MUST be
    extracted (never user_added from the extractor), explanation_text
    non-empty, explanation_source extracted|generated, pages list,
    diagram_refs list of {diagram_id, page}.
    Raises ValueError(reason) on any failure -> caller falls back to stub.
    """
    if not isinstance(concepts, list) or not concepts:
        raise ValueError("live JSON must be a non-empty list")
    seen: set[str] = set()
    mains: set[str] = set()
    for c in concepts:
        if not isinstance(c, dict):
            raise ValueError("live item must be an object")
        cid = str(c.get("concept_id") or c.get("id") or "").strip()
        if not cid:
            raise ValueError("live item missing concept_id")
        if cid in seen:
            raise ValueError(f"duplicate concept id: {cid}")
        seen.add(cid)
        if c.get("kind") not in _VALID_KINDS:
            raise ValueError(f"bad kind for {cid}")
        if c.get("kind") == "main":
            mains.add(cid)
        if not str(c.get("title") or "").strip():
            raise ValueError(f"missing title for {cid}")
        src = str(c.get("source") or "").strip().lower()
        if src == "generated":
            # Model conflation (first observed on GLM-4.7-Flash, kept
            # defensive): `source` is row provenance (extracted vs user_added);
            # synthesized text belongs in explanation_source. Coerce this one
            # value; still reject user_added.
            c["source"] = "extracted"
            log.info("extract: source generated -> extracted (%s)", cid)
        elif src == "extracted":
            pass
        elif src == "user_added":
            # Hard guardrail: a live extractor must never mint user-added rows.
            raise ValueError(f"live extractor must output extracted only ({cid})")
        else:
            # Gemma-4 conflation (2026-10-22): the model treats `source` as
            # "the concept's origin text" and puts a section title/copied
            # phrase there (e.g. "Machine Learning") or omits it. Same lenient
            # normalisation as the generated->extracted coercion: provenance
            # is never anything but extracted from a live extractor, so coerce
            # and log — a hard reject would stub-fallback an otherwise
            # perfectly shaped row.
            c["source"] = "extracted"
            log.info("extract: source %r -> extracted (%s)", src[:60], cid)
        if c.get("explanation_type") not in _VALID_EXP_TYPES:
            raise ValueError(f"bad explanation_type for {cid}")
        if not str(c.get("explanation_text") or "").strip():
            raise ValueError(f"missing explanation_text for {cid}")
        if c.get("explanation_source") not in _VALID_EXP_SRC:
            raise ValueError(f"bad explanation_source for {cid}")
        pages = c.get("pages")
        if not isinstance(pages, list):
            raise ValueError(f"pages must be a list for {cid}")
        refs = c.get("diagram_refs")
        if refs is None:
            c["diagram_refs"] = []
        elif not isinstance(refs, list):
            raise ValueError(f"diagram_refs must be a list for {cid}")
        else:
            for r in refs:
                if not isinstance(r, dict) or not str(r.get("diagram_id") or "").strip():
                    raise ValueError(f"bad diagram_ref for {cid}")
        c.setdefault("diagram_description", "")
        c.setdefault("parent_id", None)
    # Parent integrity (second pass so forward refs work).
    for c in concepts:  # type: ignore[union-attr]
        cid = str(c.get("concept_id") or c.get("id") or "").strip()  # type: ignore[union-attr]
        if c.get("kind") == "sub":  # type: ignore[union-attr]
            parent = c.get("parent_id")  # type: ignore[union-attr]
            if not parent or parent not in mains:
                raise ValueError(f"sub {cid} needs a selected main parent")
        else:
            c["parent_id"] = None  # type: ignore[index]
    if not mains:
        raise ValueError("live JSON needs >=1 main (Confirm guard)")
    return concepts  # type: ignore[return-value]


def _strip_code_fences(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        # Remove ```json ... ``` fences.
        lines = t.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        t = "\n".join(lines).strip()
    return t


# S2i caps (carried into S2j): Go primary needs headroom above DeepSeek
# parity because the Go Muse models at user-pinned xhigh reason heavily
# (S2i Spark probe: trivial P1 3513 reasoning + 391 content; real P2: 654
# reasoning; content shares max_tokens).
# DeepSeek thinks disabled (0 reasoning). P1 12000 covers a full-deck list;
# P2-P5 2000-6000 keep real verify/grade calls at finish_reason=stop.
# Costs stay tiny ($0.20/M out).
OPENCODE_MAX_TOKENS = 2000           # P2: reasoning + short JSON
OPENCODE_MAX_TOKENS_EXTRACT = 12000  # P1: list headroom at xhigh
DEEPSEEK_MAX_TOKENS = 200            # P2
DEEPSEEK_MAX_TOKENS_EXTRACT = 2000    # P1 full-deck headroom
OPENCODE_MAX_TOKENS_SCENARIO = 4000  # P3
OPENCODE_MAX_TOKENS_EVAL = 6000      # P4
OPENCODE_MAX_TOKENS_PROBE = 6000     # P5 (S5-G4: two verdicts + two short
                                     # feedbacks + two hints in one JSON object)
# S3 (caps grill): P3 verbalizes one short scenario OBJECT (~90-130 output
# tokens) and P4 grades ONE merged object with <=3 entries. The
# provider-agnostic _max_tokens map below keeps DeepSeek-parity values.
DEEPSEEK_MAX_TOKENS_SCENARIO = 350   # P3
DEEPSEEK_MAX_TOKENS_EVAL = 450       # P4
DEEPSEEK_MAX_TOKENS_PROBE = 400      # P5 (S5-G4: two verdicts + two short
                                     # feedbacks + two hints in one JSON object)
# S2g+ probe (2026-10-23): deepseek-flash thinks by default and the effort
# knob (low|high|max) does NOT turn that off (effort=low still burned ~209
# reasoning tokens; reasoning counts inside max_tokens -> empty content and
# every call stubbed). The working off-switch is the GLM-style field, same
# mechanism as the S2b GLM thinking quirk reading / S2d Gemma reasoning_effort
# finding; reasoning_effort:"none" also worked (measured) but this is the
# documented semantic switch. The old deepseek-chat alias = this same flash
# model with thinking already off server-side.
DEEPSEEK_THINKING_OFF = {"thinking": {"type": "disabled"}}

# S2i reasoning (probed live 2026-11-26 on Spark; Ember 1.1 re-probed live
# 2026-12-17 on the same knob, HTTP 200): the Go Muse models reason even at the
# lowest setting (~117 reasoning tokens on a trivial probe vs 198 at
# default, 264 at xhigh; content shares max_tokens, overflow -> null content
# + finish_reason=length -> empty-response fallthrough). Chat-completions
# translation accepts the flat reasoning_effort knob; the nested Responses
# {"reasoning": {"effort"}} shape 400s through Console translation.
# User pinned xhigh (2026-11-26): caps below carry ~2x headroom over minimal
# so real verify/grade calls still finish with finish_reason=stop.
OPENCODE_REASONING_EFFORT = {"reasoning_effort": "xhigh"}

_MAX_TOKENS_BY_SHAPE = {
    "p1": DEEPSEEK_MAX_TOKENS_EXTRACT,
    "p2": DEEPSEEK_MAX_TOKENS,
    "p3": DEEPSEEK_MAX_TOKENS_SCENARIO,
    "p4": DEEPSEEK_MAX_TOKENS_EVAL,
    "p5": DEEPSEEK_MAX_TOKENS_PROBE,
}

_OPENCODE_TOKENS_BY_SHAPE = {
    "p1": OPENCODE_MAX_TOKENS_EXTRACT,
    "p2": OPENCODE_MAX_TOKENS,
    "p3": OPENCODE_MAX_TOKENS_SCENARIO,
    "p4": OPENCODE_MAX_TOKENS_EVAL,
    "p5": OPENCODE_MAX_TOKENS_PROBE,
}


def _max_tokens(extract: bool = False, shape: str | None = None) -> int:
    """Output cap by call shape (provider-agnostic DeepSeek-parity values).

    `shape` ("p1".."p5") wins when given. The legacy boolean keeps the S2
    behaviour for existing callers/tests. Per-link overrides live in
    _max_tokens_for_model (Go primary needs ~2x for reasoning headroom).
    """
    if shape:
        return _MAX_TOKENS_BY_SHAPE.get(shape, DEEPSEEK_MAX_TOKENS)
    return _MAX_TOKENS_BY_SHAPE["p1"] if extract else _MAX_TOKENS_BY_SHAPE["p2"]


def _max_tokens_for_model(shape: str, model: str) -> int:
    """Per-link output cap: Go primary gets reasoning headroom (~2x).

    DeepSeek links keep the shared _max_tokens pacing (thinking disabled).
    """
    try:
        if config.model_provider(model) == "opencode":
            return _OPENCODE_TOKENS_BY_SHAPE.get(shape, OPENCODE_MAX_TOKENS)
    except Exception:
        pass
    return _max_tokens(shape=shape)


def _openai_compatible_generate(
    model: str, system: str, user: str, api_key: str, base_url: str,
    timeout_s: int, json_mode: bool = True, max_tokens: int | None = None,
    default_max_tokens: int = OPENCODE_MAX_TOKENS,
    extra_body: dict | None = None,
    extra_headers: dict | None = None,
) -> str:
    """One OpenAI-compatible chat-completions call (shared transport).

    Raw httpx (already a dependency): explicit timeout, no hidden retries.
    Only the JSON `content` is read (any reasoning fields are ignored). Raises
    on HTTP>=400/empty/network so the chain can advance (bad JSON is caught by
    the caller's json.loads).

    json_mode requests JSON-object mode (default; P2 object output) via
    response_format {"type": "json_object"}. P1 always passes json_mode=False:
    object mode nudged a previous provider to wrap a top-level list, which
    fails the strict extract validator.

    extra_body: provider-specific payload fields merged last (e.g.
    DeepSeek's thinking toggle). extra_headers: provider-specific headers
    merged last (e.g. OpenCode Go's x-opencode-session + User-Agent).
    """
    import httpx  # type: ignore

    url = f"{base_url.rstrip('/')}/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.2,
        "max_tokens": max_tokens or default_max_tokens,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if extra_body:
        payload.update(extra_body)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    with httpx.Client(timeout=float(timeout_s)) as client:
        resp = client.post(url, json=payload, headers=headers)
    if resp.status_code >= 400:
        raise RuntimeError(f"{model}: HTTP {resp.status_code} {resp.text[:120]}")
    data = resp.json()
    choices = data.get("choices") if isinstance(data, dict) else None
    message = (choices[0].get("message") if choices else None) or {}
    text = message.get("content") or ""
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"{model} returned empty response")
    return text


def _opencode_generate(model: str, system: str, user: str, api_key: str, timeout_s: int,
                       json_mode: bool = True, max_tokens: int | None = None) -> str:
    """One OpenCode Go call (S2j primary; Muse Ember 1.1).

    Same shared transport as DeepSeek. Go requires a stable
    x-opencode-session header (routing + prompt caching) and a real
    User-Agent (generic SDK names are treated as abuse). Native API is
    openai-responses but Console translates every text model, so
    chat/completions carries the same JSON content.
    """
    return _openai_compatible_generate(
        model, system, user, api_key, config.get_opencode_base_url(),
        timeout_s, json_mode=json_mode, max_tokens=max_tokens,
        default_max_tokens=OPENCODE_MAX_TOKENS,
        extra_body=OPENCODE_REASONING_EFFORT,
        extra_headers={
            "x-opencode-session": config.get_opencode_session_id(),
            "User-Agent": "cognimap-live/1.0",
        },
    )


def _deepseek_generate(model: str, system: str, user: str, api_key: str,
                       timeout_s: int, json_mode: bool = True,
                       max_tokens: int | None = None) -> str:
    """One DeepSeek call (S2h mixed chain: paid failover link — or primary if
    LLM_MODELS reorders; pinned S2g+ to deepseek-flash = DeepSeek-V4.1-Flash,
    pay-as-you-go, OpenAI-compatible).

    Same transport as Groq (plus one extra_body field). DeepSeek's
    response_format {"type": "json_object"} requires the word 'json' in the
    messages — both the P2 system text ("Output one JSON object only") and
    the P1 rules ("RULES: JSON list only") already carry it, so json_mode
    passes through exactly like Groq's.

    Thinking off (S2g+ probe, 2026-10-23): deepseek-flash THINKS by default
    (reasoning tokens count inside max_tokens, leaving content empty -> every
    call would fall to the stub). The model's effort levels (low|high|max)
    do NOT disable it (measured: effort=low still burned ~209 reasoning
    tokens at a 400-cap); the working switches are thinking {"type":
    "disabled"} (GLM-style, wired here) or reasoning_effort "none". The old
    deepseek-chat alias is served by the same flash model with thinking
    already off — the pinned pair below reproduces that explicitly so the
    config names the real served model.
    """
    return _openai_compatible_generate(
        model, system, user, api_key, config.get_deepseek_base_url(),
        timeout_s, json_mode=json_mode, max_tokens=max_tokens,
        default_max_tokens=DEEPSEEK_MAX_TOKENS,
        extra_body=DEEPSEEK_THINKING_OFF,
    )


def _llm_generate(model: str, system: str, user: str, api_key: str, timeout_s: int,
                  json_mode: bool = True, max_tokens: int | None = None) -> str:
    """Router for every live chain link (S2j Go-primary chain).

    Links are routed BY MODEL ID: muse-ember-* -> _opencode_generate
    (subscription primary, 1M ctx; legacy muse-spark-* also routes here),
    deepseek-* -> _deepseek_generate (paid backup, thinking off).
    Unroutable ids raise -> the chain advances to the
    next link and, after all attempted links fail, callers fail closed
    with mode="unavailable" (routes 503 AI_DOWN_MESSAGE).
    """
    provider = config.model_provider(model)
    if provider == "opencode":
        return _opencode_generate(model, system, user, api_key, timeout_s,
                                  json_mode=json_mode, max_tokens=max_tokens)
    if provider == "deepseek":
        return _deepseek_generate(model, system, user, api_key, timeout_s,
                                  json_mode=json_mode, max_tokens=max_tokens)
    raise ValueError(f"unroutable LLM chain link: {model!r}")


def extract_concepts_with_status(
    markdown: str, figures: list[dict] | None = None
) -> dict:
    """S2i live chain + labelled fallback (additive, never raises).

    Returns {concepts, mode: live|stub, model, fallback_reason}.
    Chain: mixed LLM_MODELS (S2i Go primary -> DeepSeek backup) routed
    BY MODEL ID, one attempt per link -> stub.
    On 429/5xx/bad-JSON/validation fail, advance to next link; after all
    attempted links fail, mode="unavailable" with no concepts (route 503s
    AI_DOWN_MESSAGE — no backup concepts during an outage). Only when nothing
    was attempted (all links skipped) does the stub answer (empty list).
    Logs fallback_reason server-side without keys.
    """
    figs = list(figures or [])
    if not config.is_llm_live():
        concepts = _stub_extract_concepts(markdown, figs)
        reason = config.stub_default_reason()
        log.info("extract: mode=stub reason=%s", reason)
        return {"concepts": concepts, "mode": "stub", "model": "stub", "fallback_reason": reason}
    models = config.get_llm_models()
    # Large-doc routing: collapse once to measure the real prompt size. The
    # Go primary takes up to 100k chars, so it is never skipped; DeepSeek
    # backup links (24k window) are skipped when the doc exceeds them.
    try:
        collapsed_len = len(_collapse_tables_for_prompt(markdown or ""))
    except Exception:
        collapsed_len = len(markdown or "")
    last_reason = ""
    skipped: list[str] = []
    attempted = 0
    for model in models:
        api_key = config.get_llm_key(model)  # per-link key (never logged)
        if not api_key:
            skipped.append(model)
            log.info("extract: %s: skipped (provider key absent)", model)
            continue
        if (config.model_provider(model) == "deepseek"
                and collapsed_len > P1_DEEPSEEK_WINDOW):
            skipped.append(f"{model} (doc {collapsed_len} chars > DeepSeek window)")
            log.info(
                "extract: %s: skipped (large doc %d chars, stays on Go primary)",
                model, collapsed_len,
            )
            continue
        attempted += 1
        user_prompt = build_p1_user(markdown, figs, max_chars=_p1_window_for_model(model))
        try:
            log.info("extract: trying live model=%s", model)
            raw = _llm_generate(
                model, P1_SYSTEM, user_prompt, api_key, config.LLM_TIMEOUT_S,
                json_mode=False,  # P1 wants a top-level list, not object mode
                max_tokens=_max_tokens_for_model("p1", model),
            )
            cleaned = _strip_code_fences(raw)
            try:
                data = json.loads(cleaned)
            except Exception as e:
                last_reason = f"{model}: bad JSON ({type(e).__name__})"
                log.warning("extract: %s", last_reason)
                continue
            # Accept bare list or {concepts: [...]} wrapper.
            if isinstance(data, dict) and isinstance(data.get("concepts"), list):
                data = data["concepts"]
            if isinstance(data, list) and not data:
                # Valid-but-empty live result (e.g. placeholder/empty parsed
                # text): a labelled stub keeps the demo moving; not an error.
                last_reason = f"{model}: live returned no concepts (empty list)"
                log.info("extract: %s", last_reason)
                continue
            try:
                concepts = validate_extract_shape(data)
            except ValueError as e:
                last_reason = f"{model}: validation failed ({e})"
                log.warning("extract: %s", last_reason)
                continue
            log.info("extract: live ok model=%s n=%d", model, len(concepts))
            return {"concepts": concepts, "mode": "live", "model": model, "fallback_reason": ""}
        except Exception as e:
            # 429/5xx/network/auth — advance the chain; exhausting it after
            # real attempts fails closed below (route 503), never a stub pass.
            last_reason = f"{model}: {type(e).__name__}: {str(e)[:200]}"
            log.warning("extract: %s", last_reason)
            continue
    reason = last_reason or "all live models failed — stub fallback"
    if skipped:
        reason += f" [+ unkeyed links skipped: {', '.join(skipped)}]"
    if attempted:
        # Every attempted live link failed (outage): no stub concepts as a
        # backup — the route 503s with AI_DOWN_MESSAGE so the user retries.
        log.warning("extract: mode=unavailable reason=%s", reason)
        return {"concepts": [], "mode": "unavailable", "model": "unavailable",
                "fallback_reason": reason}
    concepts = _stub_extract_concepts(markdown, figs)
    log.warning("extract: mode=stub reason=%s", reason)
    return {"concepts": concepts, "mode": "stub", "model": "stub", "fallback_reason": reason}


# 1. extract_concepts(markdown, figures) -> ConceptsJSON (§1 shape + Q4)
def extract_concepts(markdown: str, figures: list[dict] | None = None) -> list[dict]:
    """Frozen §8 signature: returns list only (labelling out-of-band).

    Live behind env flags; keyless falls back to the empty stub and an
    exhausted chain to unavailable (also []), so the route never breaks.
    Routes needing
    mode/model/warning use extract_concepts_with_status.
    """
    return extract_concepts_with_status(markdown, figures)["concepts"]


def llm_status() -> dict:
    """Additive health fragment: {llm: live|stub, llm_model}."""
    return config.llm_status()


# 2. evaluate_paraphrase(session_id, concept_id, paraphrase) -> {passed,...}
# S2 live: balanced rubric (accuracy + originality), provider chain -> stub.
# The frozen §8 function returns the result only; mode/model/fallback_reason
# travel out-of-band via evaluate_paraphrase_with_status (route labelling).

_ACCURACY_ALIASES = {
    "accurate": "Accurate",
    "mostly accurate": "Accurate",
    "accurate with minor omissions": "Accurate",
    "partly accurate": "Partly accurate",
    "partially accurate": "Partly accurate",
    "partial": "Partly accurate",
    "inaccurate": "Inaccurate",
    "incorrect": "Inaccurate",
    "wrong": "Inaccurate",
}
_ORIGINALITY_ALIASES = {
    "own words": "Own words",
    "original": "Own words",
    "original wording": "Own words",
    "paraphrased": "Own words",
    "rephrased": "Own words",
    "too close to source": "Too close to source",
    "close to source": "Too close to source",
    "near verbatim": "Too close to source",
    "near-verbatim": "Too close to source",
    "copied": "Too close to source",
    "verbatim": "Too close to source",
}
_ACCURACY_LABELS = {
    "Accurate": "Accurate — core meaning preserved (minor gaps ok)",
    "Partly accurate": "Partly accurate — key idea missing or unclear",
    "Inaccurate": "Inaccurate — contradicts or misses the core meaning",
}
_ORIGINALITY_LABELS = {
    "Own words": "Own words — clearly rephrased",
    "Too close to source": "Too close to source — near-verbatim",
}


def _normalise_band(value: object, aliases: dict[str, str],
                    allowed: tuple[str, ...], field: str) -> str:
    raw = str(value or "").strip().strip('"').strip("'").rstrip(".").strip()
    key = " ".join(raw.lower().split())
    if key in aliases:
        return aliases[key]
    for band in allowed:
        if key == band.lower():
            return band
    raise ValueError(f"bad {field}: {value!r}")


def validate_paraphrase_eval_shape(data: object, reference: str = "") -> dict:
    """Strict shape + balanced pass gate on live P2 JSON.

    The app owns `passed`: it is derived from the two bands so a model cannot
    pass a near-verbatim answer or a partly-accurate one. A fail hint that
    echoes the reference answer is replaced with a generic nudge (hints must
    never give the answer). Raises ValueError(reason) -> caller advances the
    chain, then falls back to the lenient stub.
    """
    if not isinstance(data, dict):
        raise ValueError("live JSON must be an object")
    accuracy = _normalise_band(
        data.get("accuracy"), _ACCURACY_ALIASES, P2_ACCURACY_BANDS, "accuracy"
    )
    originality = _normalise_band(
        data.get("originality"), _ORIGINALITY_ALIASES, P2_ORIGINALITY_BANDS,
        "originality",
    )
    feedback = data.get("feedback")
    if not isinstance(feedback, str) or not feedback.strip():
        raise ValueError("feedback must be a non-empty string")
    hint = data.get("hint")
    if hint is None:
        hint = ""
    if not isinstance(hint, str):
        raise ValueError("hint must be a string")
    passed = accuracy == "Accurate" and originality == "Own words"
    hint = hint.strip()[:300]
    if passed:
        hint = ""
    elif not hint:
        # One generic nudge, never the answer, if the model omitted its hint.
        hint = (
            "Point to the key idea the reference explains, then say it in your "
            "own words."
        )
    ref = (reference or "").strip()
    if not passed and len(ref) >= 24 and ref.lower() in hint.lower():
        # Guardrail: a hint must never be the reference answer verbatim.
        hint = (
            "Point to the key idea the reference explains, then say it in your "
            "own words."
        )
    return {
        "passed": passed,
        "accuracy": _ACCURACY_LABELS[accuracy],
        "originality": _ORIGINALITY_LABELS[originality],
        "feedback": feedback.strip()[:800],
        "hint": hint,
    }


def _stub_evaluate_paraphrase(concept: dict, paraphrase: str) -> dict:
    """Lenient keyless check: any non-empty paraphrase passes (stub mode)."""
    _ = concept
    ok = bool((paraphrase or "").strip())
    return {
        "passed": ok,
        "accuracy": "Accurate — core meaning assumed (stub-grounded check)."
        if ok else "Inaccurate — write a paraphrase first (stub-grounded check).",
        "originality": "Own words — not compared to source (stub-grounded check)."
        if ok else "Too close to source — no paraphrase supplied.",
        "feedback": "Nice — captures the core meaning in your own words "
        "(stub-grounded, doc scope)." if ok else
        "Explain the concept in your own words, tied to the cited pages "
        "(stub-grounded).",
        "hint": "" if ok else
        "Restate the explanation in your own words, tying to the cited pages "
        "(stub-grounded hint).",
    }


def _unavailable_paraphrase_eval() -> dict:
    """Fail-closed P2 verdict for a total outage: never passes, not graded."""
    return {
        "passed": False,
        "accuracy": f"Not graded — {AI_DOWN_MESSAGE}",
        "originality": f"Not graded — {AI_DOWN_MESSAGE}",
        "feedback": AI_DOWN_MESSAGE,
        "hint": "",
    }


def _blue_evaluate_paraphrase(paraphrase: str) -> dict:
    """Blue bypass (Locks §2+§9): no LLM, plausibility only, no accuracy."""
    text = (paraphrase or "").strip()
    ok = bool(text)
    return {
        "passed": ok,
        "feedback": "Saved — user-defined, plausibility check, not doc-cited."
        if ok else "Write your explanation first.",
        "hint": "" if ok else "State what your concept means in your own words.",
        "warning_ack": "Ensure your self-defined concept is accurate — not verified against source.",
        "user_explanation": text,
        "saved": ok,
    }


def evaluate_paraphrase_with_status(
    session_id: str, concept_id: str, paraphrase: str,
    user_id: int | None = None,
) -> dict:
    """S2 live chain + labelled fallback (additive, never raises for live I/O).

    Returns {evaluation, mode: live|stub|bypass, model, fallback_reason}.
    Grounding (§8): resolves the concept row server-side by owned
    (session_id, concept_id); only the student paraphrase is client text.
    Blue user_added rows never call the LLM (plausibility-only bypass).
    Chain: mixed LLM_MODELS routed BY MODEL ID (S2i Go primary ->
    DeepSeek backup) -> stub on 429/5xx/bad-JSON/validation failure.
    A valid live JSON verdict (even passed=false) is returned as live, never
    silently replaced by the lenient stub.
    """
    if user_id is not None:
        store.require_owned_session(session_id, user_id)
    concepts = {c["id"]: c for c in store.list_concepts(session_id)}
    c = concepts.get((concept_id or "").strip())
    if not c:
        raise KeyError("unknown concept for this session")
    text = (paraphrase or "").strip()

    if c.get("source") == "user_added":
        evaluation = _blue_evaluate_paraphrase(text)
        log.info("paraphrase: mode=bypass concept=%s", concept_id)
        return {"evaluation": evaluation, "mode": "bypass",
                "model": "rules", "fallback_reason": ""}

    if not config.is_llm_live():
        evaluation = _stub_evaluate_paraphrase(c, text)
        reason = config.stub_default_reason()
        log.info("paraphrase: mode=stub reason=%s", reason)
        return {"evaluation": evaluation, "mode": "stub",
                "model": "stub", "fallback_reason": reason}

    if not text:
        # Route rejects empty input; direct callers get an honest fail without
        # spending a model call.
        evaluation = _stub_evaluate_paraphrase(c, text)
        reason = "empty paraphrase (not sent to LLM)"
        log.info("paraphrase: mode=stub reason=%s", reason)
        return {"evaluation": evaluation, "mode": "stub",
                "model": "stub", "fallback_reason": reason}

    models = config.get_llm_models()
    user_prompt = build_p2_user(c, text)
    last_reason = ""
    skipped: list[str] = []
    attempted = 0
    for model in models:
        api_key = config.get_llm_key(model)  # per-link key (never logged)
        if not api_key:
            skipped.append(model)
            log.info("paraphrase: %s: skipped (provider key absent)", model)
            continue
        attempted += 1
        try:
            log.info("paraphrase: trying live model=%s concept=%s", model, concept_id)
            raw = _llm_generate(
                model, P2_SYSTEM, user_prompt, api_key, config.LLM_TIMEOUT_S
            )
            data = json.loads(_strip_code_fences(raw))
            evaluation = validate_paraphrase_eval_shape(
                data, reference=str(c.get("explanation_text") or "")
            )
            log.info("paraphrase: live ok model=%s passed=%s",
                     model, evaluation["passed"])
            return {"evaluation": evaluation, "mode": "live",
                    "model": model, "fallback_reason": ""}
        except Exception as e:
            # 429/5xx/network/bad-JSON/validation — advance the chain.
            last_reason = f"{model}: {type(e).__name__}: {str(e)[:200]}"
            log.warning("paraphrase: %s", last_reason)
            continue

    reason = last_reason or "all live models failed — stub fallback"
    if skipped:
        reason += f" [+ unkeyed links skipped: {', '.join(skipped)}]"
    if attempted:
        # Outage: fail closed — route 503s AI_DOWN_MESSAGE before recording
        # any attempt; direct callers get passed=False, never a stub pass.
        log.warning("paraphrase: mode=unavailable reason=%s", reason)
        return {"evaluation": _unavailable_paraphrase_eval(),
                "mode": "unavailable", "model": "unavailable",
                "fallback_reason": reason}
    evaluation = _stub_evaluate_paraphrase(c, text)
    log.warning("paraphrase: mode=stub reason=%s", reason)
    return {"evaluation": evaluation, "mode": "stub",
            "model": "stub", "fallback_reason": reason}


def evaluate_paraphrase(session_id: str, concept_id: str, paraphrase: str,
                        user_id: int | None = None) -> dict:
    """Frozen §8 signature: returns the evaluation dict only.

    Ownership (§0+§8): when user_id is given, verifies
    sessions.user_id == user_id first (route already gates via _owned;
    defense-in-depth so every §8 call verifies, never session_id alone).
    Blue (user_added): bypass LLM — non-empty user text passes with
    plausibility-check feedback, never doc-cited. Extracted: balanced live
    rubric (accuracy + originality) with keyless lenient stub fallback and
    fail-closed unavailable on an exhausted chain; routes use
    evaluate_paraphrase_with_status for mode/model/warning labelling.
    """
    return evaluate_paraphrase_with_status(
        session_id, concept_id, paraphrase, user_id=user_id
    )["evaluation"]



# 3. generate_scenario(chunk_ids, context_markdown) -> {scenario_id, text, concept_ids}
# Locks §3+§8: app owns partition, passes exact chunk; LLM verbalizes only.
# (No session scoping needed — chunk + background context are app-supplied.)

def _generate_scenario_stub(chunk_ids: list[str], context_markdown: str = "") -> dict:
    """Frozen stub behaviour (keyless + fallback): chunk ids preserved."""
    _ = context_markdown
    pick = list(chunk_ids or [])[:3]  # cap 3; 2+2 remainder + n=1 exception handled by caller
    return {
        "scenario_id": "stub-scn-1",
        "text": "stub scenario covering: " + ", ".join(pick),
        "concept_ids": pick,
    }


def generate_scenario_with_status(
    chunk_ids: list[str],
    context_markdown: str = "",
    chunk_rows: list[dict] | None = None,
    mains_rows: list[dict] | None = None,
) -> dict:
    """S3 live chain + labelled fallback (additive, never raises for I/O).

    Returns {scenario: {scenario_id, text, concept_ids},
             mode: live|stub, model, fallback_reason}.
    App owns the partition (Locks §3+§8): the chunk is app-supplied and the
    live model may only verbalize text for it — validate_scenario_text_shape
    demands an id echo that equals the chunk, else the chain advances and
    (once exhausted) mode="unavailable" answers — no stub scenario is
    persisted during an outage. Chain: mixed LLM_MODELS routed BY
    MODEL ID (S2i Go primary -> DeepSeek backup), one attempt per link;
    unkeyed links are skipped and noted in fallback_reason without burning
    an attempt. Keys never logged.
    """
    pick = list(chunk_ids or [])[:3]  # cap 3; caller gates 1-3 (store.create_scenario)
    _ = context_markdown  # frozen param; structured rows carry the live ground
    if not config.is_llm_live():
        scn = _generate_scenario_stub(chunk_ids, context_markdown)
        reason = config.stub_default_reason()
        log.info("l3 generate: mode=stub reason=%s", reason)
        return {"scenario": scn, "mode": "stub", "model": "stub",
                "fallback_reason": reason}

    user_prompt = build_p3_user(pick, chunk_rows, mains_rows)
    last_reason = ""
    skipped: list[str] = []
    attempted = 0
    for model in config.get_llm_models():
        api_key = config.get_llm_key(model)  # per-link key (never logged)
        if not api_key:
            skipped.append(model)
            log.info("l3 generate: %s: skipped (provider key absent)", model)
            continue
        attempted += 1
        try:
            log.info("l3 generate: trying live model=%s chunk=%s", model, pick)
            raw = _llm_generate(
                model, P3_SYSTEM, user_prompt, api_key, config.LLM_TIMEOUT_S,
                json_mode=True,  # object output (P3 is an object, not a list)
                max_tokens=_max_tokens_for_model("p3", model),
            )
            data = json.loads(_strip_code_fences(raw))
            text = validate_scenario_text_shape(data, pick)
            log.info("l3 generate: live ok model=%s chars=%d", model, len(text))
            return {
                "scenario": {"scenario_id": "", "text": text,
                             "concept_ids": list(pick)},
                "mode": "live", "model": model, "fallback_reason": "",
            }
        except Exception as e:
            # 429/5xx/network/auth/bad-JSON/shape-fail — advance the chain.
            last_reason = f"{model}: {type(e).__name__}: {str(e)[:200]}"
            log.warning("l3 generate: %s", last_reason)
            continue
    reason = last_reason or "all live models failed — stub fallback"
    if skipped:
        reason += f" [+ unkeyed links skipped: {', '.join(skipped)}]"
    if attempted:
        # Outage: fail closed — route 503s before creating any scenario row.
        log.warning("l3 generate: mode=unavailable reason=%s", reason)
        return {"scenario": {"scenario_id": "", "text": AI_DOWN_MESSAGE,
                             "concept_ids": list(pick)},
                "mode": "unavailable", "model": "unavailable",
                "fallback_reason": reason}
    scn = _generate_scenario_stub(chunk_ids, context_markdown)
    log.warning("l3 generate: mode=stub reason=%s", reason)
    return {"scenario": scn, "mode": "stub", "model": "stub",
            "fallback_reason": reason}


def generate_scenario(chunk_ids: list[str], context_markdown: str = "") -> dict:
    """Frozen §8 signature: returns the scenario dict only (labelling
    out-of-band via generate_scenario_with_status).

    App owns the partition: the model's verbalized text is stored against
    the APP's chunk ids (the untouched store.create_scenario gate), so a
    misbehaving echo can never corrupt the ceil(n/3) math.
    """
    return generate_scenario_with_status(chunk_ids, context_markdown)["scenario"]


# 4. evaluate_scenario(session_id, scenario_id, selections)
#    -> {results, missed_ids, scenario_cleared} (Locks §3 tier 4 + §8)

# Rule-based lane copies for the LIVE path (honest wording — no
# "(stub-grounded)" tag; that tag stays reserved for the frozen stub engine,
# whose mode=stub label makes it truthful). Tier-1 copy matches the stub.

def _tier1_entry(cid: str) -> dict:
    return {"concept_id": cid, "passed": False,
            "feedback": f"Concept {cid} is not related to this scenario.",
            "hint": "Uncheck it, or replace with a concept the scenario facts support."}


def _empty_just_entry(cid: str, blue: bool) -> dict:
    if blue:
        return {"concept_id": cid, "passed": False,
                "feedback": "Justify how your concept applies to the scenario.",
                "hint": _L3_GENERIC_HINT}
    return {"concept_id": cid, "passed": False,
            "feedback": _L3_MISSING_FEEDBACK_FAIL, "hint": _L3_GENERIC_HINT}


def _unavailable_lane_entry(cid: str, blue: bool) -> dict:
    """Fail-closed P4 lane for a total outage: never passes, not graded."""
    feedback = AI_DOWN_MESSAGE
    if blue:
        feedback = f"{P4_BLUE_PREFIX} — {AI_DOWN_MESSAGE}"
    return {"concept_id": cid, "passed": False, "feedback": feedback, "hint": ""}


def _stub_lane_entry(cid: str, blue: bool) -> dict:
    """Lenient stub copy for a live lane when no live link was attempted."""
    if blue:
        return {"concept_id": cid, "passed": True,
                "feedback": "user-defined — plausibility check, not doc-cited.",
                "hint": ""}
    return {"concept_id": cid, "passed": True,
            "feedback": _L3_MISSING_FEEDBACK_PASS + " (stub-grounded).",
            "hint": ""}


def _evaluate_scenario_stub(session_id: str, scenario_id: str,
                            selections: list[dict] | None = None) -> dict:
    """Frozen stub behaviour (keyless + fallback), byte-identical output.

    Keyless full runs still clear; keyless CI stays green; copies
    keep the historical stub-grounded wording (their mode=stub label makes
    it truthful).
    """
    rows = {x["id"]: x for x in store.list_scenarios(session_id)}
    scn = rows.get((scenario_id or "").strip())
    if not scn:
        raise KeyError("unknown scenario for this session")
    required = list(scn.get("concept_ids") or [])
    concepts = {c["id"]: c for c in store.list_concepts(session_id)}
    sels = selections or []
    got = {s.get("concept_id", "") for s in sels}
    missed = [c for c in required if c not in got]
    results = []
    for s in sels:
        cid = s.get("concept_id", "")
        just = (s.get("justification") or "").strip()
        if cid not in required:
            # Tier 1: wrong concept selected → flag + explain why not related.
            results.append(
                {
                    "concept_id": cid,
                    "passed": False,
                    "feedback": f"Concept {cid} is not related to this scenario.",
                    "hint": "Uncheck it, or replace with a concept the scenario facts support.",
                }
            )
            continue
        c = concepts.get(cid) or {}
        blue = c.get("source") == "user_added"
        ok = bool(just)
        if blue:
            # m2: plausible blue copy, still plausibility-tagged (no signature change).
            results.append(
                {
                    "concept_id": cid,
                    "passed": ok,
                    "feedback": "user-defined — plausibility check, not doc-cited."
                    if ok else "Justify how your concept applies to the scenario.",
                    "hint": "" if ok else "Tie your justification to specific scenario facts (stub-grounded hint).",
                }
            )
        else:
            # m2 (Details L3 §4): plausible tier copy, still stub-grounded.
            results.append(
                {
                    "concept_id": cid,
                    "passed": ok,
                    "feedback": "Applies here — justification supported by the scenario facts (stub-grounded)."
                    if ok else "Explain how this concept applies to the scenario facts (stub-grounded).",
                    "hint": "" if ok else "Tie your justification to specific scenario facts (stub-grounded hint).",
                }
            )
    required_ok = all(
        next((r["passed"] for r in results if r["concept_id"] == cid), False)
        for cid in required
    )
    wrong = any(r["concept_id"] not in required for r in results)
    cleared = (not missed) and (not wrong) and required_ok and bool(required)
    return {"results": results, "missed_ids": missed, "scenario_cleared": cleared}


def evaluate_scenario_with_status(
    session_id: str,
    scenario_id: str,
    selections: list[dict] | None = None,
    user_id: int | None = None,
) -> dict:
    """S3 live chain + labelled fallback (additive, never raises for live I/O).

    ONE merged P4 call per submit (the S2e+ rate-limit guardrail; the §8
    signature guarantees the merge). Pre-chain rule-based layers per
    selection: tier-1 wrong picks (selected-but-not-required -> "not
    related", retries never re-spend tokens), empty justifications (never
    sent, G7), locked passes (excluded by the caller). Blue user_added
    selections JOIN the call (G2'/G8, amending the S2h no-LLM carry): the
    lane's ground is the user's own saved explanation, graded leniently for
    consistency with it + plausible contact with the scenario facts, the
    "user-defined — plausibility check, not doc-cited" prefix enforced
    app-side, no page citations. Only extraction-grounded required
    selections reach the model.

    Returns {evaluation: {results, missed_ids, scenario_cleared},
             mode: live|stub|rules, model, fallback_reason}.
    mode=rules labels a submit that needed zero model calls (G4). Keyless ->
    frozen stub engine; a valid live fail stays live (never silently
    swapped); strict clear math stays app-side (missed empty AND no wrong
    picks AND every required selection passed); lock-aware locked coverage
    is the caller's concern (main.api_l3_submit).
    """
    if user_id is not None:
        store.require_owned_session(session_id, user_id)
    rows = {x["id"]: x for x in store.list_scenarios(session_id)}
    scn = rows.get((scenario_id or "").strip())
    if not scn:
        raise KeyError("unknown scenario for this session")
    required = list(scn.get("concept_ids") or [])
    concepts = {c["id"]: c for c in store.list_concepts(session_id)}
    sels = selections or []

    if not config.is_llm_live():
        evaluation = _evaluate_scenario_stub(session_id, scenario_id, sels)
        reason = config.stub_default_reason()
        log.info("l3 submit: mode=stub reason=%s", reason)
        return {"evaluation": evaluation, "mode": "stub", "model": "stub",
                "fallback_reason": reason}

    # Pre-chain lane split (submission order): tier-1 / empty / live lanes.
    tier1: list[dict] = []
    empty_lanes: list[dict] = []
    lanes: list[dict] = []
    for s in sels:
        cid = str(s.get("concept_id", "")).strip()
        just = (s.get("justification") or "").strip()
        if cid not in required:
            tier1.append(_tier1_entry(cid))
            continue
        c = concepts.get(cid) or {}
        blue = c.get("source") == "user_added"
        if not just:
            empty_lanes.append(_empty_just_entry(cid, blue))
            continue
        lanes.append({"concept_id": cid, "blue": blue,
                      "justification": just, "concept": c})

    def _finish(results: list[dict]) -> dict:
        got = {str(s.get("concept_id", "")) for s in sels}
        missed = [c for c in required if c not in got]
        by_id: dict[str, bool] = {}
        for r in results:
            by_id.setdefault(str(r.get("concept_id", "")), bool(r.get("passed")))
        required_ok = all(by_id.get(cid, False) for cid in required)
        wrong = any(str(r.get("concept_id", "")) not in required for r in results)
        cleared = (not missed) and (not wrong) and required_ok and bool(required)
        return {"results": results, "missed_ids": missed, "scenario_cleared": cleared}

    def _ordered(entries: list[dict]) -> list[dict]:
        # Submission order, mirroring the frozen stub shape (UI maps by id).
        by_cid: dict[str, dict] = {}
        for e in entries:
            by_cid.setdefault(str(e.get("concept_id", "")), e)
        return [by_cid[str(s.get("concept_id", ""))] for s in sels]

    if not lanes:
        log.info("l3 submit: mode=rules (no LLM-graded selections)")
        entries = tier1 + empty_lanes
        return {"evaluation": _finish(_ordered(entries)), "mode": "rules",
                "model": "rules", "fallback_reason": ""}

    grounds = {l["concept_id"]: str((l["concept"] or {}).get("explanation_text") or "")
               for l in lanes}
    blue_ids = {l["concept_id"] for l in lanes if l["blue"]}
    lane_ids = [l["concept_id"] for l in lanes]
    user_prompt = build_p4_user(str(scn.get("text") or ""), lanes)
    last_reason = ""
    skipped: list[str] = []
    attempted = 0
    for model in config.get_llm_models():
        api_key = config.get_llm_key(model)  # per-link key (never logged)
        if not api_key:
            skipped.append(model)
            log.info("l3 submit: %s: skipped (provider key absent)", model)
            continue
        attempted += 1
        try:
            log.info("l3 submit: trying live model=%s lanes=%s",
                     model, sorted(lane_ids))
            raw = _llm_generate(
                model, P4_SYSTEM, user_prompt, api_key, config.LLM_TIMEOUT_S,
                json_mode=True, max_tokens=_max_tokens_for_model("p4", model),
            )
            data = json.loads(_strip_code_fences(raw))
            lane_results = validate_eval_results_shape(data, lane_ids, grounds)
            for r in lane_results:
                if (r["concept_id"] in blue_ids
                        and not r["feedback"].startswith(P4_BLUE_PREFIX)):
                    r["feedback"] = f"{P4_BLUE_PREFIX} {r['feedback']}"[:900]
                    log.info("l3 submit: blue prefix enforced (%s)",
                             r["concept_id"])
            log.info("l3 submit: live ok model=%s passed=%s",
                     model, [r["passed"] for r in lane_results])
            entries = tier1 + empty_lanes + lane_results
            return {"evaluation": _finish(_ordered(entries)), "mode": "live",
                    "model": model, "fallback_reason": ""}
        except Exception as e:
            # 429/5xx/network/auth/bad-JSON/shape-fail — advance the chain.
            last_reason = f"{model}: {type(e).__name__}: {str(e)[:200]}"
            log.warning("l3 submit: %s", last_reason)
            continue

    reason = last_reason or "all live models failed — stub fallback"
    if skipped:
        reason += f" [+ unkeyed links skipped: {', '.join(skipped)}]"
    if attempted:
        # Whole chain dead (outage): fail closed — every live lane fails with
        # AI_DOWN_MESSAGE (route 503s before recording anything); a VALID
        # LIVE FAIL above always stays live. Tier-1/empty rule lanes above
        # still answered honestly in _finish's clear math.
        lane_results = [_unavailable_lane_entry(l["concept_id"], l["blue"]) for l in lanes]
        entries = tier1 + empty_lanes + lane_results
        log.warning("l3 submit: mode=unavailable reason=%s", reason)
        return {"evaluation": _finish(_ordered(entries)), "mode": "unavailable",
                "model": "unavailable", "fallback_reason": reason}
    # Nothing attempted (all links skipped): keyless-style stub lanes.
    lane_results = [_stub_lane_entry(l["concept_id"], l["blue"]) for l in lanes]
    entries = tier1 + empty_lanes + lane_results
    log.warning("l3 submit: mode=stub reason=%s", reason)
    return {"evaluation": _finish(_ordered(entries)), "mode": "stub",
            "model": "stub", "fallback_reason": reason}


def evaluate_scenario(
    session_id: str,
    scenario_id: str,
    selections: list[dict] | None = None,
    user_id: int | None = None,
) -> dict:
    """Frozen §8 signature: returns the evaluation dict only.

    Ownership (§0+§8): when user_id is given, verifies sessions.user_id ==
    user_id first. Raw client-supplied required sets are NEVER trusted —
    `required` always resolves from the owned scenario row (legacy
    scenario_concept_ids param removed per §8 MUST NOT trust raw client
    text). results = one entry per submitted selection (tier 1 flagged
    rule-based); missed_ids = required-but-unselected; cleared = missed
    empty AND no wrong picks AND every required selected+passed. Blue
    selections grade against the user's own saved text (G2'). Lock-passed
    inputs are excluded by the caller (main keeps the locked set); the
    caller's strict clear additionally requires locked coverage — see
    main.api_l3_submit. Routes need mode/model/warning:
    evaluate_scenario_with_status.
    """
    return evaluate_scenario_with_status(
        session_id, scenario_id, selections, user_id=user_id
    )["evaluation"]


# ---------------------------------------------------------------------------
# S5 P5 probe_link (grill ledger S5-G1..G7, model-agnostic JSON-only).
# Stable-prefix-first for implicit caching: RULES first (stable), then the
# stable EDGE/ENDPOINT blocks, variable GRADED_SIDES + ANSWERS last.
# ---------------------------------------------------------------------------

def _probe_link_stub(session_id: str, link_id: str, why_answer: str,
                     fail_answer: str) -> dict:
    """Frozen stub core (keyless + fallback), byte-identical output.

    (Locks §8): resolves the edge + endpoint explanations by owned ids.
    Raw client-supplied edge dicts are NEVER trusted — the edge always
    resolves from the owned links table. Blue-involved links (either
    endpoint source=user_added) resolve the user-supplied text as ground
    with plausibility feedback, never doc-cited.
    """
    links = {x["id"]: x for x in store.list_links(session_id)}
    edge = links.get((link_id or "").strip())
    if not edge:
        raise KeyError("unknown link for this session")
    concepts = {c["id"]: c for c in store.list_concepts(session_id)}
    a = concepts.get(edge.get("a_id", "")) or {}
    b = concepts.get(edge.get("b_id", "")) or {}
    blue = a.get("source") == "user_added" or b.get("source") == "user_added"
    tag = f"{P4_BLUE_PREFIX}. " if blue else ""
    why_ok = bool((why_answer or "").strip())
    fail_ok = bool((fail_answer or "").strip())
    # m2 (Details L5 §3): plausible per-side copy, still stub-grounded;
    # blue tag preserved ("not doc-cited") with no signature/UI change.
    return {
        "why_passed": why_ok,
        "why_feedback": f"{tag}Holds — explains what must be true for this link (stub-grounded)."
        if why_ok else f"{tag}State what must be true for this link to hold (stub-grounded).",
        "why_hint": "" if why_ok else "Name the mechanism that makes the link hold (stub-grounded hint).",
        "fail_passed": fail_ok,
        "fail_feedback": f"{tag}Boundary named — says when the link breaks (stub-grounded)."
        if fail_ok else f"{tag}Name a condition where the link breaks (stub-grounded).",
        "fail_hint": "" if fail_ok else "Give a concrete case where the relationship fails (stub-grounded hint).",
    }


def _probe_lane(concept: dict, concept_id: str) -> str:
    """One grounded P5 endpoint lane (mirrors the P4 REFERENCE lane)."""
    c = concept or {}
    blue = (c.get("source") or "") == "user_added"
    if blue:
        pages_field = "pages user-defined"
        blue_note = (" [BLUE: user_added — ground is the USER TEXT, not "
                     "the doc; never cite pages]")
        text = _clip(c.get("explanation_text"), 4000)
    else:
        pages = c.get("pages")
        if isinstance(pages, str):
            try:
                pages = json.loads(pages)
            except Exception:
                pages = []
        pages_field = f"pages {_clip(json.dumps(pages or []), 120)}"
        blue_note = ""
        text = _clip(c.get("explanation_text"), 4000)
    return (
        f"- {concept_id} | {_clip(c.get('title'), 300)} | "
        f"{_clip(c.get('explanation_type') or 'definition', 80)} | "
        f"{pages_field} | {text} | "
        f"{_clip(c.get('diagram_description'), 300)}{blue_note}"
    )


def build_p5_user(edge: dict, a_row: dict | None, b_row: dict | None,
                  sides: list[str], why_answer: str = "",
                  fail_answer: str = "") -> str:
    """P5 user prompt: RULES, then the owned EDGE + endpoint lanes.

    Grounding (§8): the edge + both concept rows are server-resolved store
    rows — the only client text in the whole prompt is the two answers.
    `sides` lists the sides graded THIS call (S5-G2: a lock-passed side is
    excluded by the caller and never re-graded). Empty answers never ride
    the call (S3 G7 carry: they pre-filter to rule-based fails).
    """
    a_id = str((edge or {}).get("a_id", ""))
    b_id = str((edge or {}).get("b_id", ""))
    etype = str((edge or {}).get("edge_type", ""))
    answer_lines = []
    if "why" in sides:
        answer_lines.append(f"- why: {_clip(why_answer, 2000)}")
    if "fail" in sides:
        answer_lines.append(f"- fail: {_clip(fail_answer, 2000)}")
    return (
        f"{P5_RULES}\n\n"
        f"EDGE: {a_id} -{_clip(etype, 40)}-> {b_id}\n\n"
        "ENDPOINT_CONCEPTS (id | title | type | pages | explanation | "
        "diagram):\n"
        f"{_probe_lane(a_row, a_id)}\n{_probe_lane(b_row, b_id)}\n\n"
        f"GRADED_SIDES: {json.dumps(list(sides or []))}\n\n"
        "ANSWERS (grade only these):\n" + "\n".join(answer_lines)
    )


# ---- P5 strict validation (live JSON) + merged six-field assembly ----

_L5_MISSING_FEEDBACK_PASS = "Probed — the answer holds for this link."
_L5_MISSING_FEEDBACK_WHY = "State what must be true for this link to hold."
_L5_MISSING_FEEDBACK_FAIL = "Name a condition where this link breaks."
_L5_GENERIC_HINT_WHY = "Name the mechanism that makes the link hold."
_L5_GENERIC_HINT_FAIL = "Give a concrete case where the link breaks."
P5_LOCKED_FEEDBACK = "Locked green from earlier pass."


def _probe_locked_entry() -> dict:
    """Frozen pass for a side that is already lock-passed (S5-G2)."""
    return {"passed": True, "feedback": P5_LOCKED_FEEDBACK, "hint": ""}


def _probe_rule_fail(side: str) -> dict:
    """Honest live rule copy for a side graded app-side (S3 G7 mirror)."""
    if side == "why":
        return {"passed": False, "feedback": _L5_MISSING_FEEDBACK_WHY,
                "hint": _L5_GENERIC_HINT_WHY}
    return {"passed": False, "feedback": _L5_MISSING_FEEDBACK_FAIL,
            "hint": _L5_GENERIC_HINT_FAIL}


def _unavailable_probe_entry(side: str, blue: bool) -> dict:
    """Fail-closed P5 lane for a total outage: never passes, not graded."""
    feedback = AI_DOWN_MESSAGE
    if blue:
        feedback = f"{P4_BLUE_PREFIX} — {AI_DOWN_MESSAGE}"
    return {"passed": False, "feedback": feedback, "hint": ""}


def _probe_stub_entry(side: str, blue: bool) -> dict:
    """Lenient stub lane when no live link was attempted (old frozen stub
    wording, truthful under the mode=stub label)."""
    tag = f"{P4_BLUE_PREFIX}. " if blue else ""
    if side == "why":
        return {"passed": True,
                "feedback": f"{tag}Holds — explains what must be true for "
                            "this link (stub-grounded).",
                "hint": ""}
    return {"passed": True,
            "feedback": f"{tag}Boundary named — says when the link breaks "
                        "(stub-grounded).",
            "hint": ""}


def validate_probe_eval_shape(data: object, sides: list[str],
                              grounds: dict[str, str] | None = None) -> dict:
    """Strict P5 shape check + stay-live coercions (S5 grill G3).

    For EVERY side in `sides`, the boolean verdict key (`side_passed`)
    must exist — a missing verdict is structural garbage and raises
    ValueError -> the caller advances the chain (never 502). Everything
    else coerces and stays live (a valid read is never thrown away):
    string verdicts fail closed, missing/empty feedback -> the generic
    side copy, pass forces hint '', failed missing hint -> one generic
    nudge, and a fail hint that echoes a ground (endpoint explanation /
    blue user text) is replaced (S2/S3 hint-guardrail carry). Extra keys
    (including ungraded sides) are tolerated and ignored.
    Returns {side: {"passed", "feedback", "hint"}} for each graded side.
    """
    if not isinstance(data, dict):
        raise ValueError("live JSON must be an object")
    inner = data.get("probe")
    if isinstance(inner, dict):
        data = inner
    out: dict[str, dict] = {}
    for side in (sides or []):
        if side not in ("why", "fail"):
            continue
        key = f"{side}_passed"
        if key not in data:
            raise ValueError(f"missing {key} verdict")
        passed = _as_bool(data.get(key))
        fb = data.get(f"{side}_feedback")
        if not isinstance(fb, str) or not fb.strip():
            fb = (_L5_MISSING_FEEDBACK_PASS if passed
                  else (_L5_MISSING_FEEDBACK_WHY if side == "why"
                        else _L5_MISSING_FEEDBACK_FAIL))
        else:
            fb = fb.strip()[:800]
        hint = data.get(f"{side}_hint")
        hint = hint.strip()[:300] if isinstance(hint, str) else ""
        if passed:
            hint = ""
        elif not hint:
            hint = (_L5_GENERIC_HINT_WHY if side == "why"
                    else _L5_GENERIC_HINT_FAIL)
        ref = str((grounds or {}).get(side) or "").strip()
        if not passed and len(ref) >= 24 and ref.lower() in hint.lower():
            # Guardrail (S2/S3 carry): a hint must never be the ground text.
            hint = (_L5_GENERIC_HINT_WHY if side == "why"
                    else _L5_GENERIC_HINT_FAIL)
        out[side] = {"passed": passed, "feedback": fb, "hint": hint}
    if not out:
        raise ValueError("no graded sides in live JSON")
    return out


def _merge_probe_eval(why_locked: bool, fail_locked: bool,
                      graded_eval: dict[str, dict] | None = None,
                      rule_fails: dict[str, dict] | None = None) -> dict:
    """Assemble the frozen six-field evaluation (Locks §5+§8).

    Side order is fixed (why then fail); a lock-passed side is a frozen
    pass; rule-fail sides never rode the call; live sides come from the
    validated model output. probe_submit's OR math keeps a locked side
    safe regardless — this shape just never contradicts the lock (S5-G2).
    """
    rule_fails = rule_fails or {}
    evaluation: dict = {}
    for side in ("why", "fail"):
        locked = why_locked if side == "why" else fail_locked
        if locked:
            entry = _probe_locked_entry()
        elif side in rule_fails:
            entry = rule_fails[side]
        else:
            e = (graded_eval or {}).get(side)
            if e is None:
                raise KeyError(f"missing graded side {side}")
            entry = {"passed": bool(e.get("passed")),
                     "feedback": str(e.get("feedback") or ""),
                     "hint": str(e.get("hint") or "")}
        evaluation[f"{side}_passed"] = bool(entry["passed"])
        evaluation[f"{side}_feedback"] = str(entry["feedback"])
        evaluation[f"{side}_hint"] = str(entry["hint"])
    return evaluation


def probe_link_with_status(
    session_id: str,
    link_id: str,
    why_answer: str = "",
    fail_answer: str = "",
    user_id: int | None = None,
) -> dict:
    """S5 live chain + labelled fallback (additive, never raises for live I/O).

    ONE P5 call per probe attempt — Why + Fail ride together in the §8
    signature; no batching across links (one click, one call, well inside
    the free-plan window). Pre-call lane split: a lock-passed side is
    NEVER re-graded — it is excluded from the prompt and returns a frozen
    pass (S5-G2); both sides locked -> zero model calls, mode=rules
    (S5-G7a, the S3 G4 mirror); empty/whitespace answers pre-filter to
    rule-based fails and never ride the call (S3 G7 carry).

    Blue-involved links JOIN the call (S5-G1, amending G2''s L5 freeze the
    same way G2'/G8 amended S3): the endpoint ground is the user's own
    saved explanation, graded leniently for consistency with it, the
    "user-defined — plausibility check, not doc-cited" prefix enforced
    app-side exactly once, never doc-cited. Custom links ride the same
    prompts (Locks §5).

    Returns {evaluation: <six-field>, mode: live|stub|rules, model,
    fallback_reason}. Keyless -> frozen stub engine; a valid live fail
    stays live (never silently swapped); brighten math stays store's
    probe_submit (both-green only) — untouched. Chain: mixed LLM_MODELS
    routed BY MODEL ID (S2i Go primary), one attempt per link, unkeyed
    links skipped and noted in fallback_reason without burning an attempt.
    Keys never logged.
    """
    if user_id is not None:
        store.require_owned_session(session_id, user_id)
    links = {x["id"]: x for x in store.list_links(session_id)}
    edge = links.get((link_id or "").strip())
    if not edge:
        raise KeyError("unknown link for this session")
    concepts = {c["id"]: c for c in store.list_concepts(session_id)}
    a = concepts.get(edge.get("a_id", "")) or {}
    b = concepts.get(edge.get("b_id", "")) or {}
    blue = a.get("source") == "user_added" or b.get("source") == "user_added"

    if not config.is_llm_live():
        evaluation = _probe_link_stub(session_id, link_id, why_answer, fail_answer)
        reason = config.stub_default_reason()
        log.info("l5 probe: mode=stub reason=%s", reason)
        return {"evaluation": evaluation, "mode": "stub", "model": "stub",
                "fallback_reason": reason}

    why_locked = bool(edge.get("why_passed"))
    fail_locked = bool(edge.get("fail_passed"))
    # S3 G7 carry + S5-G2: locked sides never ride; empty answers never ride.
    rule_fails: dict[str, dict] = {}
    lanes: list[str] = []
    for side in ("why", "fail"):
        if (why_locked if side == "why" else fail_locked):
            continue
        ans = (why_answer if side == "why" else fail_answer) or ""
        if not ans.strip():
            rule_fails[side] = _probe_rule_fail(side)
            continue
        lanes.append(side)
    if not lanes:
        log.info("l5 probe: mode=rules (no LLM-graded sides)")
        evaluation = _merge_probe_eval(why_locked, fail_locked, None, rule_fails)
        return {"evaluation": evaluation, "mode": "rules",
                "model": "rules", "fallback_reason": ""}

    ref = f"{a.get('explanation_text') or ''}\n{b.get('explanation_text') or ''}"
    grounds = {"why": ref, "fail": ref}
    user_prompt = build_p5_user(edge, a, b, lanes, why_answer, fail_answer)
    last_reason = ""
    skipped: list[str] = []
    attempted = 0
    for model in config.get_llm_models():
        api_key = config.get_llm_key(model)  # per-link key (never logged)
        if not api_key:
            skipped.append(model)
            log.info("l5 probe: %s: skipped (provider key absent)", model)
            continue
        attempted += 1
        try:
            log.info("l5 probe: trying live model=%s link=%s sides=%s",
                     model, edge.get("id"), lanes)
            raw = _llm_generate(
                model, P5_SYSTEM, user_prompt, api_key, config.LLM_TIMEOUT_S,
                json_mode=True, max_tokens=_max_tokens_for_model("p5", model),
            )
            data = json.loads(_strip_code_fences(raw))
            graded_eval = validate_probe_eval_shape(data, lanes, grounds)
            if blue:
                for side in lanes:
                    fb = graded_eval[side]["feedback"]
                    if not fb.startswith(P4_BLUE_PREFIX):
                        graded_eval[side]["feedback"] = (
                            f"{P4_BLUE_PREFIX} {fb}")[:900]
                        log.info("l5 probe: blue prefix enforced (%s)", side)
            log.info("l5 probe: live ok model=%s", model)
            evaluation = _merge_probe_eval(why_locked, fail_locked,
                                           graded_eval, rule_fails)
            return {"evaluation": evaluation, "mode": "live",
                    "model": model, "fallback_reason": ""}
        except Exception as e:
            # 429/5xx/network/auth/bad-JSON/shape-fail — advance the chain.
            last_reason = f"{model}: {type(e).__name__}: {str(e)[:200]}"
            log.warning("l5 probe: %s", last_reason)
            continue

    reason = last_reason or "all live models failed — stub fallback"
    if skipped:
        reason += f" [+ unkeyed links skipped: {', '.join(skipped)}]"
    if attempted:
        # Whole chain dead (outage): fail closed — graded lanes fail with
        # AI_DOWN_MESSAGE (route 503s before probe_submit); a VALID LIVE
        # FAIL above always stays live. Locked sides keep their frozen pass
        # and rule-fail sides stay fails via _merge_probe_eval.
        lane_eval = {s: _unavailable_probe_entry(s, blue) for s in lanes}
        log.warning("l5 probe: mode=unavailable reason=%s", reason)
        evaluation = _merge_probe_eval(why_locked, fail_locked, lane_eval,
                                       rule_fails)
        return {"evaluation": evaluation, "mode": "unavailable",
                "model": "unavailable", "fallback_reason": reason}
    # Nothing attempted (all links skipped): keyless-style stub lanes.
    lane_eval = {s: _probe_stub_entry(s, blue) for s in lanes}
    log.warning("l5 probe: mode=stub reason=%s", reason)
    evaluation = _merge_probe_eval(why_locked, fail_locked, lane_eval,
                                   rule_fails)
    return {"evaluation": evaluation, "mode": "stub", "model": "stub",
            "fallback_reason": reason}


# 5. probe_link(session_id, link_id, why_answer, fail_answer) -> 6-field
#    (Locks §5+§8+§9: per-side feedback+hints)
def probe_link(
    session_id: str,
    link_id: str,
    why_answer: str = "",
    fail_answer: str = "",
    user_id: int | None = None,
) -> dict:
    """Frozen §8 signature: returns the six-field evaluation only (mode/
    model/fallback_reason travel out-of-band via probe_link_with_status).

    Ownership (§0+§8): when user_id is given, verifies sessions.user_id ==
    user_id first. Raw client-supplied edge dicts are NEVER trusted (legacy
    link param removed) — the edge always resolves from the owned links
    table. Blue-involved links resolve the user text as ground with
    plausibility feedback, never doc-cited.
    """
    return probe_link_with_status(
        session_id, link_id, why_answer, fail_answer, user_id=user_id
    )["evaluation"]
