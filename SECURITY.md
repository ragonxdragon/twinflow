---
title: Security policy
description: How to report a vulnerability privately, which versions get fixes, what the REST and MCP surfaces expose, and where the full threat model lives.
topic_type: concept
audience: contributors
---

# Security policy

This project simulates CVE handling and vulnerability triage as part of its
domain model. A project that models that work and carries no security policy of
its own has not taken the subject seriously, so this page states the real one.

## Reporting a vulnerability

Do not open a public issue for a security finding.

Use GitHub private vulnerability reporting. Open
<https://github.com/ragonxdragon/twinflow/security/advisories> and choose
"Report a vulnerability". That channel is private between you and the
maintainer. It opens a draft advisory, which the maintainer publishes when the
fix ships, and the published advisory is then the public record.

Private reporting is a per-repository setting. If the
button is missing, open a public issue containing only the sentence "I have a
security report" and no technical detail. The maintainer will open a private
channel from there.

Include in the report:

- The affected component and the commit or release tag you tested.
- The steps to reproduce, or a proof of concept.
- Your reading of the impact, and what an attacker gets.
- Whether you have told anyone else, and any disclosure date you have in mind.

Expect a first reply within 7 days. If a report is confirmed, the fix and the
advisory go out together, and you are credited by whatever name you ask for.

## Supported versions

| Version         | Status                                        |
| --------------- | --------------------------------------------- |
| `main`          | Supported. Fixes land here first.             |
| Latest `v*` tag | Supported. Fixes are back-ported from `main`. |
| Older `v*` tags | Not supported. Upgrade to the latest tag.     |

This is a portfolio and reference project, not a product with a support
contract. Nobody is on call for it. The policy above says what the maintainer
does, not what anyone is entitled to.

## Threat model

The full analysis is
[docs/design/threat-model.md](docs/design/threat-model.md). It walks each
trust boundary with STRIDE, names the control and the test behind it, and
lists what is still open. This section is the summary a reporter needs.

### What runs today

| Surface                                               | Where                                                       | Who can reach it at the garage tier                                                                                            |
| ----------------------------------------------------- | ----------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| REST API                                              | `packages/twinflow-api`                                     | Anything on the host: it is published on `127.0.0.1:8000`                                                                      |
| Dashboard and its one write path, `POST /api/command` | `packages/twinflow-dashboard`                               | Anything on the host: it is published on `127.0.0.1:8080`                                                                      |
| Agent tools and autonomy tiers                        | `packages/twinflow-agent`                                   | A local command line, `python -m twinflow.agent`                                                                               |
| MCP server, stdio transport                           | `packages/twinflow-agent/src/twinflow/agent/mcp.py`         | The process that starts `python -m twinflow.agent.mcp` and holds its standard input                                            |
| MCP server, HTTP transport                            | `packages/twinflow-agent/src/twinflow/agent/mcp_http.py`    | Any process on the host that holds the bearer token. It listens on `127.0.0.1` alone, and only when someone starts it          |
| Local model transport                                 | `packages/twinflow-agent/src/twinflow/agent/local_model.py` | Loopback only. Any other host is refused                                                                                       |
| MQTT broker                                           | `deploy/garage/mosquitto/`                                  | Clients holding a certificate from the internal CA                                                                             |
| Voice desk, an HTTP and WebSocket server              | `web/voice/server.mjs`                                      | Whoever reaches its port. `/twiml` and `/relay` refuse a request with no valid Twilio signature, and `/healthz` answers anyone |
| Shift desk, a static page                             | `web/agents/`                                               | Any visitor of the published site. It runs in the visitor's browser and has no server                                          |

The last two rows are not part of the garage tier. The voice desk holds a Twilio
auth token and a model key in its environment, and it sends a caller's words and
the results of its reads to the model endpoint it is configured with. The shift
desk sends a visitor's messages and the data its reads return to the AI provider
the visitor picks, on the visitor's own key.

Neither the REST API nor the dashboard authenticates a caller. At this tier the
loopback binding is the boundary, so publishing either port beyond loopback
publishes an unauthenticated interface. Two requests write anything:
`POST /api/command` records a dashboard command, and `POST /api/v1/config`
records a config proposal. The garage `api` service holds no autonomy session,
so it refuses every request to apply a change.

### What is planned

The MCP server is in the tree on both transports, and the table above
lists them. Its design is
[docs/design/ai-layer.md](docs/design/ai-layer.md#54-e2-the-mcp-server)
section 5.4. What is not built is the
analytics layer the design puts behind it: a DuckDB catalog over Delta tables,
a read-only SQL path, and a sandboxed evaluator for user-supplied expressions.
The rest of this section is the contract those pieces are built to, not a
description of running code.

The assumed attacker is an authenticated client that has gone rogue: a
compromised agent, a stolen API token, or a prompt-injected model calling tools
on its operator's behalf. The design assumes such a client sends the worst
input it can construct.

### What a client will reach

- The named MCP tools and REST routes, with their declared schemas.
- Read-only SQL against a fixed set of views. Queries run through a parameter
  binder against a connection opened read-only, with no DDL, no attach, no
  copy, and no filesystem functions.
- The Python evaluator, for scoring expressions over a result set. It runs with
  no imports, no builtins beyond a fixed arithmetic set, no network, no
  filesystem, a deadline, and a memory ceiling.
- Its own scenario data, scoped by the token it presented.

### What a client will not reach

- The host filesystem. Neither surface takes a path from the client, and the
  DuckDB connection has filesystem access disabled.
- The process environment, secrets, or the storage credentials behind the Delta
  tables.
- The write path. Ingest and simulation writes come from the kernel, never from
  a request handler.
- Another scenario's data, or another token's history.
- The device fleet. The MQTT and device-agent paths are not reachable from the
  MCP or REST surface, in either direction. This one holds today: no broker
  identity has write access to a device command topic.

### The sandbox boundary in one sentence

SQL and Python from a client are treated as data, parsed and bound rather than
concatenated, and evaluated inside an interpreter with the dangerous
capabilities removed rather than filtered by pattern matching.

A denylist of forbidden strings is not a boundary, because it fails open on
every construction nobody thought of. If a change here starts to read like a
list of banned words, the change is wrong.

## What the repository does to keep itself honest

- Secrets never live in the tree. `scripts/ci-local.sh --full` and
  `scripts/ci-local.sh --security` run `gitleaks` and `trufflehog` over the
  tree. Both steps print a skip line and pass when the tool is not installed,
  so a clean local run is evidence only when the tool was present.
- SQL is always parameterized. String-interpolated SQL is a review blocker,
  not a style preference.
- The nondeterminism gate keeps a request handler from reading a wall clock or
  opening a socket directly, which also removes a class of side channel and a
  class of test flake.
- The same two local modes run `pip-audit` and `cargo audit`, under the same
  skip-when-absent rule.

The hosted workflows in `.github/workflows/` cover part of that list. The
release workflow runs the license allowlist, writes a CycloneDX SBOM, runs
`pip-audit`, and attests build provenance, all at tag time. `codeql.yml` and
`scorecard.yml` run on a schedule and on pushes. No hosted workflow runs a
secret scan, and no pull request runs a dependency audit. Milestone C11 in
`ROADMAP.md` sequences the rest, and release gate `VAL-GATE-SEC-001` makes a
clean audit and an attached SBOM a condition of tagging.

## Known gaps

Tracked openly so nobody mistakes them for solved. Section 10 of the threat
model ranks the full list; these are the ones a reporter is most likely to hit.

- No authentication on the REST API or the dashboard. Loopback binding is the
  only control.
- The dashboard command path checks `Origin` against the request's own `Host`
  and keeps no host allowlist, so DNS rebinding passes it.
- The human approver on an autonomy grant is a value the caller supplies, not
  an authenticated identity.
- A recorded run's log hash detects an accidental edit, not a deliberate
  rewrite of the whole run directory.
- The broker ACL and the network segmentation are checked statically. No test
  watches a running broker refuse a publish.
- There is no rate limit on any surface, so a caller that reaches a port can
  exhaust CPU or memory.
- The threat model has no section for the voice desk or the shift desk.
- The Python evaluator, once built, has no formal proof of confinement. It is a
  restricted interpreter, not a virtual machine, and it is scoped to
  arithmetic over a result set for that reason.
