"""Run the EdgePulse offline regression suite over 50 diagnostic windows."""

import argparse
from dataclasses import dataclass
import json
import math
from pathlib import Path
from uuid import uuid4

from edgepulse import VERSION, storage
from edgepulse.diagnosis import diagnose, timestamp, verify_citations


ROOT = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Case:
    name: str
    codes: tuple
    status: str
    document: str = ""


def corpus():
    cases = []
    for code, document in (
        ("MQTT_TIMEOUT", "DOC-01"), ("MQTT_AUTH", "DOC-02"),
        ("MEM_PRESSURE", "DOC-03"), ("QUEUE_LAG", "DOC-04"),
        ("DNS_FAILURE", "DOC-05"), ("CLOCK_SKEW", "DOC-06"),
    ):
        for description, codes in (
            ("刚好达到阈值", (code, code, code)),
            ("超过阈值", (code, code, code, code)),
            ("正常后连续异常", ("OK", code, code, code)),
            ("干扰已恢复后连续异常", ("SAMPLE_OTHER", "OK", code, code, code)),
            ("抖动结束后连续异常", (code, "OK", code, code, code)),
            ("长期正常后连续异常", ("OK", "OK", "OK", code, code, code)),
        ):
            cases.append(Case(f"{code} / {description}", codes, "pending", document))
    cases.extend(Case(name, codes, "insufficient") for name, codes in (
        ("全窗口未知故障", ("X", "X", "X")),
        ("正常后新出现未知故障", ("OK", "X", "X", "X")),
        ("未知故障在恢复后重现", ("X", "OK", "X", "X", "X")),
        ("相似但不匹配的故障码", ("MQTT_TIMEOUT_EXTRA",) * 3),
        ("两种已知故障混合", ("MQTT_TIMEOUT", "MQTT_AUTH", "MQTT_TIMEOUT")),
        ("未知故障先于已知故障", ("X", "DNS_FAILURE", "DNS_FAILURE")),
        ("未知故障晚于已知故障", ("CLOCK_SKEW", "CLOCK_SKEW", "X")),
        ("多个未收录故障码", ("X", "Y", "Z", "X")),
    ))
    cases.extend(Case(name, codes, "healthy") for name, codes in (
        ("全窗口正常", ("OK", "OK", "OK", "OK")),
        ("单次异常", ("OK", "MQTT_TIMEOUT")),
        ("两次连续异常", ("OK", "MQTT_AUTH", "MQTT_AUTH")),
        ("异常间隔出现", ("DNS_FAILURE", "OK", "DNS_FAILURE", "OK", "DNS_FAILURE")),
        ("最终心跳恢复", ("MEM_PRESSURE", "MEM_PRESSURE", "MEM_PRESSURE", "OK")),
        ("中途恢复打断连续异常", ("X", "X", "OK", "X", "X")),
    ))
    return cases


def evaluate():
    results = []
    for case in corpus():
        run = diagnose("healthy", raw_samples=[(code, f"评测样本 {code}") for code in case.codes])
        citations = run["report"]["citations"]
        correct_citations = (
            set(citations) == {"MET-01", "LOG-01", case.document}
            and verify_citations(citations, run["evidence"])
        ) if case.document else citations == (["MET-01", "LOG-01"] if case.status == "insufficient" else [])
        passed = run["status"] == case.status and correct_citations
        results.append({
            "name": case.name, "expected_status": case.status, "actual_status": run["status"],
            "expected_document": case.document, "citations": citations,
            "correct_citations": correct_citations, "passed": passed,
            "latency_ms": run["latency_ms"], "tokens": run["tokens"],
        })
    refusal = [row for row in results if row["expected_status"] == "insufficient"]
    binding = [row for row in results if row["expected_document"]]
    latencies = sorted(row["latency_ms"] for row in results)
    return {
        "id": uuid4().hex, "created_at": timestamp(), "version": VERSION,
        "suite": "diagnostic-windows-v1", "timing_scope": "rules_engine_only",
        "case_count": len(results), "pass_count": sum(row["passed"] for row in results),
        "refusal_cases": len(refusal),
        "correct_refusals": sum(row["actual_status"] == "insufficient" for row in refusal),
        "citation_cases": len(binding),
        "correct_citations": sum(row["correct_citations"] for row in binding),
        "p95_ms": latencies[math.ceil(len(latencies) * 0.95) - 1],
        "tokens": sum(row["tokens"] for row in results), "cases": results,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--save", action="store_true", help="保存至 SQLite，供工作台查看")
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "edgepulse.sqlite3")
    parser.add_argument("--json", type=Path, help="输出完整结果至给定 JSON 文件")
    args = parser.parse_args()
    summary = evaluate()
    if args.save:
        storage.init_db(args.db)
        storage.save_evaluation(args.db, summary)
    if args.json:
        args.json.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f'{summary["pass_count"]}/{summary["case_count"]} passed | '
          f'P95 {summary["p95_ms"]} ms (rules engine) | {summary["tokens"]} tokens')
    for item in summary["cases"]:
        if not item["passed"]:
            print(f'FAIL {item["name"]}: {item["actual_status"]} / {item["citations"]}')
    return int(summary["pass_count"] != summary["case_count"])


if __name__ == "__main__":
    raise SystemExit(main())
