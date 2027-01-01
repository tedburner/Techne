"""Optional cost estimation from a bundled / user-overridable price table."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Optional

from usage_common import usage_home

BUNDLED = Path(__file__).resolve().parent.parent / "references" / "pricing.json"
EFFORT_SUFFIXES = ("-minimal", "-low", "-medium", "-high", "-max", "-xhigh", "-thinking")


class Pricing:
    def __init__(self, models: Dict[str, dict], source: str = ""):
        self.models = {k.lower(): v for k, v in models.items() if isinstance(v, dict)}
        self.source = source
        self._keys = sorted(self.models, key=len, reverse=True)

    def lookup(self, model: str) -> Optional[dict]:
        name = (model or "").strip().lower()
        if not name:
            return None
        if name in self.models:
            return self.models[name]
        base = name
        for suffix in EFFORT_SUFFIXES:
            if base.endswith(suffix) and base[:-len(suffix)] in self.models:
                return self.models[base[:-len(suffix)]]
        for key in self._keys:
            if name.startswith(key):
                rest = name[len(key):]
                if rest[:1] in ("-", ":", "@", "_"):
                    return self.models[key]
        return None

    def estimate(self, model: str, input_uncached: int, cache_read: int,
                 cache_write: int, output: int, write_ttl: Optional[dict] = None) -> Optional[float]:
        price = self.lookup(model)
        if not price:
            return None
        inp = float(price.get("input") or 0.0)
        out = float(price.get("output") or 0.0)
        cr = price.get("cache_read")
        cw = price.get("cache_write")
        cr_price = float(cr) if isinstance(cr, (int, float)) else inp
        cw_price = float(cw) if isinstance(cw, (int, float)) else inp
        write_cost = cache_write * cw_price
        # Duration counters partition the write count. Keep the generic rate for any remainder.
        if write_ttl and all(n >= 0 for n in write_ttl.values()) and sum(write_ttl.values()) <= cache_write:
            for ttl, count in write_ttl.items():
                multiplier = {"5m": 1.25, "1h": 2.0, "30m": 1.25, "12h": 2.5}[ttl]
                default = cw_price if ttl in ("5m", "30m") and cw is not None else inp * multiplier
                write_cost += count * (float(price.get("cache_write_" + ttl, default)) - cw_price)
        return (input_uncached * inp + cache_read * cr_price + write_cost + output * out) / 1_000_000.0


_CACHE_KEY = None
_CACHE_VALUE = None


def _stamp(path: Path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def load_pricing() -> Pricing:
    """Load bundled + user pricing; cached by file mtime/size to keep polls cheap."""
    global _CACHE_KEY, _CACHE_VALUE
    paths = (BUNDLED, usage_home() / "pricing.json")
    key = tuple(_stamp(p) for p in paths)
    if key == _CACHE_KEY and _CACHE_VALUE is not None:
        return _CACHE_VALUE
    models: Dict[str, dict] = {}
    source = ""
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("models"), dict):
            models.update(data["models"])
            source = str(data.get("source") or source)
    _CACHE_KEY = key
    _CACHE_VALUE = Pricing(models, source)
    return _CACHE_VALUE
