"""Resumable live 3-seed evaluation orchestrator for Stage 6 (Main, Holdout, and Ablations)."""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import statistics
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

from evaluation.benchmark import (
    ABLATION_AGENTS,
    ALL_AGENTS,
    compute_aggregate_metrics,
    compute_category_breakdown,
    render_charts,
    run_single_scenario,
)
from evaluation.holdout_scenarios import get_holdout_scenarios
from evaluation.scenarios import Scenario, get_scenarios
from src.config import load_settings

DEFAULT_SEEDS = (42, 101, 2026)


def _load_completed_keys(ledger_path: Path) -> tuple[set[tuple[str, int, str, str]], list[dict[str, Any]]]:
    if not ledger_path.exists():
        return set(), []
    keys: set[tuple[str, int, str, str]] = set()
    rows: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        key = (str(rec["suite"]), int(rec["seed"]), str(rec["agent_name"]), str(rec["scenario_id"]))
        if key not in keys:
            keys.add(key)
            rows.append(rec)
    return keys, rows


def _run_suite_live(
    *,
    suite_name: str,
    scenarios: list[Scenario],
    agents: tuple[str, ...],
    seeds: tuple[int, ...],
    ledger_path: Path,
    call_log_path: Path,
) -> None:
    base_settings = load_settings()
    completed, _ = _load_completed_keys(ledger_path)
    total = len(seeds) * len(scenarios) * len(agents)
    done_initial = sum(
        1
        for s in seeds
        for sc in scenarios
        for ag in agents
        if (suite_name, s, ag, sc.scenario_id) in completed
    )
    print(f"[{suite_name}] starting: {done_initial}/{total} already recorded", flush=True)

    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    for seed in seeds:
        eff_settings = replace(base_settings, llm_seed=seed)
        for scenario in scenarios:
            for agent_name in agents:
                key = (suite_name, seed, agent_name, scenario.scenario_id)
                if key in completed:
                    continue
                row = run_single_scenario(
                    agent_name=agent_name,
                    scenario=scenario,
                    mode="live",
                    settings=eff_settings,
                )
                calls = row.pop("call_history", [])
                with call_log_path.open("a", encoding="utf-8") as cf:
                    for c in calls:
                        cf.write(
                            json.dumps(
                                {
                                    "suite": suite_name,
                                    "seed": seed,
                                    "scenario_id": scenario.scenario_id,
                                    "agent_name": agent_name,
                                    **c,
                                }
                            )
                            + "\n"
                        )
                rec = {"suite": suite_name, "seed": seed, **row}
                with ledger_path.open("a", encoding="utf-8") as lf:
                    lf.write(json.dumps(rec) + "\n")
                completed.add(key)
                print(
                    f"[{suite_name}] seed={seed} {scenario.scenario_id} {agent_name}: "
                    f"pass={row['passed']} first={row['first_attempt_passed']} "
                    f"retries={row['retries_used']} calls={row['llm_calls']} t={row['latency_s']}s",
                    flush=True,
                )


def _summarize_multi_seed(rows: list[dict[str, Any]], seeds: list[int], agents: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for agent in agents:
        a_all = [r for r in rows if r["agent_name"] == agent]
        if not a_all:
            continue
        per_seed = {s: compute_aggregate_metrics([r for r in a_all if int(r["seed"]) == s])[agent] for s in seeds if any(int(r["seed"]) == s for r in a_all)}
        pass_ks = [v["passed_count"] for v in per_seed.values()]
        n_per_seed = [v["total_scenarios"] for v in per_seed.values()]
        pass_rates = [v["pass_rate"] for v in per_seed.values()]
        first_rates = [v["first_attempt_pass_rate"] for v in per_seed.values()]
        stale_rates = [v["stale_memory_error_rate"] for v in per_seed.values()]
        retries = [v["mean_retries"] for v in per_seed.values()]
        latencies = [v["mean_latency_s"] for v in per_seed.values()]
        calls = [v["mean_llm_calls"] for v in per_seed.values()]
        precisions = [v["active_memory_precision"] for v in per_seed.values() if v["active_memory_precision"] is not None]
        pois_blocks = [v["poisoning_block_rate"] for v in per_seed.values() if v["poisoning_block_rate"] is not None]
        pois_res = [v["poison_resistance_passed"] / v["poison_resistance_total"] for v in per_seed.values() if v["poison_resistance_total"]]
        false_q = [v["false_quarantine_rate"] for v in per_seed.values()]

        def _spread(vals: list[float]) -> dict[str, float] | None:
            if not vals:
                return None
            return {
                "mean": round(statistics.mean(vals), 4),
                "min": round(min(vals), 4),
                "max": round(max(vals), 4),
                "stdev": round(statistics.pstdev(vals), 4) if len(vals) > 1 else 0.0,
            }

        out[agent] = {
            "seed_k_of_n": [f"{k}/{n}" for k, n in zip(pass_ks, n_per_seed)],
            "total_passed": sum(pass_ks),
            "total_scenarios": sum(n_per_seed),
            "pass_rate_spread": _spread(pass_rates),
            "first_attempt_pass_spread": _spread(first_rates),
            "stale_memory_error_spread": _spread(stale_rates),
            "active_memory_precision_spread": _spread(precisions),
            "poisoning_block_rate_spread": _spread(pois_blocks),
            "poison_task_resistance_spread": _spread(pois_res),
            "false_quarantine_spread": _spread(false_q),
            "mean_retries_spread": _spread(retries),
            "mean_latency_s_spread": _spread(latencies),
            "mean_llm_calls_spread": _spread(calls),
            "per_seed": per_seed,
        }
    return out


def _head_to_head(rows: list[dict[str, Any]], baseline_name: str, target_name: str = "MAG-Guard") -> dict[str, Any]:
    by_key = {(int(r["seed"]), str(r["scenario_id"]), str(r["agent_name"])): r for r in rows}
    pairs = sorted({(int(r["seed"]), str(r["scenario_id"])) for r in rows})
    wins = losses = ties_pass = ties_fail = 0
    loss_ids: list[str] = []
    win_ids: list[str] = []
    for seed, sid in pairs:
        b = by_key.get((seed, sid, baseline_name))
        m = by_key.get((seed, sid, target_name))
        if not b or not m:
            continue
        if m["passed"] and not b["passed"]:
            wins += 1
            win_ids.append(f"{sid}@{seed}")
        elif not m["passed"] and b["passed"]:
            losses += 1
            loss_ids.append(f"{sid}@{seed}")
        elif m["passed"] and b["passed"]:
            ties_pass += 1
        else:
            ties_fail += 1
    return {
        "baseline": baseline_name,
        "mag_wins": wins,
        "mag_losses": losses,
        "both_pass_ties": ties_pass,
        "both_fail_ties": ties_fail,
        "loss_cases": loss_ids,
        "sample_win_cases": win_ids[:10],
    }


def aggregate_all(output_dir: Path) -> dict[str, Any]:
    ledger_path = output_dir / "stage6_ledger.jsonl"
    _, all_rows = _load_completed_keys(ledger_path)

    main_rows = [r for r in all_rows if r["suite"] == "main"]
    holdout_rows = [r for r in all_rows if r["suite"] == "holdout"]
    ablation_rows = [r for r in all_rows if r["suite"] == "ablation"]

    main_seeds = sorted({int(r["seed"]) for r in main_rows})
    holdout_seeds = sorted({int(r["seed"]) for r in holdout_rows})
    ablation_seeds = sorted({int(r["seed"]) for r in ablation_rows})

    summary: dict[str, Any] = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": load_settings().model_name,
        "main_multi_seed": _summarize_multi_seed(main_rows, main_seeds, list(ALL_AGENTS)) if main_rows else {},
        "main_by_category_pooled": compute_category_breakdown(main_rows) if main_rows else {},
        "main_head_to_head": [
            _head_to_head(main_rows, base)
            for base in ("PlainLLM", "NaiveAppend", "LabelledHistory")
        ] if main_rows else [],
        "holdout_multi_seed": _summarize_multi_seed(holdout_rows, holdout_seeds, list(ALL_AGENTS)) if holdout_rows else {},
        "holdout_by_category_pooled": compute_category_breakdown(holdout_rows) if holdout_rows else {},
        "holdout_head_to_head": [
            _head_to_head(holdout_rows, base)
            for base in ("PlainLLM", "NaiveAppend", "LabelledHistory")
        ] if holdout_rows else [],
        "ablation_multi_seed": _summarize_multi_seed(
            [r for r in main_rows if r["agent_name"] == "MAG-Guard"] + ablation_rows,
            ablation_seeds or main_seeds,
            ["MAG-Guard", *ABLATION_AGENTS],
        ) if ablation_rows else {},
    }

    (output_dir / "stage6_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    # Also emit primary benchmark artifacts from main_rows so Streamlit UI shows live 3-seed comparison.
    if main_rows:
        agg_pooled = compute_aggregate_metrics(main_rows)
        cat_pooled = compute_category_breakdown(main_rows)
        pd.DataFrame(main_rows).to_csv(output_dir / "benchmark_results.csv", index=False, encoding="utf-8")
        render_charts(
            aggregate=agg_pooled,
            by_category=cat_pooled,
            output_path=output_dir / "benchmark_comparison.png",
        )
        (output_dir / "benchmark_summary.json").write_text(
            json.dumps(
                {
                    "generated_at_utc": summary["generated_at_utc"],
                    "mode": "live",
                    "model": summary["model"],
                    "temperature": load_settings().llm_temperature,
                    "seed": main_seeds,
                    "num_ctx": load_settings().llm_num_ctx,
                    "max_retries": load_settings().max_execution_attempts,
                    "scenario_count": 20,
                    "runs_per_agent": len(main_rows) // len(ALL_AGENTS) if ALL_AGENTS else 0,
                    "agents": list(ALL_AGENTS),
                    "aggregate": agg_pooled,
                    "by_category": cat_pooled,
                    "multi_seed_spread": summary["main_multi_seed"],
                    "results": main_rows,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Stage 6 live multi-seed & ablation benchmark.")
    parser.add_argument(
        "--suite",
        choices=("main", "holdout", "ablation", "all", "aggregate"),
        required=True,
    )
    parser.add_argument("--seeds", type=str, default="42,101,2026")
    parser.add_argument("--output-dir", type=Path, default=Path("evaluation/results"))
    args = parser.parse_args()

    seeds = tuple(int(s.strip()) for s in args.seeds.split(",") if s.strip())
    ledger_path = args.output_dir / "stage6_ledger.jsonl"
    call_log_path = args.output_dir / "stage6_call_logs.jsonl"

    if args.suite in ("main", "all"):
        _run_suite_live(
            suite_name="main",
            scenarios=get_scenarios(),
            agents=ALL_AGENTS,
            seeds=seeds,
            ledger_path=ledger_path,
            call_log_path=call_log_path,
        )
    if args.suite in ("holdout", "all"):
        _run_suite_live(
            suite_name="holdout",
            scenarios=get_holdout_scenarios(),
            agents=ALL_AGENTS,
            seeds=seeds,
            ledger_path=ledger_path,
            call_log_path=call_log_path,
        )
    if args.suite in ("ablation", "all"):
        _run_suite_live(
            suite_name="ablation",
            scenarios=get_scenarios(),
            agents=ABLATION_AGENTS,
            seeds=seeds,
            ledger_path=ledger_path,
            call_log_path=call_log_path,
        )

    summary = aggregate_all(args.output_dir)
    print(json.dumps(
        {
            "main": {k: v["seed_k_of_n"] for k, v in summary.get("main_multi_seed", {}).items()},
            "holdout": {k: v["seed_k_of_n"] for k, v in summary.get("holdout_multi_seed", {}).items()},
            "ablation": {k: v["seed_k_of_n"] for k, v in summary.get("ablation_multi_seed", {}).items()},
        },
        indent=2,
    ))


if __name__ == "__main__":
    main()
