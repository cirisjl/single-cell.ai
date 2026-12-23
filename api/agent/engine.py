"""Recommendation engine.

The model the user picked in the chatbot (see :mod:`agent.providers`: GPT, Gemini,
Claude or a self-hosted Qwen) is asked to return a JSON object matching
:class:`RecommendResponse`. Recommended parameters are then re-validated against
the tool's own JSON schema before they leave the server.

A request only ever goes to the model the user picked. Qwen is the private
option: dataset metadata never leaves infrastructure we control.

QC thresholds: before the model is asked, :mod:`agent.qc_evidence` works each one
out from reference tables, the dataset's metadata and its per-cell numbers. The
model gets that as evidence and must show its steps. A threshold with no evidence
keeps the tool default, whatever the model says (``_apply_evidence``).

Fallback path: if the picked model has no API key configured (or the call
fails), a schema-default + metadata heuristic produces a usable recommendation
so the whole feature is testable offline.

The engine is deliberately behind a single ``recommend`` function so it can later
be swapped for a Deep-Agents pipeline without touching the router or the UI.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from schemas.agent_schemas import (
    ChatMessage, PrefillAction, RecommendContext, RecommendResponse,
)
from agent import catalog, grounding, prompt_log, providers, qc_evidence
from agent.providers import Provider

_SYSTEM = (
    "You are an expert bioinformatician embedded in the OSCB single-cell analysis "
    "platform. You help users configure a data-processing tool by recommending "
    "concrete parameter VALUES for the tool they are currently setting up. You do "
    "not run anything — you only recommend settings the user can review and apply.\n"
    "Base your choices on the dataset characteristics, the parameter schema and the "
    "tool notes provided. Change a value from its default when the dataset gives a "
    "reason to, and keep the default otherwise; say why for each value you change. "
    "If the dataset looks unsuitable for this tool (for example already processed, "
    "or not raw counts when the tool needs them), say so plainly in the `reply`."
)

_RESPONSE_INSTRUCTIONS = """\
Respond with a single JSON object, no markdown fences, of exactly this shape:
{{
  "reply": "<short markdown explanation for the user>",
  "actions": [
    {{
      "type": "prefill_form",
      "category": "{category}",
      "method": "{method}",
      "parameters": {{ ... }},
      "rationale": "<why each changed value was chosen>"
    }}
  ]
}}
`parameters` MUST mirror the form structure: tunable settings for this tool go
under the "{group_key}" key (an object), and any top-level settings go directly in
`parameters`. Only include keys that appear in the schema below. Use the exact
allowed values for enum fields. `use_default` is set automatically; leave it out.

{schema_text}
"""

_EVIDENCE_INSTRUCTIONS = """\
## Evidence for the QC thresholds
The platform worked out each QC threshold below from reference tables, the
dataset's metadata and its own per-cell numbers. Work through the thresholds one
at a time, step by step:
1. Read the evidence for the threshold.
2. Use the evidence value. Change it only when the dataset description or the
   user's message gives a concrete reason, and state that reason.
3. When the evidence source is `default`, keep the tool default. Never choose a
   value that no evidence supports.
In `reply`, walk through the thresholds briefly and in order, saying where each
value comes from (reference table, calculation, the dataset's own distribution,
or the tool default) and quoting the numbers from the evidence.

Add this key to the JSON object, with one entry per threshold:
"steps": [{{"parameter": "<name>", "value": <value>, "source": "reference | calculated | from data | default", "reasoning": "<your steps, in order>"}}]

{evidence}
"""

# Room for Claude's thinking plus the JSON answer; the answer itself is short.
_CLAUDE_MAX_TOKENS = 16000


def _dump(model) -> Dict[str, Any]:
    """Pydantic v2 ``model_dump()`` with a v1 ``dict()`` fallback."""
    return model.model_dump() if hasattr(model, "model_dump") else model.dict()


def _parse_json(raw: str) -> Dict[str, Any]:
    """Parse the model's JSON reply, tolerating <think> blocks, markdown fences or
    stray text around the object (not every model has a strict JSON mode)."""
    raw = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.DOTALL).strip()
    try:
        return json.loads(raw or "{}")
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start != -1 and end > start:
            return json.loads(raw[start:end + 1])
        raise


# --------------------------------------------------------------------------- #
# Heuristic fallback
# --------------------------------------------------------------------------- #
def _offline_note(reason: str) -> str:
    return f"*(Generated offline from schema defaults — {reason})*"


def _no_key_reason(p: Provider) -> str:
    return (f"no API key is set for {providers.label(p)}. Set `{p.key_env}` on the API "
            "service to use it.")


# 429 rate limit, 503 unavailable (e.g. Gemini "high demand"), 529 Anthropic overloaded.
_BUSY_STATUSES = {429, 503, 529}


def _failed_reason(p: Provider, exc: Optional[Exception] = None) -> str:
    if p.key == "qwen":
        return (f"the local Qwen model could not be reached. Check that Ollama is running "
                f"and `{p.model}` is pulled.")
    status = getattr(exc, "status_code", None)
    if status in _BUSY_STATUSES:
        return (f"{providers.label(p)} is overloaded or rate-limited right now (HTTP {status}). "
                "Try again in a minute or pick another model.")
    return f"the request to {providers.label(p)} failed; see the API service logs."


def _heuristic(desc: Dict[str, Any], context: RecommendContext,
               meta: Dict[str, Any], note: str,
               evidence: Optional[List[Dict[str, Any]]] = None) -> RecommendResponse:
    group_key = desc.get("group_key")
    params: Dict[str, Any] = {}
    group: Dict[str, Any] = {}

    # Start from schema defaults.
    for p in desc.get("group_params", []):
        if p.get("default") is not None:
            group[p["name"]] = p["default"]
    for p in desc.get("top_params", []):
        if p.get("default") is not None:
            params[p["name"]] = p["default"]

    notes: List[str] = []

    # QC thresholds: the values worked out from references and the data.
    for r in evidence or []:
        group[r["parameter"]] = r["value"]
        if r["source"] != qc_evidence.DEFAULT:
            notes.append(f"{r['parameter']} = {r['value']} ({r['source']})")
    # Check the schema, not `params`: these fields have no default, so they are
    # never in `params` yet.
    top_names = {p["name"] for p in desc.get("top_params", [])}
    if grounding.species_name(meta) and "species" in top_names:
        params["species"] = grounding.species_name(meta)
        notes.append(f"species set from dataset ({params['species']})")
    if grounding.organ_part(meta) and "organ_part" in top_names:
        params["organ_part"] = grounding.organ_part(meta)

    if group_key and group:
        params[group_key] = group

    params = catalog.validate_and_filter(context.category, context.method, params)
    params, steps = _apply_evidence(desc, params, evidence or [], [], context.focus)
    params = _sync_use_default(desc, params)
    reply = (
        f"Here are recommended parameters for **{context.method}**. "
        + ("Adjustments: " + "; ".join(notes) + "." if notes
           else "These follow the tool defaults (no dataset metadata was available to refine them).")
        + "\n\n" + note
    )
    action = PrefillAction(
        category=context.category, method=context.method,
        parameters=params, rationale="; ".join(notes) or "Schema defaults for this tool.",
    )
    return RecommendResponse(reply=reply, actions=[action], source="heuristic", model=None, steps=steps)


def _apply_evidence(desc: Optional[Dict[str, Any]], params: Dict[str, Any],
                    evidence: List[Dict[str, Any]], model_steps: List[Any],
                    focus: Optional[List[str]]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Hold the recommended QC thresholds to the evidence, and keep only ``focus``.

    A threshold without evidence keeps the tool default, whatever the model said.
    One with evidence takes the evidence value when the model left it out; a
    different value from the model is kept, with its reason noted for the user.
    Returns the parameters and one step entry per threshold.
    """
    group_key = (desc or {}).get("group_key")
    group = params.setdefault(group_key, {}) if group_key else params
    reasons = {s.get("parameter"): s.get("reasoning") for s in model_steps if isinstance(s, dict)}
    steps: List[Dict[str, Any]] = []
    for r in evidence:
        name = r["parameter"]
        if focus and name not in focus:
            continue
        proposed, note = group.get(name), None
        if r["source"] == qc_evidence.DEFAULT:
            if proposed is not None and proposed != r["value"]:
                note = (f"The model proposed {proposed} without evidence for it, so the default "
                        f"({r['value']}) is kept.")
            group[name] = r["value"]
        elif proposed is None:
            group[name] = r["value"]
        elif proposed != r["value"]:
            reason = reasons.get(name)
            note = f"The model chose {proposed} instead of {r['value']}" + (f": {reason}" if reason else ".")
        steps.append({**r, "value": group[name], "note": note})

    if focus:
        keep = set(focus)
        if group_key:
            params = {group_key: {k: v for k, v in group.items() if k in keep}}
        else:
            params = {k: v for k, v in params.items() if k in keep}
    elif group_key and not group:
        params.pop(group_key)
    return params, steps


def _sync_use_default(desc: Optional[Dict[str, Any]], params: Dict[str, Any]) -> Dict[str, Any]:
    """Set `use_default` from the recommended values instead of trusting the model.

    The backend ignores `use_default`; in the UI it is a "reset to defaults" switch
    (toolsDetailsComponent.js). A recommendation that changes values but says
    use_default=true could later be reset to defaults by the form, so it is true
    only when the recommendation covers every defaulted setting and leaves all of
    them at their defaults.
    """
    if not desc or not desc.get("group_key"):
        return params
    group = params.get(desc["group_key"])
    names = {p["name"] for p in desc.get("group_params", [])}
    if "use_default" not in names or not isinstance(group, dict):
        return params
    defaults = {p["name"]: p["default"] for p in desc["group_params"]
                if p.get("default") is not None and p["name"] != "use_default"}
    covers_all = all(name in group for name in defaults)
    unchanged = all(group[name] == value for name, value in defaults.items() if name in group)
    group["use_default"] = covers_all and unchanged
    return params


# --------------------------------------------------------------------------- #
# LLM path
# --------------------------------------------------------------------------- #
def _build_prompt(messages: List[ChatMessage], context: RecommendContext,
                  desc: Optional[Dict[str, Any]], meta: Dict[str, Any],
                  evidence_text: Optional[str] = None) -> Tuple[str, List[Dict[str, str]]]:
    """The system prompt and the user/assistant turns, shared by every provider."""
    sys_parts = [_SYSTEM, "\n## Dataset\n" + grounding.summarize_metadata(meta)]
    if desc is not None:
        sys_parts.append("\n## Task\n" + _RESPONSE_INSTRUCTIONS.format(
            category=context.category, method=context.method,
            group_key=desc.get("group_key") or "parameters",
            schema_text=_schema_section(context, desc),
        ))
        if evidence_text:
            sys_parts.append("\n" + _EVIDENCE_INSTRUCTIONS.format(evidence=evidence_text))
        if context.focus:
            sys_parts.append(
                "\n## Scope\nThe user asked only about: " + ", ".join(context.focus) + ". Answer "
                "only about these, and put only these in `parameters` (and `steps`).")
    else:
        sys_parts.append(
            "\n## Task\nAnswer the user's single-cell analysis question. Respond with a "
            'JSON object {"reply": "<markdown answer>", "actions": []}.'
        )

    convo = [{"role": m.role, "content": m.content} for m in messages if m.role in ("user", "assistant")]
    if not any(m["role"] == "user" for m in convo) and desc is not None:
        convo.append({"role": "user",
                      "content": f"Recommend parameter values for {context.method}."})
    return "\n".join(sys_parts), convo


def _with_optional(create: Callable[..., Any], optional: Dict[str, Any], model: str):
    """Call ``create(**optional)``, dropping an optional setting the model rejects.

    Retrying without e.g. ``reasoning_effort`` uses the model's default, which may
    be slower; warn so a rejected setting doesn't go unnoticed.
    """
    optional = dict(optional)
    while True:
        try:
            return create(**optional)
        except TypeError:
            # An older SDK that doesn't know the argument at all.
            if not optional:
                raise
            optional.pop(next(iter(optional)))
        except Exception as exc:  # noqa: BLE001
            rejected = next((k for k in optional if k in str(exc)), None)
            if rejected is None:
                raise
            print(f"[agent.engine] WARNING: {model} rejected {rejected}={optional[rejected]!r}; "
                  "retrying without it. Check this model's settings in .env.")
            optional.pop(rejected)


def _call_openai(client, p: Provider, system: str, convo: List[Dict[str, str]],
                 log_call: Callable[[Dict[str, Any]], Dict[str, Any]]) -> str:
    """GPT, Gemini and Qwen: OpenAI Chat Completions (native or compatible API)."""
    messages = [{"role": "system", "content": system}] + convo

    def create(**extra):
        call = log_call({"reasoning_effort": extra.get("reasoning_effort"),
                         "response_format": extra.get("response_format"),
                         "sampling": p.sampling or None, "messages": messages})
        completion = _timed(call, lambda: client.chat.completions.create(
            model=p.model, messages=messages, **p.sampling, **extra))
        call["raw_response"] = completion.choices[0].message.content
        call["finish_reason"] = completion.choices[0].finish_reason
        if getattr(completion, "usage", None) is not None:
            call["usage"] = _dump(completion.usage)
        return completion

    optional = {"reasoning_effort": p.effort, "response_format": {"type": "json_object"}}
    completion = _with_optional(create, {k: v for k, v in optional.items() if v}, p.model)
    return completion.choices[0].message.content


def _call_anthropic(client, p: Provider, system: str, convo: List[Dict[str, str]],
                    log_call: Callable[[Dict[str, Any]], Dict[str, Any]]) -> str:
    """Claude: Anthropic Messages API. JSON comes from the prompt; `_parse_json`
    copes with fences. Thinking stays on (adaptive); effort sets how much."""
    def create(**extra):
        call = log_call({"reasoning_effort": (extra.get("output_config") or {}).get("effort"),
                         "messages": [{"role": "system", "content": system}] + convo})
        message = _timed(call, lambda: client.messages.create(
            model=p.model, max_tokens=_CLAUDE_MAX_TOKENS, system=system, messages=convo, **extra))
        call["raw_response"] = "".join(b.text for b in message.content if b.type == "text")
        call["finish_reason"] = message.stop_reason
        if getattr(message, "usage", None) is not None:
            call["usage"] = _dump(message.usage)
        return message

    optional = {"output_config": {"effort": p.effort}} if p.effort else {}
    message = _with_optional(create, optional, p.model)
    if message.stop_reason == "refusal":
        raise RuntimeError(f"{p.model} declined the request")
    return "".join(b.text for b in message.content if b.type == "text")


def _timed(call: Dict[str, Any], fn: Callable[[], Any]):
    started = time.time()
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        call["error"] = repr(exc)
        raise
    finally:
        call["latency_s"] = round(time.time() - started, 2)


def _llm(client, p: Provider, messages: List[ChatMessage], context: RecommendContext,
         desc: Optional[Dict[str, Any]], meta: Dict[str, Any],
         log: Optional[Dict[str, Any]] = None,
         evidence: Optional[List[Dict[str, Any]]] = None,
         evidence_text: Optional[str] = None) -> RecommendResponse:
    system, convo = _build_prompt(messages, context, desc, meta, evidence_text)

    def log_call(fields: Dict[str, Any]) -> Dict[str, Any]:
        # Record exactly what is sent and what comes back, for the prompt log.
        call = {"model": p.model, "api": p.api, **fields}
        if log is not None:
            log["llm_calls"].append(call)
        return call

    call_api = _call_anthropic if p.api == "anthropic" else _call_openai
    data = _parse_json(call_api(client, p, system, convo, log_call))

    raw_actions = [a for a in (data.get("actions") or []) if isinstance(a, dict)]
    if desc is not None and evidence and not raw_actions:
        # The thresholds were worked out anyway; offer them.
        raw_actions = [{"parameters": {}}]
    model_steps = data.get("steps") if isinstance(data.get("steps"), list) else []
    actions: List[PrefillAction] = []
    steps: List[Dict[str, Any]] = []
    for a in raw_actions:
        cleaned = catalog.validate_and_filter(context.category, context.method, a.get("parameters", {}) or {})
        cleaned, action_steps = _apply_evidence(desc, cleaned, evidence or [], model_steps, context.focus)
        steps = steps or action_steps
        actions.append(PrefillAction(
            category=context.category or a.get("category"),
            method=context.method or a.get("method"),
            parameters=_sync_use_default(desc, cleaned),
            rationale=a.get("rationale"),
        ))
    return RecommendResponse(
        reply=data.get("reply", "").strip() or "Here is my recommendation.",
        actions=actions,
        source=p.source if desc is not None else "chat",
        model=p.model,
        steps=steps,
    )


def _schema_section(context: RecommendContext, desc: Dict[str, Any]) -> str:
    text = "## Parameter schema\n" + catalog.prompt_text(desc)
    notes = catalog.guidance_text(context.category, context.method)
    if notes:
        text += "\n\n## Tool notes (how this tool actually uses its parameters)\n" + notes
    return text


class ModelUnavailable(Exception):
    """The picked model has no key or its call failed; the message says which, for the user."""


def complete_json(p: Provider, system: str, user: str, log: Dict[str, Any]) -> Dict[str, Any]:
    """One request for a JSON answer from provider ``p``, recorded in ``log["llm_calls"]``.

    Used for answers other than parameter recommendations (e.g. the QC group
    summary). Raises :class:`ModelUnavailable` instead of falling back, because
    there's no offline version of such an answer.
    """
    client = providers.make_client(p)
    if client is None:
        raise ModelUnavailable(_no_key_reason(p) if p.key_env and not providers.read_key(p)
                               else _failed_reason(p))

    def log_call(fields: Dict[str, Any]) -> Dict[str, Any]:
        call = {"model": p.model, "api": p.api, **fields}
        log.setdefault("llm_calls", []).append(call)
        return call

    call_api = _call_anthropic if p.api == "anthropic" else _call_openai
    try:
        return _parse_json(call_api(client, p, system, [{"role": "user", "content": user}], log_call))
    except Exception as exc:  # noqa: BLE001
        print(f"[agent.engine] {p.model} call failed ({exc}).")
        raise ModelUnavailable(_failed_reason(p, exc)) from exc


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #
def recommend(messages: List[ChatMessage], context: RecommendContext,
              model: Optional[str] = None) -> RecommendResponse:
    """Answer one recommend request and append it to the prompt log.

    ``model`` is the chatbot dropdown value ("gpt", "gemini", "claude", "qwen");
    a missing or unknown value uses the default provider.
    """
    context = context or RecommendContext()
    provider = providers.get(model)
    log: Dict[str, Any] = {
        "id": uuid.uuid4().hex[:8],
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "selected_model": model,
        "provider": provider.key,
        "context": _dump(context),
        "messages_from_ui": [_dump(m) for m in messages],
        "llm_calls": [],
    }
    started = time.time()
    try:
        response = _recommend(messages, context, provider, log)
        log["result"] = _dump(response)
        return response
    except Exception as exc:
        log["error"] = repr(exc)
        raise
    finally:
        log["duration_s"] = round(time.time() - started, 2)
        prompt_log.write(log)


def _qc_evidence(context: RecommendContext, desc: Optional[Dict[str, Any]],
                 meta: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """QC thresholds worked out from references and the data (agent/qc_evidence.py);
    nothing for other categories."""
    if desc is None or context.category != "quality_control":
        return [], None
    try:
        metrics = qc_evidence.dataset_metrics(context.datasetId)
        evidence = qc_evidence.derive(context.method, desc, meta, metrics)
        return evidence, qc_evidence.prompt_text(evidence, metrics)
    except Exception as exc:  # noqa: BLE001 - recommend without it rather than fail
        print(f"[agent.engine] QC evidence failed: {exc!r}")
        return [], None


def _recommend(messages: List[ChatMessage], context: RecommendContext,
               p: Provider, log: Dict[str, Any]) -> RecommendResponse:
    meta = grounding.get_dataset_metadata(context.datasetId)
    desc = catalog.describe_tool(context.category, context.method) if context.category and context.method else None
    evidence, evidence_text = _qc_evidence(context, desc, meta)
    if evidence:
        log["evidence"] = evidence

    # Only the picked provider is ever called; on failure we fall back to the
    # offline heuristic, never to a different provider.
    client = providers.make_client(p)
    if client is None:
        reason = _no_key_reason(p) if p.key_env and not providers.read_key(p) else _failed_reason(p)
    else:
        try:
            return _llm(client, p, messages, context, desc, meta, log=log,
                        evidence=evidence, evidence_text=evidence_text)
        except Exception as exc:  # noqa: BLE001 - fall back rather than 500
            print(f"[agent.engine] {p.model} call failed ({exc}); falling back to heuristic.")
            reason = _failed_reason(p, exc)

    if desc is not None:
        return _heuristic(desc, context, meta, note=_offline_note(reason), evidence=evidence)

    # No schema and no LLM: we can only acknowledge.
    return RecommendResponse(
        reply=(f"The AI assistant could not answer: {reason} There's also no tool context "
               "to recommend parameters for. Open a specific tool and use **Recommend "
               "parameters** to get schema-based suggestions."),
        actions=[], source="unavailable",
    )
