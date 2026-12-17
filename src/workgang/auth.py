"""How Claude Code sessions authenticate: `[claude] auth` and the settings that go with it.

Modes:
  "api_key"       ANTHROPIC_API_KEY from the environment (default).
  "subscription"  your own claude.ai login; personal use only.
  "endpoint"      any Anthropic-compatible endpoint: `base_url` plus the key held in the environment
                  variable named by `api_key_env` (LiteLLM, OpenRouter, a company gateway...).
  "local"         a local Anthropic-compatible server (Ollama, LM Studio, llama.cpp); no key needed,
                  `model` is required.

Keys are never stored in config.toml: only the name of the environment variable that holds one.
Every mode refuses to start sessions when something is missing, rather than falling back to another login.
"""
from __future__ import annotations

import os
from typing import Any

MODES = ("api_key", "subscription", "endpoint", "local")
LOCAL_DEFAULT_URL = "http://localhost:11434"   # Ollama
HEADERS = ("bearer", "x-api-key")
# Claude Code picks these per task (background work, sub-agents...). A local server only has the model
# you named, so point every one of them at it.
_MODEL_VARS = ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
               "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL")
# Never let these leak from Workgang's own environment into a session aimed at another endpoint.
_CLEARED = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
            "CLAUDE_CODE_USE_FOUNDRY")


def mode(cfg: Any) -> str:
    return str(cfg.get("claude.auth", "api_key") or "api_key")


def _base_url(cfg: Any) -> str:
    url = str(cfg.get("claude.base_url", "") or "").strip()
    if not url and mode(cfg) == "local":
        url = LOCAL_DEFAULT_URL
    return url.rstrip("/")


def problem(cfg: Any) -> str | None:
    """Why sessions can't start with this configuration, or None when they can."""
    m = mode(cfg)
    if m not in MODES:
        return f"claude.auth is {m!r}; use one of {', '.join(MODES)}"
    if m == "api_key":
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return ("ANTHROPIC_API_KEY isn't set, so no sessions can start. Set it in the environment you run "
                    "Workgang from, or set claude.auth in .workgang/config.toml")
        return None
    if m == "subscription":
        return None
    url = _base_url(cfg)
    if not url:
        return "claude.auth is 'endpoint' but claude.base_url isn't set"
    if not url.startswith(("http://", "https://")):
        return f"claude.base_url must start with http:// or https:// (got {url!r})"
    if url.endswith("/v1"):
        return "claude.base_url must not end in /v1: Claude Code adds /v1/messages itself"
    header = str(cfg.get("claude.auth_header", "bearer") or "bearer")
    if header not in HEADERS:
        return f"claude.auth_header is {header!r}; use 'bearer' or 'x-api-key'"
    var = str(cfg.get("claude.api_key_env", "") or "")
    if m == "endpoint":
        if not var:
            return ("claude.auth is 'endpoint' but claude.api_key_env isn't set: name the environment "
                    "variable that holds the endpoint's key")
        if not os.environ.get(var):
            return f"claude.api_key_env names {var}, but {var} isn't set in Workgang's environment"
    if m == "local":
        if not cfg.get("claude.model"):
            return "claude.auth is 'local' but claude.model isn't set: name the model your local server runs"
        if var and not os.environ.get(var):
            return f"claude.api_key_env names {var}, but {var} isn't set in Workgang's environment"
    return None


def session_env(cfg: Any) -> dict[str, str]:
    """Environment overrides for a Claude Code process (agent session or take-over terminal)."""
    m = mode(cfg)
    if m not in ("endpoint", "local"):
        return {}
    env = {k: "" for k in _CLEARED}
    env["ANTHROPIC_BASE_URL"] = _base_url(cfg)
    var = str(cfg.get("claude.api_key_env", "") or "")
    key = os.environ.get(var, "") if var else ""
    if m == "local" and not key:
        key = "local"           # local servers ignore it, but Claude Code wants a credential to send
    header = str(cfg.get("claude.auth_header", "bearer") or "bearer")
    env["ANTHROPIC_API_KEY" if header == "x-api-key" else "ANTHROPIC_AUTH_TOKEN"] = key
    model = str(cfg.get("claude.model", "") or "")
    if m == "local":
        env.update({k: model for k in _MODEL_VARS})
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"   # nothing else leaves the machine
    return env


def tracks_cost(cfg: Any) -> bool:
    """False for local models: Claude Code prices tokens at Anthropic's rates, which means nothing there."""
    return mode(cfg) != "local"


def describe(cfg: Any) -> str:
    m = mode(cfg)
    if m == "api_key":
        return "API key (ANTHROPIC_API_KEY, pay per token)"
    if m == "subscription":
        return "Your claude.ai login (personal use only)"
    if m == "endpoint":
        return f"Custom endpoint {_base_url(cfg)} (key from {cfg.get('claude.api_key_env') or '?'})"
    if m == "local":
        return f"Local model {cfg.get('claude.model') or '?'} at {_base_url(cfg)}"
    return m
