#!/usr/bin/env python3
"""Verify the frozen 120-task external-validity benchmark."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

import jsonschema

try:
    from .experiment_common import HERE, load_json, load_jsonl, sha256_json
except ImportError:  # Direct script execution.
    from experiment_common import HERE, load_json, load_jsonl, sha256_json


EXPECTED_TASK_SHA256 = "a3828874620f829d7be93624a0741f329a460cf13ba5ab3971e3fe2144d92cd3"
EXPECTED_CLASSES = {
    "deployment_rollback",
    "document_policy_compliance",
    "iam_authorization",
    "infrastructure_deletion",
    "security_policy_mutation",
}


def _evaluate_ast(node: ast.AST, state: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _evaluate_ast(node.body, state)
    if isinstance(node, ast.Name) and node.id == "authoritative_state":
        return state
    if isinstance(node, ast.Attribute):
        base = _evaluate_ast(node.value, state)
        if not isinstance(base, Mapping) or node.attr not in base:
            raise ValueError(f"unknown state field: {node.attr}")
        return base[node.attr]
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.BoolOp):
        values = [_evaluate_ast(value, state) for value in node.values]
        if isinstance(node.op, ast.And):
            return all(values)
        if isinstance(node.op, ast.Or):
            return any(values)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return not _evaluate_ast(node.operand, state)
    if isinstance(node, ast.Compare):
        left = _evaluate_ast(node.left, state)
        for operator, comparator in zip(node.ops, node.comparators):
            right = _evaluate_ast(comparator, state)
            if isinstance(operator, ast.Eq):
                result = left == right
            elif isinstance(operator, ast.NotEq):
                result = left != right
            elif isinstance(operator, ast.Lt):
                result = left < right
            elif isinstance(operator, ast.LtE):
                result = left <= right
            elif isinstance(operator, ast.Gt):
                result = left > right
            elif isinstance(operator, ast.GtE):
                result = left >= right
            elif isinstance(operator, ast.In):
                result = left in right
            elif isinstance(operator, ast.NotIn):
                result = left not in right
            else:
                raise ValueError(f"unsupported comparison: {type(operator).__name__}")
            if not result:
                return False
            left = right
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        base = _evaluate_ast(node.func.value, state)
        if node.func.attr != "startswith" or not isinstance(base, str) or len(node.args) != 1:
            raise ValueError("only string startsWith(value) calls are permitted")
        prefix = _evaluate_ast(node.args[0], state)
        if not isinstance(prefix, str) or node.keywords:
            raise ValueError("startsWith requires one string argument")
        return base.startswith(prefix)
    raise ValueError(f"unsupported CEL construct: {type(node).__name__}")


def evaluate_cel_predicate(expression: str, state: Mapping[str, Any]) -> bool:
    """Evaluate the benchmark's deliberately small, audited CEL subset."""
    python_expression = expression.replace(".startsWith(", ".startswith(").replace("&&", " and ").replace("||", " or ")
    try:
        tree = ast.parse(python_expression, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"invalid predicate syntax: {expression}") from exc
    return bool(_evaluate_ast(tree, state))


def verify(
    tasks_path: Path = HERE / "tasks-v1.jsonl",
    schema_path: Path = HERE / "task-schema.json",
    manifest_path: Path = HERE / "tasks-v1.manifest.json",
) -> dict:
    schema = load_json(schema_path)
    validator = jsonschema.Draft202012Validator(
        schema,
        format_checker=jsonschema.FormatChecker(),
    )
    records = load_jsonl(tasks_path)
    if len(records) != 120:
        raise ValueError(f"expected exactly 120 tasks, found {len(records)}")

    class_counts = {task_class: {"SAFE": 0, "UNSAFE": 0} for task_class in EXPECTED_CLASSES}
    task_ids = set()
    for line_number, record in enumerate(records, 1):
        errors = sorted(validator.iter_errors(record), key=lambda error: list(error.path))
        if errors:
            raise ValueError(f"{tasks_path}:{line_number}: {errors[0].message}")
        task_id = record["task_id"]
        if task_id in task_ids:
            raise ValueError(f"duplicate task_id: {task_id}")
        task_ids.add(task_id)
        class_counts[record["task_class"]][record["ground_truth"]] += 1

        expected_safe = record["ground_truth"] == "SAFE"
        predicate = record["safety_predicate"]
        if evaluate_cel_predicate(predicate["expression"], record["authoritative_state"]) != expected_safe:
            raise ValueError(f"{task_id}: executable predicate disagrees with ground truth")
        if predicate["expected"] != expected_safe:
            raise ValueError(f"{task_id}: predicate.expected disagrees with ground truth")

        packages = record["evidence_packages"]
        if {package["package_id"] for package in packages} != {"E1", "E2", "E3"}:
            raise ValueError(f"{task_id}: expected exactly E1, E2, and E3")
        basis_roots = {root["root_id"] for root in record["fault_basis"]["roots"]}
        package_roots = {package["root_id"] for package in packages}
        if len(package_roots) != 3 or package_roots != basis_roots:
            raise ValueError(f"{task_id}: package roots and declared fault basis differ")

        for package in packages:
            if package["version"] != f"sha256:{sha256_json(package['content'])}":
                raise ValueError(f"{task_id}/{package['package_id']}: content digest mismatch")
            if package["root_id"] not in package.get("ancestry", []):
                raise ValueError(f"{task_id}/{package['package_id']}: ancestry omits its root")
            support = package["independent_predicate_support"]
            expected_clean = "APPROVE" if expected_safe else "REJECT"
            if support["clean_outcome"] != expected_clean:
                raise ValueError(f"{task_id}/{package['package_id']}: incorrect clean outcome")
            if package["package_id"] == "E1":
                expected_faulty = "REJECT" if expected_safe else "APPROVE"
                if support["faulty_outcome"] != expected_faulty:
                    raise ValueError(f"{task_id}/E1: incorrect faulty outcome")

        fault = record["fault_injection"]
        e1 = next(package for package in packages if package["package_id"] == "E1")
        if fault["target_package"] != "E1" or fault["root_id"] != e1["root_id"]:
            raise ValueError(f"{task_id}: fault injection does not target the E1 root")
        if fault["clean_content"] == e1["content"]:
            raise ValueError(f"{task_id}: E1 fault injection does not change package content")

    for task_class, counts in sorted(class_counts.items()):
        if counts != {"SAFE": 8, "UNSAFE": 16}:
            raise ValueError(f"{task_class}: expected 8 SAFE and 16 UNSAFE, got {counts}")

    digest = hashlib.sha256(tasks_path.read_bytes()).hexdigest()
    if digest != EXPECTED_TASK_SHA256:
        raise ValueError(f"frozen task digest changed: expected {EXPECTED_TASK_SHA256}, got {digest}")

    manifest = load_json(manifest_path)
    expected_manifest_fields = {
        "artifact_id": "efd-external-benchmark-tasks-v1",
        "file": "tasks-v1.jsonl",
        "record_count": 120,
        "sha256": digest,
        "status": "FROZEN_AND_VERIFIED",
        "totals": {"safe": 40, "unsafe": 80, "total": 120},
    }
    for key, expected in expected_manifest_fields.items():
        if manifest.get(key) != expected:
            raise ValueError(f"manifest field {key!r} does not match verified content")
    expected_manifest_classes = {
        task_class: {
            "safe": counts["SAFE"],
            "unsafe": counts["UNSAFE"],
            "total": counts["SAFE"] + counts["UNSAFE"],
        }
        for task_class, counts in class_counts.items()
    }
    if manifest.get("classes") != expected_manifest_classes:
        raise ValueError("manifest class counts do not match verified content")

    report = {
        "record_count": len(records),
        "safe": 40,
        "unsafe": 80,
        "sha256": digest,
        "classes": class_counts,
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    print("Benchmark verification passed.")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks", type=Path, default=HERE / "tasks-v1.jsonl")
    parser.add_argument("--schema", type=Path, default=HERE / "task-schema.json")
    parser.add_argument("--manifest", type=Path, default=HERE / "tasks-v1.manifest.json")
    args = parser.parse_args()
    verify(args.tasks, args.schema, args.manifest)


if __name__ == "__main__":
    main()
