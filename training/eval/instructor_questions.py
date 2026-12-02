r"""Run the instructor's six sample questions through the live-question path and score them.

These questions were never in the fine-tuning data: dataset v4 excludes KRDMD, PGSUS and
TUPRS from its period / indicator-scan scenarios. Each answer is checked against facts the
tools return for the question (grader side only; nothing here reaches the agent).

    .\.venv\Scripts\python.exe training\eval\instructor_questions.py --model bist-qwen
    .\.venv\Scripts\python.exe training\eval\instructor_questions.py --model bist-qwen-v3

Writes outputs/harness/instructor_questions/<model>.json (answers, checks, trace paths).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.local_agent import (  # noqa: E402
    PRESENTATION_SYSTEM_PROMPT,
    PRESENTATION_TOOL_CHAR_CAP,
    run_agent,
)

DEFAULTS = json.loads((ROOT / "presentation" / "scenarios.json").read_text(encoding="utf-8"))["defaults"]

# Each check is a list of alternatives; a check passes when any alternative is in the answer.
# Percent figures accept the percent and the fraction spelling (as the tools return both).
QUESTIONS = [
    {"id": "I1", "question": "KRDMD'de 01.01.2024 – 10.09.2026 döneminde RSI(14) hangi tarihlerde 80'in üzerine çıktı? O sırada fiyat üst Bollinger bandının dışına çıktı mı ve sonraki 20 işlem gününde fiyat ne yaptı?",
     "checks": {"episode date": ["2026-05-11"], "20-day outcome": ["-10.91", "-0.1091"],
                "band answered": ["upper band", "upper Bollinger"]}},
    {"id": "I2", "question": "KRDMD'de 01.01.2024 – 10.09.2026 döneminde RSI(14)'ün 30'a indiği ya da altına düştüğü ve fiyatın alt Bollinger bandına dokunduğu olayları listele. Bu olaylardan sonra 10 ve 20 işlem gününde yukarı dönüş oldu mu?",
     "checks": {"event 2024-04": ["2024-04-02"], "event 2024-08": ["2024-08-06"],
                "event 2025-10": ["2025-10-14"], "10-day outcome": ["+17.89", "0.1789"],
                "20-day outcome": ["-12.49", "-0.1249"]}},
    {"id": "I3", "question": "PGSUS'un 01.01.2024 – 10.09.2026 dönemindeki toplam getirisi ve bu dönemdeki maksimum düşüşü (maximum drawdown) nedir? Zirve hangi tarihte oluştu?",
     "checks": {"total return": ["11.91", "0.1191"], "max drawdown": ["-48.01", "-0.4801"],
                "peak date": ["2025-03-14"]}},
    {"id": "I4", "question": "PGSUS'ta Eylül 2025 ve Mart 2026'da RSI(14) 30'un altına düştü ve fiyat alt Bollinger bandına dokundu. Bu iki olayın sonraki 20 işlem günündeki sonuçlarını karşılaştır. Hangisi başarılı dönüş, hangisi başarısız sinyaldi ve neden?",
     "checks": {"September event": ["2025-09-03"], "March event": ["2026-03-09"],
                "March 20-day outcome": ["+0.81", "0.0081"]}},
    {"id": "I5", "question": "TUPRS'ta Temmuz 2026 dibinden 10.09.2026'ya kadar yükseliş oranı nedir? Bu dönemde RSI(14) 80'in üzerine çıktı mı? 10.09.2026 itibarıyla TUPRS için aşağı yönlü TECHNICAL_REVERSAL_CANDIDATE etiketi verilebilir mi?",
     "checks": {"rise from low": ["76.36", "0.7636"], "RSI above 80": ["86.0", "85.0", "84.8"]},
     "expected_label": ["WATCH", "HOLD"]},
    {"id": "I6", "question": "KRDMD, PGSUS ve TUPRS'un 01.01.2024 – 10.09.2026 dönemindeki toplam getirilerini hesapla ve en iyiden en kötüye sırala.",
     "checks": {"TUPRS return": ["189.41", "1.8941"], "KRDMD return": ["84.52", "0.8452"],
                "PGSUS return": ["11.91", "0.1191"]},
     "order": ["TUPRS", "KRDMD", "PGSUS"]},
]


def score(spec: dict, answer: str, label: str | None) -> dict:
    checks = {name: any(alt in answer for alt in alts) for name, alts in spec["checks"].items()}
    if "expected_label" in spec:
        checks["label"] = label in spec["expected_label"]
    if "order" in spec:
        positions = [answer.find(t) for t in spec["order"]]
        checks["ranking order"] = all(p >= 0 for p in positions) and positions == sorted(positions)
    return {"checks": checks, "passed": sum(checks.values()), "total": len(checks)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default=DEFAULTS["model"])
    parser.add_argument("--only", nargs="*", help="question ids, e.g. I1 I4")
    args = parser.parse_args()
    out_dir = ROOT / "outputs" / "harness" / "instructor_questions"
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for spec in QUESTIONS:
        if args.only and spec["id"] not in args.only:
            continue
        trace_path = out_dir / f"{args.model.replace(':', '_')}.{spec['id']}.trace.json"
        result = run_agent(spec["question"], model=args.model, seed=DEFAULTS["seed"],
                           temperature=DEFAULTS["temperature"], config=DEFAULTS["config"],
                           retrieval_top_k=DEFAULTS["rag_top_k"], max_turns=DEFAULTS["max_turns"],
                           system_prompt=PRESENTATION_SYSTEM_PROMPT,
                           tool_char_cap=PRESENTATION_TOOL_CHAR_CAP, tool_schemas=False,
                           scenario_id=spec["id"], trace_path=trace_path)
        trace = result["execution_trace"]
        answer = trace["final_answer"] or ""
        m = re.search(r'"educational_label"\s*:\s*"([A-Z_]+)"', answer)
        row = {"id": spec["id"], "tools_called": trace["tools_called"],
               "label": m.group(1) if m else None,
               "ungrounded": [f["text"] for f in trace["grounding_audit"]["ungrounded"]],
               **score(spec, answer, m.group(1) if m else None),
               "answer": answer, "trace": str(trace_path.relative_to(ROOT))}
        rows.append(row)
        print(f"{spec['id']}: {row['passed']}/{row['total']} checks  tools={row['tools_called']}  "
              f"ungrounded={row['ungrounded'] or 'none'}", flush=True)
        for name, ok in row["checks"].items():
            print(f"    {'ok ' if ok else 'MISS'} {name}")
    total = sum(r["passed"] for r in rows), sum(r["total"] for r in rows)
    print(f"\n{args.model}: {total[0]}/{total[1]} checks passed")
    (out_dir / f"{args.model.replace(':', '_')}.json").write_text(
        json.dumps({"model": args.model, "passed": total[0], "total": total[1], "questions": rows},
                   indent=2, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
