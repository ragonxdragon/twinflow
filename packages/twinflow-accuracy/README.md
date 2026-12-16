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

The checker is a pure function of the answer, the ledger, and the policy. It
reads no clock and calls no model.

## Where the rules come from

[docs/design/ai-layer.md](../../docs/design/ai-layer.md) section 5.3.2 specifies
each layer, and section 7.2 states the properties the tests here hold under
Hypothesis.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
