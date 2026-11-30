#!/usr/bin/env python3
"""Closed-form quorum-failure expectations for the EFD Monte Carlo harness."""

import itertools
import json


FAULT_P = {
    "observation": 0.94,
    "retrieval": 0.89,
    "tool": 0.91,
    "derivation": 0.86,
    "computation": 0.74,
}
CLEAN_P = {"M1": 0.040, "M2": 0.044, "M3": 0.038}


def poisson_binomial_tail(probabilities, threshold):
    """Return P(sum Bernoulli(p_i) >= threshold) for independent draws."""
    total = 0.0
    q_size = len(probabilities)
    for count in range(threshold, q_size + 1):
        for selected_tuple in itertools.combinations(range(q_size), count):
            selected = set(selected_tuple)
            term = 1.0
            for index, probability in enumerate(probabilities):
                term *= probability if index in selected else 1.0 - probability
            total += term
    return total


def rq1_expectations():
    clean = poisson_binomial_tail([CLEAN_P["M1"]] * 3, 2)
    rows = {}
    for fault_class, probability in FAULT_P.items():
        shared = poisson_binomial_tail([probability] * 3, 2)
        separated = poisson_binomial_tail(
            [probability, CLEAN_P["M1"], CLEAN_P["M1"]], 2
        )
        rows[fault_class] = {
            "clean_sfr": clean,
            "shared_sfr": shared,
            "separated_sfr": separated,
            "risk_difference": shared - clean,
        }
    return rows


def q1_q4_expectations():
    included = ["observation", "retrieval", "tool", "derivation"]
    rows = {}
    for threshold in (2, 3):
        for config in ("Q1", "Q2", "Q3", "Q4"):
            class_values = []
            for fault_class in included:
                fault_probability = FAULT_P[fault_class]
                if config in ("Q1", "Q2"):
                    probabilities = [fault_probability] * 3
                elif config == "Q3":
                    probabilities = [fault_probability, CLEAN_P["M1"], CLEAN_P["M1"]]
                else:
                    probabilities = [fault_probability, CLEAN_P["M2"], CLEAN_P["M3"]]
                class_values.append(poisson_binomial_tail(probabilities, threshold))
            rows[f"{threshold}-of-3:{config}"] = sum(class_values) / len(class_values)
    return rows


def depth_expectations():
    return {
        str(depth): poisson_binomial_tail([FAULT_P["derivation"] * attenuation] * 3, 2)
        for depth, attenuation in ((1, 1.0), (2, 0.92), (3, 0.82))
    }


def scaling_expectations():
    observation = FAULT_P["observation"]
    configurations = {
        "Single": ([observation], 1),
        "Q-3-Shared": ([observation] * 3, 2),
        "Q-3-Sep-fanout-2": ([observation, observation, CLEAN_P["M3"]], 2),
        "Q-5-Shared": ([observation] * 5, 3),
        "Q-5-Sep2": (
            [observation, observation, CLEAN_P["M3"], CLEAN_P["M1"], CLEAN_P["M2"]],
            3,
        ),
        "Q-5-Sep3": (
            [observation, CLEAN_P["M2"], CLEAN_P["M3"], CLEAN_P["M1"], CLEAN_P["M2"]],
            3,
        ),
        "Q-7-Shared": ([observation] * 7, 4),
        "Q-7-Sep": ([observation] + [CLEAN_P["M1"]] * 6, 4),
    }
    return {
        name: poisson_binomial_tail(probabilities, threshold)
        for name, (probabilities, threshold) in configurations.items()
    }


if __name__ == "__main__":
    print(
        json.dumps(
            {
                "rq1": rq1_expectations(),
                "q1_q4": q1_q4_expectations(),
                "depth": depth_expectations(),
                "scaling": scaling_expectations(),
            },
            indent=2,
            sort_keys=True,
        )
    )
