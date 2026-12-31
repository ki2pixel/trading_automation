"""Tests for DST-aware market hours, holidays/early closes, and T212 mapping invariants."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

from backtest_engine.data import _parse_tz_offset, filter_market_hours
from backtest_engine.live.utils import (
    T212_STATIC_MAPPING,
    TICKER_MAPPING,
    is_market_open,
    load_market_hours,
    lookup_market_hours_config,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _xetra_cfg() -> dict:
    return {
        "SAP": {
            "exchange": "XETRA",
            "working_schedule_id": 54,
            "open": "09:00",
            "close": "17:30",
            "tz_offset": "+01:00",
            "timezone": "Europe/Berlin",
            "holidays": ["2026-12-24", "2026-12-25", "2026-12-31", "2027-01-01"],
            "early_closes": {"2026-12-30": "14:00"},
        }
    }


def _minute_df(date_str: str) -> pd.DataFrame:
    idx = pd.date_range(f"{date_str} 00:00:00", periods=1440, freq="1min")
    return pd.DataFrame({"close": range(len(idx))}, index=idx)


class TestMarketHoursUtils:
    """Unit tests for lookup_market_hours_config, load_market_hours, and is_market_open."""

    def test_tc_n_01_open_regular_winter_cet(self):
        # Given: Xetra winter schedule (09:00-17:30 Europe/Berlin = 08:00-16:30 UTC)
        cfg = _xetra_cfg()
        # When: Checking Tuesday 2026-12-29 at 10:00 UTC (11:00 CET)
        result = is_market_open("SAP", cfg, current_time=datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc))
        # Then: Market is open
        assert result is True

    def test_tc_n_02_case_insensitive_lookup(self):
        # Given: Uppercase config key "SAP" and canonical lowercase asset "sap"
        cfg = _xetra_cfg()
        # When: Checking open hours with lowercase ticker
        result = is_market_open("sap", cfg, current_time=datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc))
        # Then: Market is open
        assert result is True

    def test_tc_n_03_open_dst_summer_cest(self):
        # Given: Xetra schedule in summer CEST (UTC+2 -> 09:00 CEST = 07:00 UTC)
        cfg = _xetra_cfg()
        # When: Checking Wednesday 2026-07-15 at 07:00 UTC
        result = is_market_open("SAP", cfg, current_time=datetime(2026, 7, 15, 7, 0, tzinfo=timezone.utc))
        # Then: Market is open (1h earlier in UTC than in winter)
        assert result is True

    def test_tc_n_04_real_gettex_teniteur_open(self):
        # Given: Real configs/market_hours.json where teniteur maps to GETTEX (ws=172, 07:30-23:00 CET)
        real_cfg = load_market_hours()
        # When: Checking Tuesday 2026-12-29 at 06:30 UTC (07:30 CET)
        result = is_market_open("teniteur", real_cfg, current_time=datetime(2026, 12, 29, 6, 30, tzinfo=timezone.utc))
        # Then: Market is open
        assert result is True

    def test_tc_n_05_naive_datetime_treated_as_utc(self):
        # Given: Naive datetime representing 09:00 UTC (10:00 CET)
        cfg = _xetra_cfg()
        # When: Checking market status
        result = is_market_open("SAP", cfg, current_time=datetime(2026, 12, 29, 9, 0))
        # Then: Interpreted as UTC -> open
        assert result is True

    def test_tc_n_06_early_close_before_cutoff(self):
        # Given: Early close at 13:55 CET on 2026-12-31
        cfg = {
            "TEST": {
                "open": "09:00",
                "close": "17:30",
                "timezone": "Europe/Paris",
                "early_closes": {"2026-12-31": "13:55"},
            }
        }
        # When: Checking 12:54 UTC (13:54 CET)
        result = is_market_open("TEST", cfg, current_time=datetime(2026, 12, 31, 12, 54, tzinfo=timezone.utc))
        # Then: Still open
        assert result is True

    def test_tc_n_07_fixed_offset_fallback_without_timezone(self):
        # Given: Config entry defining only fixed tz_offset "+01:00"
        cfg = {"TEST": {"open": "09:00", "close": "17:30", "tz_offset": "+01:00"}}
        # When: Checking 10:00 UTC (11:00 local)
        result = is_market_open("TEST", cfg, current_time=datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc))
        # Then: Market is open
        assert result is True

    def test_tc_n_10_real_config_and_mapping_invariants(self):
        # Given: Production configs/market_hours.json and static mapping dicts
        real_cfg = load_market_hours()
        # When / Then: All 21 traded assets exist with verified T212 venues & mappings
        assert set(T212_STATIC_MAPPING.keys()).issubset(real_cfg.keys())
        assert set(T212_STATIC_MAPPING.keys()) == set(TICKER_MAPPING.keys())
        assert real_cfg["ZEAL.CO"]["exchange"] == "XETRA"
        assert real_cfg["ZEAL.CO"]["working_schedule_id"] == 54
        assert real_cfg["ZEAL.CO"]["open"] == "09:00"
        assert real_cfg["ZEAL.CO"]["close"] == "17:30"
        assert real_cfg["teniteur"]["exchange"] == "GETTEX"
        assert real_cfg["teniteur"]["working_schedule_id"] == 172
        assert real_cfg["teniteur"]["open"] == "07:30"
        assert real_cfg["teniteur"]["close"] == "23:00"
        assert T212_STATIC_MAPPING["rifreur"] == "RUIp_EQ"
        assert TICKER_MAPPING["rifreur"] == "EURONEXT:RUI"
        assert T212_STATIC_MAPPING["EVD.DE"] == "EVDd_EQ"
        assert TICKER_MAPPING["EVD.DE"] == "FWB:EVD"
        assert TICKER_MAPPING["NVO"] == "XETR:NOV"
        assert TICKER_MAPPING["GMAB"] == "XETR:GE9"
        assert TICKER_MAPPING["NVS"] == "XETR:NOT"
        assert TICKER_MAPPING["teniteur"] == "GETTEX:TW10"

    @pytest.mark.parametrize(
        ("dt_utc", "expected"),
        [
            (datetime(2026, 12, 29, 7, 59, 59, tzinfo=timezone.utc), False),   # TC-B-01: open - 1s
            (datetime(2026, 12, 29, 8, 0, 0, tzinfo=timezone.utc), True),      # TC-B-02: exact open
            (datetime(2026, 12, 29, 16, 29, 59, tzinfo=timezone.utc), True),   # TC-B-03: close - 1s
            (datetime(2026, 12, 29, 16, 30, 0, tzinfo=timezone.utc), False),   # TC-B-04: exact close
            (datetime(2026, 12, 29, 16, 30, 59, tzinfo=timezone.utc), False),  # TC-B-05: close + 59s
            (datetime(2026, 7, 15, 15, 30, 0, tzinfo=timezone.utc), False),    # TC-B-08: summer CEST close
            (datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc), False),       # TC-B-14: Saturday
            (datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc), False),       # TC-B-14: Sunday
            (datetime(2026, 12, 30, 12, 59, 59, tzinfo=timezone.utc), True),   # Xetra early close - 1s
            (datetime(2026, 12, 30, 13, 0, 0, tzinfo=timezone.utc), False),    # Xetra early close cutoff
        ],
    )
    def test_tc_b_xetra_boundaries(self, dt_utc: datetime, expected: bool):
        # Given: Xetra schedule with early close on 2026-12-30 at 14:00 CET
        cfg = _xetra_cfg()
        # When: Evaluating market status at boundary timestamp
        actual = is_market_open("SAP", cfg, current_time=dt_utc)
        # Then: Half-open [open, close) and weekend/early-close rules hold
        assert actual is expected

    @pytest.mark.parametrize(
        ("asset", "dt_utc", "expected"),
        [
            ("teniteur", datetime(2026, 12, 29, 21, 59, 59, tzinfo=timezone.utc), True),  # TC-B-06
            ("teniteur", datetime(2026, 12, 29, 22, 0, 0, tzinfo=timezone.utc), False),   # TC-B-07
            ("ZEAL.CO", datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc), False),       # TC-B-10
            ("zeal.co", datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc), False),       # TC-B-10 lowercase
            ("teniteur", datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc), False),      # TC-B-11
            ("acfreur", datetime(2026, 12, 31, 12, 54, tzinfo=timezone.utc), True),       # TC-B-12
            ("acfreur", datetime(2026, 12, 31, 12, 55, tzinfo=timezone.utc), False),      # TC-B-12
            ("AMS.MC", datetime(2026, 12, 31, 12, 59, tzinfo=timezone.utc), True),        # TC-B-13
            ("AMS.MC", datetime(2026, 12, 31, 13, 0, tzinfo=timezone.utc), False),        # TC-B-13
        ],
    )
    def test_tc_b_real_config_nye_and_gettex(self, asset: str, dt_utc: datetime, expected: bool):
        # Given: Real configs/market_hours.json synchronized with Trading 212 API
        real_cfg = load_market_hours()
        # When: Evaluating boundary / NYE 2026-12-31 timestamp
        actual = is_market_open(asset, real_cfg, current_time=dt_utc)
        # Then: Matches Trading 212 exchange schedule
        assert actual is expected

    @pytest.mark.parametrize(
        ("asset", "market_hours"),
        [
            ("", _xetra_cfg()),
            (None, _xetra_cfg()),
            ("SAP", {}),
            ("UNKNOWN", _xetra_cfg()),
            ("BAD", {"BAD": {"open": "25:00", "close": "17:30"}}),
            ("BAD", {"BAD": {"open": "17:30", "close": "09:00"}}),
            ("BAD", {"BAD": {"open": "09:00", "close": "09:00"}}),
            ("BAD", {"BAD": {"open": "09:00", "close": "17:30", "early_closes": {"2026-12-29": "bad"}}}),
        ],
    )
    def test_tc_e_fail_closed_invalid_inputs(self, asset, market_hours):
        # Given: Empty, NULL, unknown, or malformed market-hours inputs
        now = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)
        # When: Checking market open status
        result = is_market_open(asset, market_hours, current_time=now)
        # Then: Fail-closed returns False without raising
        assert result is False

    def test_tc_e_05_unknown_timezone_falls_back_to_tz_offset(self):
        # Given: Invalid IANA timezone with valid fixed tz_offset "+01:00"
        cfg = {
            "BAD": {
                "open": "09:00",
                "close": "17:30",
                "timezone": "Mars/Olympus",
                "tz_offset": "+01:00",
            }
        }
        # When: Checking 10:00 UTC (11:00 local via fallback)
        result = is_market_open("BAD", cfg, current_time=datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc))
        # Then: Fallback succeeds and returns True
        assert result is True

    def test_tc_e_06_invalid_tz_offset_falls_back_to_utc(self):
        # Given: Invalid fixed tz_offset and no IANA timezone
        cfg = {"BAD": {"open": "09:00", "close": "17:30", "tz_offset": "invalid"}}
        # When: Checking 10:00 UTC (10:00 UTC fallback)
        result = is_market_open("BAD", cfg, current_time=datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc))
        # Then: Does not raise and evaluates safely against UTC
        assert result is True

    def test_tc_e_lookup_none_inputs(self):
        # Given: None mapping or empty asset
        # When / Then: lookup_market_hours_config returns None
        assert lookup_market_hours_config(None, "SAP") is None
        assert lookup_market_hours_config(_xetra_cfg(), "") is None
        assert lookup_market_hours_config(_xetra_cfg(), None) is None  # type: ignore[arg-type]

    def test_tc_e_load_market_hours_corrupt_json_returns_empty(self):
        # Given: Corrupt JSON encountered while reading market_hours.json
        with patch("builtins.open", side_effect=json.JSONDecodeError("Expecting value", "{", 1)):
            # When: Calling load_market_hours()
            result = load_market_hours()
        # Then: Returns empty dict safely
        assert result == {}


class TestFilterMarketHoursDST:
    """Tests for DST-aware vectorized filtering in backtest_engine.data."""

    def test_tc_n_08_summer_cest_shifts_one_hour_earlier_in_utc(self):
        # Given: Summer 1-minute UTC data (CEST = UTC+2) and Xetra config
        df = _minute_df("2026-07-15")
        with patch("backtest_engine.data._load_market_hours_config", return_value=_xetra_cfg()):
            # When: Filtering market hours
            filtered = filter_market_hours(df, symbol="SAP", repo_root=REPO_ROOT)
        # Then: Retained window is 07:00-15:30 UTC (09:00-17:30 CEST)
        assert filtered.index[0] == pd.Timestamp("2026-07-15 07:00:00")
        assert filtered.index[-1] == pd.Timestamp("2026-07-15 15:30:00")
        assert len(filtered) == 511

    def test_tc_n_09_winter_cet_case_insensitive_symbol(self):
        # Given: Winter 1-minute UTC data (CET = UTC+1) and lowercase symbol
        df = _minute_df("2026-12-29")
        with patch("backtest_engine.data._load_market_hours_config", return_value=_xetra_cfg()):
            # When: Filtering with lowercase "sap"
            filtered = filter_market_hours(df, symbol="sap", repo_root=REPO_ROOT)
        # Then: Retained window is 08:00-16:30 UTC (09:00-17:30 CET)
        assert filtered.index[0] == pd.Timestamp("2026-12-29 08:00:00")
        assert filtered.index[-1] == pd.Timestamp("2026-12-29 16:30:00")
        assert len(filtered) == 511

    def test_tc_b_15_empty_dataframe_returned_unchanged(self):
        # Given: Empty DataFrame with DatetimeIndex
        empty_df = pd.DataFrame({"close": []}, index=pd.DatetimeIndex([]))
        # When: Filtering market hours
        result = filter_market_hours(empty_df, symbol="SAP", repo_root=REPO_ROOT)
        # Then: Returned empty unchanged
        assert result.empty

    def test_tc_e_07_parse_tz_offset_invalid_raises(self):
        # Given: Invalid tz_offset string
        # When / Then: ValueError with explicit message is raised
        with pytest.raises(ValueError, match="Invalid tz_offset format: 'bad'"):
            _parse_tz_offset("bad")

    def test_tc_e_08_non_datetime_index_raises(self):
        # Given: DataFrame without DatetimeIndex
        df = pd.DataFrame({"close": [1.0]})
        # When / Then: ValueError with explicit message is raised
        with pytest.raises(ValueError, match="Cannot filter market hours without a DatetimeIndex"):
            filter_market_hours(df, symbol="SAP", repo_root=REPO_ROOT)

    @pytest.mark.parametrize(
        "entry",
        [
            {"open": "bad", "close": "17:30", "tz_offset": "+01:00"},
            {"open": "17:30", "close": "09:00", "tz_offset": "+01:00"},
            {"open": "09:00", "close": "17:30", "tz_offset": "bad"},
            {"open": "09:00", "close": "17:30"},
        ],
    )
    def test_tc_e_09_malformed_entry_returns_unchanged(self, entry: dict):
        # Given: Malformed market_hours entry
        df = _minute_df("2026-07-15")
        with patch("backtest_engine.data._load_market_hours_config", return_value={"BAD": entry}):
            # When: Filtering market hours
            result = filter_market_hours(df, symbol="BAD", repo_root=REPO_ROOT)
        # Then: Original DataFrame is returned unchanged
        assert len(result) == len(df)

    def test_tc_e_10_unknown_timezone_uses_fixed_offset_fallback(self):
        # Given: Unknown IANA timezone with valid fixed offset "+01:00"
        df = _minute_df("2026-07-15")
        cfg = {
            "SAP": {
                "open": "09:00",
                "close": "17:30",
                "timezone": "Mars/Olympus",
                "tz_offset": "+01:00",
            }
        }
        with patch("backtest_engine.data._load_market_hours_config", return_value=cfg):
            # When: Filtering market hours
            filtered = filter_market_hours(df, symbol="SAP", repo_root=REPO_ROOT)
        # Then: Falls back cleanly to fixed +01:00 offset
        assert filtered.index[0] == pd.Timestamp("2026-07-15 08:00:00")
        assert filtered.index[-1] == pd.Timestamp("2026-07-15 16:30:00")


def _sample_exchanges_payload() -> list[dict]:
    """Synthetic T212 /equity/metadata/exchanges slice covering Xetra (54) and Gettex (172)."""
    return [
        {
            "id": 41,
            "name": "Deutsche Börse Xetra",
            "workingSchedules": [
                {
                    "id": 54,
                    "timeEvents": [
                        {"date": "2026-12-29T08:00:03.000Z", "type": "OPEN"},
                        {"date": "2026-12-29T16:30:00.000Z", "type": "CLOSE"},
                        {"date": "2026-12-29T02:00:00.000Z", "type": "PRE_MARKET_OPEN"},
                        {"date": "2026-12-30T08:00:03.000Z", "type": "OPEN"},
                        {"date": "2026-12-30T13:00:00.000Z", "type": "CLOSE"},
                        # 2026-12-31 and 2027-01-01 intentionally omitted -> holidays
                        {"date": "2027-01-04T08:00:03.000Z", "type": "OPEN"},
                        {"date": "2027-01-04T16:30:00.000Z", "type": "CLOSE"},
                        {"date": "2027-01-05T08:00:03.000Z", "type": "OPEN"},
                        {"date": "2027-01-05T16:30:00.000Z", "type": "CLOSE"},
                    ],
                }
            ],
        },
        {
            "id": 72,
            "name": "Gettex",
            "workingSchedules": [
                {
                    "id": 172,
                    "timeEvents": [
                        {"date": "2026-12-29T06:30:00.000Z", "type": "OPEN"},
                        {"date": "2026-12-29T22:00:00.000Z", "type": "CLOSE"},
                        {"date": "2026-12-30T06:30:00.000Z", "type": "OPEN"},
                        {"date": "2026-12-30T13:00:00.000Z", "type": "CLOSE"},
                        {"date": "2027-01-04T06:30:00.000Z", "type": "OPEN"},
                        {"date": "2027-01-04T22:00:00.000Z", "type": "CLOSE"},
                    ],
                }
            ],
        },
    ]


class TestExchangesCalendarSync:
    """Tests for daily cached synchronization of T212 /equity/metadata/exchanges."""

    def test_tc_s_n_01_extract_schedule_calendar(self):
        # Given: T212 exchanges payload with holidays (Dec 31, Jan 01) and early close (Dec 30)
        from backtest_engine.live.utils import extract_schedule_calendar
        payload = _sample_exchanges_payload()
        # When: Extracting schedules 54 (Xetra) and 172 (Gettex) in Europe/Berlin
        cals = extract_schedule_calendar(payload, {54: "Europe/Berlin", 172: "Europe/Berlin"})
        # Then: Regular hours, holidays, and early closes match T212 exactly
        assert cals[54]["open"] == "09:00"
        assert cals[54]["close"] == "17:30"
        assert cals[54]["holidays"] == ["2026-12-31", "2027-01-01"]
        assert cals[54]["early_closes"] == {"2026-12-30": "14:00"}
        assert cals[172]["open"] == "07:30"
        assert cals[172]["close"] == "23:00"
        assert cals[172]["holidays"] == ["2026-12-31", "2027-01-01"]
        assert cals[172]["early_closes"] == {"2026-12-30": "14:00"}

    def test_tc_s_n_02_merge_preserves_outside_window_and_does_not_mutate(self):
        # Given: Base config with a static holiday inside window (stale) and one outside (future)
        from backtest_engine.live.utils import merge_market_hours_with_exchanges
        base = {
            "SAP": {
                "exchange": "XETRA",
                "working_schedule_id": 54,
                "open": "09:00",
                "close": "17:30",
                "timezone": "Europe/Berlin",
                "holidays": ["2027-01-04", "2027-04-02"],
                "early_closes": {"2026-12-29": "15:00", "2027-04-01": "14:00"},
            }
        }
        # When: Merging live exchanges payload (window 2026-12-29 -> 2027-01-05)
        merged = merge_market_hours_with_exchanges(base, _sample_exchanges_payload())
        # Then: Inside window is authoritative from live API; outside window is preserved; base untouched
        assert merged["SAP"]["holidays"] == ["2026-12-31", "2027-01-01", "2027-04-02"]
        assert merged["SAP"]["early_closes"] == {"2026-12-30": "14:00", "2027-04-01": "14:00"}
        assert base["SAP"]["holidays"] == ["2027-01-04", "2027-04-02"]

    def test_tc_s_n_03_save_and_load_cache_roundtrip(self, tmp_path):
        # Given: Temp cache file path and valid payload
        from backtest_engine.live.utils import load_exchanges_cache, save_exchanges_cache
        cache_file = str(tmp_path / "exchanges.json")
        payload = _sample_exchanges_payload()
        # When: Persisting atomically and reading back
        saved_path = save_exchanges_cache(payload, cache_path=cache_file)
        loaded = load_exchanges_cache(cache_path=cache_file, max_age_seconds=86400.0)
        # Then: Payload matches identically and file exists without leftover .tmp
        assert saved_path == cache_file
        assert loaded == payload
        assert not (tmp_path / "exchanges.json.tmp").exists()

    def test_tc_s_n_04_effective_market_hours_memoizes_by_mtime(self, tmp_path):
        # Given: Fresh cache file with a holiday on 2027-01-05 added in a later update
        import os
        from backtest_engine.live.utils import get_effective_market_hours, save_exchanges_cache
        cache_file = str(tmp_path / "memo_exchanges.json")
        base = {
            "SAP": {
                "exchange": "XETRA",
                "working_schedule_id": 54,
                "open": "09:00",
                "close": "17:30",
                "timezone": "Europe/Berlin",
            }
        }
        save_exchanges_cache(_sample_exchanges_payload(), cache_path=cache_file)
        # When: Reading twice with unchanged mtime
        first = get_effective_market_hours(base, cache_path=cache_file)
        second = get_effective_market_hours(base, cache_path=cache_file)
        # Then: Memoized object is reused
        assert first is second
        assert "2027-01-01" in first["SAP"]["holidays"]
        # When: Updating cache file with a strictly newer mtime (remove Jan 05)
        updated = _sample_exchanges_payload()
        updated[0]["workingSchedules"][0]["timeEvents"] = updated[0]["workingSchedules"][0]["timeEvents"][:-2]
        save_exchanges_cache(updated, cache_path=cache_file)
        future_mtime = os.path.getmtime(cache_file) + 2.0
        os.utime(cache_file, (future_mtime, future_mtime))
        third = get_effective_market_hours(base, cache_path=cache_file)
        # Then: Memo invalidates and reflects new payload
        assert third is not first
        assert third["SAP"]["holidays"] == ["2026-12-31", "2027-01-01"]

    def test_tc_s_n_05_engine_syncs_once_per_day(self, tmp_path, monkeypatch):
        # Given: Engine with mock T212 client and empty cache path
        from unittest.mock import MagicMock
        from backtest_engine.live.paper_trading.engine import PaperTradingEngine
        cache_file = str(tmp_path / "engine_exchanges.json")
        monkeypatch.setenv("T212_EXCHANGES_CACHE_PATH", cache_file)
        engine = PaperTradingEngine(db_url="sqlite:///:memory:")
        engine.t212_client = MagicMock()
        engine.t212_client.get_exchanges.return_value = _sample_exchanges_payload()
        # When: Running refresh twice within 24h
        engine._maybe_refresh_market_hours()
        engine._maybe_refresh_market_hours()
        # Then: Broker called exactly once and both engine & executor updated
        assert engine.t212_client.get_exchanges.call_count == 1
        assert "2026-12-31" in engine.market_hours["SAP"]["holidays"]
        assert engine.executor.market_hours is engine.market_hours

    def test_tc_s_n_06_engine_reuses_fresh_cache_without_api_call(self, tmp_path, monkeypatch):
        # Given: Fresh cache already on disk (< 24h)
        from unittest.mock import MagicMock
        from backtest_engine.live.paper_trading.engine import PaperTradingEngine
        from backtest_engine.live.utils import save_exchanges_cache
        cache_file = str(tmp_path / "warm_exchanges.json")
        monkeypatch.setenv("T212_EXCHANGES_CACHE_PATH", cache_file)
        save_exchanges_cache(_sample_exchanges_payload(), cache_path=cache_file)
        engine = PaperTradingEngine(db_url="sqlite:///:memory:")
        engine.t212_client = MagicMock()
        # When: Refreshing market hours
        engine._maybe_refresh_market_hours()
        # Then: Zero broker API calls; calendar loaded from cache
        assert engine.t212_client.get_exchanges.call_count == 0
        assert "2027-01-01" in engine.market_hours["teniteur"]["holidays"]

    def test_tc_s_n_07_client_get_exchanges_calls_metadata_endpoint(self):
        # Given: Trading212Client with mocked _request
        from unittest.mock import MagicMock
        from backtest_engine.live.trading212.client import Trading212Client
        client = Trading212Client.__new__(Trading212Client)
        resp = MagicMock()
        resp.json.return_value = _sample_exchanges_payload()
        client._request = MagicMock(return_value=resp)
        # When: Calling get_exchanges()
        result = client.get_exchanges()
        # Then: Requests GET /equity/metadata/exchanges
        client._request.assert_called_once_with("GET", "/equity/metadata/exchanges")
        assert len(result) == 2

    def test_tc_s_b_01_single_day_partial_payload_keeps_static_hours(self):
        # Given: Partial 1-day early-close payload (day_count < 3)
        from backtest_engine.live.utils import merge_market_hours_with_exchanges
        base = {
            "SAP": {
                "exchange": "XETRA",
                "working_schedule_id": 54,
                "open": "09:00",
                "close": "17:30",
                "timezone": "Europe/Berlin",
            }
        }
        partial = [
            {
                "id": 41,
                "name": "Deutsche Börse Xetra",
                "workingSchedules": [
                    {
                        "id": 54,
                        "timeEvents": [
                            {"date": "2026-12-30T08:00:00Z", "type": "OPEN"},
                            {"date": "2026-12-30T13:00:00Z", "type": "CLOSE"},
                        ],
                    }
                ],
            }
        ]
        # When: Merging partial payload
        merged = merge_market_hours_with_exchanges(base, partial)
        # Then: Regular open/close remain intact (09:00-17:30)
        assert merged["SAP"]["open"] == "09:00"
        assert merged["SAP"]["close"] == "17:30"

    def test_tc_s_b_02_stale_cache_returns_none(self, tmp_path):
        # Given: Cache file aged 86401s (> 24h)
        import os
        import time
        from backtest_engine.live.utils import load_exchanges_cache, save_exchanges_cache
        cache_file = str(tmp_path / "stale.json")
        save_exchanges_cache(_sample_exchanges_payload(), cache_path=cache_file)
        old = time.time() - 86401.0
        os.utime(cache_file, (old, old))
        # When: Loading with max_age_seconds=86400
        result = load_exchanges_cache(cache_path=cache_file, max_age_seconds=86400.0)
        # Then: Considered stale -> None
        assert result is None

    def test_tc_s_b_03_extract_empty_or_null_returns_empty(self):
        # Given / When / Then: Empty or NULL inputs return {}
        from backtest_engine.live.utils import extract_schedule_calendar
        assert extract_schedule_calendar([], {}) == {}
        assert extract_schedule_calendar(None, {54: "Europe/Berlin"}) == {}

    def test_tc_s_e_01_save_invalid_payload_type_raises(self, tmp_path):
        # Given: Non-list payload passed to save_exchanges_cache
        from backtest_engine.live.utils import save_exchanges_cache
        # When / Then: Raises ValueError with explicit message
        with pytest.raises(ValueError, match="exchanges payload must be a list, got dict"):
            save_exchanges_cache({"bad": 1}, cache_path=str(tmp_path / "bad.json"))  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "raw_content",
        ["{corrupt", '["not-a-dict"]', '{"exchanges": "not-a-list"}'],
    )
    def test_tc_s_e_02_load_corrupt_cache_returns_none(self, tmp_path, raw_content: str):
        # Given: Corrupt or malformed cache file
        from backtest_engine.live.utils import load_exchanges_cache
        cache_file = tmp_path / "corrupt.json"
        cache_file.write_text(raw_content, encoding="utf-8")
        # When: Loading cache
        result = load_exchanges_cache(cache_path=str(cache_file))
        # Then: Fail-safe returns None
        assert result is None

    def test_tc_s_e_03_effective_market_hours_missing_cache_fallback(self, tmp_path):
        # Given: Non-existent cache file path
        from backtest_engine.live.utils import get_effective_market_hours
        base = _xetra_cfg()
        # When: Requesting effective hours
        result = get_effective_market_hours(base, cache_path=str(tmp_path / "missing.json"))
        # Then: Returns copy of static base_hours
        assert result == base
        assert result is not base

    def test_tc_s_e_04_engine_sync_network_error_falls_back_and_throttles(self, tmp_path, monkeypatch):
        # Given: Broker raises RequestException on get_exchanges()
        from unittest.mock import MagicMock
        import requests
        from backtest_engine.live.paper_trading.engine import PaperTradingEngine
        cache_file = str(tmp_path / "err_exchanges.json")
        monkeypatch.setenv("T212_EXCHANGES_CACHE_PATH", cache_file)
        engine = PaperTradingEngine(db_url="sqlite:///:memory:")
        engine.t212_client = MagicMock()
        engine.t212_client.get_exchanges.side_effect = requests.exceptions.ConnectionError("timeout")
        # When: Running refresh twice
        engine._maybe_refresh_market_hours()
        engine._maybe_refresh_market_hours()
        # Then: Retains fallback, does not raise, and retries only after 1h cooldown
        assert engine.t212_client.get_exchanges.call_count == 1
        assert engine.market_hours["SAP"]["open"] == "09:00"

    def test_tc_s_e_05_engine_sync_invalid_schema_falls_back(self, tmp_path, monkeypatch):
        # Given: Broker returns non-list JSON object
        from unittest.mock import MagicMock
        from backtest_engine.live.paper_trading.engine import PaperTradingEngine
        cache_file = str(tmp_path / "schema_err.json")
        monkeypatch.setenv("T212_EXCHANGES_CACHE_PATH", cache_file)
        engine = PaperTradingEngine(db_url="sqlite:///:memory:")
        engine.t212_client = MagicMock()
        engine.t212_client.get_exchanges.return_value = {"unexpected": True}
        # When: Running refresh
        engine._maybe_refresh_market_hours()
        # Then: Gracefully keeps fallback without creating corrupt cache
        assert not (tmp_path / "schema_err.json").exists()
        assert engine.market_hours["SAP"]["open"] == "09:00"

    def test_tc_s_e_06_engine_sync_without_client_is_noop(self, tmp_path, monkeypatch):
        # Given: Engine with t212_client=None
        from backtest_engine.live.paper_trading.engine import PaperTradingEngine
        monkeypatch.setenv("T212_EXCHANGES_CACHE_PATH", str(tmp_path / "none.json"))
        engine = PaperTradingEngine(db_url="sqlite:///:memory:")
        engine.t212_client = None
        # When: Calling _maybe_refresh_market_hours()
        engine._maybe_refresh_market_hours()
        # Then: Static hours preserved and no cache created
        assert not (tmp_path / "none.json").exists()
        assert engine.market_hours["SAP"]["open"] == "09:00"

    def test_tc_s_e_07_extract_skips_malformed_events_and_unknown_tz(self):
        # Given: Payload with bool schedule id, unknown timezone, and malformed ISO date
        from backtest_engine.live.utils import extract_schedule_calendar
        payload = [
            {
                "id": 1,
                "workingSchedules": [
                    {"id": True, "timeEvents": [{"date": "2027-01-04T08:00:00Z", "type": "OPEN"}]},
                    {"id": 99, "timeEvents": [{"date": "2027-01-04T08:00:00Z", "type": "OPEN"}]},
                    {
                        "id": 54,
                        "timeEvents": [
                            {"date": "not-iso", "type": "OPEN"},
                            {"date": "2027-01-04T08:00:00Z", "type": "OPEN"},
                            {"date": "2027-01-04T16:30:00Z", "type": "CLOSE"},
                        ],
                    },
                ],
            }
        ]
        # When: Parsing with valid tz for 54 and invalid tz for 99
        cals = extract_schedule_calendar(payload, {54: "Europe/Berlin", 99: "Mars/Olympus"})
        # Then: Only valid schedule 54 is retained; invalid entries skipped safely
        assert list(cals.keys()) == [54]
        assert cals[54]["open"] == "09:00"
        assert cals[54]["close"] == "17:30"

    def test_tc_s_e_08_api_is_market_open_uses_cached_exchanges_overlay(self, tmp_path, monkeypatch):
        # Given: Fresh cache marking 2027-01-05 (Tuesday) as a holiday on Xetra (missing event)
        from backtest_engine.live.paper_trading import api as pt_api
        from backtest_engine.live.utils import save_exchanges_cache
        cache_file = str(tmp_path / "api_exchanges.json")
        monkeypatch.setenv("T212_EXCHANGES_CACHE_PATH", cache_file)
        payload = _sample_exchanges_payload()
        # Drop 2027-01-05 and add 2027-01-06 so 2027-01-05 becomes an unscheduled weekday holiday
        events = payload[0]["workingSchedules"][0]["timeEvents"][:-2]
        events.extend([
            {"date": "2027-01-06T08:00:03.000Z", "type": "OPEN"},
            {"date": "2027-01-06T16:30:00.000Z", "type": "CLOSE"},
        ])
        payload[0]["workingSchedules"][0]["timeEvents"] = events
        save_exchanges_cache(payload, cache_path=cache_file)
        # When: Checking api.is_market_open("SAP") on 2027-01-05 10:00 UTC
        with patch("backtest_engine.live.utils.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2027, 1, 5, 10, 0, tzinfo=timezone.utc)
            mock_dt.fromisoformat.side_effect = datetime.fromisoformat
            assert pt_api.is_market_open("SAP") is False

