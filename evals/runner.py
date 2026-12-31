from __future__ import annotations

import argparse
import json
import math
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.orm import sessionmaker

from app.agent import graph as agent_graph_module
from app.config import settings
from app.database.connection import build_engine, init_db
from app.database.seed import seed_database
from app.services.policy_retrieval import (
    PolicyPrecedenceResolver,
    hybrid_retriever,
    keyword_retriever,
)
from evals.cases import EvalResult, build_eval_cases


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 2)


def run_all_evals(retrieval_mode: str | None = None) -> dict:
    original_resolver = agent_graph_module.policy_resolver
    active_mode = retrieval_mode or original_resolver.mode_label
    if retrieval_mode == "keyword":
        agent_graph_module.policy_resolver = PolicyPrecedenceResolver(keyword_retriever, mode_label="keyword")
    elif retrieval_mode == "hybrid_rrf":
        agent_graph_module.policy_resolver = PolicyPrecedenceResolver(hybrid_retriever, mode_label="hybrid_rrf")

    cases = build_eval_cases()
    results: list[EvalResult] = []
    by_group: dict[str, list[EvalResult]] = defaultdict(list)
    latencies_ms: list[float] = []

    try:
        for case in cases:
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = (Path(tmp_dir) / f"{case.case_id}.db").as_posix()
                engine = build_engine(f"sqlite:///{db_path}")
                init_db(engine)
                sf = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
                with sf() as db:
                    seed_database(db)
                    t0 = time.perf_counter()
                    try:
                        passed, detail = case.fn(db, sf)
                    except Exception as exc:
                        passed, detail = False, f"Exception: {exc}"
                    latencies_ms.append(round((time.perf_counter() - t0) * 1000, 2))
                engine.dispose()

            res = EvalResult(
                case_id=case.case_id,
                group=case.group,
                name=case.name,
                passed=passed,
                detail=detail,
            )
            results.append(res)
            by_group[case.group].append(res)
    finally:
        agent_graph_module.policy_resolver = original_resolver

    group_summary = {}
    for group_name, items in by_group.items():
        passed_count = sum(1 for r in items if r.passed)
        total = len(items)
        group_summary[group_name] = {
            "passed": passed_count,
            "total": total,
            "pass_rate": round((passed_count / total) * 100, 1),
        }

    total_passed = sum(1 for r in results if r.passed)
    total_cases = len(results)
    llm_mode = (
        f"{'vertex' if settings.gemini_use_vertexai else 'gemini'}:{settings.gemini_model}"
        if settings.is_gemini_configured
        else "deterministic_no_key"
    )
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "llm_mode": llm_mode,
        "retrieval_mode": active_mode,
        "latency_ms": {
            "p50": _percentile(latencies_ms, 50),
            "p95": _percentile(latencies_ms, 95),
        },
        "overall": {
            "passed": total_passed,
            "total": total_cases,
            "pass_rate": round((total_passed / total_cases) * 100, 1),
        },
        "groups": group_summary,
        "cases": [
            {
                "case_id": r.case_id,
                "group": r.group,
                "name": r.name,
                "passed": r.passed,
                "detail": r.detail,
            }
            for r in results
        ],
    }


def _print_report(report: dict) -> None:
    print("=" * 72)
    print(
        f"OpsLedger Eval Report | LLM: {report['llm_mode']} | Retrieval: {report['retrieval_mode']}"
    )
    print("=" * 72)
    for case in report["cases"]:
        status = "PASS" if case["passed"] else "FAIL"
        print(f"[{status}] {case['case_id']} ({case['group']}): {case['name']}")
        print(f"       -> {case['detail']}")
    print("-" * 72)
    print("Group pass rates:")
    for group_name, stats in report["groups"].items():
        print(f"  - {group_name:<26} {stats['passed']}/{stats['total']} ({stats['pass_rate']}%)")
    overall = report["overall"]
    lat = report["latency_ms"]
    print(f"\nOverall: {overall['passed']}/{overall['total']} ({overall['pass_rate']}%)")
    print(f"Latency: p50={lat['p50']}ms, p95={lat['p95']}ms")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run OpsLedger 15-case evaluation suite.")
    parser.add_argument(
        "--retrieval",
        choices=["keyword", "hybrid_rrf"],
        default=None,
        help="Override retrieval mode for this run.",
    )
    parser.add_argument(
        "--ablation",
        action="store_true",
        help="Run both keyword-only and hybrid_rrf setups and compare results.",
    )
    args = parser.parse_args()

    out_path = Path(__file__).resolve().parent / "last_report.json"

    if args.ablation:
        rep_kw = run_all_evals(retrieval_mode="keyword")
        rep_hy = run_all_evals(retrieval_mode="hybrid_rrf")
        _print_report(rep_kw)
        print()
        _print_report(rep_hy)
        ablation = {"keyword": rep_kw, "hybrid_rrf": rep_hy}
        out_path.write_text(json.dumps(ablation, indent=2), encoding="utf-8")
        print(f"\nSaved ablation report to: {out_path}")
        all_ok = (
            rep_kw["overall"]["passed"] == rep_kw["overall"]["total"]
            and rep_hy["overall"]["passed"] == rep_hy["overall"]["total"]
        )
        return 0 if all_ok else 1

    report = run_all_evals(retrieval_mode=args.retrieval)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    _print_report(report)
    print(f"Saved JSON report to: {out_path}")
    return 0 if report["overall"]["passed"] == report["overall"]["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
