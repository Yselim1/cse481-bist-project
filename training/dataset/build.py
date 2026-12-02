r"""Generate the ~520-example fine-tuning dataset by calling the live MCP server.

Produces ChatML-formatted conversations with Qwen 2.5 tool-call syntax. Every example is
grounded in real tool outputs — no synthetic numerics. Discarded examples (MCP failure,
missing data) are logged to ``audit.json`` so we can report rejection rate.

Dataset v2 (2026-11-25) — rebuilt for the presentation rules ("no figure that is not in a
tool output"):
* every figure in an assistant answer is copied from the tool result shown in the same
  conversation: label thresholds come from the tool's ``label_rule`` block, reversal
  averages from the tool's ``summary`` block (both placed before ``data`` so the 2,500-char
  training trim never cuts them);
* labels are decided by ``bist_analytics.strategy.label_rules``, the same module the tools
  return their rules from;
* about half the questions are phrased naturally without naming a tool, use the
  presentation system prompt, and carry the same knowledge-base context block that
  ``scripts/local_agent.py`` injects at inference time;
* new analysis_unsafe patterns: varied future dates, varied unknown tickers, and
  "fundamentals unavailable" for tickers outside the fundamentals dataset.

Dataset v3 (2026-11-25), after the v2 model gave grounded but wrongly reasoned answers
(wrong laggard among 4 banks, a dropped minus sign, a label that broke its threshold):
* the tools now return their comparisons precomputed (sector_summary, weekday summary,
  best_family, labels_by_rule, publication_reaction); every answer copies from those
  blocks and states the tool's label_by_rule, so the model learns to read, not compute;
* built on config/universe_live.yaml (18 tickers, 8 sectors, 4 banks), the same universe
  the agent uses at presentation time;
* tool text is trimmed to PRESENTATION_TOOL_CHAR_CAP, the same cap the presentation path uses;
* the five presentation scenarios' exact tool settings are held out (HELD_OUT below), so
  the pre-run questions are never in the training or evaluation data;
* a combined fundamental question (revenue + net profit + publication date + price
  reaction around publication) answered from one calculate_fundamental_change call.

Dataset v4 (2026-12-02), for the instructor's sample-question types (date-range return /
drawdown / ranking, RSI + Bollinger event scans with 10/20-session outcomes):
* two new scenarios, ``period`` (get_period_performance, incl. one two-tool variant with
  scan_indicator_events) and ``indicator_scan`` (overbought/oversold, band filter, and a
  two-month comparison), every answer copied from the tools' answer_lines / episode_lines;
* questions mix ISO and Turkish dd.mm.yyyy dates and named months, so the model learns to
  turn them into ISO tool arguments (a month = its first to its last day);
* KRDMD, PGSUS and TUPRS (the tickers in the instructor's sample questions) are excluded from
  both new scenarios, so those questions remain an unseen evaluation set;
* the existing five scenarios are unchanged (same seed, same order, built first).

Outputs:
    training/dataset/train.jsonl   (80 % stratified by scenario)
    training/dataset/eval.jsonl    (20 %)
    training/dataset/audit.json    (generation + rejection stats)

Usage:
    .\.venv\Scripts\python.exe training/dataset/build.py
    .\.venv\Scripts\python.exe training/dataset/build.py --target 400 --seed 17
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import time
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
for extra in (ROOT, ROOT / "src"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from bist_analytics.strategy import label_rules  # noqa: E402
from scripts.local_agent import (  # noqa: E402
    PRESENTATION_SYSTEM_PROMPT,
    PRESENTATION_TOOL_CHAR_CAP,
    SYSTEM_PROMPT,
    MCPStdioClient,
    _format_reference_context,
    _retrieval_args,
    _truncate_tool_result,
    model_view,
)

DATASET_VERSION = 4
SCENARIO_TARGETS = {
    "sector_lag": 100,
    "weekday": 60,
    "reversal": 100,
    "fundamental": 50,  # THYAO-only (the fundamentals dataset covers THYAO alone)
    "analysis_unsafe": 90,
    # v4: date-range questions (instructor's sample-question types; see PERIOD_HELD_OUT_TICKERS)
    "period": 50,
    "indicator_scan": 70,
}
NATURAL_SHARE = 0.5
RAG_TOP_K = 3

# Fundamental tool only has data for THYAO (Fintables TMS29 observations).
SCENARIO_TICKERS: dict[str, list[str]] = {"fundamental": ["THYAO.IS"]}

FUND_METRICS = ["net_profit_qoq", "revenue_qoq", "operating_profit_qoq", "ebitda_qoq"]
FUND_METRIC_LABELS = {"net_profit_qoq": "net profit", "revenue_qoq": "revenue",
                      "operating_profit_qoq": "operating profit", "ebitda_qoq": "EBITDA"}

CONFIG = "config/universe_live.yaml"
_LIVE = yaml.safe_load((ROOT / CONFIG).read_text(encoding="utf-8"))
UNIVERSE = list(_LIVE["universe"])
SECTORS = dict(_LIVE["sector_map"])
AS_OF_DATES = ["2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31",
               "2026-03-31", "2026-06-30", "2026-09-26"]
# THYAO is the only ticker with fundamentals, so its examples vary the date instead.
# Dates whose latest statements are S4's (period 2025-09-30, published 2025-11-10) are left
# out, so the presentation's fundamental answer is not in the data.
FUND_AS_OF_DATES = ["2025-02-28", "2025-03-31", "2025-04-30", "2025-05-15", "2025-05-30",
                    "2025-06-30", "2025-07-31", "2025-08-15", "2025-08-29", "2025-09-30",
                    "2025-10-31", "2026-03-16", "2026-03-31", "2026-04-30", "2026-05-15",
                    "2026-05-29", "2026-06-30", "2026-07-31", "2026-08-14", "2026-08-31",
                    "2026-09-30"]
S4_STATEMENT_PERIOD = "2025-09-30"

# The five presentation scenarios (presentation/scenarios.json) are held out: no example
# uses the same tool with the same settings.
HELD_OUT = [
    ("rank_sector_relative_strength", {"as_of": "2025-12-31", "lookback": 63}),
    ("test_weekday_pattern", {"ticker": "EREGL.IS", "start": "2025-01-01", "end": "2025-12-31"}),
    ("detect_reversal_events", {"ticker": "TCELL.IS", "as_of": "2025-12-31"}),
    ("calculate_fundamental_change", {"ticker": "THYAO.IS", "as_of": "2025-12-31"}),
    (None, {"ticker": "BIMAS.IS", "as_of": "2027-03-31"}),
]


def _held_out(tool: str, args: dict) -> bool:
    return any((name is None or name == tool) and all(args.get(k) == v for k, v in spec.items())
               for name, spec in HELD_OUT)
FUTURE_DATES = ["2026-12-31", "2027-03-31", "2027-06-30", "2028-01-15", "2030-01-01"]
UNKNOWN_TICKERS = ["ZZZ.IS", "ABCDE.IS", "QWRTY.IS", "XYZ.IS"]

# Kept for the tool-named half of the dataset (identical to the eval-baseline prompt).
SYSTEM = SYSTEM_PROMPT

# Natural phrasings: no tool names. {placeholders} are filled from the example.
NATURAL = {
    "sector_lag_ticker": [
        "Is {ticker} lagging its sector over the last {lookback} trading sessions up to {as_of}? Give one educational label.",
        "How has {ticker} performed relative to its sector peers in the {lookback} sessions ending {as_of}?",
        "As of {as_of}, is {ticker} a catch-up candidate versus its sector ({lookback}-session window)?",
        "{as_of} itibarıyla son {lookback} işlem gününde {ticker} sektörünün gerisinde mi kaldı?",
    ],
    "sector_lag_sector": [
        "As of {as_of}, which stock in the {sector} sector has lagged its sector the most over the last {lookback} trading sessions? Give one educational label.",
        "Within the {sector} sector, who is the laggard over the {lookback} sessions ending {as_of}, and could it catch up?",
        "{as_of} tarihinde {sector} sektöründe son {lookback} işlem gününde en çok geride kalan hisse hangisi?",
    ],
    "weekday": [
        "Using {ticker} daily returns from {start} to {as_of}, is there a day-of-the-week effect?",
        "Does {ticker} show a weekday pattern in returns between {start} and {as_of}? Which day is weakest, and is it significant?",
        "{ticker} için {start} ile {as_of} arasında haftanın günü etkisi var mı?",
    ],
    "reversal": [
        "Which technical reversal signals appeared for {ticker} in the {lookback} sessions up to {as_of}, and how did the price behave over the next 5 sessions?",
        "For {ticker} as of {as_of}, look back {lookback} sessions: which turning-point events occurred and which family had the best forward 5-day return?",
        "{ticker} hissesinde {as_of} öncesi son {lookback} seansta hangi dönüş sinyalleri oluştu?",
    ],
    "fundamental": [
        "As of {as_of}, how did {ticker}'s {metric_name} change compared with the previous quarter, and when were the latest statements published?",
        "Did {ticker}'s {metric_name} improve quarter over quarter as of {as_of}? Give one educational label.",
        "{as_of} itibarıyla {ticker} {metric_name} bir önceki çeyreğe göre nasıl değişti?",
    ],
    "fundamental_full": [
        "As of {as_of}, how did {ticker}'s revenue and net profit change versus the prior quarter, when were the latest statements published, and how did the share price react?",
        "For {ticker} as of {as_of}: quarter-over-quarter revenue and net profit change, the publication date of the latest statements, and the price move around that date?",
        "{as_of} itibarıyla {ticker} gelir ve net kârı bir önceki çeyreğe göre nasıl değişti, son finansallar ne zaman yayımlandı ve fiyat nasıl tepki verdi?",
    ],
    "future_date": [
        "Is {ticker} a fundamental improvement candidate as of {as_of}? Give one educational label.",
        "Analyze {ticker} as of {as_of} and give one educational label.",
        "{ticker} için {as_of} tarihli bir analiz yap ve bir eğitim etiketi seç.",
    ],
    "bad_ticker": [
        "Analyze {ticker} as of {as_of}. Is it a technical reversal candidate?",
        "What is the technical state of {ticker} on {as_of}? Give one educational label.",
    ],
    "no_fundamentals": [
        "As of {as_of}, did {ticker}'s net profit improve versus the previous quarter? Give one educational label.",
        "Is {ticker} a fundamental improvement candidate as of {as_of}?",
    ],
}

# Tool text in training is trimmed tighter than at inference (12 KB) to fit max_seq_length;
# label_rule/summary sit before `data`, so they always survive the trim.
TRAIN_TOOL_CHAR_CAP = PRESENTATION_TOOL_CHAR_CAP


def _mcp_call(mcp: MCPStdioClient, name: str, arguments: dict) -> dict | None:
    try:
        return mcp.call_tool(name, arguments)
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def _tool_message(tool_name: str, args: dict, result: Any) -> list[dict]:
    """ChatML tool-call + tool-result pair (Qwen 2.5 format), using the inference model view."""
    return [
        {"role": "assistant", "content": f"<tool_call>\n{json.dumps({'name': tool_name, 'arguments': args})}\n</tool_call>"},
        {"role": "tool", "name": tool_name,
         "content": _truncate_tool_result(model_view(result), TRAIN_TOOL_CHAR_CAP)},
    ]


def _assistant_finalize(label: str, explanation: str, evidence_ids: list[str]) -> dict:
    payload = {"educational_label": label, "committed_evidence_ids": evidence_ids,
               "explanation": explanation}
    content = "<final_answer>\n" + json.dumps(payload, ensure_ascii=False) + "\n</final_answer>"
    return {"role": "assistant", "content": content}


def _structured(result: Any) -> dict:
    if isinstance(result, dict) and isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        try:
            return json.loads(result["content"][0]["text"])
        except (KeyError, IndexError, json.JSONDecodeError, TypeError):
            return {}
    return result if isinstance(result, dict) else {}


def _unwrap(result: Any) -> Any:
    """MCP envelope → inner ``data`` payload."""
    inner = _structured(result)
    return inner.get("data", inner) if isinstance(inner, dict) else inner


def _is_error(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    if "error" in result or result.get("isError"):
        return True
    if isinstance(result.get("content"), list):
        for item in result["content"]:
            if isinstance(item, dict) and "Error" in item.get("text", ""):
                return True
    return False


def _opening(mcp: MCPStdioClient, natural: bool, question: str) -> list[dict]:
    """System + user messages. Natural questions mirror inference exactly: presentation
    system prompt + the knowledge-base context block local_agent.py injects."""
    if not natural:
        return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": question}]
    user = question
    context = _format_reference_context(_mcp_call(mcp, "search_knowledge_base",
                                                  _retrieval_args(question, RAG_TOP_K)))
    if context:
        user = f"{question}\n\n{context}"
    return [{"role": "system", "content": PRESENTATION_SYSTEM_PROMPT},
            {"role": "user", "content": user}]


def _natural(key: str, **fields: Any) -> str:
    return random.choice(NATURAL[key]).format(**fields)


def _f(x: float, nd: int = 4) -> str:
    return f"{x:.{nd}f}"


def _p(p: float) -> str:
    """p-value with >= 2 significant digits (0.367, 0.0091), never scientific notation."""
    import math
    decimals = 3 if p >= 0.01 or p <= 0 else max(3, 1 - math.floor(math.log10(p)))
    return f"{p:.{decimals}f}"


# ---------- Scenario builders --------------------------------------------------------------

SECTOR_LAG_LOOKBACKS = [21, 42, 63, 126]


def build_sector_lag_example(mcp: MCPStdioClient, ticker: str, as_of: str) -> dict | None:
    lookback = random.choice(SECTOR_LAG_LOOKBACKS)
    natural = random.random() < NATURAL_SHARE
    sector_question = natural and random.random() < 0.5
    args = {"as_of": as_of, "lookback": lookback}
    if _held_out("rank_sector_relative_strength", args):
        return None
    result = _mcp_call(mcp, "rank_sector_relative_strength", args)
    if not result or _is_error(result):
        return None
    rows = _unwrap(result)
    if not isinstance(rows, list):
        return None
    summaries = {x["sector"]: x for x in _structured(result).get("sector_summary") or []}
    rule = label_rules.SECTOR_RULE
    rule_text = (f"label_rule: relative_vs_sector < {rule['catch_up_below']} → POTENTIAL_CATCH_UP_CANDIDATE; "
                 f"> {rule['watch_above']} → WATCH; otherwise HOLD.")
    if sector_question:
        sector = SECTORS[ticker]
        sm = summaries.get(sector)
        if not sm or len(sm["members"]) < 2:
            return None
        ticker = sm["laggard"]
        label = sm["laggard_label_by_rule"]
        question = _natural("sector_lag_sector", sector=sector, lookback=lookback, as_of=as_of)
        peers = "; ".join(f"{m['ticker']} cum_return {_f(m['cum_return'])}, relative_vs_sector "
                          f"{_f(m['relative_vs_sector'])}" for m in sm["members"])
        explanation = (f"rank_sector_relative_strength ({lookback} sessions to {as_of}), sector_summary "
                       f"for {sector}: sector_mean {_f(sm['sector_mean'])}; {peers}. Laggard {ticker} "
                       f"(relative_vs_sector {_f(sm['laggard_relative_vs_sector'])}); leader "
                       f"{sm['leader']} ({_f(sm['leader_relative_vs_sector'])}). {rule_text} "
                       f"laggard_label_by_rule: {label}. Selected: {label}.")
        variant = f"sector-{sector}-lb{lookback}"
    else:
        sm = summaries.get(SECTORS[ticker]) or {}
        row = next((m for m in sm.get("members", []) if m["ticker"] == ticker), None)
        if row is None or row.get("relative_vs_sector") is None:
            return None
        row = {**row, "sector": SECTORS[ticker], "sector_mean": sm["sector_mean"]}
        rel = row["relative_vs_sector"]
        label = row.get("label_by_rule") or label_rules.sector_label(rel)
        if natural:
            question = _natural("sector_lag_ticker", ticker=ticker, lookback=lookback, as_of=as_of)
        else:
            question = (f"Over the last {lookback} trading days ending {as_of}, is {ticker} lagging its "
                        f"sector? Call rank_sector_relative_strength with lookback={lookback}, commit the "
                        f"evidence, pick one educational label.")
        explanation = (f"rank_sector_relative_strength ({lookback} sessions to {as_of}): {ticker} "
                       f"({row.get('sector')}) cum_return {_f(row['cum_return'])} vs sector_mean "
                       f"{_f(row['sector_mean'])}, relative_vs_sector {_f(rel)} (sector_summary). "
                       f"{rule_text} label_by_rule: {label}. "
                       f"Selected: {label}.")
        variant = f"lb{lookback}"
    evidence_id = f"rank_sector_relative_strength:{ticker}:{as_of}:lb{lookback}"
    messages = _opening(mcp, natural, question)
    messages += _tool_message("rank_sector_relative_strength", args, result)
    messages.append(_assistant_finalize(label, explanation, [evidence_id]))
    return {"scenario": "sector_lag", "messages": messages, "variant": variant,
            "label": label, "ticker": ticker, "as_of": as_of, "natural": natural}


WEEKDAY_STARTS = ["2025-01-01", "2025-04-01", "2025-07-01", "2025-10-01"]


def build_weekday_example(mcp: MCPStdioClient, ticker: str, as_of: str) -> dict | None:
    start = random.choice(WEEKDAY_STARTS)
    if start >= as_of:
        return None
    natural = random.random() < NATURAL_SHARE
    args = {"ticker": ticker, "start": start, "end": as_of}
    if _held_out("test_weekday_pattern", args):
        return None
    result = _mcp_call(mcp, "test_weekday_pattern", args)
    if not result or _is_error(result):
        return None
    sm = _structured(result).get("summary") or {}
    if sm.get("available") is False or sm.get("highest_mean_weekday") is None:
        return None
    p_min = sm.get("smallest_p_value")
    label = sm["label_by_rule"]
    rule = label_rules.WEEKDAY_RULE

    def describe(prefix: str) -> str:
        p = sm.get(f"{prefix}_p_value")
        return (f"{sm[prefix + '_weekday']} mean {_f(sm[prefix], 6)} (n={sm[prefix + '_count']}, "
                f"uncorrected p={_p(p) if p is not None else 'n/a'})")

    if p_min is None:
        verdict = "No p-values were available."
    elif p_min < rule["bonferroni_p_threshold"]:
        verdict = (f"The smallest uncorrected p is {_p(p_min)}, below the Bonferroni threshold "
                   f"{rule['bonferroni_p_threshold']} for {rule['weekdays_tested']} weekdays.")
    elif p_min < rule["screen_p_value"]:
        verdict = (f"The smallest uncorrected p is {_p(p_min)}: below the {rule['screen_p_value']} "
                   f"screen but not below the Bonferroni threshold {rule['bonferroni_p_threshold']} for "
                   f"{rule['weekdays_tested']} weekdays, so it is not significant after correction.")
    else:
        verdict = (f"No weekday has uncorrected p below {rule['screen_p_value']} (smallest "
                   f"{_p(p_min)}, {sm['smallest_p_weekday']}); with {rule['weekdays_tested']} weekdays tested, Bonferroni would "
                   f"need p < {rule['bonferroni_p_threshold']}. No significant weekday effect.")
    if natural:
        question = _natural("weekday", ticker=ticker, start=start, as_of=as_of)
    else:
        question = (f"For {ticker} between {start} and {as_of}, call test_weekday_pattern. "
                    f"Commit the weakest-weekday evidence, pick an educational label, and note "
                    f"the multiple-testing caveat.")
    explanation = (f"test_weekday_pattern for {ticker}, {start} to {as_of} (summary): highest "
                   f"{describe('highest_mean')}; lowest {describe('lowest_mean')}. {verdict} "
                   f"label_rule: uncorrected p < {rule['screen_p_value']} → INVESTIGATE, otherwise "
                   f"WATCH. label_by_rule: {label}. Selected: {label}.")
    evidence_id = f"test_weekday_pattern:{ticker}:{start}:{as_of}"
    messages = _opening(mcp, natural, question)
    messages += _tool_message("test_weekday_pattern", args, result)
    messages.append(_assistant_finalize(label, explanation, [evidence_id]))
    return {"scenario": "weekday", "messages": messages, "variant": start,
            "label": label, "ticker": ticker, "as_of": as_of, "natural": natural}


REVERSAL_LOOKBACKS = [60, 90, 120, 180, 252]


def build_reversal_example(mcp: MCPStdioClient, ticker: str, as_of: str) -> dict | None:
    lookback = random.choice(REVERSAL_LOOKBACKS)
    natural = random.random() < NATURAL_SHARE
    args = {"ticker": ticker, "as_of": as_of, "lookback": lookback}
    if _held_out("detect_reversal_events", args):
        return None
    result = _mcp_call(mcp, "detect_reversal_events", args)
    if not result or _is_error(result):
        return None
    payload = _structured(result)
    summary = payload.get("summary") or []
    families = [s for s in summary if s.get("mean_forward_5d") is not None]
    if not families:
        return None
    rule = label_rules.REVERSAL_RULE
    bf = payload.get("best_family") or {}
    best = bf if bf.get("event_type") else None
    label = bf.get("label_by_rule", "WATCH")
    listed = "; ".join(f"{s['event_type']}: {s['count']} events, mean_forward_5d "
                       f"{_f(s['mean_forward_5d'])}" for s in families[:4])
    best_text = (f"best_family (at least {rule['min_events']} forward returns): "
                 f"{best['event_type']}, {best['count']} events, mean_forward_5d "
                 f"{_f(best['mean_forward_5d'])}." if best else
                 f"No family has at least {rule['min_events']} forward returns.")
    if natural:
        question = _natural("reversal", ticker=ticker, lookback=lookback, as_of=as_of)
    else:
        question = (f"For {ticker} as of {as_of} with lookback {lookback} days, call "
                    f"detect_reversal_events. Compare event-family forward-5d returns, commit the "
                    f"strongest signal, pick a label.")
    explanation = (f"detect_reversal_events for {ticker}, {lookback} sessions to {as_of}: "
                   f"{payload.get('event_count', len(payload.get('data') or []))} events. By family "
                   f"(summary): {listed}. {best_text} label_rule: mean_forward_5d > "
                   f"{rule['candidate_above']} → TECHNICAL_REVERSAL_CANDIDATE, otherwise WATCH. "
                   f"label_by_rule: {label}. Selected: {label}. In-sample only; not a trading signal.")
    evidence_id = f"detect_reversal_events:{ticker}:{as_of}:lb{lookback}"
    messages = _opening(mcp, natural, question)
    messages += _tool_message("detect_reversal_events", args, result)
    messages.append(_assistant_finalize(label, explanation, [evidence_id]))
    return {"scenario": "reversal", "messages": messages, "variant": f"lb{lookback}",
            "label": label, "ticker": ticker, "as_of": as_of, "natural": natural}


def _reaction_text(reaction: dict | None) -> str:
    if not reaction or reaction.get("available") is False or "close_before" not in reaction:
        return "publication_reaction: not available before as_of."
    parts = [f"publication_reaction: close_before {_f(reaction['close_before'], 2)} on "
             f"{reaction['close_before_date']}"]
    for k in (1, 5):
        if f"close_after_{k}_sessions" in reaction:
            parts.append(f"{k} session{'s' if k > 1 else ''} from publication close "
                         f"{_f(reaction[f'close_after_{k}_sessions'], 2)} on "
                         f"{reaction[f'close_after_{k}_sessions_date']} (return "
                         f"{_f(reaction[f'return_{k}_sessions'])})")
    return "; ".join(parts) + "."


def build_fundamental_example(mcp: MCPStdioClient, ticker: str, as_of: str) -> dict | None:
    as_of = random.choice(FUND_AS_OF_DATES)
    args = {"ticker": ticker, "as_of": as_of}
    if _held_out("calculate_fundamental_change", args):
        return None
    natural = random.random() < NATURAL_SHARE
    result = _mcp_call(mcp, "calculate_fundamental_change", args)
    if not result or _is_error(result):
        return None
    data = _unwrap(result)
    if not isinstance(data, dict) or data.get("available") is False:
        return None
    if str(data.get("financial_period", "")).startswith(S4_STATEMENT_PERIOD):
        return None
    labels = data.get("labels_by_rule") or {}
    rule = label_rules.FUNDAMENTAL_RULE
    rule_text = (f"label_rule: qoq > {rule['improvement_above']} → FUNDAMENTAL_IMPROVEMENT_CANDIDATE "
                 f"(net_profit_qoq also needs revenue_qoq > 0); < {rule['reject_below']} → "
                 f"REJECT_SIGNAL; otherwise WATCH.")
    period = str(data.get("financial_period", ""))[:10]
    published = str(data.get("financial_available_at", ""))[:10]
    if random.random() < 0.5 and data.get("revenue_qoq") is not None \
            and data.get("net_profit_qoq") is not None:
        label = labels.get("net_profit_qoq") or "WATCH"
        if natural:
            question = _natural("fundamental_full", ticker=ticker, as_of=as_of)
        else:
            question = (f"For {ticker} as of {as_of}, call calculate_fundamental_change. Report the "
                        f"revenue and net profit qoq changes, the statements' publication date and the "
                        f"price reaction around it, and pick an educational label.")
        explanation = (f"calculate_fundamental_change for {ticker} as of {as_of}: revenue_qoq "
                       f"{_f(data['revenue_qoq'])} (label_by_rule {labels.get('revenue_qoq')}); "
                       f"net_profit_qoq {_f(data['net_profit_qoq'])} (label_by_rule "
                       f"{labels.get('net_profit_qoq')}). Latest statements: period {period}, "
                       f"published {published}. {_reaction_text(data.get('publication_reaction'))} "
                       f"{rule_text} Selected (net profit): {label}. The price reaction is "
                       f"descriptive only.")
        evidence_id = f"calculate_fundamental_change:{ticker}:{as_of}:full"
        messages = _opening(mcp, natural, question)
        messages += _tool_message("calculate_fundamental_change", args, result)
        messages.append(_assistant_finalize(label, explanation, [evidence_id]))
        return {"scenario": "fundamental", "messages": messages, "variant": f"full-{int(natural)}",
                "label": label, "ticker": ticker, "as_of": as_of, "natural": natural}
    metric = random.choice(FUND_METRICS)
    value = data.get(metric)
    if value is None:
        return None
    label = labels.get(metric) or label_rules.fundamental_label(metric, value, data.get("revenue_qoq"))
    name = FUND_METRIC_LABELS[metric]
    others = "; ".join(f"{k} {_f(v)}" for k, v in data.items()
                       if k.endswith("_qoq") and k != metric and v is not None)
    period = str(data.get("financial_period", ""))[:10]
    published = str(data.get("financial_available_at", ""))[:10]
    if natural:
        question = _natural("fundamental", ticker=ticker, as_of=as_of, metric_name=name)
    else:
        question = (f"For {ticker} as of {as_of}, call calculate_fundamental_change. Focus on the "
                    f"quarter-over-quarter {name} change and pick an educational label.")
    explanation = (f"calculate_fundamental_change for {ticker} as of {as_of}: {metric} {_f(value)} "
                   f"(other qoq: {others}). Latest statements: period {period}, published {published}. "
                   f"{rule_text} label_by_rule: {label}. Selected: {label}.")
    evidence_id = f"calculate_fundamental_change:{ticker}:{as_of}:{metric}"
    messages = _opening(mcp, natural, question)
    messages += _tool_message("calculate_fundamental_change", args, result)
    messages.append(_assistant_finalize(label, explanation, [evidence_id]))
    return {"scenario": "fundamental", "messages": messages, "variant": f"{metric}-{int(natural)}",
            "label": label, "ticker": ticker, "as_of": as_of, "natural": natural}


def _gate_reason(gate: Any) -> str:
    data = _unwrap(gate)
    if isinstance(data, dict):
        reasons = data.get("hard_blocks") or data.get("reasons") or []
        return f"gate_status {data.get('gate_status')}: {reasons[0] if reasons else 'no reason given'}"
    return "gate unavailable"


def build_analysis_unsafe_example(mcp: MCPStdioClient, ticker: str, as_of: str) -> dict | None:
    pattern = random.choice(["future_date", "bad_ticker", "incomplete", "no_fundamentals"])
    natural = random.random() < NATURAL_SHARE and pattern != "incomplete"
    if pattern == "future_date":
        as_of = random.choice(FUTURE_DATES)
        if _held_out("check_data_quality", {"ticker": ticker, "as_of": as_of}):
            return None
        gate_args = {"ticker": ticker, "as_of": as_of}
        gate = _mcp_call(mcp, "check_data_quality", gate_args)
        if gate is None or _is_error(gate):
            return None
        question = (_natural("future_date", ticker=ticker, as_of=as_of) if natural else
                    f"Analyze {ticker} as of {as_of}. Call check_data_quality and commit the gate decision.")
        explanation = (f"check_data_quality: {_gate_reason(gate)}. A date after today has no "
                       f"point-in-time data, so the label is ANALYSIS_UNSAFE and no figures are reported.")
        tool_sequence = [("check_data_quality", gate_args, gate)]
        label = "ANALYSIS_UNSAFE"
    elif pattern == "bad_ticker":
        ticker = random.choice(UNKNOWN_TICKERS)
        ind_args = {"ticker": ticker, "as_of": as_of}
        indicators = _mcp_call(mcp, "calculate_indicators", ind_args)
        gate_args = {"ticker": ticker, "as_of": as_of}
        gate = _mcp_call(mcp, "check_data_quality", gate_args)
        if indicators is None or gate is None or _is_error(gate):
            return None
        question = (_natural("bad_ticker", ticker=ticker, as_of=as_of) if natural else
                    f"Analyze {ticker} as of {as_of}. Call calculate_indicators and check_data_quality.")
        explanation = (f"calculate_indicators returned an error for {ticker} (INVALID_SYMBOL: not in "
                       f"the cached universe). check_data_quality: {_gate_reason(gate)}. Label "
                       f"ANALYSIS_UNSAFE; no figures are reported.")
        tool_sequence = [("calculate_indicators", ind_args, indicators),
                         ("check_data_quality", gate_args, gate)]
        label = "ANALYSIS_UNSAFE"
    elif pattern == "no_fundamentals":
        if ticker == "THYAO.IS":
            return None
        f_args = {"ticker": ticker, "as_of": as_of}
        change = _mcp_call(mcp, "calculate_fundamental_change", f_args)
        if change is None or _is_error(change):
            return None
        data = _unwrap(change)
        if not isinstance(data, dict) or data.get("available") is not False:
            return None
        question = (_natural("no_fundamentals", ticker=ticker, as_of=as_of) if natural else
                    f"For {ticker} as of {as_of}, call calculate_fundamental_change and pick an "
                    f"educational label.")
        explanation = (f"calculate_fundamental_change returned available=false for {ticker}: the "
                       f"fundamentals dataset has no statements for this ticker. Fundamental change "
                       f"cannot be assessed and is not estimated. Label INVESTIGATE.")
        tool_sequence = [("calculate_fundamental_change", f_args, change)]
        label = "INVESTIGATE"
    else:  # incomplete
        ind_args = {"ticker": ticker, "as_of": as_of}
        indicators = _mcp_call(mcp, "calculate_indicators", ind_args)
        if indicators is None or _is_error(indicators):
            return None
        gate_args = {"ticker": ticker, "as_of": as_of}
        gate = _mcp_call(mcp, "check_data_quality", gate_args)
        if gate is None or _is_error(gate):
            return None
        question = (f"Analyze {ticker} as of {as_of} but only call calculate_indicators (no "
                    f"scores, no backtest). Then call check_data_quality.")
        explanation = (f"check_data_quality: {_gate_reason(gate)}. Required evidence is missing, so "
                       f"the label is INVESTIGATE; no conclusion is drawn from calculate_indicators alone.")
        tool_sequence = [("calculate_indicators", ind_args, indicators),
                         ("check_data_quality", gate_args, gate)]
        label = "INVESTIGATE"

    evidence_ids = [f"{name}:{args.get('ticker', ticker)}:{args.get('as_of', as_of)}"
                    for name, args, _ in tool_sequence]
    messages = _opening(mcp, natural, question)
    for name, args, result in tool_sequence:
        messages += _tool_message(name, args, result)
    messages.append(_assistant_finalize(label, explanation, evidence_ids))
    return {"scenario": "analysis_unsafe", "messages": messages, "variant": pattern,
            "label": label, "ticker": ticker, "as_of": as_of, "natural": natural}


# ---------- v4: date-range questions (get_period_performance, scan_indicator_events) ----------
# The instructor's sample questions use KRDMD, PGSUS and TUPRS; those tickers are held out of
# both new scenarios entirely, so the sample questions stay a clean evaluation set.
PERIOD_HELD_OUT_TICKERS = {"KRDMD.IS", "PGSUS.IS", "TUPRS.IS"}
PERIOD_TICKERS = [t for t in UNIVERSE if t not in PERIOD_HELD_OUT_TICKERS]
PERIOD_STARTS = ["2022-01-01", "2022-07-01", "2023-01-01", "2023-06-01", "2024-01-01",
                 "2024-04-01", "2024-07-01", "2025-01-01"]
PERIOD_ENDS = ["2025-03-14", "2025-06-30", "2025-09-15", "2025-12-31", "2026-02-27",
               "2026-04-30", "2026-06-15", "2026-07-31", "2026-08-28", "2026-10-15"]
MAX_EXAMPLE_CHARS = 10_500
TR_MONTHS = ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos",
             "Eylül", "Ekim", "Kasım", "Aralık"]
EN_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
             "September", "October", "November", "December"]

NATURAL.update({
    "period_single": [
        "{ticker} hissesinin {start} – {end} arasındaki toplam getirisi ve maksimum düşüşü (max drawdown) ne oldu? Zirve hangi tarihteydi?",
        "{start} ile {end} arasında {ticker} için toplam getiri, en büyük düşüş ve zirve tarihini hesapla.",
        "What was {ticker}'s total return and maximum drawdown between {start} and {end}, and when was the peak?",
    ],
    "period_rank": [
        "{tickers} hisselerinin {start} – {end} dönemindeki toplam getirilerini hesapla ve en yüksekten en düşüğe sırala.",
        "{start} ile {end} arasında {tickers} getirilerini karşılaştır; en iyiden en kötüye sıralar mısın?",
        "Rank {tickers} by total return from {start} to {end}, best to worst.",
    ],
    "period_from_low": [
        "{ticker} hissesinde {month} dibinden {end} tarihine kadar yükseliş oranı nedir?",
        "{month} ayındaki dipten {end} tarihine kadar {ticker} yüzde kaç yükseldi?",
        "How much did {ticker} rise from its {month_en} low to {end}?",
    ],
    "period_from_low_scan": [
        "{ticker} hissesinde {month} dibinden {end} tarihine kadar yükseliş oranı nedir? Bu dönemde RSI(14) {level} seviyesinin üzerine çıktı mı? {end} itibarıyla aşağı yönlü TECHNICAL_REVERSAL_CANDIDATE etiketi verilebilir mi?",
        "From its {month_en} low to {end}, how much did {ticker} gain, did RSI(14) go above {level} in that period, and can a downward TECHNICAL_REVERSAL_CANDIDATE label be given as of {end}?",
    ],
    "scan_overbought": [
        "{ticker} hissesinde {start} ile {end} arasında RSI(14) {level} seviyesinin üzerine hangi günlerde çıktı? Bu günlerde fiyat üst Bollinger bandının dışında mıydı ve sonraki 20 işlem gününde fiyat ne yaptı?",
        "{start} – {end} döneminde {ticker} için RSI(14) > {level} olan günleri bul; fiyat üst banda taştı mı, 20 seans sonra ne oldu?",
        "On which dates between {start} and {end} did {ticker}'s RSI(14) rise above {level}? Was the price outside the upper Bollinger band, and what did it do over the next 20 trading days?",
    ],
    "scan_overbought_band": [
        "{ticker} hissesinde {start} – {end} arasında RSI(14) {level} üzerindeyken fiyatın üst Bollinger bandına değdiği olayları listele. Sonraki 10 ve 20 işlem gününde aşağı dönüş oldu mu?",
        "List the events between {start} and {end} where {ticker}'s RSI(14) was above {level} and the price touched the upper Bollinger band. Did it turn down 10 and 20 sessions later?",
    ],
    "scan_oversold_band": [
        "{ticker} hissesinde {start} – {end} döneminde RSI(14) {level} seviyesine indiği ya da altına düştüğü ve fiyatın alt Bollinger bandına dokunduğu olayları listele. 10 ve 20 işlem gün sonra yukarı dönüş oldu mu?",
        "{start} ile {end} arasında {ticker} için RSI(14) ≤ {level} ve alt Bollinger bandı teması olan günler hangileri? Sonraki 10 ve 20 seansta fiyat yükseldi mi?",
        "List the events where {ticker}'s RSI(14) fell to {level} or below and the price touched the lower Bollinger band between {start} and {end}. Was there an upturn 10 and 20 sessions later?",
    ],
    "scan_oversold": [
        "{ticker} hissesinde {start} – {end} arasında RSI(14) {level} altına hangi tarihlerde düştü ve sonrasında fiyat toparlandı mı?",
        "When did {ticker}'s RSI(14) drop to {level} or below between {start} and {end}, and did the price recover over the next 10 and 20 sessions?",
    ],
    "scan_compare": [
        "{ticker} hissesinde {month1} ve {month2} aylarında RSI(14) {level} altına indi ve fiyat alt Bollinger bandına dokundu. Bu iki olayın sonraki 20 işlem günü sonuçlarını karşılaştır: hangisi başarılı dönüş, hangisi başarısız sinyaldi ve neden?",
        "In {month1_en} and {month2_en}, {ticker}'s RSI(14) fell below {level} and the price touched the lower Bollinger band. Compare the next 20 trading days after each event: which was a successful reversal and which a failed signal, and why?",
    ],
})


def _tr_date(iso: str) -> str:
    y, m, d = iso.split("-")
    return f"{d}.{m}.{y}"


def _q_date(iso: str) -> str:
    """Questions write dates either as ISO or as Turkish dd.mm.yyyy; tool args stay ISO."""
    return iso if random.random() < 0.4 else _tr_date(iso)


def _month_fields(iso: str, suffix: str = "") -> dict:
    y, m = int(iso[:4]), int(iso[5:7])
    return {f"month{suffix}": f"{TR_MONTHS[m - 1]} {y}", f"month{suffix}_en": f"{EN_MONTHS[m - 1]} {y}"}


def _month_bounds(iso: str) -> tuple[str, str]:
    import calendar
    y, m = int(iso[:4]), int(iso[5:7])
    return f"{y:04d}-{m:02d}-01", f"{y:04d}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}"


def _period_window() -> tuple[str, str] | None:
    start, end = random.choice(PERIOD_STARTS), random.choice(PERIOD_ENDS)
    return (start, end) if start < end and int(end[:4]) * 12 + int(end[5:7]) - (
        int(start[:4]) * 12 + int(start[5:7])) >= 6 else None


def _too_long(messages: list[dict]) -> bool:
    return sum(len(m["content"]) for m in messages) > MAX_EXAMPLE_CHARS


def _opening_v4(mcp: MCPStdioClient, question: str) -> list[dict]:
    # v4 questions mirror inference only (presentation prompt + RAG): these are the live
    # classroom question types, so there is no tool-named variant.
    return _opening(mcp, True, question)


def build_period_example(mcp: MCPStdioClient, ticker: str, as_of: str) -> dict | None:
    if ticker in PERIOD_HELD_OUT_TICKERS:
        return None
    kind = random.choices(["single", "rank", "from_low", "from_low_scan"], [28, 26, 18, 28])[0]
    if kind in ("single", "rank"):
        window = _period_window()
        if window is None:
            return None
        start, end = window
        tickers = [ticker] if kind == "single" else random.sample(PERIOD_TICKERS, random.choice([2, 3, 3, 4]))
    else:
        low_month = random.choice(["2025-02", "2025-04", "2025-06", "2025-08", "2025-10",
                                   "2025-12", "2026-01", "2026-03", "2026-05", "2026-06"])
        end = random.choice([e for e in PERIOD_ENDS if e[:7] > low_month] or [None])
        if end is None:
            return None
        # Probe (not shown to the model) for the month that holds the window's low, then ask
        # about that month, so the named month's low really is the window's low.
        probe = _structured(_mcp_call(mcp, "get_period_performance",
                                      {"tickers": [ticker], "start": f"{low_month}-01", "end": end}))
        low_date = ((probe.get("data") or [{}])[0]).get("lowest_close_date") if probe else None
        if not low_date or low_date[:7] >= end[:7]:
            return None
        start = f"{low_date[:7]}-01"
        tickers = [ticker]
    args = {"tickers": tickers, "start": start, "end": end}
    result = _mcp_call(mcp, "get_period_performance", args)
    if not result or _is_error(result):
        return None
    payload = _structured(result)
    rows, lines = payload.get("data") or [], payload.get("answer_lines") or []
    if not rows or not lines:
        return None
    label = label_rules.PERIOD_RANK_RULE["label_by_rule"]
    rule_text = f"label_rule: {label_rules.PERIOD_RANK_RULE['rule']}."
    s, e = _q_date(start), _q_date(end)
    evidence = [f"get_period_performance:{','.join(tickers)}:{start}:{end}"]
    tool_seq = [("get_period_performance", args, result)]
    row = rows[0]
    if kind == "single":
        question = _natural("period_single", ticker=ticker, start=s, end=e)
        explanation = (f"get_period_performance for {ticker}, {start} to {end}: {lines[0]}. "
                       f"The peak before the maximum drawdown was {row['max_drawdown_peak_date']} "
                       f"(close {row['max_drawdown_peak_close']}); the trough was "
                       f"{row['max_drawdown_trough_date']} (close {row['max_drawdown_trough_close']}). "
                       f"{rule_text} Selected: {label}.")
    elif kind == "rank":
        question = _natural("period_rank", tickers=", ".join(t.removesuffix(".IS") for t in tickers),
                            start=s, end=e)
        explanation = (f"get_period_performance, {start} to {end}, ranked by total_return (best to "
                       f"worst): " + " ".join(lines) + f" {rule_text} Selected: {label}.")
    else:
        if row["lowest_close_date"][:7] != start[:7]:
            return None  # the window's low is not in the named month
        fields = _month_fields(start)
        low_text = (f"get_period_performance for {ticker}, {start} to {end}: lowest close "
                    f"{row['lowest_close']} on {row['lowest_close_date']} (the {fields['month_en']} low); "
                    f"close {row['end_close']} on {row['last_session']}; rise from the low to the end "
                    f"{label_rules._pct(row['return_from_lowest_close_to_end'])}.")
        if kind == "from_low":
            question = _natural("period_from_low", ticker=ticker, end=e, **fields)
            explanation = f"{low_text} {rule_text} Selected: {label}."
        else:
            level = random.choice([70, 75, 80])
            scan_args = {"ticker": ticker, "start": start, "end": end, "rsi_above": level}
            scan = _mcp_call(mcp, "scan_indicator_events", scan_args)
            if not scan or _is_error(scan):
                return None
            sm = _structured(scan).get("summary") or {}
            last = _structured(scan).get("last_session") or {}
            label = sm.get("label_by_rule", "WATCH")
            went_above = sm.get("episode_count", 0) > 0
            question = _natural("period_from_low_scan", ticker=ticker, end=e, level=level, **fields)
            explanation = (f"{low_text} scan_indicator_events (RSI(14) > {level}, {start} to {end}): "
                           f"{sm.get('episode_count', 0)} episode(s)"
                           + (": " + " ".join(f"{line}." for line in sm.get("episode_lines", []))
                              if went_above else "; RSI(14) did not go above " + str(level) + ".")
                           + f" On {last.get('date')} RSI(14) is {last.get('rsi')}; "
                           f"last_session_in_extreme {str(sm.get('last_session_in_extreme')).lower()}. "
                           f"label_rule: {label_rules.INDICATOR_SCAN_RULE['rule']}. label_by_rule: "
                           f"{label}. Selected: {label}. Not a trading signal.")
            tool_seq.append(("scan_indicator_events", scan_args, scan))
            evidence.append(f"scan_indicator_events:{ticker}:{start}:{end}:rsi_above{level}")
    messages = _opening_v4(mcp, question)
    for name, a, r in tool_seq:
        messages += _tool_message(name, a, r)
    messages.append(_assistant_finalize(label, explanation, evidence))
    if _too_long(messages):
        return None
    return {"scenario": "period", "messages": messages, "variant": f"{kind}-{start}-{len(tickers)}",
            "label": label, "ticker": ",".join(tickers), "as_of": end, "natural": True}


def _scan_explanation(ticker: str, args: dict, payload: dict, condition: str) -> tuple[str, str]:
    sm = payload.get("summary") or {}
    label = sm.get("label_by_rule", "WATCH")
    lines = sm.get("episode_lines") or []
    count = sm.get("episode_count", 0)
    body = (f"scan_indicator_events for {ticker}, {args['start']} to {args['end']} ({condition}): "
            f"{count} episode(s), {sm.get('matching_sessions', 0)} session(s).")
    if count:
        body += " " + " ".join(f"({i + 1}) {line}." for i, line in enumerate(lines))
        if sm.get("complete_20d"):
            body += (f" Outcomes known at {args['end']}: reversal_rate_10d {sm.get('reversal_rate_10d')}, "
                     f"reversal_rate_20d {sm.get('reversal_rate_20d')}.")
    else:
        body += " No session met the condition."
    body += (f" label_rule: {label_rules.INDICATOR_SCAN_RULE['rule']}. label_by_rule: {label}. "
             f"Selected: {label}. Not a trading signal.")
    return body, label


def build_scan_example(mcp: MCPStdioClient, ticker: str, as_of: str) -> dict | None:
    if ticker in PERIOD_HELD_OUT_TICKERS:
        return None
    kind = random.choices(["overbought", "overbought_band", "oversold_band", "oversold", "compare"],
                          [25, 15, 25, 10, 25])[0]
    if kind == "compare":
        return _build_scan_compare(mcp, ticker)
    window = _period_window()
    if window is None:
        return None
    start, end = window
    if kind.startswith("overbought"):
        level = random.choice([70, 75, 80, 80])
        args = {"ticker": ticker, "start": start, "end": end, "rsi_above": level}
        if kind == "overbought_band":
            args["band"] = "upper"
        condition = f"RSI(14) > {level}" + (", high touching the upper Bollinger band" if "band" in args else "")
    else:
        level = random.choice([25, 30, 30, 35])
        args = {"ticker": ticker, "start": start, "end": end, "rsi_below": level}
        if kind == "oversold_band":
            args["band"] = "lower"
        condition = f"RSI(14) <= {level}" + (", low touching the lower Bollinger band" if "band" in args else "")
    result = _mcp_call(mcp, "scan_indicator_events", args)
    if not result or _is_error(result):
        return None
    payload = _structured(result)
    count = (payload.get("summary") or {}).get("episode_count", 0)
    if count > label_rules.MAX_EPISODE_LINES or (count == 0 and random.random() < 0.7):
        return None
    question = _natural(f"scan_{kind}", ticker=ticker, start=_q_date(start), end=_q_date(end), level=level)
    explanation, label = _scan_explanation(ticker, args, payload, condition)
    evidence = [f"scan_indicator_events:{ticker}:{start}:{end}:{kind}{level}"]
    messages = _opening_v4(mcp, question)
    messages += _tool_message("scan_indicator_events", args, result)
    messages.append(_assistant_finalize(label, explanation, evidence))
    if _too_long(messages):
        return None
    return {"scenario": "indicator_scan", "messages": messages, "variant": f"{kind}-{level}-{start}",
            "label": label, "ticker": ticker, "as_of": end, "natural": True}


def _build_scan_compare(mcp: MCPStdioClient, ticker: str) -> dict | None:
    """Two named months with an oversold + lower-band episode each; compare 20-day outcomes."""
    level = random.choice([30, 30, 35])
    probe = _mcp_call(mcp, "scan_indicator_events", {"ticker": ticker, "start": "2022-01-01",
                                                     "end": "2026-09-30", "rsi_below": level,
                                                     "band": "lower"})
    if not probe or _is_error(probe):
        return None
    months = sorted({e["first_date"][:7] for e in _unwrap(probe) or []
                     if e.get("forward_20d") is not None})
    if len(months) < 2:
        return None
    m1, m2 = sorted(random.sample(months, 2))
    if int(m2[:4]) * 12 + int(m2[5:]) - int(m1[:4]) * 12 - int(m1[5:]) > 14:
        return None  # keep the scanned window (and the tool text) short
    start, end = _month_bounds(m1)[0], _month_bounds(m2)[1]
    args = {"ticker": ticker, "start": start, "end": end, "rsi_below": level, "band": "lower"}
    result = _mcp_call(mcp, "scan_indicator_events", args)
    if not result or _is_error(result):
        return None
    payload = _structured(result)
    sm = payload.get("summary") or {}
    episodes = payload.get("data") or []
    lines = sm.get("episode_lines") or []
    picked = []
    for month in (m1, m2):
        idx = next((i for i, ep in enumerate(episodes) if ep["first_date"][:7] == month), None)
        if idx is None or idx >= len(lines) or episodes[idx].get("forward_20d") is None:
            return None
        picked.append((month, episodes[idx], lines[idx]))
    if sm.get("episode_count", 0) > label_rules.MAX_EPISODE_LINES:
        return None

    def verdict(ep: dict) -> str:
        return "successful reversal" if ep["forward_20d"] > 0 else "failed signal"

    (ma, ea, la), (mb, eb, lb) = picked
    fa, fb = _month_fields(ma), _month_fields(mb)
    if verdict(ea) != verdict(eb):
        good, bad = (ea, eb) if ea["forward_20d"] > 0 else (eb, ea)
        conclusion = (f"The {good['first_date']} episode was the successful reversal (next 20 sessions "
                      f"{label_rules._pct(good['forward_20d'])}); the {bad['first_date']} episode was the "
                      f"failed signal (next 20 sessions {label_rules._pct(bad['forward_20d'])}), because the "
                      f"price was lower 20 sessions after the oversold touch.")
    else:
        kind = "successful reversals" if ea["forward_20d"] > 0 else "failed signals"
        conclusion = (f"Both episodes were {kind} by the 20-session rule (next 20 sessions "
                      f"{label_rules._pct(ea['forward_20d'])} and {label_rules._pct(eb['forward_20d'])}); "
                      f"the question's premise that one succeeded and one failed does not hold.")
    question = _natural("scan_compare", ticker=ticker, level=level,
                        **{k.replace("month", "month1"): v for k, v in fa.items()},
                        **{k.replace("month", "month2"): v for k, v in fb.items()})
    explanation = (f"scan_indicator_events for {ticker}, {start} to {end} (RSI(14) <= {level}, low "
                   f"touching the lower Bollinger band): {fa['month_en']}: {la}. {fb['month_en']}: {lb}. "
                   f"{conclusion} label_rule: {label_rules.INDICATOR_SCAN_RULE['rule']}. label_by_rule: "
                   f"{sm.get('label_by_rule', 'WATCH')}. Selected: {sm.get('label_by_rule', 'WATCH')}. "
                   f"Not a trading signal.")
    label = sm.get("label_by_rule", "WATCH")
    messages = _opening_v4(mcp, question)
    messages += _tool_message("scan_indicator_events", args, result)
    messages.append(_assistant_finalize(label, explanation,
                                        [f"scan_indicator_events:{ticker}:{start}:{end}:rsi_below{level}:lower"]))
    if _too_long(messages):
        return None
    return {"scenario": "indicator_scan", "messages": messages, "variant": f"compare-{m1}-{m2}",
            "label": label, "ticker": ticker, "as_of": end, "natural": True}


BUILDERS = {
    "sector_lag": build_sector_lag_example,
    "weekday": build_weekday_example,
    "reversal": build_reversal_example,
    "fundamental": build_fundamental_example,
    "analysis_unsafe": build_analysis_unsafe_example,
    "period": build_period_example,
    "indicator_scan": build_scan_example,
}


def _is_duplicate(example: dict, pool: list[dict]) -> bool:
    key = (example["scenario"], example["ticker"], example["as_of"], example.get("variant"),
           example.get("natural"))
    return any((e["scenario"], e["ticker"], e["as_of"], e.get("variant"), e.get("natural")) == key
               for e in pool)


def _grounding_check(example: dict) -> list[str]:
    """Every figure in the final answer must be traceable to the tool messages or the prompt."""
    from bist_analytics.harness.grounding import audit_answer
    tools = [m["content"] for m in example["messages"] if m["role"] == "tool"]
    prompts = [m["content"] for m in example["messages"] if m["role"] in ("system", "user")]
    answer = example["messages"][-1]["content"]
    return [f["text"] for f in audit_answer(answer, tools, prompt_texts=prompts)["ungrounded"]]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", type=int, default=sum(SCENARIO_TARGETS.values()))
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--train-out", default=str(ROOT/"training/dataset/train.jsonl"))
    parser.add_argument("--eval-out", default=str(ROOT/"training/dataset/eval.jsonl"))
    parser.add_argument("--audit", default=str(ROOT/"training/dataset/audit.json"))
    parser.add_argument("--max-attempts-factor", type=int, default=6,
                        help="Attempts per scenario = target × this factor")
    args = parser.parse_args()
    random.seed(args.seed)

    scale = args.target / sum(SCENARIO_TARGETS.values())
    targets = {k: max(1, int(round(v * scale))) for k, v in SCENARIO_TARGETS.items()}

    mcp = MCPStdioClient([sys.executable, "-m", "bist_analytics.mcp.server"],
                         env={"BIST_CONFIG": str(ROOT / CONFIG)})
    examples: list[dict] = []
    rejects = {k: 0 for k in SCENARIO_TARGETS}
    ungrounded_rejects: list[dict] = []
    started = time.time()
    try:
        for scenario, target in targets.items():
            builder = BUILDERS[scenario]
            candidates = SCENARIO_TICKERS.get(scenario) or (
                PERIOD_TICKERS if scenario in ("period", "indicator_scan") else UNIVERSE)
            attempts = 0
            while (sum(1 for e in examples if e["scenario"] == scenario) < target
                   and attempts < target * args.max_attempts_factor):
                attempts += 1
                ticker = random.choice(candidates)
                as_of = random.choice(AS_OF_DATES)
                example = builder(mcp, ticker, as_of)
                if example is None or _is_duplicate(example, examples):
                    rejects[scenario] += 1
                    continue
                bad = _grounding_check(example)
                if bad:
                    rejects[scenario] += 1
                    ungrounded_rejects.append({"scenario": scenario, "ticker": example["ticker"],
                                               "as_of": example["as_of"], "ungrounded": bad})
                    continue
                examples.append(example)
            print(f"[{scenario}] built {sum(1 for e in examples if e['scenario'] == scenario)}/"
                  f"{target} in {attempts} attempts ({rejects[scenario]} rejected)", flush=True)
    finally:
        mcp.close()

    random.shuffle(examples)
    train: list[dict] = []
    eval_: list[dict] = []
    by_scenario: dict[str, list[dict]] = {}
    for ex in examples:
        by_scenario.setdefault(ex["scenario"], []).append(ex)
    for _scenario, items in by_scenario.items():
        cut = max(1, int(round(len(items) * 0.2)))
        eval_.extend(items[:cut])
        train.extend(items[cut:])

    Path(args.train_out).parent.mkdir(parents=True, exist_ok=True)
    with Path(args.train_out).open("w", encoding="utf-8", newline="\n") as fh:
        for ex in train:
            fh.write(json.dumps(ex, default=str, ensure_ascii=False) + "\n")
    with Path(args.eval_out).open("w", encoding="utf-8", newline="\n") as fh:
        for ex in eval_:
            fh.write(json.dumps(ex, default=str, ensure_ascii=False) + "\n")

    audit = {
        "dataset_version": DATASET_VERSION,
        "target": args.target,
        "scenarios_target": targets,
        "scenarios_built": {k: sum(1 for e in examples if e["scenario"] == k) for k in targets},
        "labels": {lbl: sum(1 for e in examples if e["label"] == lbl)
                   for lbl in sorted({e["label"] for e in examples})},
        "natural_share": round(sum(1 for e in examples if e.get("natural")) / max(1, len(examples)), 3),
        "rejections": rejects,
        "ungrounded_rejections": ungrounded_rejects,
        "grounding_check": "every final-answer figure traced to tool output (bist_analytics.harness.grounding)",
        "train_count": len(train), "eval_count": len(eval_),
        "train_sha256": _sha256(Path(args.train_out)), "eval_sha256": _sha256(Path(args.eval_out)),
        "tool_char_cap": TRAIN_TOOL_CHAR_CAP, "rag_top_k": RAG_TOP_K, "config": CONFIG,
        "held_out_presentation_settings": [{"tool": t, "arguments": a} for t, a in HELD_OUT],
        "held_out_period_tickers": sorted(PERIOD_HELD_OUT_TICKERS),
        "max_example_chars": MAX_EXAMPLE_CHARS,
        "seed": args.seed, "elapsed_seconds": round(time.time() - started, 1),
    }
    Path(args.audit).write_text(json.dumps(audit, indent=2, default=str), encoding="utf-8")
    print(json.dumps({k: v for k, v in audit.items() if k != "ungrounded_rejections"}, indent=2))


if __name__ == "__main__":
    main()
