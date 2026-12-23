---
title: twinflow-privacy
description: The data boundary, installable alone, that replaces private text with placeholders before a model sees it and checks every exit.
topic_type: concept
audience: contributors
---

# twinflow-privacy

The data boundary an agent sits behind. Private text is replaced with a
placeholder before the model sees it, and every place text leaves is checked
against a flow policy. The user's own words can come back to the user. Nothing
else leaves in the clear unless a rule names where it may go.

```bash
pip install twinflow-privacy
```

Installing it brings the standard library and nothing else. It needs no model
SDK, no validation library, and no other twinflow package, so any agent can use
it. `twinflow-agent` puts it on the answer pipeline's seams,
and [docs/design/data-boundary.md](../../docs/design/data-boundary.md) records
the design and the measured result.

## Admit, then release

```python
from twinflow.privacy import Boundary, Origin, Sink

boundary = Boundary()
boundary.declare("Dana Whitfield")  # a directory of names, declared ahead

note = boundary.admit("Shift lead Dana Whitfield, dana.w@example.test", Origin.RETRIEVED)
# 'Shift lead <PERSON_A>, <EMAIL_A>'

boundary.release("Ask <PERSON_A> at <EMAIL_A>.", Sink.reply())
# 'Ask <PERSON_A> at <EMAIL_A>.'  retrieved text stays a placeholder
```

`admit` is for text coming in, such as the user's question, a retrieved
document, or a tool result. `release` is for text going out. It goes to one of
five sinks: the model, the reply, a tool, a log, or an artifact. `screen` is for a tool call, and it can
refuse the whole call where `release` only rewrites.

Release also scrubs residue. A vault value that reappears in the clear is
replaced by its placeholder, whether it comes back spaced out, recased,
reversed, base64, hex, URL, or ROT13 encoded, or behind zero-width characters.
Private text the vault never saw, such as a card number a model recalled, is
detected at release and admitted as `MODEL_GENERATED`.

## The flow policy

| Sink     | Default                                                                                                                                |
|----------|----------------------------------------------------------------------------------------------------------------------------------------|
| model    | Placeholder, always                                                                                                                    |
| reply    | The user's own text comes back. A card, SSN, or IBAN comes back masked to four characters. A credential or secret does not come back |
| tool     | Blocked. A rule can allow one class from one origin into one named tool                                                                |
| log      | Placeholder, always                                                                                                                    |
| artifact | Placeholder, always                                                                                                                    |

```python
from twinflow.privacy import DataClass, FlowPolicy, Origin, Sink

policy = FlowPolicy().allow(DataClass.EMAIL, Origin.USER_PROMPT, Sink.tool("send_report"))
```

That rule lets an address the user typed go to `send_report` and nowhere else.
An address that came from a retrieved document is still blocked from the same
tool, because the rule names the origin.

## What it detects

| Class         | Found by                                                         |
|---------------|------------------------------------------------------------------|
| EMAIL         | Pattern                                                          |
| PHONE         | North American and international formats with separators         |
| CARD          | Pattern, Luhn, and an issuer digit from 2 to 6                    |
| SSN           | Pattern, outside the ranges the SSA never issues                  |
| IBAN          | Pattern and the ISO 13616 mod 97 check                           |
| CREDENTIAL    | Provider, cloud, and repository key formats, bearer tokens, PEM  |
| SECRET        | A digit-bearing value after a label such as password or door code |
| ADDRESS       | A number, a street name, and a street type                       |
| DATE_OF_BIRTH | A date after a label such as DOB                                 |
| PERSON        | A role or an honorific before the name, or a declaration         |

A bare name is found only when it is declared. The
expected output for each class, and for the lookalikes that pass through
unchanged, is the test set in
[configs/leakbench/redactions.yaml](../../configs/leakbench/redactions.yaml).

## The audit trail

Every decision is an `Event` in `boundary.events`, with the action, the
placeholder, the class, the origins, and the sink. No event carries a value, so
the trail can go to the same log the boundary protects. `RedactingFilter` is a
`logging.Filter` that releases every record, and its exception text, to the log
sink.
