"""Redaction of secrets and prompt bodies in events and exports (review T2, section 8).

Two entry points, both walking JSON values and returning redacted copies:

- ``redact_secrets(obj)`` replaces secrets: values of secret-looking environment variables and of the variables
  named in ``security.env``, ``redact.env`` and the agent profiles' ``pass_env`` (snapshotted when the redactor
  is made), known key and token formats, ``NAME=value``/``name: value`` assignments to secret-looking names,
  ``Authorization`` headers, URL userinfo, secret query values and secret config values (``server.token``,
  webhook URLs, agent profiles' ``env`` tables ...). The store applies it when it writes an event (best effort)
  and evidence output and logs are redacted with it before they are stored (T126).
- ``redact_export(obj, prompts=False)`` applies the same rules again and, unless ``prompts`` is true, swaps
  prompt bodies (assistant and user text, tool input and output, briefings) for
  ``{"redacted": "prompt", "chars": N, "sha256": "<12 hex>"}``. Exports and diagnostics use it.

Both are idempotent: the ``[redacted:<kind>]`` markers are never matched again. Commit SHAs (40 or 64 hex
characters), ids, state names and file paths are never redacted, so timelines stay readable.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Callable, Iterable, Mapping

MARK = "[redacted"
ENV_NAME = re.compile(r"KEY|TOKEN|SECRET|PASS(WORD)?|CREDENTIAL|AUTH|COOKIE|PRIVATE", re.I)
MIN_SECRET_LEN = 8
_HEX_SHA = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")
# dictionary keys whose string values are secrets whatever they look like
SECRET_FIELDS = re.compile(
    r"^(?:proxy-)?authorization$|^(?:set-)?cookie$|^passw(?:or)?d$|^secret$|^client_secret$|^token$|"
    r"^(?:access|refresh|auth|id|bearer)_token$|^api[-_]?key$|^x-api-key$|^private_key$", re.I)

# (kind, pattern): the whole match becomes [redacted:<kind>]; order matters (specific before generic)
FORMATS: list[tuple[str, re.Pattern[str]]] = [
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
                               re.S)),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}")),
    ("openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("stripe_key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}")),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{30,}")),
    ("pypi_token", re.compile(r"\bpypi-[A-Za-z0-9_-]{50,}")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("google_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}")),
]
# (kind, pattern): group 1 is kept, group 2 (the secret) is replaced
VALUES: list[tuple[str, re.Pattern[str]]] = [
    ("authorization", re.compile(r"(\b(?:proxy-)?authorization[\"']?\s*[:=]\s*[\"']?)([^\"'\r\n,}]+)", re.I)),
    ("credential", re.compile(r"(\b(?:Bearer|Basic|token)\s+)([A-Za-z0-9._~+/=-]{8,})")),
    ("userinfo", re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@:\"'<>]+:[^/\s@\"'<>]+)(?=@)")),
    ("query", re.compile(r"([?&](?:token|access_token|auth|key|api_key|apikey|secret|password)=)([^&\s#\"'<>]+)",
                         re.I)),
]


# ``NAME=value`` / ``name: value`` / ``"name": "value"`` (also JSON escaped inside a string) where the name looks
# secret (T126). Quoted values may hold spaces; unquoted ones end at whitespace or punctuation.
_ASSIGN_NAME = r"(?<![\w.])(?P<name>[A-Za-z_][\w.-]*?)(?P<q1>\\?[\"'])?[ \t]*(?P<sep>[:=])[ \t]*"
ASSIGN_QUOTED = re.compile(_ASSIGN_NAME + r"(?P<q2>\\?[\"'])(?P<val>[^\"'\\\r\n]+)")
ASSIGN_BARE = re.compile(_ASSIGN_NAME + r"(?P<val>[^\s\"'\\,;}\]]+)")
_SECRET_WORDS = {"secret", "secrets", "password", "passwd", "pwd", "pass", "passphrase", "token", "credential",
                 "credentials", "apikey", "privatekey", "secretkey", "accesskey"}
_SECRET_PAIRS = {("api", "key"), ("access", "key"), ("private", "key"), ("auth", "key"), ("signing", "key"),
                 ("encryption", "key"), ("master", "key"), ("client", "secret")}
# a name ending in one of these names something about a secret (where it lives, how long it is), not the secret
_NOT_SECRET_TAIL = {"env", "name", "names", "file", "path", "dir", "url", "uri", "id", "type", "mode", "kind",
                    "length", "len", "min", "max", "count", "size", "limit", "ttl", "expiry", "expires", "header",
                    "field", "prefix", "helper", "command", "cmd", "source", "required", "policy", "hint", "tokens"}
_PLACEHOLDERS = {"true", "false", "null", "none", "nil", "undefined", "required", "optional", "redacted", "secret",
                 "password", "changeme", "example", "string", "unset"}
_DOTTED_NAME = re.compile(r"[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)+")


def _secret_name(name: str) -> bool:
    """``DATABASE_PASSWORD``, ``aws_secret_access_key``, ``apiKey``, ``GITLAB_TOKEN``: yes. ``max_tokens``,
    ``api_key_env``, ``token_url``, ``sort_key``: no."""
    words = [w for w in re.split(r"[_.\-]+", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()) if w]
    if not words or words[-1] in _NOT_SECRET_TAIL:
        return False
    return any(w in _SECRET_WORDS for w in words) or any(p in _SECRET_PAIRS for p in zip(words, words[1:]))


def _assigned_secret(m: re.Match[str], quoted: bool) -> bool:
    """Whether the value of a secret-named assignment is worth redacting: not a placeholder, reference, number,
    path, SHA or (unquoted) a piece of code."""
    val = m.group("val").strip()
    if not val or MARK in val or _is_sha(val) or not _secret_name(m.group("name")):
        return False
    if val.lower() in _PLACEHOLDERS or len(set(val)) == 1 or val[0] in "$%<{[(" or val.startswith(("~/", "./")):
        return False
    if val.startswith(("/", "\\")) or re.match(r"[A-Za-z]:[\\/]", val) or val.isdigit():
        return False
    if quoted:
        return len(val) >= 6
    if len(val) < MIN_SECRET_LEN or any(c in val for c in "()[]{}<>$") or _DOTTED_NAME.fullmatch(val):
        return False
    pre = m.group(0)[:m.start("val") - m.start()]
    if m.group("sep") == "=" and m.group("q1") is None and not any(c.isspace() for c in pre):
        return True   # NAME=value, as in a .env file or a shell: the value is the secret whatever it looks like
    # ``name: value`` / ``name = value``: prose and code use these too, so the value must look like a credential
    return any(c.isdigit() for c in val) or len(val) >= 24 or any(c in "+/=~-" for c in val)


def _redact_assignments(s: str) -> str:
    """Each pattern is searched by hand rather than with ``re.sub``: when a match isn't a secret, the search goes on
    from its value, so ``error: password=hunter22`` still finds the assignment inside the value."""
    for pat, quoted in ((ASSIGN_QUOTED, True), (ASSIGN_BARE, False)):
        out, pos, at = [], 0, 0
        while (m := pat.search(s, at)) is not None:
            if not _assigned_secret(m, quoted):
                at = m.start("val")
                continue
            name = m.group("name").lower()
            kind = "aws_secret" if "aws" in name and "secret" in name else "secret_value"
            out.append(s[pos:m.start("val")] + f"[redacted:{kind}]")
            pos = at = m.end()
        s = "".join(out) + s[pos:]
    return s


def _credential_like(value: str) -> bool:
    """Tells a token after "Bearer"/"Basic"/"token" from an English word ("token expiry")."""
    return (any(c.isdigit() for c in value) or any(c in "+/=_.~-" for c in value) or len(value) >= 24
            or any(c.isupper() for c in value[1:]))


def _is_sha(value: str) -> bool:
    return bool(_HEX_SHA.fullmatch(value))


def _env_secrets(environ: Mapping[str, str], extra_names: Iterable[str] = ()) -> dict[str, str]:
    """Secret-looking environment values worth redacting, by name. File paths and SHAs are not secrets."""
    extra = {n for n in extra_names if n}
    out: dict[str, str] = {}
    for name, value in environ.items():
        if not (ENV_NAME.search(name) or name in extra):
            continue
        value = (value or "").strip()
        if len(value) < MIN_SECRET_LEN or _is_sha(value) or value.lower() in ("true", "false"):
            continue
        # SSH_AUTH_SOCK, GIT_ASKPASS ...: paths, not secrets. Since Python 3.13, os.path.isabs on Windows is False
        # for a rooted path without a drive ("/tmp/x"), so rooted paths are checked separately.
        if os.path.isabs(value) or value.startswith(("/", "\\")) or value.isdigit():
            continue
        out[name] = value
    return out


def _config_secrets(cfg: Any) -> dict[str, str]:
    """Secret values from config: the server token, webhook URLs, keys (the keys ``config.redact`` hides)."""
    from .config import _secret_key

    out: dict[str, str] = {}

    def walk(data: Any, path: str) -> None:
        if isinstance(data, dict):
            for k, v in data.items():
                p = f"{path}.{k}" if path else str(k)
                if str(k).lower() == "env" and isinstance(v, dict):
                    for ek, ev in v.items():
                        if isinstance(ev, str) and len(ev) >= MIN_SECRET_LEN:
                            out[f"{p}.{ek}"] = ev
                elif _secret_key(str(k)) and isinstance(v, str) and len(v) >= MIN_SECRET_LEN:
                    out[p] = v
                else:
                    walk(v, p)
        elif isinstance(data, list):
            for v in data:
                walk(v, path)
    walk(getattr(cfg, "data", cfg) if cfg is not None else {}, "")
    return out


def env_names(cfg: Any) -> list[str]:
    """Environment variable names whose values are redacted whatever they look like (T126): ``redact.env``, the
    names restricted sessions get through ``security.env`` and each agent profile's ``pass_env``."""
    if cfg is None or not hasattr(cfg, "get"):
        return []
    names: list[str] = []
    for key in ("redact.env", "security.env"):
        v = cfg.get(key, []) or []
        names += [str(x) for x in v] if isinstance(v, (list, tuple)) else []
    agents = cfg.get("agents", {}) or {}
    if isinstance(agents, Mapping):
        for prof in agents.values():
            v = prof.get("pass_env") if isinstance(prof, Mapping) else None
            names += [str(x) for x in v] if isinstance(v, (list, tuple)) else []
    return [n for n in dict.fromkeys(names) if n]


class Redactor:
    """Redacts secrets from JSON values. ``literals`` maps a label to a secret value (env or config)."""

    def __init__(self, literals: Mapping[str, str] | None = None):
        # longest first, so a secret that contains another is replaced whole
        self.literals = sorted(((v, k) for k, v in (literals or {}).items() if v), key=lambda x: -len(x[0]))

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None, cfg: Any = None) -> "Redactor":
        names = env_names(cfg)
        lits = {f"env:{k}": v for k, v in _env_secrets(os.environ if environ is None else environ, names).items()}
        lits.update({f"config:{k}": v for k, v in _config_secrets(cfg).items()})
        return cls(lits)

    # ---- strings ----------------------------------------------------------------------------------
    def text(self, s: str) -> str:
        if not s:
            return s
        for value, label in self.literals:
            if value in s:
                s = s.replace(value, f"[redacted:{label}]")
        for kind, pat in FORMATS:
            s = pat.sub(lambda m, k=kind: m.group(0) if _is_sha(m.group(0)) else f"[redacted:{k}]", s)
        for kind, pat in VALUES:
            def sub(m: re.Match[str], k: str = kind) -> str:
                secret = m.group(2)
                if MARK in secret or _is_sha(secret.strip()) or not secret.strip():
                    return m.group(0)
                if k == "credential" and not _credential_like(secret):
                    return m.group(0)
                if k == "credential" and m.group(1).strip() == "token" and not any(c.isdigit() for c in secret):
                    return m.group(0)   # "token handoff_context_tokens" is prose, not a credential
                return f"{m.group(1)}[redacted:{k}]"
            s = pat.sub(sub, s)
        return _redact_assignments(s)

    # ---- JSON values ------------------------------------------------------------------------------
    def __call__(self, obj: Any) -> Any:
        return self.walk(obj)

    def walk(self, obj: Any, key: str = "") -> Any:
        if isinstance(obj, str):
            if key and SECRET_FIELDS.match(key) and obj and not obj.startswith(MARK) and not _is_sha(obj):
                return f"[redacted:field:{key.lower()}]"
            return self.text(obj)
        if isinstance(obj, dict):
            return {k: self.walk(v, str(k)) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.walk(v, key) for v in obj]
        return obj


# ---- prompt bodies (export only) -------------------------------------------------------------------
# event type -> payload fields that hold prompt bodies (what a session was told, said or saw)
PROMPT_FIELDS: dict[str, tuple[str, ...]] = {
    "assistant": ("text",), "thinking": ("text",), "user_message": ("text",), "user_answer": ("text",),
    "tool_use": ("input",), "tool_result": ("text",), "mail_delivered": ("text",), "nudge": ("text",),
    "result": ("text",), "run_start": ("message",), "handoff": ("summary",),
    "session": ("summary", "message", "text"),   # backend lifecycle events (T39): the model's last words
}
PROMPT_KEYS = {"pending_message", "briefing", "prompt"}   # prompt bodies wherever they appear


def prompt_stub(value: Any) -> dict[str, Any]:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    return {"redacted": "prompt", "chars": len(text),
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]}


def _is_stub(value: Any) -> bool:
    return isinstance(value, dict) and value.get("redacted") == "prompt"


def _strip_prompt_keys(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: (prompt_stub(v) if k in PROMPT_KEYS and v not in ("", None) and not _is_stub(v)
                    else _strip_prompt_keys(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_strip_prompt_keys(v) for v in obj]
    return obj


def _strip_prompts(obj: Any) -> Any:
    """Prompt bodies in events (dicts with ``type`` and ``payload``/``data``) and under PROMPT_KEYS anywhere."""
    if isinstance(obj, list):
        return [_strip_prompts(v) for v in obj]
    if not isinstance(obj, dict):
        return obj
    fields = PROMPT_FIELDS.get(obj.get("type", "")) if isinstance(obj.get("type"), str) else None
    out: dict[str, Any] = {}
    for k, v in obj.items():
        if fields and k in ("payload", "data") and isinstance(v, dict):
            v = {fk: (prompt_stub(fv) if fk in fields and fv not in ("", None) and not _is_stub(fv) else fv)
                 for fk, fv in v.items()}
            out[k] = _strip_prompt_keys(v)
        elif k in PROMPT_KEYS and v not in ("", None) and not _is_stub(v):
            out[k] = prompt_stub(v)
        else:
            out[k] = _strip_prompts(v)
    return out


# ---- module-level defaults ---------------------------------------------------------------------------
_default: Redactor | None = None


def default_redactor() -> Redactor:
    """A redactor over this process's environment, snapshotted on first use."""
    global _default
    if _default is None:
        _default = Redactor.from_env()
    return _default


def redact_secrets(obj: Any, redactor: Redactor | None = None) -> Any:
    return (redactor or default_redactor())(obj)


def redact_export(obj: Any, prompts: bool = False, redactor: Redactor | None = None) -> Any:
    """Secrets redacted again and, unless ``prompts`` is true, prompt bodies replaced by a size and hash.
    Secrets go first, so the hash is of the redacted text and cannot confirm a guessed secret."""
    out = redact_secrets(obj, redactor)
    return out if prompts else _strip_prompts(out)


def for_config(get_config: Callable[[], Any]) -> Callable[[Any], Any]:
    """The store's write-time redactor for an engine: environment snapshotted now, config secrets read
    from the current config (it can be reloaded), re-derived only when they change."""
    env = {f"env:{k}": v for k, v in _env_secrets(os.environ).items()}
    cache: dict[str, Any] = {"key": None, "redactor": Redactor(env)}

    def current() -> Redactor:
        cfg = get_config()
        lits = {f"config:{k}": v for k, v in _config_secrets(cfg).items()}
        names = env_names(cfg)
        lits.update({f"env:{k}": v for k, v in _env_secrets(
            {n: os.environ.get(n, "") for n in names}, names).items()})
        key = json.dumps(lits, sort_keys=True)
        if key != cache["key"]:
            cache["key"], cache["redactor"] = key, Redactor({**env, **lits})
        return cache["redactor"]

    def redact(obj: Any) -> Any:
        return current()(obj)
    redact.redactor = current   # type: ignore[attr-defined]
    return redact
