"""Strategy adapters for converted Pine strategies."""

from importlib import import_module
from typing import Any

_LAZY_EXPORTS: dict[str, str] = {
    "PMaxExplorerConfigOverrides": ".pmax_explorer",
    "pmax_overrides_from_mapping": ".pmax_explorer",
    "run_pmax_explorer": ".pmax_explorer",
    "clear_pmax_explorer_feature_cache": ".pmax_explorer",
    "BjorgumDoubleTapConfigOverrides": ".bjorgum_double_tap",
    "bjorgum_double_tap_overrides_from_mapping": ".bjorgum_double_tap",
    "run_bjorgum_double_tap": ".bjorgum_double_tap",
    "clear_bjorgum_double_tap_feature_cache": ".bjorgum_double_tap",
}

__all__ = list(_LAZY_EXPORTS.keys())


def __getattr__(name: str) -> Any:
    """Resolve exported strategy helpers lazily on first attribute access."""
    module_rel = _LAZY_EXPORTS.get(name)
    if module_rel is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(module_rel, package=__name__)
    value = getattr(module, name)
    globals()[name] = value
    return value
