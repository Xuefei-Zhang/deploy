"""Model alias mapping for proxy layers.

Maps frontend model aliases (e.g. "claude-opus-4-8") to actual backend model names.
Default is the detected backend model.

This is the single source of truth — both cc-switch-proxy and litellm config
generation use this module.
"""

# ── Default fallback ─────────────────────────────────────────────────────────
DEFAULT_MODEL = "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"

# ── Alias → backend mapping ──────────────────────────────────────────────────
# All claude-* aliases map to the same backend model.
# Update via update_model_map() after auto-detection.
MODEL_MAP = {
    "claude-fable-5": DEFAULT_MODEL,
    "claude-haiku-4-5": DEFAULT_MODEL,
    "claude-haiku-4-5-20251001": DEFAULT_MODEL,
    "claude-opus-4-0": DEFAULT_MODEL,
    "claude-opus-4-1": DEFAULT_MODEL,
    "claude-opus-4-1-20250805": DEFAULT_MODEL,
    "claude-opus-4-20250514": DEFAULT_MODEL,
    "claude-opus-4-5": DEFAULT_MODEL,
    "claude-opus-4-5-20251101": DEFAULT_MODEL,
    "claude-opus-4-6": DEFAULT_MODEL,
    "claude-opus-4-6-fast": DEFAULT_MODEL,
    "claude-opus-4-7": DEFAULT_MODEL,
    "claude-opus-4-7-fast": DEFAULT_MODEL,
    "claude-opus-4-8": DEFAULT_MODEL,
    "claude-opus-4-8-fast": DEFAULT_MODEL,
    "claude-opus-4-8[1m]": DEFAULT_MODEL,
    "claude-sonnet-4-0": DEFAULT_MODEL,
    "claude-sonnet-4-20250514": DEFAULT_MODEL,
    "claude-sonnet-4-5": DEFAULT_MODEL,
    "claude-sonnet-4-5-20250929": DEFAULT_MODEL,
    "claude-sonnet-4-6": DEFAULT_MODEL,
    "claude-sonnet-5": DEFAULT_MODEL,
}


def resolve_model(requested: str) -> str:
    """Resolve a requested model alias to the actual backend model name.

    Known aliases are mapped directly; everything else falls back to
    DEFAULT_MODEL (the detected backend).
    """
    return MODEL_MAP.get(requested, DEFAULT_MODEL)


def update_model_map(backend_model: str) -> None:
    """Update MODEL_MAP with a new backend model name.

    Call this after backend auto-detection to point all aliases to the
    actual running model.
    """
    for key in MODEL_MAP:
        MODEL_MAP[key] = backend_model
    global DEFAULT_MODEL
    DEFAULT_MODEL = backend_model
