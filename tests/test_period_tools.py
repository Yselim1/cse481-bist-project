import pandas as pd
import pytest

from bist_analytics.analysis.period import period_performance, scan_indicator_events
from bist_analytics.strategy import label_rules as lr


def _frame(closes, rsi, upper=None, lower=None):
    idx = pd.bdate_range("2024-01-01", periods=len(closes))
    close = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame({"close": close, "raw_close": close * 1.1, "high": close + 1, "low": close - 1,
                         "rsi": rsi, "bb_upper": upper if upper is not None else close + 5,
                         "bb_lower": lower if lower is not None else close - 5,
                         "supertrend_direction": 1.0}, index=idx)


def test_period_performance_return_drawdown_and_extremes():
    f = _frame([100, 120, 90, 60, 80, 110], [50] * 6)
    p = period_performance(f)
    assert p["total_return"] == pytest.approx(0.10)
    assert p["max_drawdown"] == pytest.approx(-0.5)
    assert (p["max_drawdown_peak_date"], p["max_drawdown_trough_date"]) == ("2024-01-02", "2024-01-04")
    assert p["highest_close_date"] == "2024-01-02" and p["lowest_close"] == 60
    assert p["return_from_lowest_close_to_end"] == pytest.approx(110 / 60 - 1, abs=1e-4)
    assert p["total_return_raw_close"] == pytest.approx(0.10)


def test_scan_groups_consecutive_sessions_and_flags_outcomes_after_end():
    closes = [100.0] * 40
    rsi = [50.0] * 40
    rsi[2] = rsi[3] = 85.0  # one episode of two sessions
    rsi[25] = 82.0          # inside the window, but its 10-day outcome lies after end
    rsi[35] = 90.0          # after end: must not be detected
    closes[12], closes[22], closes[35] = 95.0, 90.0, 120.0
    f = _frame(closes, rsi)
    end = f.index[29]
    out = scan_indicator_events(f, rsi_above=80, end=end)
    assert out["matching_sessions"] == 3 and out["last_session"]["date"] == str(end.date())
    first, late = out["episodes"]
    assert (first["first_date"], first["days"], first["extreme_rsi"]) == ("2024-01-03", 2, 85.0)
    assert first["forward_10d"] == pytest.approx(-0.05) and first["reversal_10d"] is True
    assert first["forward_20d"] == pytest.approx(-0.10) and first["forward_20d_known_at_end"] is True
    assert late["forward_10d"] == pytest.approx(0.20) and late["forward_10d_known_at_end"] is False
    assert late["forward_20d"] is None and late["reversal_20d"] is None
    summary = lr.summarize_indicator_scan(out, rsi_above=80)
    assert summary["complete_10d"] == 1  # the after-end outcome is not used for the label
    assert "after end date" in lr.episode_lines(out["episodes"], "overbought")[1]


def test_scan_band_filter_and_argument_validation():
    closes = [100.0] * 25
    rsi = [25.0] * 25
    lower = [90.0] * 25
    lower[4] = 99.5  # only session 4 touches the lower band (low = 99)
    f = _frame(closes, rsi, lower=lower)
    out = scan_indicator_events(f, rsi_below=30, band="lower")
    assert [e["first_date"] for e in out["episodes"]] == ["2024-01-05"]
    assert out["episodes"][0]["low_touched_lower_band_days"] == 1
    with pytest.raises(ValueError):
        scan_indicator_events(f, rsi_above=70, rsi_below=30)
    with pytest.raises(ValueError):
        scan_indicator_events(f, rsi_below=30, band="middle")


def test_scan_summary_label_requires_current_extreme():
    scan = {"direction": "overbought", "matching_sessions": 3,
            "episodes": [{"first_date": d, "forward_10d": -0.02, "reversal_10d": True,
                          "forward_20d": -0.05, "reversal_20d": True} for d in ("a", "b", "c")],
            "last_session": {"rsi": 72.0}}
    assert lr.summarize_indicator_scan(scan, rsi_above=80)["label_by_rule"] == "WATCH"
    scan["last_session"]["rsi"] = 84.0
    s = lr.summarize_indicator_scan(scan, rsi_above=80)
    assert s["label_by_rule"] == "TECHNICAL_REVERSAL_CANDIDATE" and s["reversal_direction"] == "down"
    assert s["reversal_rate_20d"] == 1.0 and s["complete_20d"] == 3


def test_rank_period_returns_orders_highest_first():
    rows = [{"ticker": "A", "total_return": 0.1}, {"ticker": "B", "total_return": 1.9},
            {"ticker": "C", "total_return": 0.8}]
    assert [r["ticker"] for r in lr.rank_period_returns(rows)] == ["B", "C", "A"]


def test_mcp_accepts_bare_bist_code_but_rejects_unknown(monkeypatch):
    from types import SimpleNamespace

    from bist_analytics.mcp import server
    fake = SimpleNamespace(config=SimpleNamespace(ticker="THYAO.IS"), universe_prices={"KRDMD.IS": None})
    monkeypatch.setattr(server, "analysis", lambda: fake)
    assert server.canonical_ticker("KRDMD") == "KRDMD.IS"
    assert server.canonical_ticker("krdmd") == "KRDMD.IS"
    assert server.canonical_ticker("THYAO") == "THYAO.IS"
    assert server.canonical_ticker("FOO") == "FOO"
