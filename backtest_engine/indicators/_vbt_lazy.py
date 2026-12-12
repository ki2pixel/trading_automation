"""Lazy builder for optional VectorBT ``IndicatorFactory`` wrappers."""

from __future__ import annotations

from typing import Any, Callable


def resolve_indicator_factory(
    module_globals: dict[str, Any],
    attr_name: str,
    expected_name: str,
    factory_kwargs: dict[str, Any],
    apply_func: Callable[..., Any],
    apply_kwargs: dict[str, Any],
) -> Any:
    """Resolve and cache a VectorBT ``IndicatorFactory`` lazily on attribute lookup."""
    if attr_name != expected_name:
        mod_name = module_globals.get("__name__", "<indicator>")
        raise AttributeError(f"module {mod_name!r} has no attribute {attr_name!r}")

    if expected_name in module_globals:
        return module_globals[expected_name]

    try:
        import vectorbt as vbt
    except ImportError as exc:
        raise ImportError(
            f"vectorbt is required for {expected_name}; install backtest dependencies (requirements-backtest.txt)."
        ) from exc

    factory = vbt.IndicatorFactory(**factory_kwargs).from_apply_func(apply_func, **apply_kwargs)
    module_globals[expected_name] = factory
    return factory
