"""Period statistics over an explicit [start, end] window.

``period_performance`` answers "total return / maximum drawdown / peak date" questions over
the window's sessions; ``scan_indicator_events`` answers "on which dates did RSI(14) cross X,
was price outside the Bollinger band, and what happened in the next N sessions" questions.
Scan outcomes may use cached sessions after ``end`` and are flagged when they do.
"""

from __future__ import annotations

import pandas as pd

FORWARD_HORIZONS = (10, 20)
EPISODE_GAP_SESSIONS = 3


def _d(ts) -> str:
    return str(pd.Timestamp(ts).date())


def _r(value, digits: int = 4):
    return None if value is None or pd.isna(value) else round(float(value), digits)


def period_performance(frame: pd.DataFrame) -> dict:
    """Return, drawdown and extremes for a window of adjusted closes (plus raw close return)."""
    close = frame["close"].dropna()
    if len(close) < 2:
        raise ValueError("window needs at least 2 sessions")
    drawdown = close / close.cummax() - 1
    trough = drawdown.idxmin()
    peak = close.loc[:trough].idxmax()
    high_day, low_day = close.idxmax(), close.idxmin()
    after_low = close.loc[low_day:]
    result = {
        "first_session": _d(close.index[0]), "last_session": _d(close.index[-1]),
        "sessions": int(len(close)),
        "start_close": _r(close.iloc[0]), "end_close": _r(close.iloc[-1]),
        "total_return": _r(close.iloc[-1] / close.iloc[0] - 1),
        "max_drawdown": _r(drawdown.min()),
        "max_drawdown_peak_date": _d(peak), "max_drawdown_peak_close": _r(close[peak]),
        "max_drawdown_trough_date": _d(trough), "max_drawdown_trough_close": _r(close[trough]),
        "highest_close_date": _d(high_day), "highest_close": _r(close[high_day]),
        "lowest_close_date": _d(low_day), "lowest_close": _r(close[low_day]),
        "return_from_lowest_close_to_end": _r(close.iloc[-1] / close[low_day] - 1),
        "highest_close_after_lowest": _r(after_low.max()),
    }
    if "raw_close" in frame:
        raw = frame["raw_close"].dropna()
        if len(raw) >= 2:
            result["total_return_raw_close"] = _r(raw.iloc[-1] / raw.iloc[0] - 1)
    return result


def scan_indicator_events(frame: pd.DataFrame, *, rsi_above: float | None = None,
                          rsi_below: float | None = None, band: str | None = None,
                          start=None, end=None) -> dict:
    """Sessions in [start, end] with RSI > rsi_above or RSI <= rsi_below (optionally also
    touching a Bollinger band), grouped into episodes.

    ``frame`` may extend past ``end``: forward returns then use those later sessions, and each
    is flagged ``forward_{h}d_known_at_end`` (False when the horizon ends after ``end``), so a
    retrospective question gets its outcome while a label decided at ``end`` can ignore it."""
    if (rsi_above is None) == (rsi_below is None):
        raise ValueError("give exactly one of rsi_above or rsi_below")
    if band not in (None, "upper", "lower"):
        raise ValueError("band must be 'upper', 'lower' or omitted")
    start = frame.index[0] if start is None else pd.Timestamp(start)
    end = frame.index[-1] if end is None else pd.Timestamp(end)
    in_window = (frame.index >= start) & (frame.index <= end)
    if in_window.sum() < 1:
        raise ValueError("no sessions in [start, end]")
    end_pos = int(in_window.nonzero()[0][-1])
    direction = "overbought" if rsi_above is not None else "oversold"
    mask = frame.rsi > rsi_above if rsi_above is not None else frame.rsi <= rsi_below
    if band == "upper":
        mask &= frame.high >= frame.bb_upper
    elif band == "lower":
        mask &= frame.low <= frame.bb_lower
    mask = mask.fillna(False) & in_window
    close = frame.close
    positions = [i for i, hit in enumerate(mask.to_numpy()) if hit]

    groups: list[list[int]] = []
    for pos in positions:
        if groups and pos - groups[-1][-1] <= EPISODE_GAP_SESSIONS:
            groups[-1].append(pos)
        else:
            groups.append([pos])

    episodes = []
    for group in groups:
        first = group[0]
        rows = frame.iloc[group]
        extreme = rows.rsi.max() if direction == "overbought" else rows.rsi.min()
        start_close = close.iloc[first]
        episode = {
            "first_date": _d(frame.index[first]), "last_date": _d(frame.index[group[-1]]),
            "days": len(group),
            "first_close": _r(start_close), "first_rsi": _r(frame.rsi.iloc[first], 1),
            "extreme_rsi": _r(extreme, 1),
        }
        if direction == "overbought":
            episode["close_above_upper_band_days"] = int((rows.close > rows.bb_upper).sum())
            episode["high_touched_upper_band_days"] = int((rows.high >= rows.bb_upper).sum())
        else:
            episode["close_below_lower_band_days"] = int((rows.close < rows.bb_lower).sum())
            episode["low_touched_lower_band_days"] = int((rows.low <= rows.bb_lower).sum())
        for h in FORWARD_HORIZONS:
            stop = first + h
            if stop < len(frame):
                ret = close.iloc[stop] / start_close - 1
                episode[f"forward_{h}d"] = _r(ret)
                if h == FORWARD_HORIZONS[-1]:
                    path = close.iloc[first + 1:stop + 1] / start_close - 1
                    episode[f"max_gain_{h}d"] = _r(path.max())
                    episode[f"max_loss_{h}d"] = _r(path.min())
                reverted = ret < 0 if direction == "overbought" else ret > 0
                episode[f"reversal_{h}d"] = bool(reverted)
                episode[f"forward_{h}d_known_at_end"] = stop <= end_pos
            else:
                episode[f"forward_{h}d"] = None
                episode[f"reversal_{h}d"] = None
                episode[f"forward_{h}d_known_at_end"] = False
        episodes.append(episode)

    last = frame.iloc[end_pos]
    return {"direction": direction, "episodes": episodes,
            "matching_sessions": len(positions),
            "last_session": {"date": _d(frame.index[end_pos]), "close": _r(last.close),
                             "rsi": _r(last.rsi, 1), "bb_upper": _r(last.bb_upper),
                             "bb_lower": _r(last.bb_lower),
                             "supertrend_direction": _r(last.get("supertrend_direction"), 0)}}
