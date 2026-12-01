#!/usr/bin/env python3
"""R-9 Phase 4 audit — read-only Walk-Forward Analysis of live risk parameters.

Scope (no database write, no live parameter mutation):

* Volet 1: stop-loss sensitivity sweep for ``NVO`` (and reference assets
  ``NVS`` / ``AMS.MC``) on ``momentum_based_zigzag``, including a "no hard SL"
  variant, with OOS aggregation, PBO (CSCV) and DSR.
* Volet 2: OOS / PBO / DSR audit of the current ``SAP`` configuration to decide
  whether it should be kept or retired.
* Volet 3: R-6 impact measurement — how many closed trades earn less than the
  0.20 % round-trip fee floor and what PnL they contribute.

Everything is computed from the local canonical Parquet datasets under
``storage/processed``. Results are written to ``reports/phase4_wfa_audit/``.

Usage:
    python scripts/wfa_audit_phase4.py
    python scripts/wfa_audit_phase4.py --sweep-tickers NVO,NVS,AMS.MC --is-years 3 --oos-years 1
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from backtest_engine.data import load_canonical_market_data
from backtest_engine.overfitting_analysis import compute_dsr, compute_pbo_cscv
from backtest_engine.reports import BacktestRunResult
from backtest_engine.strategy_registry import StrategyRegistry
from backtest_engine.walk_forward import generate_rolling_windows

logger = logging.getLogger("phase4_wfa_audit")

STRATEGY = "momentum_based_zigzag"
STOP_LOSS_SWEEP: tuple[float | None, ...] = (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, None)
ROUND_TRIP_FEE_PCT = 0.20

# Certified live parameters (mirror of `db_setup.SEED_CONFIGS`, never written back).
NVO_BASELINE_PARAMS: dict[str, Any] = {
    "rsi_period": 8,
    "qqe_factor": 2.0,
    "rsi_smoothing": 4,
    "ob": 82.0,
    "os": 10.0,
    "signal_mode": "Close",
    "enable_stop_loss": True,
    "stop_loss_pct": 0.5,
    "enable_take_profit": True,
    "take_profit_pct": 11.9,
    "enable_trailing_stop": False,
}

SAP_BASELINE_PARAMS: dict[str, Any] = {
    "rsi_period": 25,
    "qqe_factor": 5.6,
    "rsi_smoothing": 15,
    "ob": 79.0,
    "os": 18.0,
    "signal_mode": "Live",
    "enable_stop_loss": True,
    "stop_loss_pct": 4.8,
    "enable_take_profit": True,
    "take_profit_pct": 13.4,
    "enable_trailing_stop": False,
}


@dataclass
class FoldOutcome:
    is_start: str
    is_end: str
    oos_start: str
    oos_end: str
    is_sharpe: float | None
    oos_sharpe: float | None
    oos_cagr: float | None
    oos_mdd: float | None
    oos_trades: int | None


@dataclass
class CandidateResult:
    label: str
    stop_loss_pct: float | None
    symbol: str
    timeframe_minutes: int
    folds: list[FoldOutcome] = field(default_factory=list)
    mean_is_sharpe: float | None = None
    mean_oos_sharpe: float | None = None
    mean_oos_cagr: float | None = None
    worst_oos_mdd: float | None = None
    total_oos_trades: int = 0
    dsr: float | None = None
    dsr_n_trials: int = 1
    dsr_note: str | None = None
    oos_returns: np.ndarray | None = None


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Phase 4 R-9 read-only WFA audit")
    parser.add_argument("--sweep-tickers", default="NVO,NVS,AMS.MC")
    parser.add_argument("--sap-ticker", default="SAP")
    parser.add_argument("--start-date", default=None)
    parser.add_argument("--end-date", default=None)
    parser.add_argument("--is-years", type=int, default=3)
    parser.add_argument("--oos-years", type=int, default=1)
    parser.add_argument("--initial-capital", type=float, default=1000.0)
    parser.add_argument(
        "--processed-dir",
        default="storage/processed",
        help="Canonical dataset root (read-only)",
    )
    parser.add_argument(
        "--output-dir",
        default="reports/phase4_wfa_audit",
    )
    return parser.parse_args()


def _mean(values: list[float | None]) -> float | None:
    clean = [v for v in values if v is not None and not (isinstance(v, float) and np.isnan(v))]
    return float(np.mean(clean)) if clean else None


def _worst(values: list[float | None]) -> float | None:
    clean = [v for v in values if v is not None and not (isinstance(v, float) and np.isnan(v))]
    return float(np.min(clean)) if clean else None


def _run_backtest(
    *,
    data: pd.DataFrame,
    symbol: str,
    params: dict[str, Any],
    timeframe_minutes: int,
    initial_capital: float,
) -> BacktestRunResult:
    """Run one strategy through the registry (same path as the optimizer)."""
    info = StrategyRegistry.get(STRATEGY)
    overrides = info.overrides_from_mapping_function(params)
    return info.run_function(
        data=data,
        symbol=symbol,
        overrides=overrides,
        initial_capital=initial_capital,
        timeframe_minutes=timeframe_minutes,
        compute_full_metrics=True,
    )


def _daily_oos_returns(result: BacktestRunResult) -> np.ndarray:
    equity_curve = result.equity_curve
    if equity_curve is None or equity_curve.empty or "equity" not in equity_curve.columns:
        return np.array([], dtype=float)
    daily_equity = equity_curve["equity"].resample("D").last().dropna()
    returns = daily_equity.pct_change().dropna().to_numpy(dtype=float)
    return returns[np.isfinite(returns)]


def _candidate_params(
    stop_loss_pct: float | None,
    base_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    params = dict(base_params if base_params is not None else NVO_BASELINE_PARAMS)
    if stop_loss_pct is None:
        params["enable_stop_loss"] = False
        params.pop("stop_loss_pct", None)
    else:
        params["enable_stop_loss"] = True
        params["stop_loss_pct"] = float(stop_loss_pct)
    return params


def _candidate_label(stop_loss_pct: float | None) -> str:
    return "no_hard_sl" if stop_loss_pct is None else f"sl_{stop_loss_pct:.1f}pct"


def _evaluate_candidate(
    *,
    symbol: str,
    data: pd.DataFrame,
    timeframe_minutes: int,
    stop_loss_pct: float | None,
    windows: list[tuple[str, str, str, str]],
    initial_capital: float,
    base_params: dict[str, Any] | None = None,
) -> CandidateResult:
    params = _candidate_params(stop_loss_pct, base_params=base_params)
    outcome = CandidateResult(
        label=_candidate_label(stop_loss_pct),
        stop_loss_pct=stop_loss_pct,
        symbol=symbol,
        timeframe_minutes=timeframe_minutes,
    )
    oos_return_chunks: list[np.ndarray] = []

    for is_s, is_e, oos_s, oos_e in windows:
        is_data = data.loc[is_s:is_e]
        oos_data = data.loc[oos_s:oos_e]
        if is_data.empty or oos_data.empty:
            continue

        is_result = _run_backtest(
            data=is_data,
            symbol=symbol,
            params=params,
            timeframe_minutes=timeframe_minutes,
            initial_capital=initial_capital,
        )
        oos_result = _run_backtest(
            data=oos_data,
            symbol=symbol,
            params=params,
            timeframe_minutes=timeframe_minutes,
            initial_capital=initial_capital,
        )

        is_metrics = is_result.metrics or {}
        oos_metrics = oos_result.metrics or {}
        outcome.folds.append(
            FoldOutcome(
                is_start=is_s,
                is_end=is_e,
                oos_start=oos_s,
                oos_end=oos_e,
                is_sharpe=is_metrics.get("sharpe_ratio"),
                oos_sharpe=oos_metrics.get("sharpe_ratio"),
                oos_cagr=oos_metrics.get("cagr_pct"),
                oos_mdd=oos_metrics.get("max_drawdown_pct"),
                oos_trades=oos_metrics.get("closed_trades"),
            )
        )
        chunk = _daily_oos_returns(oos_result)
        if chunk.size:
            oos_return_chunks.append(chunk)

    outcome.mean_is_sharpe = _mean([f.is_sharpe for f in outcome.folds])
    outcome.mean_oos_sharpe = _mean([f.oos_sharpe for f in outcome.folds])
    outcome.mean_oos_cagr = _mean([f.oos_cagr for f in outcome.folds])
    outcome.worst_oos_mdd = _worst([f.oos_mdd for f in outcome.folds])
    outcome.total_oos_trades = int(sum(f.oos_trades or 0 for f in outcome.folds))
    outcome.oos_returns = (
        np.concatenate(oos_return_chunks) if oos_return_chunks else None
    )
    return outcome


def _classify_dsr_result(
    *,
    sharpe_observed: float,
    dsr_value: float | None,
    n_trials: int,
) -> str:
    if dsr_value is None:
        return "indisponible"
    sr0 = 0.0 if n_trials <= 1 else math.sqrt(2.0 * math.log(n_trials))
    if sharpe_observed <= sr0:
        return f"sr <= sr0 ({sr0:.3f})"
    if dsr_value == 0.0:
        return "psi_sq <= 0 (skew/kurtosis sur SR élevé)"
    if n_trials <= 1:
        return "n_trials=1 (non pénalisé)"
    return "OK (Sharpe déflaté)"


def _apply_dsr(candidates: list[CandidateResult]) -> None:
    n_trials = max(len(candidates), 1)
    for candidate in candidates:
        candidate.dsr_n_trials = n_trials
        if candidate.oos_returns is None or candidate.oos_returns.size < 2:
            candidate.dsr_note = "indisponible"
            continue
        if candidate.mean_oos_sharpe is None:
            candidate.dsr_note = "indisponible"
            continue
        candidate.dsr = compute_dsr(
            returns=candidate.oos_returns,
            sharpe_observed=float(candidate.mean_oos_sharpe),
            n_trials=n_trials,
        )
        candidate.dsr_note = _classify_dsr_result(
            sharpe_observed=float(candidate.mean_oos_sharpe),
            dsr_value=candidate.dsr,
            n_trials=n_trials,
        )


def _apply_pbo(candidates: list[CandidateResult]) -> float | None:
    usable = [c for c in candidates if c.oos_returns is not None and c.oos_returns.size > 1]
    if len(usable) < 2:
        return None
    min_len = min(int(c.oos_returns.size) for c in usable)
    if min_len < 4:
        return None
    n_splits = 4 if min_len < 8 else 8
    matrix = np.array([c.oos_returns[:min_len] for c in usable], dtype=float)
    try:
        return compute_pbo_cscv(matrix, n_splits=n_splits)
    except ValueError as exc:
        logger.warning("PBO skipped: %s", exc)
        return None


def _fee_floor_audit(
    *,
    symbol: str,
    data: pd.DataFrame,
    params: dict[str, Any],
    timeframe_minutes: int,
    initial_capital: float,
) -> dict[str, Any]:
    result = _run_backtest(
        data=data,
        symbol=symbol,
        params=params,
        timeframe_minutes=timeframe_minutes,
        initial_capital=initial_capital,
    )
    trades = result.trades
    if trades is None or trades.empty:
        return {
            "symbol": symbol,
            "closed_trades": 0,
            "fee_floor_pct": ROUND_TRIP_FEE_PCT,
            "trades_below_floor": 0,
            "pnl_below_floor": 0.0,
            "total_net_pnl": 0.0,
        }

    notional = trades["entry_price"].astype(float) * trades["qty"].astype(float)
    net_pnl = trades["net_pnl"].astype(float)
    net_pct = (net_pnl / notional.replace(0.0, np.nan)) * 100.0
    below = net_pct < ROUND_TRIP_FEE_PCT
    return {
        "symbol": symbol,
        "closed_trades": int(len(trades)),
        "fee_floor_pct": ROUND_TRIP_FEE_PCT,
        "trades_below_floor": int(below.sum()),
        "pnl_below_floor": float(net_pnl[below].sum()),
        "total_net_pnl": float(net_pnl.sum()),
        "median_net_pct": float(net_pct.median()) if net_pct.notna().any() else None,
    }


def _candidate_to_dict(candidate: CandidateResult) -> dict[str, Any]:
    payload = asdict(candidate)
    payload.pop("oos_returns", None)
    return payload


def _fmt(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)


def _markdown_table(rows: list[dict[str, Any]], columns: list[str]) -> str:
    header = "| " + " | ".join(columns) + " |"
    separator = "|" + "|".join([" --- " for _ in columns]) + "|"
    lines = [header, separator]
    for row in rows:
        lines.append("| " + " | ".join(_fmt(row.get(c)) for c in columns) + " |")
    return "\n".join(lines)


def _write_reports(
    *,
    output_dir: Path,
    sweep: dict[str, list[CandidateResult]],
    sweep_pbo: dict[str, float | None],
    sap_result: CandidateResult | None,
    fee_floor: dict[str, Any] | None,
    args: argparse.Namespace,
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at_utc": pd.Timestamp.now(tz="UTC").isoformat(),
        "strategy": STRATEGY,
        "stop_loss_sweep": {
            symbol: {
                "pbo_cscv": sweep_pbo.get(symbol),
                "candidates": [_candidate_to_dict(c) for c in candidates],
            }
            for symbol, candidates in sweep.items()
        },
        "sap_audit": _candidate_to_dict(sap_result) if sap_result else None,
        "fee_floor_audit": fee_floor,
    }
    (output_dir / "wfa_audit_phase4.json").write_text(
        json.dumps(payload, indent=2, default=str), encoding="utf-8"
    )

    lines: list[str] = [
        "# Phase 4 — R-9 WFA Audit (lecture seule)",
        "",
        f"**Généré:** {pd.Timestamp.now(tz='UTC').strftime('%Y-%m-%d %H:%M UTC')}",
        f"**Stratégie:** `{STRATEGY}`",
        f"**Fenêtres:** {args.is_years} an(s) IS / {args.oos_years} an(s) OOS",
        "",
        "> Aucune écriture en base. Aucun paramètre live n'est modifié.",
        "> Modèle de courtage WFA (Volets 1 et 2) : **0.00 %** (Trading 212, brut avant plancher R-6 mesuré en Volet 3).",
        "",
        "## Volet 1 — Sensibilité du Stop-Loss (`NVO` + références)",
        "",
    ]
    for symbol, candidates in sweep.items():
        rows = [
            {
                "Candidat": c.label,
                "SL %": c.stop_loss_pct,
                "IS Sharpe moy.": c.mean_is_sharpe,
                "OOS Sharpe moy.": c.mean_oos_sharpe,
                "OOS CAGR moy.": c.mean_oos_cagr,
                "OOS MaxDD pire": c.worst_oos_mdd,
                "OOS trades": c.total_oos_trades,
                "DSR": c.dsr,
                "Lecture DSR": c.dsr_note,
            }
            for c in candidates
        ]
        lines.extend(
            [
                f"### {symbol}",
                "",
                _markdown_table(
                    rows,
                    [
                        "Candidat",
                        "SL %",
                        "IS Sharpe moy.",
                        "OOS Sharpe moy.",
                        "OOS CAGR moy.",
                        "OOS MaxDD pire",
                        "OOS trades",
                        "DSR",
                        "Lecture DSR",
                    ],
                ),
                "",
                f"**PBO (CSCV, groupe de {len(candidates)} candidats):** "
                f"{_fmt(sweep_pbo.get(symbol))}",
                "",
            ]
        )

    lines.extend(["## Volet 2 — Audit `SAP`", ""])
    if sap_result is None:
        lines.append("Données `SAP` indisponibles ou fenêtres WFA insuffisantes.")
    else:
        lines.append(
            _markdown_table(
                [
                    {
                        "IS Sharpe moy.": sap_result.mean_is_sharpe,
                        "OOS Sharpe moy.": sap_result.mean_oos_sharpe,
                        "OOS CAGR moy.": sap_result.mean_oos_cagr,
                        "OOS MaxDD pire": sap_result.worst_oos_mdd,
                        "OOS trades": sap_result.total_oos_trades,
                        "DSR": sap_result.dsr,
                        "Lecture DSR": sap_result.dsr_note,
                    }
                ],
                [
                    "IS Sharpe moy.",
                    "OOS Sharpe moy.",
                    "OOS CAGR moy.",
                    "OOS MaxDD pire",
                    "OOS trades",
                    "DSR",
                    "Lecture DSR",
                ],
            )
        )
    lines.extend(["", "## Volet 3 — Impact du plancher de profit (R-6)", ""])
    if fee_floor is None:
        lines.append("Données `NVO` indisponibles pour l'audit des frais.")
    else:
        lines.extend(
            [
                _markdown_table(
                    [fee_floor],
                    [
                        "symbol",
                        "closed_trades",
                        "fee_floor_pct",
                        "trades_below_floor",
                        "pnl_below_floor",
                        "total_net_pnl",
                        "median_net_pct",
                    ],
                ),
                "",
                f"Seuil de frais aller-retour appliqué: **{ROUND_TRIP_FEE_PCT:.2f} %**.",
            ]
        )

    lines.extend(
        [
            "",
            "## Lecture",
            "",
            "- `PBO > 0.5` signale une probabilité d'overfitting supérieure au hasard.",
            "- `DSR` (`backtest_engine.overfitting_analysis.compute_dsr`) renvoie un **Sharpe déflaté** `SR * sqrt(psi_sq)` (pouvant dépasser `1.0`), et non une probabilité dans `[0, 1]`.",
            "- Un `DSR` égal à `0.000` provient soit de `SR <= sr0 = sqrt(2 * ln(N_trials))` (rejet multi-essais), soit de `psi_sq <= 0` (`1 - V * SR^2 / (2 * N) <= 0`), qui annule des `SR` élevés lorsque les rendements OOS quotidiens sont fortement asymétriques/leptokurtiques (voir colonne `Lecture DSR`).",
            "- Sur `SAP` (Volet 2), un seul jeu de paramètres (`SAP_BASELINE_PARAMS`, `n_trials = 1`) est audité : `sr0 = 0.0`, donc `DSR` reflète l'ajustement `psi` sans pénalité de sélection multiple.",
            "- Les Volets 1 et 2 reflètent les frais courtage T212 (`0.00 %`) hors friction ; le Volet 3 quantifie l'exposition au plancher R-6 de `0.20 %` aller-retour.",
            "- Ces chiffres informent R-9 ; ils ne déclenchent aucune modification en base.",
            "",
        ]
    )
    (output_dir / "wfa_audit_phase4.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    args = _parse_args()
    output_dir = Path(args.output_dir)

    sweep: dict[str, list[CandidateResult]] = {}
    sweep_pbo: dict[str, float | None] = {}
    for symbol in [s.strip().upper() for s in args.sweep_tickers.split(",") if s.strip()]:
        try:
            data = load_canonical_market_data(
                symbol=symbol,
                repo_root=_REPO_ROOT,
                processed_dir=args.processed_dir,
                timeframe_minutes=45,
                start_date=args.start_date,
                end_date=args.end_date,
            )
        except (FileNotFoundError, ValueError) as exc:
            logger.warning("Skipping %s: %s", symbol, exc)
            continue

        start = args.start_date or str(data.index.min().date())
        end = args.end_date or str(data.index.max().date())
        windows = generate_rolling_windows(start, end, args.is_years, args.oos_years)
        if not windows:
            logger.warning("No WFA windows for %s (%s → %s)", symbol, start, end)
            continue

        logger.info("%s: %d WFA fold(s), %d bars", symbol, len(windows), len(data))
        candidates = [
            _evaluate_candidate(
                symbol=symbol,
                data=data,
                timeframe_minutes=45,
                stop_loss_pct=sl,
                windows=windows,
                initial_capital=args.initial_capital,
            )
            for sl in STOP_LOSS_SWEEP
        ]
        _apply_dsr(candidates)
        sweep_pbo[symbol] = _apply_pbo(candidates)
        sweep[symbol] = candidates

    sap_result: CandidateResult | None = None
    try:
        sap_data = load_canonical_market_data(
            symbol=args.sap_ticker,
            repo_root=_REPO_ROOT,
            processed_dir=args.processed_dir,
            timeframe_minutes=30,
            start_date=args.start_date,
            end_date=args.end_date,
        )
        sap_start = args.start_date or str(sap_data.index.min().date())
        sap_end = args.end_date or str(sap_data.index.max().date())
        sap_windows = generate_rolling_windows(
            sap_start, sap_end, args.is_years, args.oos_years
        )
        if sap_windows:
            sap_result = _evaluate_candidate(
                symbol=args.sap_ticker,
                data=sap_data,
                timeframe_minutes=30,
                stop_loss_pct=SAP_BASELINE_PARAMS.get("stop_loss_pct"),
                windows=sap_windows,
                initial_capital=args.initial_capital,
                base_params=SAP_BASELINE_PARAMS,
            )
            _apply_dsr([sap_result])
    except (FileNotFoundError, ValueError) as exc:
        logger.warning("Skipping SAP audit: %s", exc)

    fee_floor: dict[str, Any] | None = None
    try:
        nvo_data = load_canonical_market_data(
            symbol="NVO",
            repo_root=_REPO_ROOT,
            processed_dir=args.processed_dir,
            timeframe_minutes=45,
            start_date=args.start_date,
            end_date=args.end_date,
        )
        fee_floor = _fee_floor_audit(
            symbol="NVO",
            data=nvo_data,
            params=NVO_BASELINE_PARAMS,
            timeframe_minutes=45,
            initial_capital=args.initial_capital,
        )
    except (FileNotFoundError, ValueError) as exc:
        logger.warning("Skipping fee-floor audit: %s", exc)

    _write_reports(
        output_dir=output_dir,
        sweep=sweep,
        sweep_pbo=sweep_pbo,
        sap_result=sap_result,
        fee_floor=fee_floor,
        args=args,
    )
    logger.info("Reports written to %s", output_dir.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
