"""Cost provenance for recorded usage (T43): where each run's cost figure came from, and Workgang's own estimate.

Every run's cost carries one of four source labels:

``reported``
    The backend reported the figure (Claude Code's ``total_cost_usd``, a fake's ``cost`` step).
``estimated``
    The backend reported no cost, but token counts and a model this price table knows: Workgang priced them.
``unavailable``
    Neither: the cost is unknown. It is recorded as NULL, never as 0, and totals list it separately.
``local``
    A local model (``claude.auth = "local"``): nothing is billed, so the cost is 0 by definition.

The price table ships with Workgang as ``prices.json`` (USD per million tokens) and carries a ``version``. Each
estimate records the version and time it was made, so :func:`workgang.ledger.recalculate` can re-price recorded
usage with a newer table: estimates change, reported figures never do.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

REPORTED, ESTIMATED, UNAVAILABLE, LOCAL = "reported", "estimated", "unavailable", "local"
COST_SOURCES = (REPORTED, ESTIMATED, UNAVAILABLE, LOCAL)
# the backend-level labels of protocol.Usage.cost_source (T38/T39) that mean "the backend reported it"
_BACKEND_REPORTED = ("backend", REPORTED)
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
# price-table keys for each token field
_RATE_KEYS = {"input_tokens": "input", "output_tokens": "output", "cache_read_tokens": "cache_read",
              "cache_write_tokens": "cache_write"}
BUNDLED = Path(__file__).with_name("prices.json")


@dataclass(frozen=True)
class ModelPrice:
    input: float
    output: float
    cache_read: float
    cache_write: float


@dataclass(frozen=True)
class PriceTable:
    version: str
    models: dict[str, ModelPrice]
    aliases: dict[str, str] = field(default_factory=dict)
    currency: str = "USD"

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PriceTable":
        if not str(d.get("version") or "").strip():
            raise ValueError("a price table needs a version")
        models = {}
        for name, p in (d.get("models") or {}).items():
            inp = float(p["input"])
            models[str(name).lower()] = ModelPrice(
                input=inp, output=float(p["output"]),
                cache_read=float(p.get("cache_read", inp * 0.1)), cache_write=float(p.get("cache_write", inp * 1.25)))
        aliases = {str(k).lower(): str(v).lower() for k, v in (d.get("aliases") or {}).items()}
        return cls(version=str(d["version"]), models=models, aliases=aliases, currency=str(d.get("currency", "USD")))

    def price_for(self, model: str) -> ModelPrice | None:
        key = normalise_model(model)
        if not key:
            return None
        key = self.aliases.get(key, key)
        return self.models.get(key)

    def estimate(self, model: str, tokens: dict[str, int]) -> float | None:
        """USD for these token counts on ``model``; None when the model isn't in the table or there are no tokens."""
        price = self.price_for(model)
        if price is None or not any(int(tokens.get(k) or 0) for k in TOKEN_FIELDS):
            return None
        usd = sum(int(tokens.get(k) or 0) * getattr(price, rate) for k, rate in _RATE_KEYS.items()) / 1_000_000
        return round(usd, 6)


_DATE_SUFFIX = re.compile(r"(-|@)\d{8}$")
_BEDROCK_SUFFIX = re.compile(r"-v\d+(:\d+)?$")


def normalise_model(model: str) -> str:
    """A reported model id as a table key: lower case, without a provider prefix (``us.anthropic.``), a context
    marker (``[1m]``), a Bedrock version (``-v1:0``) or a snapshot date (``-20250929``, ``@20250929``)."""
    m = str(model or "").strip().lower()
    m = re.sub(r"\[[^\]]*\]$", "", m)
    if "anthropic." in m:
        m = m.rsplit("anthropic.", 1)[1]
    m = _BEDROCK_SUFFIX.sub("", m)
    m = _DATE_SUFFIX.sub("", m)
    return m


def load(path: str | Path | None = None) -> PriceTable:
    """The price table at ``path``, or the one that ships with Workgang."""
    if path is None:
        return bundled()
    return PriceTable.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


@lru_cache(maxsize=1)
def bundled() -> PriceTable:
    return PriceTable.from_dict(json.loads(BUNDLED.read_text(encoding="utf-8")))


@dataclass
class CostRecord:
    """One run's usage with its cost provenance, as stored in the ``runs`` ledger."""
    cost_source: str = UNAVAILABLE
    cost_usd: float | None = None          # the figure that counts: reported, else estimated, 0 if local, else None
    reported_usd: float | None = None      # what the backend reported (never changed by re-pricing)
    estimate_usd: float | None = None      # Workgang's estimate from tokens, when the model is priced
    price_version: str = ""
    priced_at: float | None = None
    backend: str = ""
    auth_mode: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def columns(self) -> dict[str, Any]:
        """The ``runs`` columns this record fills (``model`` only when known, so the run's requested model stays)."""
        d = asdict(self)
        if not d["model"]:
            d.pop("model")
        return d

    def tokens(self) -> dict[str, int]:
        return {k: int(getattr(self, k) or 0) for k in TOKEN_FIELDS}


def _get(usage: Any, key: str, default: Any = None) -> Any:
    if isinstance(usage, dict):
        return usage.get(key, default)
    return getattr(usage, key, default)


def resolve(usage: Any, table: PriceTable | None = None, *, backend: str = "", auth_mode: str = "",
            now: float | None = None) -> CostRecord:
    """Label ``usage`` (a ``protocol.Usage`` or its dict) with where its cost comes from, and estimate it from the
    price table when the tokens and model allow. ``None`` usage (nothing was recorded) is ``unavailable``."""
    table = table or bundled()
    if usage is None:
        return CostRecord(backend=backend, auth_mode=auth_mode)
    rec = CostRecord(backend=str(_get(usage, "backend", "") or backend), auth_mode=str(_get(usage, "auth_mode", "") or auth_mode),
                     model=str(_get(usage, "model", "") or ""),
                     **{k: int(_get(usage, k, 0) or 0) for k in TOKEN_FIELDS})
    raw_cost = _get(usage, "cost_usd")
    source = str(_get(usage, "cost_source", "") or "")
    if rec.auth_mode == LOCAL or source == LOCAL:
        rec.cost_source, rec.cost_usd = LOCAL, 0.0
        return rec
    est = table.estimate(rec.model, rec.tokens())
    if est is not None:
        rec.estimate_usd, rec.price_version, rec.priced_at = est, table.version, time.time() if now is None else now
    if raw_cost is not None and source in _BACKEND_REPORTED:
        rec.cost_source, rec.cost_usd, rec.reported_usd = REPORTED, float(raw_cost), float(raw_cost)
    elif est is not None:
        rec.cost_source, rec.cost_usd = ESTIMATED, est
    return rec


def combine(sources: dict[str, float] | dict[str, Any]) -> str:
    """One label for an aggregate of runs: the shared source, ``mixed``, or ``none`` when nothing ran."""
    present = [s for s in sources if s in COST_SOURCES]
    if not present:
        return "none"
    return present[0] if len(present) == 1 else "mixed"
