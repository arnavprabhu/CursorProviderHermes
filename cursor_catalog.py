"""Cursor model catalog: cached live list, context windows and reasoning-effort mapping.

The live list comes from the SDK (`Cursor.models.list`, account-specific) and is cached on disk so
hot paths (context length, effort mapping) never spawn anything. Model ids are Cursor's own
(``claude-opus-5-5``, ``gpt-5.5``, ``composer-2.5``), except Auto: Cursor's ``default`` is shown to
Hermes as ``cursor-auto`` (see ``AUTO_ID``). A Cursor model parameter
can be pinned in the id after ``@``: ``claude-opus-5-5@context=1m,fast=true``.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

try:
    from . import cursor_runtime as rt
except ImportError:  # flat import (tests, setup CLI)
    import cursor_runtime as rt

CACHE_TTL_S = 6 * 3600
DEFAULT_CONTEXT = 200_000

# Cursor Auto: Cursor picks the model per request (its catalog id is ``default``). Hermes sees it as
# ``cursor-auto``: a bare ``auto`` is Hermes' own "inherit / auto-detect" sentinel for auxiliary
# models, and ``default`` reads like a config placeholder. ``auto`` and ``default`` still resolve.
AUTO_ID = "cursor-auto"
CURSOR_AUTO_ID = "default"
AUTO_NOTE = "Auto: Cursor picks the model for each request"

# Shown when the live list is unavailable (logged out, runtime missing). Ids verified against the
# live catalog when this plugin was written; the live list always wins when it loads.
FALLBACK_MODELS = (
    AUTO_ID, "composer-2.5", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "gpt-5.5",
    "gpt-5.6-sol", "gemini-3.1-pro", "grok-4.7",
)
EFFORT_PARAMS = ("effort", "reasoning_effort", "reasoning")
_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_ALIASES = {"extra-high": "xhigh", "extra_high": "xhigh"}

_memo = {"mtime": None, "rows": None}

# Short names; Hermes resolves them via the profile's model_aliases, the client resolves them too.
ALIASES = {
    "auto": AUTO_ID,
    "composer": "composer-2.5",
    "opus": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-5",
    "haiku": "claude-haiku-5-5",
    "gpt": "gpt-5.5",
    "gemini": "gemini-3.1-pro",
    "grok": "grok-4.7",
}


def cache_path():
    return rt.state_dir() / "models.json"


def load_cached(max_age=None):
    path = cache_path()
    try:
        stat = path.stat()
    except OSError:
        return None
    if max_age is not None and time.time() - stat.st_mtime > max_age:
        return None
    if _memo["mtime"] == (str(path), stat.st_mtime) and _memo["rows"] is not None:
        return _memo["rows"]
    try:
        rows = json.loads(path.read_text(encoding="utf-8")).get("models")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(rows, list):
        return None
    _memo.update(mtime=(str(path), stat.st_mtime), rows=rows)
    return rows


def store(rows):
    path = cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"fetched_at": time.time(), "models": rows}), encoding="utf-8")
    tmp.replace(path)


def cursor_id(model_id):
    """Hermes-facing id -> the id Cursor's API expects (``cursor-auto`` -> ``default``)."""
    model_id = ALIASES.get(model_id, model_id)
    return CURSOR_AUTO_ID if model_id == AUTO_ID else model_id


def hermes_id(model_id):
    """Cursor catalog id -> the id Hermes shows and stores (``default`` -> ``cursor-auto``)."""
    return AUTO_ID if model_id == CURSOR_AUTO_ID else model_id


def split_model(model):
    """``id@k=v,k2=v2`` -> (Cursor id, {k: v})."""
    base, _, tail = (model or "").partition("@")
    base = cursor_id(base.strip())
    pins = {}
    for part in filter(None, (p.strip() for p in tail.split(","))):
        key, _, value = part.partition("=")
        if key.strip() and value.strip():
            pins[key.strip()] = value.strip()
    return base, pins


def find(model_id):
    for row in load_cached() or ():
        if row.get("id") == model_id:
            return row
    return None


def _parse_window(value):
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([km]?)\s*", str(value).lower())
    if not match:
        return None
    number, unit = float(match.group(1)), match.group(2)
    return int(number * {"k": 1_000, "m": 1_000_000, "": 1}[unit])


def context_length(model):
    model_id, pins = split_model(model)
    row = find(model_id)
    if row is None:
        return None
    defaults = dict(row.get("default_params") or [])
    value = pins.get("context") or defaults.get("context")
    if value is None:
        options = next((p.get("values") for p in row.get("parameters") or [] if p.get("id") == "context"), None)
        value = options[0] if options else None
    return _parse_window(value) if value is not None else DEFAULT_CONTEXT


def _normalize_effort(value):
    value = str(value or "").strip().lower()
    return _ALIASES.get(value, value)


def resolve_params(model, reasoning=None):
    """(cursor model id, [(param, value)]) for a request: pins from the id, then Hermes' reasoning
    setting mapped onto whichever effort/thinking parameter this model exposes (clamped down to
    the nearest value it offers, never escalated)."""
    model_id, pins = split_model(model)
    row = find(model_id)
    # Start from the model's default variant so an override never silently changes the other
    # parameters (the context window reported to Hermes is the default variant's).
    params = dict((row or {}).get("default_params") or []) if (pins or reasoning) else {}
    params.update(pins)
    if row is not None and isinstance(reasoning, dict) and reasoning:
        pinned = set(pins)  # an explicit @pin in the model id beats Hermes' reasoning setting
        offered = {p.get("id"): [str(v) for v in p.get("values") or []] for p in row.get("parameters") or []}
        disabled = reasoning.get("enabled") is False or _normalize_effort(reasoning.get("effort")) == "none"
        if disabled and "thinking" in offered and "false" in offered["thinking"] and "thinking" not in pinned:
            params["thinking"] = "false"
        effort_param = next((name for name in EFFORT_PARAMS if name in offered), None)
        wanted = "none" if disabled else _normalize_effort(reasoning.get("effort"))
        if effort_param and wanted and effort_param not in pinned:
            values = offered[effort_param]
            by_norm = {_normalize_effort(v): v for v in values}
            if wanted in by_norm:
                params[effort_param] = by_norm[wanted]
            elif wanted in _EFFORT_ORDER:
                rank = _EFFORT_ORDER.index(wanted)
                lower = [v for v in by_norm if v in _EFFORT_ORDER and _EFFORT_ORDER.index(v) <= rank]
                if lower:
                    params[effort_param] = by_norm[max(lower, key=_EFFORT_ORDER.index)]
        if (reasoning.get("enabled") is True and not disabled and "thinking" in offered
                and "true" in offered["thinking"] and "thinking" not in pinned):
            params["thinking"] = "true"
    return model_id, sorted(params.items())


def model_ids(rows=None):
    """Hermes-facing ids for the picker, Auto first (Cursor lists it wherever it likes)."""
    rows = rows if rows is not None else load_cached()
    ids = [hermes_id(row["id"]) for row in rows or () if isinstance(row, dict) and row.get("id")]
    return sorted(ids, key=lambda i: i != AUTO_ID)


# Cursor's models.list payload has no modality flags. Hermes attaches a user image only when
# vision support resolves to true; unknown is treated as text-only, so the screenshot never
# reaches the Cursor model. Look each Cursor id up in the first-party models.dev vendor.
# Composer 2.5 is absent from that catalog and was confirmed by a live Cursor SDK image request.
LIVE_VISION_MODELS = frozenset({"composer-2.5"})
_AUTO_IDS = frozenset({AUTO_ID, "auto", CURSOR_AUTO_ID, "default"})
_VENDOR_PREFIXES = (
    ("grok-", "xai"),
    ("claude-", "anthropic"),
    ("gpt-", "openai"),
    ("gemini-", "google"),
    ("kimi-", "moonshotai"),
    ("glm-", "zai"),
    ("muse-", "meta"),
    ("deepseek-", "deepseek"),
)
# Hermes provider ids that resolve to the same first-party catalogs. Kimi is omitted:
# Hermes maps it to kimi-for-coding, which does not list the moonshotai models Cursor serves.
_HERMES_PROVIDER = {
    "xai": "xai",
    "anthropic": "anthropic",
    "openai": "openai",
    "google": "google",
    "zai": "zai",
    "meta": "meta",
    "deepseek": "deepseek",
}
_models_dev_memo = {"key": None, "data": None}
_GLM_P_VERSION = re.compile(r"(\d)p(\d)")


def _hermes_home():
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:  # noqa: BLE001 - standalone tests have no Hermes install
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def _models_dev_registry():
    """models.dev JSON keyed by vendor. Cache file first, then Hermes fetch if available."""
    path = _hermes_home() / "models_dev_cache.json"
    try:
        stat = path.stat()
    except OSError:
        stat = None
    if stat is not None:
        key = (str(path), stat.st_mtime, stat.st_size)
        if _models_dev_memo["key"] == key and isinstance(_models_dev_memo["data"], dict):
            return _models_dev_memo["data"]
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and data:
            _models_dev_memo.update(key=key, data=data)
            return data
    try:
        from agent.models_dev import fetch_models_dev
        data = fetch_models_dev(allow_network=True)
    except Exception:  # noqa: BLE001 - offline tests and hosts without Hermes
        data = None
    if isinstance(data, dict) and data:
        _models_dev_memo.update(key=("fetch",), data=data)
        return data
    _models_dev_memo.update(key=None, data={})
    return {}


def _vendor_for(model_id):
    low = (model_id or "").lower()
    for prefix, vendor in _VENDOR_PREFIXES:
        if low.startswith(prefix):
            return vendor
    return None


def _catalog_slugs(model_id):
    """Cursor spellings that still mean the same first-party catalog id."""
    slugs = [model_id]
    repaired = _GLM_P_VERSION.sub(r"\1.\2", model_id) if model_id.startswith("glm-") else model_id
    if repaired not in slugs:
        slugs.append(repaired)
    if model_id.startswith("gemini-") and not model_id.endswith("-preview"):
        slugs.append(model_id + "-preview")
    return slugs


def _entry_supports_vision(entry):
    if not isinstance(entry, dict):
        return None
    modalities = entry.get("modalities")
    inputs = modalities.get("input") if isinstance(modalities, dict) else None
    if isinstance(inputs, list):
        return "image" in inputs
    if "attachment" in entry:
        return bool(entry.get("attachment"))
    return None


def _catalog_entry(models, slug):
    if slug in models:
        return models[slug]
    low = slug.lower()
    for key, entry in models.items():
        if str(key).lower() == low:
            return entry
    return None


def _catalog_supports_vision(model_id):
    vendor = _vendor_for(model_id)
    if not vendor:
        return None
    provider = _models_dev_registry().get(vendor)
    models = provider.get("models") if isinstance(provider, dict) else None
    if isinstance(models, dict):
        for slug in _catalog_slugs(model_id):
            verdict = _entry_supports_vision(_catalog_entry(models, slug))
            if verdict is not None:
                return verdict
    return _hermes_supports_vision(vendor, model_id)


def _hermes_supports_vision(vendor, model_id):
    """Hermes fill-gaps, such as a Claude slug models.dev has not indexed yet."""
    provider = _HERMES_PROVIDER.get(vendor)
    if not provider:
        return None
    try:
        from agent.models_dev import get_model_capabilities
    except ImportError:
        return None
    for slug in _catalog_slugs(model_id):
        try:
            caps = get_model_capabilities(provider, slug, allow_network=True)
        except Exception:  # noqa: BLE001 - a catalog miss must stay undeclared
            return None
        if caps is not None and caps.supports_vision is not None:
            return caps.supports_vision
    return None


def supports_vision(model):
    """True only when a live probe or the first-party catalog confirms image input."""
    raw = (model or "").strip()
    if not raw or raw in _AUTO_IDS:
        return False
    base, _pins = split_model(raw)
    if base in _AUTO_IDS or base == CURSOR_AUTO_ID:
        return False
    if base in LIVE_VISION_MODELS:
        return True
    return _catalog_supports_vision(base) is True


class _CapabilityMap(dict):
    """Resolve unseen Cursor ids at lookup time so a new catalog model does not need a plugin edit."""

    def _resolve(self, model):
        if dict.__contains__(self, model):
            return dict.__getitem__(self, model)
        if supports_vision(model):
            declared = {"supports_vision": True}
            dict.__setitem__(self, model, declared)
            return declared
        return None

    def get(self, model, default=None):
        found = self._resolve(model)
        return default if found is None else found

    def __getitem__(self, model):
        found = self._resolve(model)
        if found is None:
            raise KeyError(model)
        return found

    def __contains__(self, model):
        return self._resolve(model) is not None


def model_capabilities():
    """Per-model Hermes capability declarations, including picker aliases of vision models."""
    caps = _CapabilityMap()
    ids = set(FALLBACK_MODELS) | set(ALIASES) | set(ALIASES.values()) | set(LIVE_VISION_MODELS)
    ids.update(model_ids() or ())
    for model_id in ids:
        if supports_vision(model_id):
            dict.__setitem__(caps, model_id, {"supports_vision": True})
    return caps
