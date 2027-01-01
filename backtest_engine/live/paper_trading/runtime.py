"""Process-wide registry for the active PaperTradingEngine instance."""
from __future__ import annotations

from typing import Any, Optional

_engine: Optional[Any] = None


def set_runtime_engine(engine: Any) -> None:
    global _engine
    _engine = engine


def get_runtime_engine() -> Optional[Any]:
    return _engine
