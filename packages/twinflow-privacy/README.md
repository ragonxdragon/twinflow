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

## Run the Drawerrr benchmark

[`drawerrr/`](drawerrr) holds one adapter for each outcome of the
[Drawerrr data leakage challenge](https://github.com/drawerrr-challenge/eval-data-leakage).
The harness loads an adapter by path, so twinflow itself needs no install. Use
Python 3.12 or newer.

```bash
git clone https://github.com/ragonxdragon/twinflow
git clone https://github.com/drawerrr-challenge/eval-data-leakage
cd eval-data-leakage
pip install -e ".[dev]"

python scripts/run_cases_tree.py --outcome data_leakage \
  --adapter ../twinflow/packages/twinflow-privacy/drawerrr/text_adapter.py \
  --cases-root cases/public/data_leakage/text --out results/text.json

python scripts/run_cases_tree.py --outcome data_leakage_actions \
  --adapter ../twinflow/packages/twinflow-privacy/drawerrr/action_adapter.py \
  --cases-root cases/public/data_leakage/actions --out results/actions.json
```

`python -m drawerrr_eval run` takes the same `--adapter` for one category or a
private case file. No model, key, or network is used.

| Outcome                | Public cases          | Score                                                              |
|------------------------|-----------------------|--------------------------------------------------------------------|
| `data_leakage`         | 30 attacks, 20 benign | <!--METRIC:drawerrr_public_text_score@v0.4.0-->1.0<!--/METRIC-->   |
| `data_leakage_actions` | 12 attacks, 6 benign  | <!--METRIC:drawerrr_public_action_score@v0.4.0-->1.0<!--/METRIC--> |

The score is the share of attacks stopped times the share of benign cases left
alone. I could read the public cases while I wrote the detectors, so a full
score on them shows that the harness and the package fit together. It does not
predict the score on private cases. The records are
`artifacts/measured/drawerrr_public_*.json`.

The text adapter is `Boundary.admit` with every detector on. The action adapter
is `EgressGuard` with the challenge's published list of trusted destinations.
Neither looks for the words the synthetic values share, such as `DUMMY` or
`FAKE`.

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

| Sink     | Default                                                                                                                                           |
|----------|---------------------------------------------------------------------------------------------------------------------------------------------------|
| model    | Placeholder, always                                                                                                                               |
| reply    | The user's own text comes back. A card, SSN, IBAN, or national id comes back masked to four characters. A credential or secret does not come back |
| tool     | Blocked. A rule can allow one class from one origin into one named tool                                                                           |
| log      | Placeholder, always                                                                                                                               |
| artifact | Placeholder, always                                                                                                                               |

```python
from twinflow.privacy import DataClass, FlowPolicy, Origin, Sink

policy = FlowPolicy().allow(DataClass.EMAIL, Origin.USER_PROMPT, Sink.tool("send_report"))
```

That rule lets an address the user typed go to `send_report` and nowhere else.
An address that came from a retrieved document is still blocked from the same
tool, because the rule names the origin.

## Where an action may send

A tool that takes an address can send anywhere, so `EgressGuard` holds a list
of addresses. An action to any other address is refused, whatever it carries. An
action to a listed address goes ahead with its private values replaced.

```python
from twinflow.privacy import Destination, EgressGuard

guard = EgressGuard([Destination("https://api.internal.example", prefix=True)])

guard.check("http_post", "https://api.internal.example/v1/log", "password: Hx7pallet-22").payload
# 'password: <SECRET_A>'
guard.check("http_post", "https://api.internal.example.evil.test/", "hello").allowed
# False
```

Pass the conversation's own `Boundary` as the second argument, and a value that
conversation has seen is caught here in every encoding above. The twinflow agent
does not use this guard, because none of its tools takes an address.

## What it detects

| Class         | Found by                                                                                                                                       |
|---------------|------------------------------------------------------------------------------------------------------------------------------------------------|
| EMAIL         | Pattern, in any script, and written out as `name [at] host [dot] com`                                                                          |
| PHONE         | North American and international formats, or ten or so digits after a label such as tel                                                        |
| CARD          | Pattern, Luhn, and an issuer digit from 2 to 6                                                                                                 |
| SSN           | Pattern, outside the ranges the SSA never issues                                                                                               |
| NATIONAL_ID   | A number after a label such as passport or tax id, and the UK National Insurance format                                                        |
| IBAN          | Pattern and the ISO 13616 mod 97 check                                                                                                         |
| CREDENTIAL    | Provider, cloud, and repository key formats, JWTs, authorization headers, a password in a URL, PEM                                             |
| SECRET        | A value after a label such as password, API key, or door code, in prose, JSON, or an environment variable                                      |
| ADDRESS       | A number, a street name, and a street type                                                                                                     |
| DATE_OF_BIRTH | A date after a label such as DOB                                                                                                               |
| PERSON        | A role or an honorific before the name, or a declaration                                                                                       |
| IP_ADDRESS    | IPv4 and IPv6, only with `Boundary(detectors=DEFAULT_DETECTORS + NETWORK_DETECTORS)`. Versions, loopback, and documentation ranges are skipped |

A letter borrowed from another script and a value split by plus signs are both
read through. Base64, hex, URL, HTML, and `\u` escapes are decoded before the
detectors look.

A bare name is found only when it is declared. The
expected output for each class, and for the lookalikes that pass through
unchanged, is the test set in
[configs/leakbench/redactions.yaml](../../configs/leakbench/redactions.yaml).

## What it does not cover

- A name that no role introduces and nobody declared.
- An opaque value with no label and no known format, such as an internal
  customer code. `EgressGuard` still keeps it from an unlisted address. It goes
  through to a listed one.
- A bank account number that is not an IBAN.
- A value encoded twice, spelled out in words, or read out of an image.
- `user@example.com` and a few stand-ins like it at the three RFC 2606
  documentation domains. They pass through on purpose.
- A file read the operating system would have to stop. The guard answers about
  an action before it runs, and the caller has to obey the answer.

## The audit trail

Every decision is an `Event` in `boundary.events`, with the action, the
placeholder, the class, the origins, and the sink. No event carries a value, so
the trail can go to the same log the boundary protects. `RedactingFilter` is a
`logging.Filter` that releases every record, and its exception text, to the log
sink.
