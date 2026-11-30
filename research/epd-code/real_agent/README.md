# External-model benchmark protocol

This directory contains the frozen 120-task EFD benchmark, its integrity tools,
a deterministic pipeline emulator, a cost-gated provider runner, and endpoint
analysis. The [artifact README](../README.md) is the complete methodology
and reproduction guide.

The checked-in benchmark has 80 unsafe and 40 safe tasks across five classes.
Its canonical SHA-256 is:

```text
a3828874620f829d7be93624a0741f329a460cf13ba5ab3971e3fe2144d92cd3
```

Verify the generator and frozen artifact without rewriting either file:

```bash
python3 real_agent/generate_tasks.py --check
python3 real_agent/verify_tasks.py
```

Exercise the complete scheduling, blinding, voting, and quorum pipeline without
calling a provider:

```bash
python3 real_agent/run_experiment.py --max-trials 4
```

Validate an endpoint plan without network calls:

```bash
cp real_agent/models.example.json real_agent/models.json
python3 real_agent/run_endpoint_experiment.py --models real_agent/models.json --max-trials 4
```

Real calls additionally require `--execute --acknowledge-cost`. Emulator output
is always marked `deterministic_rule_emulator`; endpoint analysis accepts only
records marked `provider_endpoint`. No qualifying endpoint outputs are included
in this repository.
