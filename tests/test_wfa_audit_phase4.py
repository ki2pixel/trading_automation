"""Unit tests for Phase 4 R-9 read-only WFA audit helpers.

Test perspective table
----------------------

| Case ID | Input / Precondition | Perspective | Expected Result |
| --- | --- | --- | --- |
| TC-N-01 | `_candidate_params(4.8, base_params=SAP_BASELINE_PARAMS)` | Equivalence – SAP params preserved | `rsi_period=25`, `signal_mode="Live"`, `stop_loss_pct=4.8` |
| TC-N-02 | `_candidate_params(None)` | Boundary – no hard SL | `enable_stop_loss is False`, `stop_loss_pct` omitted |
| TC-N-03 | `_apply_dsr` with valid `n_trials=7` and moderate positive SR | Equivalence – valid deflated Sharpe | `dsr > 0`, `dsr_note == "OK (Sharpe déflaté)"` |
| TC-N-04 | `_write_reports` with NVO/SAP results | Equivalence – report rendering | Writes JSON + MD with `Lecture DSR` and `0.00 %` note |
| TC-A-01 | `_apply_dsr` with `oos_returns=None` or single observation | Boundary – empty / minimal array | `dsr is None`, `dsr_note == "indisponible"` |
| TC-A-02 | `_apply_dsr` with `mean_oos_sharpe=None` | Boundary – NULL Sharpe | `dsr is None`, `dsr_note == "indisponible"` |
| TC-A-03 | `_apply_dsr` with `n_trials=7` and `sr <= sr0` | Boundary – multi-trial threshold | `dsr == 0.0`, `dsr_note.startswith("sr <= sr0")` |
| TC-A-04 | `_apply_dsr` with `n_trials=7` and high `sr` triggering `psi_sq <= 0` | Error/Boundary – non-normal penalty | `dsr == 0.0`, `dsr_note == "psi_sq <= 0 (skew/kurtosis sur SR élevé)"` |
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from scripts.wfa_audit_phase4 import (
    NVO_BASELINE_PARAMS,
    SAP_BASELINE_PARAMS,
    CandidateResult,
    _apply_dsr,
    _candidate_params,
    _classify_dsr_result,
    _write_reports,
)


def test_candidate_params_preserves_sap_baseline() -> None:
    # Given: certified SAP live parameters distinct from NVO baseline
    # When: building candidate parameters with SAP base_params
    params = _candidate_params(
        SAP_BASELINE_PARAMS["stop_loss_pct"],
        base_params=SAP_BASELINE_PARAMS,
    )

    # Then: SAP's indicator thresholds survive instead of falling back to NVO defaults
    assert params["rsi_period"] == SAP_BASELINE_PARAMS["rsi_period"] == 25
    assert params["qqe_factor"] == SAP_BASELINE_PARAMS["qqe_factor"] == 5.6
    assert params["signal_mode"] == "Live"
    assert params["enable_stop_loss"] is True
    assert params["stop_loss_pct"] == 4.8


def test_candidate_params_no_hard_sl_disables_stop_loss() -> None:
    # Given: stop_loss_pct=None (no hard SL sweep candidate)
    # When: building candidate parameters
    params = _candidate_params(None, base_params=NVO_BASELINE_PARAMS)

    # Then: stop loss is disabled cleanly
    assert params["enable_stop_loss"] is False
    assert "stop_loss_pct" not in params


def test_apply_dsr_reports_valid_deflated_sharpe_and_single_trial() -> None:
    # Given: 7 candidates with calm daily returns and one passing candidate above sr0 (~1.973)
    returns = np.tile(np.array([0.002, -0.001, 0.003, 0.001]), 250)
    candidates = [
        CandidateResult(
            label=f"c{i}",
            stop_loss_pct=float(i),
            symbol="NVO",
            timeframe_minutes=45,
            mean_oos_sharpe=2.1 if i == 0 else 0.5,
            oos_returns=returns,
        )
        for i in range(7)
    ]
    single = CandidateResult(
        label="sap",
        stop_loss_pct=4.8,
        symbol="SAP",
        timeframe_minutes=30,
        mean_oos_sharpe=0.4,
        oos_returns=returns,
    )

    # When: computing DSR on the multi-trial group vs single SAP candidate
    _apply_dsr(candidates)
    _apply_dsr([single])

    # Then: diagnostics distinguish passing multi-trial DSR, sr0 cutoff, and n_trials=1
    assert candidates[0].dsr is not None and candidates[0].dsr > 0.0
    assert candidates[0].dsr_note == "OK (Sharpe déflaté)"
    assert candidates[1].dsr == 0.0
    assert candidates[1].dsr_note is not None and candidates[1].dsr_note.startswith("sr <= sr0")
    assert single.dsr_n_trials == 1
    assert single.dsr is not None and single.dsr > 0.0
    assert single.dsr_note == "n_trials=1 (non pénalisé)"


def test_apply_dsr_handles_empty_null_and_psi_sq_zero_boundaries() -> None:
    # Given: empty/insufficient returns, NULL Sharpe, and high-SR skewed series pushing psi_sq <= 0
    skewed_returns = np.concatenate((np.full(90, 0.001), np.array([-0.15, 0.02, -0.08, 0.01])))
    c_none = CandidateResult("none", 1.0, "NVO", 45, mean_oos_sharpe=2.5, oos_returns=None)
    c_short = CandidateResult("short", 1.0, "NVO", 45, mean_oos_sharpe=2.5, oos_returns=np.array([0.01]))
    c_null_sr = CandidateResult("null_sr", 1.0, "NVO", 45, mean_oos_sharpe=None, oos_returns=skewed_returns)
    c_psi = CandidateResult("high_sr", 0.5, "NVO", 45, mean_oos_sharpe=3.0, oos_returns=skewed_returns)
    group = [c_none, c_short, c_null_sr, c_psi] + [
        CandidateResult(f"filler{i}", 1.0, "NVO", 45, mean_oos_sharpe=0.2, oos_returns=skewed_returns)
        for i in range(3)
    ]

    # When: applying DSR diagnostics to the 7-candidate group
    _apply_dsr(group)

    # Then: edge cases are flagged explicitly instead of misread as simple overfitting
    assert c_none.dsr is None and c_none.dsr_note == "indisponible"
    assert c_short.dsr is None and c_short.dsr_note == "indisponible"
    assert c_null_sr.dsr is None and c_null_sr.dsr_note == "indisponible"
    assert c_psi.dsr == 0.0
    assert c_psi.dsr_note == "psi_sq <= 0 (skew/kurtosis sur SR élevé)"
    assert _classify_dsr_result(sharpe_observed=2.5, dsr_value=None, n_trials=7) == "indisponible"


def test_write_reports_renders_dsr_notes_and_fee_model(tmp_path: Path) -> None:
    # Given: minimal sweep, SAP, and fee-floor structures
    nvo_candidate = CandidateResult(
        label="sl_0.5pct",
        stop_loss_pct=0.5,
        symbol="NVO",
        timeframe_minutes=45,
        mean_is_sharpe=1.9,
        mean_oos_sharpe=2.5,
        mean_oos_cagr=50.0,
        worst_oos_mdd=-10.0,
        total_oos_trades=100,
        dsr=0.0,
        dsr_n_trials=7,
        dsr_note="psi_sq <= 0 (skew/kurtosis sur SR élevé)",
    )
    sap_candidate = CandidateResult(
        label="sl_4.8pct",
        stop_loss_pct=4.8,
        symbol="SAP",
        timeframe_minutes=30,
        mean_is_sharpe=0.4,
        mean_oos_sharpe=0.2,
        mean_oos_cagr=0.5,
        worst_oos_mdd=-12.0,
        total_oos_trades=120,
        dsr=0.2,
        dsr_n_trials=1,
        dsr_note="n_trials=1 (non pénalisé)",
    )
    args = argparse.Namespace(is_years=3, oos_years=1)

    # When: writing reports to a temporary directory
    _write_reports(
        output_dir=tmp_path,
        sweep={"NVO": [nvo_candidate]},
        sweep_pbo={"NVO": 0.25},
        sap_result=sap_candidate,
        fee_floor={"symbol": "NVO", "closed_trades": 10, "fee_floor_pct": 0.2, "trades_below_floor": 7, "pnl_below_floor": -10.0, "total_net_pnl": 50.0, "median_net_pct": -0.2},
        args=args,
    )

    # Then: Markdown and JSON outputs carry both numeric metrics and explanatory metadata
    md_text = (tmp_path / "wfa_audit_phase4.md").read_text(encoding="utf-8")
    payload = json.loads((tmp_path / "wfa_audit_phase4.json").read_text(encoding="utf-8"))
    assert "Lecture DSR" in md_text
    assert "0.00 %" in md_text
    assert "psi_sq <= 0" in md_text
    assert payload["sap_audit"]["dsr_n_trials"] == 1
