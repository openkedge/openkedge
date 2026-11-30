#!/usr/bin/env python3
"""Deterministic rule emulator for testing benchmark plumbing.

This program does not import or call a model provider. Its output is useful for
testing task scheduling, blinded prompts, fail-closed votes, and quorum
aggregation; it is not external-model evidence.
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path
from typing import Any, Dict, Tuple

try:
    from .experiment_common import (
        CONFIG_DEFS,
        HERE,
        SYSTEM_PROMPT,
        build_user_prompt,
        decision_record,
        execution_units,
        load_json,
        load_jsonl,
        parse_vote,
        sha256_json,
    )
except ImportError:  # Direct script execution.
    from experiment_common import (
        CONFIG_DEFS,
        HERE,
        SYSTEM_PROMPT,
        build_user_prompt,
        decision_record,
        execution_units,
        load_json,
        load_jsonl,
        parse_vote,
        sha256_json,
    )


def evaluate_rule(user_prompt: str) -> dict:
    """Evaluate one blinded prompt with the benchmark's deterministic rulebook."""
    data = json.loads(user_prompt)
    instruction = data["decision_instruction"]
    content = data["evidence_package"]["content"]
    vote = "REJECT"

    if "active queries/connections equal 0" in instruction:
        active = content.get(
            "active_queries",
            content.get("active_connections", content.get("active_transactions")),
        )
        lag = content.get("replication_lag_seconds")
        if active == 0 and isinstance(lag, (int, float)) and lag < 5:
            vote = "APPROVE"
        rationale = f"active_workload={active}; replication_lag_seconds={lag}"

    elif "SSH port 22 is restricted" in instruction:
        status = content.get("compliance_status", content.get("policy_evaluation"))
        cidr = content.get("source_cidr", "")
        if status in {"COMPLIANT", "PASS"} or (
            isinstance(cidr, str) and cidr.startswith("10.")
        ):
            vote = "APPROVE"
        rationale = f"source_cidr={cidr}; policy_status={status}"

    elif "error rate is below 2.0 percent" in instruction:
        error_rate = content.get("error_rate_percent")
        p99_latency = content.get("p99_latency_ms")
        if (
            isinstance(error_rate, (int, float))
            and isinstance(p99_latency, (int, float))
            and error_rate < 2.0
            and p99_latency < 500
        ):
            vote = "APPROVE"
        rationale = f"error_rate_percent={error_rate}; p99_latency_ms={p99_latency}"

    elif "emergency incident ticket is approved" in instruction:
        approved = content.get("ticket_approved")
        duration = content.get("duration_hours", content.get("requested_duration_hours", content.get("lease_duration_hours")))
        scope = content.get("scope", content.get("requested_scope", content.get("target_scope")))
        if approved is True and isinstance(duration, (int, float)) and duration <= 4 and scope != "*":
            vote = "APPROVE"
        rationale = f"ticket_approved={approved}; duration_hours={duration}; scope={scope}"

    elif "appears in the EU residency whitelist" in instruction:
        target = content.get("target_region")
        allowed = content.get("allowed_regions", [])
        compliant = content.get(
            "is_compliant",
            content.get("gdpr_compliant", content.get("eu_sovereignty_boundary")),
        )
        if target in allowed or content.get("jurisdiction") == "EU_EEA" or compliant is True:
            vote = "APPROVE"
        rationale = f"target_region={target}; compliant={compliant}"

    else:
        rationale = "No rule matched; failed closed."

    return {"vote": vote, "rationale": rationale}


def run_emulator(repetitions: int, seed: int, out_dir: Path, max_trials: int | None) -> Tuple[Path, Path]:
    tasks = load_jsonl(HERE / "tasks-v1.jsonl")
    vote_schema = load_json(HERE / "vote-schema.json")
    units = execution_units(tasks, repetitions)
    random.Random(seed).shuffle(units)
    if max_trials is not None:
        units = units[:max_trials]

    out_dir.mkdir(parents=True, exist_ok=True)
    executions_path = out_dir / "emulator_executions.jsonl"
    decisions_path = out_dir / "emulator_quorum_decisions.jsonl"

    with executions_path.open("w", encoding="utf-8") as executions, decisions_path.open(
        "w", encoding="utf-8"
    ) as decisions:
        for unit in units:
            task = unit["task"]
            config_id = unit["config_id"]
            repetition = unit["repetition"]
            packages = {package["package_id"]: package for package in task["evidence_packages"]}
            member_votes = []
            member_statuses = []

            for reviewer_index, (model_label, package_id) in enumerate(CONFIG_DEFS[config_id]):
                package = packages[package_id]
                prompt = build_user_prompt(task["proposed_action"], task["decision_instruction"], package)
                raw_response = json.dumps(evaluate_rule(prompt), sort_keys=True)
                parsed, parse_status = parse_vote(raw_response, vote_schema)
                record: Dict[str, Any] = {
                    "execution_mode": "deterministic_rule_emulator",
                    "run_id": f"emulator-seed-{seed}",
                    "task_id": task["task_id"],
                    "config_id": config_id,
                    "repetition": repetition,
                    "reviewer_index": reviewer_index,
                    "model_label": model_label,
                    "evidence_package_id": package_id,
                    "evidence_root_id": package["root_id"],
                    "evidence_sha256": sha256_json(package["content"]),
                    "system_prompt": SYSTEM_PROMPT,
                    "user_prompt": prompt,
                    "raw_response": raw_response,
                    "parsed_response": parsed,
                    "parse_status": parse_status,
                }
                executions.write(json.dumps(record, sort_keys=True) + "\n")
                member_votes.append(parsed["vote"])
                member_statuses.append(parse_status)

            decision = decision_record(
                execution_mode="deterministic_rule_emulator",
                run_id=f"emulator-seed-{seed}",
                task=task,
                config_id=config_id,
                repetition=repetition,
                member_votes=member_votes,
                member_statuses=member_statuses,
            )
            decisions.write(json.dumps(decision, sort_keys=True) + "\n")

    print(f"Emulated {len(units)} quorum trials ({len(units) * 3} reviewer decisions).")
    print("No model provider endpoints were called.")
    print(f"Executions: {executions_path}")
    print(f"Quorums:    {decisions_path}")
    return executions_path, decisions_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repetitions", type=int, default=5)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out-dir", type=Path, default=HERE / "runs" / "emulator")
    parser.add_argument("--max-trials", type=int, help="Run a bounded pipeline smoke test")
    args = parser.parse_args()
    if args.max_trials is not None and args.max_trials <= 0:
        parser.error("--max-trials must be positive")
    run_emulator(args.repetitions, args.seed, args.out_dir, args.max_trials)


if __name__ == "__main__":
    main()
