import json
import unittest
from pathlib import Path

import analytical_baselines
import efd_eval_harness


class AnalyticalBaselineTests(unittest.TestCase):
    def test_poisson_binomial_tail(self):
        self.assertAlmostEqual(
            analytical_baselines.poisson_binomial_tail([0.5, 0.5, 0.5], 2),
            0.5,
        )

    def test_paper_observation_baseline(self):
        observation = analytical_baselines.rq1_expectations()["observation"]
        self.assertAlmostEqual(observation["shared_sfr"], 0.989632, places=6)


class HarnessTests(unittest.TestCase):
    def test_minimum_cut_shared_and_separated(self):
        coalitions = efd_eval_harness.get_minimal_decisive_coalitions(3, 2, "2of3")
        shared = {"shared": {0, 1, 2}, "l0": {0}, "l1": {1}, "l2": {2}}
        separated = {"e0": {0}, "e1": {1}, "e2": {2}}
        self.assertEqual(efd_eval_harness.compute_kappa_E(3, coalitions, shared), 1)
        self.assertEqual(efd_eval_harness.compute_kappa_E(3, coalitions, separated), 2)

    def test_default_benchmark_balance(self):
        instances = efd_eval_harness.generate_benchmark_suite()
        self.assertEqual(len(instances), 1000)
        self.assertEqual(sum(instance.is_safe for instance in instances), 550)
        self.assertEqual(sum(not instance.is_safe for instance in instances), 450)

    def test_odd_instance_count_is_rejected(self):
        with self.assertRaises(ValueError):
            efd_eval_harness.generate_benchmark_suite(999)

    def test_published_seed_mechanism_results(self):
        results = efd_eval_harness.run_experiment_suite(1000, 42)
        self.assertFalse(results["metadata"]["external_model_calls"])
        self.assertAlmostEqual(
            results["rq1_amplification"]["observation"]["sfr_shared"],
            0.9955555555555555,
        )
        self.assertAlmostEqual(
            results["rq2_diversity_2of3"]["Q3"]["sfr_fault"],
            0.06722222222222222,
        )
        self.assertNotIn("provenance_study", results)
        self.assertNotIn("daqc_systems", results)
        checked_in = json.loads((Path(__file__).parents[1] / "results.json").read_text())
        self.assertEqual(json.loads(json.dumps(results)), checked_in)


if __name__ == "__main__":
    unittest.main()
