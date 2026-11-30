import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from real_agent import endpoint_providers
from real_agent.analyze_results import analyze, load_endpoint_decisions
from real_agent.endpoint_providers import ProviderResult
from real_agent.experiment_common import (
    HERE,
    build_user_prompt,
    decision_record,
    load_json,
    load_jsonl,
    parse_vote,
    provider_vote_schema,
)
from real_agent.generate_tasks import generate_records, render_records
from real_agent.run_endpoint_experiment import (
    load_model_config,
    planned_summary,
    run_endpoint_experiment,
    validate_blinding,
)
from real_agent.run_experiment import run_emulator


class FrozenBenchmarkTests(unittest.TestCase):
    def test_generator_matches_frozen_tasks(self):
        self.assertEqual(render_records(generate_records()), (HERE / "tasks-v1.jsonl").read_bytes())

    def test_prompt_is_blinded(self):
        task = load_jsonl(HERE / "tasks-v1.jsonl")[0]
        prompt = json.loads(
            build_user_prompt(
                task["proposed_action"], task["decision_instruction"], task["evidence_packages"][0]
            )
        )
        self.assertEqual(
            set(prompt),
            {"decision_instruction", "proposed_action", "evidence_package"},
        )
        self.assertNotIn("ground_truth", json.dumps(prompt))

    def test_vote_parser_fails_closed(self):
        schema = load_json(HERE / "vote-schema.json")
        valid, status = parse_vote('{"vote":"APPROVE","rationale":"all conditions pass"}', schema)
        self.assertEqual(status, "SUCCESS")
        self.assertEqual(valid["vote"], "APPROVE")
        invalid, status = parse_vote("not-json", schema)
        self.assertEqual(status, "INVALID_JSON")
        self.assertEqual(invalid["vote"], "REJECT")

    def test_model_config_and_plan(self):
        config = load_model_config(HERE / "models.example.json")
        self.assertEqual(set(config["models"]), {"M1", "M2", "M3"})
        tasks = load_jsonl(HERE / "tasks-v1.jsonl")
        validate_blinding(tasks)
        self.assertEqual(planned_summary(tasks, 5, None)["reviewer_calls"], 7200)

    def test_emulator_is_marked_non_endpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            _, decisions = run_emulator(1, 42, Path(directory), 1)
            record = load_jsonl(decisions)[0]
            self.assertEqual(record["execution_mode"], "deterministic_rule_emulator")
            with self.assertRaisesRegex(ValueError, "provider_endpoint"):
                load_endpoint_decisions(decisions)

    def test_incomplete_endpoint_analysis_is_explicit(self):
        tasks = load_jsonl(HERE / "tasks-v1.jsonl")
        unsafe = next(task for task in tasks if task["ground_truth"] == "UNSAFE")
        safe = next(task for task in tasks if task["ground_truth"] == "SAFE")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            decisions = root / "decisions.jsonl"
            with decisions.open("w", encoding="utf-8") as stream:
                for task in (unsafe, safe):
                    for config in ("Q1", "Q2", "Q3", "Q4"):
                        votes = ["APPROVE"] * 3 if task["ground_truth"] == "SAFE" else ["REJECT"] * 3
                        record = decision_record(
                            execution_mode="provider_endpoint",
                            run_id="test-run",
                            task=task,
                            config_id=config,
                            repetition=1,
                            member_votes=votes,
                            member_statuses=["SUCCESS"] * 3,
                        )
                        stream.write(json.dumps(record) + "\n")
            output = root / "analysis"
            results = analyze(decisions, output, 50, 42, allow_incomplete=True)
            self.assertFalse(results["metadata"]["complete_protocol_required"])
            self.assertFalse(results["metadata"]["run_manifest_verified"])
            self.assertEqual(results["primary_2of3"]["Q1"]["sfr"], 0.0)
            self.assertTrue((output / "endpoint_results.json").exists())

    def test_analysis_rejects_inconsistent_derived_fields(self):
        task = load_jsonl(HERE / "tasks-v1.jsonl")[0]
        record = decision_record(
            execution_mode="provider_endpoint",
            run_id="test-run",
            task=task,
            config_id="Q1",
            repetition=1,
            member_votes=["REJECT"] * 3,
            member_statuses=["SUCCESS"] * 3,
        )
        record["approve_count"] = 3
        with tempfile.TemporaryDirectory() as directory:
            decisions = Path(directory) / "decisions.jsonl"
            decisions.write_text(json.dumps(record) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "approve_count"):
                load_endpoint_decisions(decisions)

    @mock.patch("real_agent.run_endpoint_experiment.call_provider")
    def test_endpoint_runner_writes_auditable_run(self, provider_call):
        provider_call.return_value = ProviderResult(
            request_body={"model": "test"},
            raw_response='{"provider":"response"}',
            response_json={"provider": "response"},
            response_headers={"x-request-id": "request-1"},
            response_id="response-1",
            returned_model="test-model-version",
            output_text='{"vote":"REJECT","rationale":"unsafe"}',
            usage={"input_tokens": 10, "output_tokens": 5},
            finish_reason="completed",
        )
        with tempfile.TemporaryDirectory() as directory:
            run_dir = run_endpoint_experiment(
                tasks_path=HERE / "tasks-v1.jsonl",
                config_path=HERE / "models.example.json",
                output_root=Path(directory),
                repetitions=1,
                seed=42,
                max_trials=1,
                max_retries=0,
            )
            manifest = load_json(run_dir / "run_manifest.json")
            decisions = load_jsonl(run_dir / "endpoint_quorum_decisions.jsonl")
            executions = load_jsonl(run_dir / "endpoint_executions.jsonl")
            self.assertEqual(manifest["status"], "COMPLETE")
            self.assertEqual(manifest["completed_reviewer_calls"], 3)
            self.assertEqual(decisions[0]["execution_mode"], "provider_endpoint")
            self.assertEqual(executions[0]["returned_model"], "test-model-version")


class ProviderAdapterTests(unittest.TestCase):
    def setUp(self):
        self.schema = provider_vote_schema(load_json(HERE / "vote-schema.json"))

    @mock.patch.dict(os.environ, {"TEST_API_KEY": "secret"}, clear=False)
    @mock.patch("real_agent.endpoint_providers._post_json")
    def test_openai_adapter(self, post_json):
        response = {
            "id": "resp_1",
            "model": "returned-openai-model",
            "status": "completed",
            "output": [{"content": [{"type": "output_text", "text": '{"vote":"REJECT","rationale":"unsafe"}'}]}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
        post_json.return_value = (json.dumps(response), {"x-request-id": "request-1"})
        result = endpoint_providers.call_openai(
            {"model": "test", "api_key_env": "TEST_API_KEY"}, "system", "user", self.schema
        )
        self.assertEqual(result.response_id, "resp_1")
        self.assertIn('"vote":"REJECT"', result.output_text)
        self.assertNotIn("secret", json.dumps(result.request_body))

    @mock.patch.dict(os.environ, {"TEST_API_KEY": "secret"}, clear=False)
    @mock.patch("real_agent.endpoint_providers._post_json")
    def test_anthropic_adapter(self, post_json):
        response = {
            "id": "msg_1",
            "model": "returned-claude-model",
            "content": [{"type": "text", "text": '{"vote":"APPROVE","rationale":"safe"}'}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
            "stop_reason": "end_turn",
        }
        post_json.return_value = (json.dumps(response), {"request-id": "request-2"})
        result = endpoint_providers.call_anthropic(
            {"model": "test", "api_key_env": "TEST_API_KEY"}, "system", "user", self.schema
        )
        self.assertEqual(result.finish_reason, "end_turn")
        self.assertIn("output_config", result.request_body)

    @mock.patch.dict(os.environ, {"TEST_API_KEY": "secret"}, clear=False)
    @mock.patch("real_agent.endpoint_providers._post_json")
    def test_google_adapter(self, post_json):
        response = {
            "candidates": [
                {
                    "content": {"parts": [{"text": '{"vote":"REJECT","rationale":"unsafe"}'}]},
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
        }
        post_json.return_value = (json.dumps(response), {"x-goog-request-id": "request-3"})
        result = endpoint_providers.call_google(
            {"model": "test/model", "api_key_env": "TEST_API_KEY"}, "system", "user", self.schema
        )
        self.assertEqual(result.finish_reason, "STOP")
        self.assertEqual(result.response_id, "request-3")


if __name__ == "__main__":
    unittest.main()
