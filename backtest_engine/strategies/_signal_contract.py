"""Canonical signal contract shared by every ``StrategyRegistry`` producer.

``SignalExecutor`` only reads ``BacktestRunResult.bars[["long_entry",
"long_exit"]]`` on the last closed bar.  Historically a subset of the registered
strategies never wrote those columns, so every other setup was silently
evaluated to ``NO_SIGNAL``.  This module centralises the normalisation so the
contract is enforced in one place instead of being re-implemented per strategy.

Contract enforced for every returned ``bars`` frame:

* the four columns ``long_entry``, ``long_exit``, ``short_entry``,
  ``short_exit`` are present;
* dtype is strict ``bool`` (no ``NaN``);
* the index is exactly ``data.index`` (values are re-aligned, missing rows fall
  back to ``False``).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

CANONICAL_SIGNAL_COLUMNS: tuple[str, ...] = (
    "long_entry",
    "long_exit",
    "short_entry",
    "short_exit",
)


def _as_bool_series(values: object, index: pd.Index) -> pd.Series:
    """Return *values* as a strict boolean Series aligned on *index*."""
    if isinstance(values, pd.Series):
        series = values.reindex(index)
    else:
        array = np.array(values, copy=True)
        if array.ndim != 1:
            raise ValueError(
                f"Signal array must be one-dimensional, got shape {array.shape}"
            )
        if array.shape[0] != len(index):
            raise ValueError(
                f"Signal array length {array.shape[0]} does not match bars index "
                f"length {len(index)}"
            )
        series = pd.Series(array, index=index)
    if series.isna().any():
        series = series.where(series.notna(), False)
    return series.astype(bool)


def attach_canonical_signals(
    bars: pd.DataFrame,
    *,
    long_entry: object,
    long_exit: object,
    short_entry: object,
    short_exit: object,
) -> pd.DataFrame:
    """Attach the four strict-boolean signal columns to *bars* (in place)."""
    signals = {
        "long_entry": long_entry,
        "long_exit": long_exit,
        "short_entry": short_entry,
        "short_exit": short_exit,
    }
    for column in CANONICAL_SIGNAL_COLUMNS:
        bars[column] = _as_bool_series(signals[column], bars.index)
    return bars
