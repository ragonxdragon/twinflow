---
title: twinflow-accuracy
description: The agent accuracy stack, installable alone, with the grounding checker and the execution verification loop.
topic_type: concept
audience: contributors
---

# twinflow-accuracy

The parts of the agent accuracy stack that do not need an agent. A team that
already has one installs this and keeps its own.

```bash
pip install twinflow-accuracy
```

Installing it brings pydantic and nothing else. No model SDK, no agent
framework, and no other twinflow package. The ledger it checks answers against
is a protocol declared here, so any object with a `numerals()` method is a
ledger.

## The grounding checker

A sentence carrying a number that matches no logged result does not ship.

```python
from decimal import Decimal

from twinflow.accuracy import GroundingChecker, LedgerNumeral, StaticLedger

ledger = StaticLedger.of(
    [
        LedgerNumeral("r1", "throughput", Decimal("1234.56"), "1/hour"),
        LedgerNumeral("r2", "fill_rate", Decimal("0.97341"), None, "ratio"),
    ]
)
checker = GroundingChecker(ledger)

checker.check("Throughput was 1,234.6 per hour at 97.3% fill.").passed  # True
checker.check("Throughput was 1,260 per hour.").passed  # False
```

The checker extracts digits, decimals, thousands separators, percentages,
currency symbols and codes, ranges, scientific notation, and spelled-out
integers up to twenty. It normalizes each to a value and a unit, then matches it
against the ledger within a relative tolerance of 0.005 by default, which admits
honest rounding and refuses a fabricated third digit.

Names are not numbers. `WP-P2-07`, `v0.3.0`, and a URL are set aside and listed
in the verdict with the reason. A date is one timestamp token, never three
quantities. Four kinds of unmatched numeral may pass, each behind its own flag.
They are a numeral echoed from the question, a list index, a timestamp inside a
window a result covers, and an identifier a result carried. `GroundingPolicy.strict()`
turns all four off.

`GroundingPolicy(require_logged_names=True)` holds an id to the ledger too. An id
is a token that fuses letters with digits, such as `plt-0159` or `hour-4`. Each
one must be written in an identifier string a result carried, be the id of a
logged result, or be written in the question. Any other id is listed in
`GroundingVerdict.unlogged_names` and the answer is refused. The flag is off by
default, because a ledger has to carry identifiers before an id can pass.

`GroundingPolicy(echo_needs_a_result=True)` narrows the question echo. A numeral
the question wrote is admitted only in an answer that also states a number that
matched the ledger or an id a result carried. An id the question wrote and the
id of a result are neither. An answer whose every figure is copied from the
question rests on no result, and the check refuses the echo in it. The flag is
off by default and is not an allowance.

The checker is a pure function of the answer, the ledger, and the policy. It
reads no clock and calls no model.

## The verification loop

Every generated query runs before an answer ships. `RepairLoop` executes it,
classifies a failure as one of six classes, and hands the generator a repair
message carrying the error, the failing SQL, the schema snippet, and the metric
definition. It stops after two retries by default.

```python
from twinflow.accuracy import ResultPlausibilityBand, RepairLoop, retry_resolution_rate

loop = RepairLoop(bands={"fill_rate": ResultPlausibilityBand.from_domain(0, 1)})
outcome = loop.run(generate_query, sandbox, max_retries=2)
outcome.status  # verified, resolved_after_retry, special_cause, or exhausted

retry_resolution_rate(outcomes).rate  # resolved after retry over needed retry
```

A value outside its plausibility band drives a retry. If the generator returns
the same query and the value holds, the value is reported with a special-cause
note rather than discarded. The rate is None when nothing needed a retry,
because a rate over nothing is not a measurement.

An executor raises `QueryUnanswerable` when its source does not hold the value
at all. The loop stops there with no retry, and `outcome.unanswerable` is true.
The first attempt failed, so the outcome counts in the rate's denominator and
never in its numerator.

## Calibrated abstention

`AbstentionPolicy.calibrate` takes scored eval records in the shape published at
`schemas/agent/eval_result/v1.json` and sweeps a threshold over their combined
confidence. It selects the lowest threshold whose Wilson 95% lower bound on
conditional accuracy reaches the target, 0.98 by default, with at least 30
answered cases. When none does, the policy carries no threshold and abstains on
everything, because a threshold nobody earned is a guess.

```python
from twinflow.accuracy import AbstentionPolicy, ConfidenceSignals, min_support_for

min_support_for(0.98)  # 189 answered cases, all correct, before 0.98 is reachable
policy = AbstentionPolicy.calibrate(calibration_records, target=0.98, min_support=30)
policy.decide(ConfidenceSignals(agreement=0.8, rubric_score=0.9, grounding="pass"))
policy.to_document(suite_version="1.0.0", commit=sha)  # configs/abstention_policy.json
```

The records are mappings, not a class from the eval harness, so this package
still depends on pydantic alone.

## Where the rules come from

[docs/design/ai-layer.md](../../docs/design/ai-layer.md) section 5.3.2 specifies
each layer, and section 7.2 states the properties the tests here hold under
Hypothesis.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
