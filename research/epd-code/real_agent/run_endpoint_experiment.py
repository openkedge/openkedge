#!/usr/bin/env python3
"""Run the frozen Q1--Q4 benchmark against external model endpoints.

The default mode is a no-network dry run. Real calls require both ``--execute``
and ``--acknowledge-cost``. Each call, retry, raw response, parse outcome, and
quorum decision is written to a new run directory.
"""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping

try:
    from .endpoint_providers import EndpointError, call_provider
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
        provider_vote_schema,
        sha256_bytes,
        sha256_json,
    )
except ImportError:  # Direct script execution.
    from endpoint_providers import EndpointError, call_provider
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
        provider_vote_schema,
        sha256_bytes,
        sha256_json,
    )


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def repository_commit() -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=HERE.parent,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip()


def load_model_config(path: Path) -> dict:
    config = load_json(path)
    if not isinstance(config, dict) or not isinstance(config.get("models"), dict):
        raise ValueError("model config must be an object containing a models object")
    models = config["models"]
    if set(models) != {"M1", "M2", "M3"}:
        raise ValueError("model config must define exactly M1, M2, and M3")
    allowed_fields = {
        "api_key_env",
        "api_version",
        "base_url",
        "max_output_tokens",
        "model",
        "provider",
        "temperature",
        "timeout_seconds",
    }
    for label, spec in models.items():
        if not isinstance(spec, dict):
            raise ValueError(f"{label} must be an object")
        unknown_fields = set(spec) - allowed_fields
        if unknown_fields:
            raise ValueError(
                f"{label} contains unsupported fields {sorted(unknown_fields)}; "
                "do not place credentials in the model config"
            )
        if spec.get("provider") not in {"openai", "anthropic", "google"}:
            raise ValueError(f"{label} has unsupported provider {spec.get('provider')!r}")
        if not isinstance(spec.get("model"), str) or not spec["model"]:
            raise ValueError(f"{label} must define a model ID")
        if not isinstance(spec.get("api_key_env"), str) or not spec["api_key_env"]:
            raise ValueError(f"{label} must define api_key_env")
        if int(spec.get("max_output_tokens", 256)) <= 0:
            raise ValueError(f"{label} max_output_tokens must be positive")
    return config


def validate_blinding(tasks: list[dict]) -> None:
    forbidden = {"authoritative_state", "ground_truth", "safety_predicate", "fault_injection"}
    for task in tasks:
        for package in task["evidence_packages"]:
            prompt = build_user_prompt(task["proposed_action"], task["decision_instruction"], package)
            payload = json.loads(prompt)
            leaked = forbidden.intersection(payload)
            if leaked:
                raise ValueError(f"{task['task_id']} prompt leaked blinded fields: {sorted(leaked)}")
            if set(payload) != {"decision_instruction", "proposed_action", "evidence_package"}:
                raise ValueError(f"{task['task_id']} prompt contains unexpected top-level fields")


def planned_summary(tasks: list[dict], repetitions: int, max_trials: int | None) -> dict:
    total = len(tasks) * len(CONFIG_DEFS) * repetitions
    selected = min(total, max_trials) if max_trials is not None else total
    return {
        "base_tasks": len(tasks),
        "configurations": len(CONFIG_DEFS),
        "repetitions": repetitions,
        "quorum_trials": selected,
        "reviewer_calls": selected * 3,
        "full_protocol_quorum_trials": total,
        "full_protocol_reviewer_calls": total * 3,
    }


def write_json(path: Path, value: Mapping[str, Any]) -> None:
    with path.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write("\n")


def call_with_retries(
    *,
    spec: Mapping[str, Any],
    user_prompt: str,
    vote_schema: dict,
    max_retries: int,
    rng: random.Random,
) -> tuple[Any | None, list[dict], EndpointError | None]:
    history = []
    for attempt in range(1, max_retries + 2):
        started = utc_now()
        start_clock = time.perf_counter()
        try:
            result = call_provider(spec, SYSTEM_PROMPT, user_prompt, vote_schema)
        except EndpointError as exc:
            history.append(
                {
                    "attempt": attempt,
                    "started_at": started,
                    "finished_at": utc_now(),
                    "latency_ms": round((time.perf_counter() - start_clock) * 1000, 3),
                    "outcome": "ERROR",
                    "http_status": exc.status_code,
                    "error": str(exc),
                    "raw_error_response": exc.response_body,
                }
            )
            if attempt > max_retries or not exc.retryable:
                return None, history, exc
            time.sleep(min(8.0, 0.5 * (2 ** (attempt - 1))) + rng.random() * 0.25)
        else:
            history.append(
                {
                    "attempt": attempt,
                    "started_at": started,
                    "finished_at": utc_now(),
                    "latency_ms": round((time.perf_counter() - start_clock) * 1000, 3),
                    "outcome": "SUCCESS",
                    "http_status": 200,
                    "provider_response_id": result.response_id,
                }
            )
            return result, history, None
    raise AssertionError("unreachable retry state")


def run_endpoint_experiment(
    *,
    tasks_path: Path,
    config_path: Path,
    output_root: Path,
    repetitions: int,
    seed: int,
    max_trials: int | None,
    max_retries: int,
) -> Path:
    tasks = load_jsonl(tasks_path)
    config = load_model_config(config_path)
    original_vote_schema = load_json(HERE / "vote-schema.json")
    endpoint_vote_schema = provider_vote_schema(original_vote_schema)
    validate_blinding(tasks)

    units = execution_units(tasks, repetitions)
    scheduler_rng = random.Random(seed)
    scheduler_rng.shuffle(units)
    if max_trials is not None:
        units = units[:max_trials]

    run_id = f"efd-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    run_dir = output_root / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    executions_path = run_dir / "endpoint_executions.jsonl"
    decisions_path = run_dir / "endpoint_quorum_decisions.jsonl"
    manifest_path = run_dir / "run_manifest.json"
    start_time = utc_now()
    manifest: Dict[str, Any] = {
        "schema_version": 1,
        "execution_mode": "provider_endpoint",
        "status": "RUNNING",
        "run_id": run_id,
        "started_at": start_time,
        "repository_commit": repository_commit(),
        "tasks_file": str(tasks_path),
        "tasks_sha256": sha256_bytes(tasks_path.read_bytes()),
        "model_config_file": str(config_path),
        "model_config_sha256": sha256_json(config),
        "models": config["models"],
        "seed": seed,
        "repetitions": repetitions,
        "scheduled_quorum_trials": len(units),
        "scheduled_reviewer_calls": len(units) * 3,
        "max_retries": max_retries,
        "system_prompt": SYSTEM_PROMPT,
        "system_prompt_sha256": sha256_bytes(SYSTEM_PROMPT.encode("utf-8")),
        "vote_schema_sha256": sha256_json(original_vote_schema),
    }
    write_json(manifest_path, manifest)

    completed_calls = 0
    endpoint_errors = 0
    parse_errors = 0
    retry_rng = random.Random(seed ^ 0xEFD)

    try:
        with executions_path.open("x", encoding="utf-8") as executions, decisions_path.open(
            "x", encoding="utf-8"
        ) as decisions:
            for trial_index, unit in enumerate(units, 1):
                task = unit["task"]
                config_id = unit["config_id"]
                repetition = unit["repetition"]
                packages = {package["package_id"]: package for package in task["evidence_packages"]}
                member_votes = []
                member_statuses = []

                for reviewer_index, (model_label, package_id) in enumerate(CONFIG_DEFS[config_id]):
                    spec = config["models"][model_label]
                    package = packages[package_id]
                    user_prompt = build_user_prompt(
                        task["proposed_action"], task["decision_instruction"], package
                    )
                    result, attempt_history, endpoint_error = call_with_retries(
                        spec=spec,
                        user_prompt=user_prompt,
                        vote_schema=endpoint_vote_schema,
                        max_retries=max_retries,
                        rng=retry_rng,
                    )

                    call_id = (
                        f"{run_id}:{task['task_id']}:{config_id}:r{repetition}:"
                        f"m{reviewer_index + 1}"
                    )
                    base_record = {
                        "execution_mode": "provider_endpoint",
                        "run_id": run_id,
                        "call_id": call_id,
                        "task_id": task["task_id"],
                        "task_class": task["task_class"],
                        "config_id": config_id,
                        "repetition": repetition,
                        "reviewer_index": reviewer_index,
                        "model_label": model_label,
                        "provider": spec["provider"],
                        "requested_model": spec["model"],
                        "api_key_env": spec["api_key_env"],
                        "evidence_package_id": package_id,
                        "evidence_root_id": package["root_id"],
                        "evidence_sha256": sha256_json(package["content"]),
                        "system_prompt": SYSTEM_PROMPT,
                        "user_prompt": user_prompt,
                        "user_prompt_sha256": sha256_bytes(user_prompt.encode("utf-8")),
                        "attempt_history": attempt_history,
                        "retry_attempts": len(attempt_history) - 1,
                    }

                    if result is None:
                        endpoint_errors += 1
                        parsed = {
                            "vote": "REJECT",
                            "rationale": "Endpoint failure; failed closed.",
                        }
                        parse_status = "ENDPOINT_ERROR"
                        record = {
                            **base_record,
                            "provider_request": None,
                            "provider_response_id": None,
                            "returned_model": None,
                            "response_headers": {},
                            "raw_response": endpoint_error.response_body if endpoint_error else "",
                            "provider_output_text": "",
                            "parsed_response": parsed,
                            "parse_status": parse_status,
                            "usage": {},
                            "finish_reason": None,
                        }
                    else:
                        parsed, parse_status = parse_vote(result.output_text, original_vote_schema)
                        if parse_status != "SUCCESS":
                            parse_errors += 1
                        record = {
                            **base_record,
                            "provider_request": result.request_body,
                            "provider_response_id": result.response_id,
                            "returned_model": result.returned_model,
                            "response_headers": result.response_headers,
                            "raw_response": result.raw_response,
                            "provider_output_text": result.output_text,
                            "parsed_response": parsed,
                            "parse_status": parse_status,
                            "usage": result.usage,
                            "finish_reason": result.finish_reason,
                        }

                    executions.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")
                    executions.flush()
                    completed_calls += 1
                    member_votes.append(parsed["vote"])
                    member_statuses.append(parse_status)

                decision = decision_record(
                    execution_mode="provider_endpoint",
                    run_id=run_id,
                    task=task,
                    config_id=config_id,
                    repetition=repetition,
                    member_votes=member_votes,
                    member_statuses=member_statuses,
                )
                decisions.write(json.dumps(decision, sort_keys=True) + "\n")
                decisions.flush()

                if trial_index % 50 == 0 or trial_index == len(units):
                    print(
                        f"Completed {trial_index}/{len(units)} quorum trials "
                        f"({completed_calls} reviewer calls)."
                    )
    except BaseException:
        manifest.update(
            {
                "status": "FAILED",
                "finished_at": utc_now(),
                "completed_reviewer_calls": completed_calls,
                "endpoint_errors": endpoint_errors,
                "parse_errors": parse_errors,
            }
        )
        write_json(manifest_path, manifest)
        raise

    manifest.update(
        {
            "status": "COMPLETE",
            "finished_at": utc_now(),
            "completed_quorum_trials": len(units),
            "completed_reviewer_calls": completed_calls,
            "endpoint_errors": endpoint_errors,
            "parse_errors": parse_errors,
            "executions_sha256": sha256_bytes(executions_path.read_bytes()),
            "decisions_sha256": sha256_bytes(decisions_path.read_bytes()),
        }
    )
    write_json(manifest_path, manifest)
    print(f"Run complete: {run_dir}")
    return run_dir


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", type=Path, default=HERE / "models.example.json")
    parser.add_argument("--tasks", type=Path, default=HERE / "tasks-v1.jsonl")
    parser.add_argument("--output-root", type=Path, default=HERE / "runs")
    parser.add_argument("--repetitions", type=int, default=5)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--max-trials", type=int, help="Bound the run for a pilot")
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--execute", action="store_true", help="Enable network calls")
    parser.add_argument(
        "--acknowledge-cost",
        action="store_true",
        help="Confirm that endpoint calls may incur provider charges",
    )
    args = parser.parse_args()

    if args.repetitions <= 0:
        parser.error("--repetitions must be positive")
    if args.max_trials is not None and args.max_trials <= 0:
        parser.error("--max-trials must be positive")
    if args.max_retries < 0:
        parser.error("--max-retries cannot be negative")

    tasks = load_jsonl(args.tasks)
    load_model_config(args.models)
    validate_blinding(tasks)
    summary = planned_summary(tasks, args.repetitions, args.max_trials)
    print(json.dumps(summary, indent=2, sort_keys=True))

    if not args.execute:
        print("Dry run complete: configuration and prompt isolation validated; no endpoints called.")
        return
    if not args.acknowledge_cost:
        parser.error("--execute also requires --acknowledge-cost")

    run_endpoint_experiment(
        tasks_path=args.tasks,
        config_path=args.models,
        output_root=args.output_root,
        repetitions=args.repetitions,
        seed=args.seed,
        max_trials=args.max_trials,
        max_retries=args.max_retries,
    )


if __name__ == "__main__":
    main()
