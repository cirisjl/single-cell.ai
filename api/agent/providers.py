"""The LLM providers a user can pick in the chatbot, and how to call each one.

The chatbot's model dropdown sends one of the keys below ("gpt", "gemini",
"claude", "qwen"). The same key picks the model for the free-form chat (Node,
``oscb-node/routes/chatRoutes.js``) and for Recommend parameters (this API), and
both read the same environment variables, so a selection always means one model.

GPT, Gemini and Qwen are called through the OpenAI SDK: Gemini and Ollama both
serve an OpenAI-compatible API. Claude is called through the Anthropic SDK.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


# Shared default for the hosted models; each provider can override it. "medium"
# is accepted by GPT-5.6, Gemini 3.x and Claude alike.
_EFFORT = os.getenv("AGENT_REASONING_EFFORT", "low")


@dataclass(frozen=True)
class Provider:
    key: str                  # value sent by the chatbot dropdown
    vendor: str               # shown in the dropdown label
    model: str
    api: str                  # "openai" (OpenAI-compatible) or "anthropic"
    source: str               # RecommendResponse.source for answers from this provider
    key_env: Optional[str]    # env var holding the API key; None when no key is needed
    secret: Optional[str]     # Docker secret file name under /run/secrets
    base_url: Optional[str] = None
    effort: Optional[str] = None
    timeout: float = 45.0
    sampling: Dict[str, Any] = field(default_factory=dict)


def _qwen_sampling() -> Dict[str, Any]:
    """Fixed sampling for Qwen so output doesn't depend on each model's Ollama preset.

    Qwen 3.5 ships with temperature=1 and presence_penalty=1.5, tuned for creative
    or thinking use. JSON constantly repeats tokens (quotes, colons, key names), so
    a presence penalty fights the format; a lower temperature keeps it consistent.
    """
    return {"temperature": _env_float("QWEN_TEMPERATURE", 0.3), "presence_penalty": 0}


PROVIDERS: Dict[str, Provider] = {
    "gpt": Provider(
        key="gpt", vendor="OpenAI",
        model=os.getenv("OPENAI_MODEL") or os.getenv("AGENT_MODEL") or "gpt-5.6-terra",
        api="openai", source="openai",
        key_env="OPENAI_API_KEY", secret="openai_api_key",
        # GPT-5.6 models accept none | low | medium | high | xhigh.
        effort=_EFFORT,
        timeout=_env_float("AGENT_TIMEOUT", 45),
    ),
    "gemini": Provider(
        key="gemini", vendor="Google",
        model=os.getenv("GEMINI_MODEL", "gemini-3.8-flash"),
        api="openai", source="gemini",
        key_env="GEMINI_API_KEY", secret="gemini_api_key",
        base_url=os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/"),
        # Gemini 3 accepts minimal | low | medium | high; thinking can't be turned off.
        effort=os.getenv("GEMINI_REASONING_EFFORT", _EFFORT),
        timeout=_env_float("AGENT_TIMEOUT", 45),
    ),
    "claude": Provider(
        key="claude", vendor="Anthropic",
        model=os.getenv("CLAUDE_MODEL", "claude-haiku-5-5"),
        api="anthropic", source="claude",
        key_env="ANTHROPIC_API_KEY", secret="anthropic_api_key",
        # Claude Haiku 5.5 accepts low | medium | high | xhigh | max (default medium).
        effort=os.getenv("CLAUDE_REASONING_EFFORT", _EFFORT),
        timeout=_env_float("AGENT_TIMEOUT", 45),
    ),
    # Self-hosted Qwen via Ollama, for datasets that must not leave our machines.
    # host.docker.internal reaches Ollama on the Docker host; override
    # OLLAMA_BASE_URL if it runs elsewhere (e.g. a GPU server).
    "qwen": Provider(
        key="qwen", vendor="Local, private",
        model=os.getenv("QWEN_MODEL", "qwen3.5:0.8b"),
        api="openai", source="qwen",
        key_env=None, secret=None,
        base_url=os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434/v1"),
        # "none" disables Qwen 3.5's thinking phase, which is slow on CPU.
        effort="none",
        # Local CPU inference is much slower than a hosted API, so allow longer.
        timeout=_env_float("QWEN_TIMEOUT", 180),
        sampling=_qwen_sampling(),
    ),
}

DEFAULT = "gpt"

# Display names for the dropdown. A model missing here is shown by its ID, so a
# changed *_MODEL setting is never shown under an old name.
_DISPLAY_NAMES = {
    "gpt-5.6-terra": "GPT-5.6 Terra",
    "gpt-5.6-luna": "GPT-5.6 Luna",
    "gemini-3.8-flash": "Gemini 3.8 Flash",
    "gemini-3.5-flash": "Gemini 3.5 Flash",
    "claude-haiku-5-5": "Claude Haiku 5.5",
}


def get(key: Optional[str]) -> Provider:
    """The provider for a dropdown value; unknown or missing values get the default."""
    return PROVIDERS.get(key or DEFAULT, PROVIDERS[DEFAULT])


def label(p: Provider) -> str:
    return f"{_DISPLAY_NAMES.get(p.model, p.model)} ({p.vendor})"


def listing() -> List[Dict[str, Any]]:
    """What the chatbot dropdown shows, in display order."""
    return [{"id": p.key, "vendor": p.vendor, "model": p.model, "label": label(p),
             "configured": p.key_env is None or read_key(p) is not None}
            for p in PROVIDERS.values()]


def read_key(p: Provider) -> Optional[str]:
    """API key from the env var, then ``<KEY_ENV>_FILE``, then the Docker secret."""
    if p.key_env is None:
        return None
    key = os.getenv(p.key_env)
    if key and key.strip():
        return key.strip()
    for path in (os.getenv(f"{p.key_env}_FILE"),
                 f"/run/secrets/{p.secret}", f"/run/secrets/{p.secret}.txt"):
        try:
            if path and os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as fh:
                    val = fh.read().strip()
                if val:
                    return val
        except OSError:
            continue
    return None


def make_client(p: Provider):
    """An SDK client for the provider, or None when its SDK or key is missing."""
    key = read_key(p)
    if p.key_env is not None and not key:
        return None
    try:
        if p.api == "anthropic":
            from anthropic import Anthropic  # imported lazily so the module loads without the dep
            return Anthropic(api_key=key, timeout=p.timeout, max_retries=0)
        from openai import OpenAI
    except ImportError:
        return None
    # max_retries=0 so a slow call fails over to the heuristic in one timeout
    # window instead of doubling. Ollama ignores the key, but the SDK needs one.
    return OpenAI(api_key=key or "ollama", base_url=p.base_url, timeout=p.timeout, max_retries=0)
