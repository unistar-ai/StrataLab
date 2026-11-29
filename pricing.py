"""Versioned API price presets used for audit estimates and local savings."""

PRICING_PRESETS = {
    "qwen38_cn": {
        "version": "2026-11-20",
        "label": "Qwen3.8-Flash 北京",
        "cny": {"cache_hit": 0.1, "cache_miss": 0.8, "output": 2.7},
        "usd": {"cache_hit": 0.014, "cache_miss": 0.113, "output": 0.382},
    },
    "qwen38_intl": {
        "version": "2026-11-20",
        "label": "Qwen3.8-Flash 国际",
        "cny": {"cache_hit": 0.117, "cache_miss": 1.094, "output": 3.427},
        "usd": {"cache_hit": 0.016, "cache_miss": 0.15, "output": 0.47},
    },
    "deepseek_peak": {
        "version": "2026-11-24",
        "label": "DeepSeek V4.1 Flash 高峰",
        "cny": {"cache_hit": 0.04, "cache_miss": 2, "output": 8},
        "usd": {"cache_hit": 0.006, "cache_miss": 0.3, "output": 1.2},
    },
    "deepseek_offpeak": {
        "version": "2026-11-24",
        "label": "DeepSeek V4.1 Flash 闲时",
        "cny": {"cache_hit": 0.02, "cache_miss": 1, "output": 4},
        "usd": {"cache_hit": 0.003, "cache_miss": 0.15, "output": 0.6},
    },
}

LEGACY_PRICING_ID = "legacy_deepseek_peak"
LEGACY_PRICING = {
    "version": "2026-10-24",
    "label": "旧版 DeepSeek Flash 峰价",
    "cny": {"cache_hit": 0.04, "cache_miss": 2, "output": 8},
    "usd": {"cache_hit": 0.006, "cache_miss": 0.3, "output": 1.2},
}
DEFAULT_ESTIMATE_PRICING = "qwen38_cn"
QUOTA_PRICING = "deepseek_peak"


def get_pricing(pricing_id):
    if pricing_id == LEGACY_PRICING_ID:
        return LEGACY_PRICING
    return PRICING_PRESETS.get(pricing_id)


def cost(prompt_tokens, cached_tokens, completion_tokens, currency, pricing_id):
    preset = get_pricing(pricing_id)
    if preset is None or currency not in ("CNY", "USD"):
        return 0.0
    rates = preset["usd" if currency == "USD" else "cny"]
    prompt = max(0, int(prompt_tokens or 0))
    cached = min(prompt, max(0, int(cached_tokens or 0)))
    uncached = max(0, prompt - cached)
    completion = max(0, int(completion_tokens or 0))
    return (cached * rates["cache_hit"] + uncached * rates["cache_miss"]
            + completion * rates["output"]) / 1_000_000


def public_presets():
    return [{"id": key, "label": value["label"], "version": value["version"],
             "cny": value["cny"], "usd": value["usd"]}
            for key, value in PRICING_PRESETS.items()]
