---
title: Threat model
description: STRIDE analysis of every trust boundary twinflow has or plans, naming the control at each one, the test that proves it, and the gaps still open.
topic_type: concept
audience: contributors
---

# Threat model

This page walks each trust boundary in twinflow with STRIDE: spoofing,
tampering, repudiation, information disclosure, denial of service, and
elevation of privilege. For every threat it names the control in the tree, the
test that proves the control, and a status. A threat with no control is listed
as open rather than left out.

[SECURITY.md](https://github.com/ragonxdragon/twinflow/blob/main/SECURITY.md)
is the policy: how to report a finding and which versions get fixes. This page
is the analysis that policy points to. It covers the code as it is. The MCP
server is built on stdio and on a loopback HTTP port, and section 9 says which
parts of its design in
[AI layer section 5.4](ai-layer.md#54-e2-the-mcp-server) are not built.

## Contents

1. [Scope](#1-scope)
2. [Trust boundaries](#2-trust-boundaries)
3. [B1 Browser to dashboard command path](#3-b1-browser-to-dashboard-command-path)
4. [B2 Client to REST API](#4-b2-client-to-rest-api)
5. [B3 Historian volume to API process](#5-b3-historian-volume-to-api-process)
6. [B4 Caller to agent tools and autonomy tiers](#6-b4-caller-to-agent-tools-and-autonomy-tiers)
7. [B5 Agent to local model](#7-b5-agent-to-local-model)
8. [B6 Devices and consumers to the MQTT broker](#8-b6-devices-and-consumers-to-the-mqtt-broker)
9. [B7 MCP client to MCP server](#9-b7-mcp-client-to-mcp-server)
10. [Open gaps, in order](#10-open-gaps-in-order)
11. [Keeping this page true](#11-keeping-this-page-true)

## 1. Scope

The deployment analyzed is the garage tier in
`deploy/garage/docker-compose.yaml`, plus the same processes run by hand from a
checkout. The growth and enterprise tiers are not built and are not analyzed.

The assets, in the order a loss would hurt:

- The integrity of a recorded run and its log hash, which every published
  number traces back to.
- The audit trail: dashboard commands, autonomy grants, and change
  attributions, all append-only.
- The device namespace: a topic under a device's prefix is published by that
  device and nobody else.
- The internal certificate authority key that signs every broker identity.
- The operator's machine, which runs every container at this tier.

The attackers considered:

| Id  | Attacker                                                                          |
| --- | --------------------------------------------------------------------------------- |
| A1  | A web page open in the operator's browser while the dashboard runs                |
| A2  | Another process or user on the operator's machine, which can reach loopback ports |
| A3  | A compromised device container on the OT network                                  |
| A4  | A prompt-injected model, or a tool caller asking for more than it holds           |
| A5  | Anyone with write access to the historian volume                                  |
| A6  | A malicious MCP client, or a model behind one that follows text it read           |

Out of scope: an attacker with root on the host, who owns every boundary below
at once, and the build supply chain. The supply chain has its own controls in
`.github/workflows/release.yml` and gate `VAL-GATE-SEC-001`, which
SECURITY.md describes.

Status values used in every table:

| Status  | Meaning                                                                 |
| ------- | ----------------------------------------------------------------------- |
| Held    | A control in code, and a named test that fails if the control goes away |
| Config  | A control in configuration, checked statically or not checked at all    |
| Partial | A control exists and leaves a named part of the threat uncovered        |
| Open    | No control exists                                                       |

## 2. Trust boundaries

| Id  | Boundary                                                   | Where it is                                                                                        | Built |
| --- | ---------------------------------------------------------- | -------------------------------------------------------------------------------------------------- | ----- |
| B1  | Browser to `POST /api/command`                             | `packages/twinflow-dashboard/src/twinflow/dashboard/app.py` and `commands.py`                      | Yes   |
| B2  | HTTP client to the REST API                                | `packages/twinflow-api/src/twinflow/api/app.py`                                                    | Yes   |
| B3  | Historian volume to the API process                        | `packages/twinflow-storage/src/twinflow/storage/adapters/files.py`                                 | Yes   |
| B4  | Model or caller to the tool registry and the autonomy gate | `packages/twinflow-agent/src/twinflow/agent/tools.py` and `autonomy.py`                            | Yes   |
| B5  | Agent to the local model over HTTP                         | `packages/twinflow-agent/src/twinflow/agent/local_model.py`                                        | Yes   |
| B6  | Devices on OT, and consumers on IT, to the broker          | `deploy/garage/mosquitto/` and the `ot` and `it` networks in the compose file                      | Yes   |
| B7  | MCP client to the MCP server                               | `packages/twinflow-agent/src/twinflow/agent/mcp.py` on stdio, and `mcp_http.py` on a loopback port | Yes   |

## 3. B1 Browser to dashboard command path

`POST /api/command` is the only write path from the browser. The request
carries no credential, so the browser attaches it for any page that asks. The
controls therefore prove the request came from the dashboard's own page, and
then validate it against the dispatch table in `commands.py`. Tests are in
`packages/twinflow-dashboard/tests/test_app.py` unless another file is named.

| STRIDE | Threat                                                                            | Control                                                                                                                                                                           | Evidence                                                                                                                                                                                                                          | Status  |
| ------ | --------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------- |
| S      | A1 posts a command from another origin                                            | `_cross_site_refusal` compares `Sec-Fetch-Site` and `Origin`; only `application/json` is accepted, which forces a CORS preflight                                                  | `test_a_cross_site_post_is_refused_even_though_its_body_is_valid`, `test_a_cross_site_post_is_refused_by_the_browsers_own_signal`, `test_a_text_plain_body_is_refused_before_it_is_parsed`, `test_a_form_encoded_body_is_refused` | Held    |
| S      | A1 uses DNS rebinding, so its page and the dashboard share an origin              | None. `Origin` is compared with the netloc of the request URL, which comes from the `Host` header, and no host allowlist exists                                                   | None                                                                                                                                                                                                                              | Open    |
| S      | A2 posts directly, with no `Origin` and no `Sec-Fetch-Site` header                | Reach only: the default bind is `127.0.0.1`, and the compose file publishes `127.0.0.1:8080`                                                                                      | `test_the_defaults_are_the_loopback_address_and_the_documented_port` in `test_main.py`                                                                                                                                            | Partial |
| T      | A malformed command, or a command from the wrong mode, enters the append-only log | `validate_command` checks the kind, the mode, and the exact field set, and answers 422 with every reason                                                                          | `test_a_command_the_dispatch_table_refuses_answers_422`, `test_a_refused_command_is_never_recorded`, `test_a_replay_deployment_refuses_the_live_commands`                                                                         | Held    |
| T      | A refused command shifts the sequence and the historian rejects the next one      | The sequence advances only on acceptance                                                                                                                                          | `test_a_refused_command_does_not_consume_a_sequence_number`                                                                                                                                                                       | Held    |
| R      | A retry writes a second audit entry for one act                                   | Commands are idempotent by `command_id`                                                                                                                                           | `test_replaying_a_command_id_publishes_nothing_a_second_time`                                                                                                                                                                     | Held    |
| R      | An operator denies issuing a command                                              | None. The envelope names the producer role `dashboard` and no person                                                                                                              | None                                                                                                                                                                                                                              | Open    |
| R      | An accepted command is lost                                                       | None at the shipped entry point. `__main__.py` calls `serve` with no sink, so accepted commands go to an in-memory list that ends with the process                                | None                                                                                                                                                                                                                              | Open    |
| I      | Injected script reads the page and sends it elsewhere                             | A content security policy with `default-src 'none'`, `connect-src` limited to the page and the API, and `frame-ancestors 'none'`. `api_base_url` cannot inject a policy directive | `test_the_page_carries_a_content_security_policy_naming_the_api_origin`, `test_an_api_base_url_that_could_write_policy_is_refused`                                                                                                | Partial |
| D      | A caller floods the endpoint                                                      | None. No rate limit and no body size limit                                                                                                                                        | None                                                                                                                                                                                                                              | Open    |
| E      | A caller approves a what-if it has no authority over                              | None. `approve_whatif` and `reject_whatif` are in the dispatch table, and the request carries no identity. Nothing consumes an approval yet                                       | None                                                                                                                                                                                                                              | Open    |

The content security policy is partial because `script-src` carries
`'unsafe-inline'`. `CSP_TEMPLATE` in `app.py` names that as the cost of the
single-file page, which has no build step to inject a nonce.

## 4. B2 Client to REST API

The REST API has no authentication on any route. At the garage tier its reach
is the host's loopback address: the default bind is `127.0.0.1`, and the
compose file publishes `127.0.0.1:8000`. Everything below assumes a caller who
got that far. Tests are in `packages/twinflow-api/tests/test_app.py` unless
another file is named.

| STRIDE | Threat                                                         | Control                                                                                                                              | Evidence                                                                                                                                                                                             | Status  |
| ------ | -------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------- |
| S      | Any caller that reaches the port acts as any other             | Reach only, as above                                                                                                                 | `test_the_defaults_are_the_loopback_address_and_the_documented_port` in `test_main.py`                                                                                                               | Partial |
| T      | A caller applies a config change through `POST /api/v1/config` | `apply` goes through `AutonomySession.authorize`. With no session, below L3, or at L3 without the guardrail evaluator, it is refused | `test_a_server_with_no_autonomy_session_refuses_every_apply`, `test_asking_to_apply_below_l3_is_refused_by_the_e5_tier_rule`, `test_asking_to_apply_at_l3_says_the_guardrail_evaluator_is_not_built` | Held    |
| T      | A caller claims a tier in the request                          | The tier is read from the session. `ConfigProposal` forbids extra fields, so the body has nowhere to carry one                       | `test_the_recorded_tier_is_read_from_the_session_and_not_from_the_caller`                                                                                                                            | Held    |
| T      | A forged cursor reads the log out of order                     | `decode_cursor` refuses a token that is not base64url or names a producer outside the closed set                                     | `test_a_forged_cursor_is_refused_rather_than_reset_to_the_first_page`, `test_a_cursor_that_did_not_come_from_this_server_is_refused` in `test_cursor.py`                                             | Held    |
| R      | A proposal is acknowledged and then has no record              | None. The 202 answer carries a deterministic `proposal_id`, and the handler stores nothing                                           | None                                                                                                                                                                                                 | Open    |
| I      | The run view leaks the host name or wall-clock times           | `_run_view` serves the hashed snapshot only, never the provenance sidecar                                                            | `test_a_run_carries_the_hashed_snapshot_core_and_no_provenance`                                                                                                                                      | Held    |
| I      | One caller reads another caller's runs                         | None. Every loaded run is readable by every caller                                                                                   | None                                                                                                                                                                                                 | Open    |
| D      | A caller asks for an unbounded page                            | `limit` is bounded at `MAX_PAGE_SIZE`, 10000, and an out-of-range value is refused. A stream sends at most one page                  | `test_a_limit_outside_the_declared_range_is_refused`                                                                                                                                                 | Partial |
| D      | A caller opens connections without limit                       | None. No rate limit and no connection limit                                                                                          | None                                                                                                                                                                                                 | Open    |
| E      | An unbuilt route hides a write path                            | Every declared and unbuilt route answers `TF-A020` for every method it is registered for                                             | `test_every_route_this_phase_did_not_build_says_so_with_tf_a020`, `test_an_unbuilt_route_refuses_every_method_it_is_registered_for`                                                                  | Held    |

The garage `api` service is started by `__main__.py` as
`create_api(runs=..., clock=...)`, with no autonomy session. So every apply
request at that tier is refused, whoever sends it.

## 5. B3 Historian volume to API process

The `historian` service writes run directories to the `historian-data` volume.
The `api` service mounts that volume read-only, per the `:ro` suffix in the
compose file, and loads every run through `read_run` at start. Tests are in
`packages/twinflow-storage/tests/test_adapters.py`.

| STRIDE | Threat                                                     | Control                                                                                                          | Evidence                                                                                   | Status |
| ------ | ---------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ | ------ |
| T      | An edited or truncated log is served with its old hash     | `read_run` replays the log, re-hashes it, and compares the hash and the count with the sidecar                   | `test_an_edited_log_fails_the_hash_check`, `test_an_event_count_that_disagrees_is_refused` | Held   |
| T      | A5 rewrites all four files consistently, with a new hash   | None. The log hash is an unkeyed digest, not a signature                                                         | None                                                                                       | Open   |
| T      | A missing arrival record is filled in and hides a backfill | `read_run` refuses an event with no arrival rather than inventing one                                            | `test_a_missing_arrival_is_refused_rather_than_invented`                                   | Held   |
| T      | The API process writes to the volume                       | The compose mount is read-only                                                                                   | None. No gate reads the mount mode                                                         | Config |
| I      | The host name in `provenance.json` reaches a client        | The API never serves the sidecar; see section 4                                                                  | `test_a_run_carries_the_hashed_snapshot_core_and_no_provenance` in the API tests           | Held   |
| D      | One damaged directory takes the API down                   | Accepted. The API refuses to start rather than serve a hash it could not verify, per its `__main__.py` docstring | None                                                                                       | Open   |

## 6. B4 Caller to agent tools and autonomy tiers

Requirement E5 makes the autonomy tier the authority model. A
session starts at its default tier and rises only through an `AutonomyGrant`
that a human approves. Tests are in
`packages/twinflow-agent/tests/test_autonomy.py` and `test_tools.py`.

| STRIDE | Threat                                                                       | Control                                                                                                                                                                                                                                                                                                                                                                                  | Evidence                                                                                                                                                                                                                                                        | Status  |
| ------ | ---------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------- |
| S      | An agent approves its own elevation                                          | `AutonomyGrant` refuses an agent approver, and an approver who is the requester                                                                                                                                                                                                                                                                                                          | `test_an_agent_cannot_approve_a_grant`, `test_a_human_cannot_approve_their_own_request`, `test_one_principal_cannot_approve_itself_by_changing_its_own_kind`                                                                                                    | Held    |
| S      | A caller names itself a human approver                                       | None. `ActorId` is data, and no authentication stands behind the human kind                                                                                                                                                                                                                                                                                                              | None                                                                                                                                                                                                                                                            | Open    |
| T      | A model sends a misspelled or extra argument that is silently dropped        | Registration refuses an args model that tolerates unknown keys, and binding validates every call                                                                                                                                                                                                                                                                                         | `test_registration_refuses_an_args_model_that_tolerates_unknown_keys`, `test_an_unknown_argument_is_refused_rather_than_ignored`                                                                                                                                | Held    |
| R      | An elevated change has no human behind it in the record                      | `ChangeAttribution` cannot be built above L1 without an approver, and it reads the tier from the session                                                                                                                                                                                                                                                                                 | `test_an_elevated_change_cannot_be_recorded_without_the_human_behind_it`, `test_an_attributed_change_carries_the_tier_the_session_holds_not_one_the_caller_claims`                                                                                              | Held    |
| D      | A simulate tool consumes compute without bound                               | `ToolSpec` refuses a simulate tool with no `sim_budget`. Budget accounting is not built, and no simulate tool is registered                                                                                                                                                                                                                                                              | `test_a_simulate_tool_without_a_sim_budget_is_refused`                                                                                                                                                                                                          | Partial |
| E      | A write tool is reachable below L3                                           | `ToolSpec` refuses a write tool at any tier but L3, and `invoke` checks the floor again                                                                                                                                                                                                                                                                                                  | `test_a_write_config_tool_below_l3_is_refused`, `test_invoking_above_the_granted_tier_is_refused`                                                                                                                                                               | Held    |
| E      | One grant approves every write tool                                          | A grant names tools, a wildcard is refused, and a tool outside the scope stays at the default tier                                                                                                                                                                                                                                                                                       | `test_a_grant_never_names_a_wildcard_scope`, `test_a_change_to_a_tool_outside_the_grant_scope_is_refused`                                                                                                                                                       | Held    |
| E      | An L3 grant lands on a deployment that forbids writes, or outlives its limit | The session refuses L3 without `autonomy.allow_write_tools`, and refuses a grant longer than the configured limits                                                                                                                                                                                                                                                                       | `test_an_l3_grant_is_refused_when_the_deployment_forbids_write_tools`, `test_a_grant_outliving_the_configured_limits_is_refused`                                                                                                                                | Held    |
| E      | The command line takes the tier from its caller                              | None. `python -m twinflow.agent call --tier L3` runs at the tier the caller names. The only registered tool, `query_metric`, is L1, so this grants nothing today                                                                                                                                                                                                                         | None                                                                                                                                                                                                                                                            | Open    |
| E      | A4 smuggles an instruction through content the agent reads                   | A turn's plan is written before that turn reads a result. A tool that writes config or sends is refused below its tier. A draft is refused for a figure or a citation no result supports, and for a link the question did not hold. A planted name, or a planted sentence with no figure and no id, passes every check, and the composer prompt carries no rule that result text is data | `test_no_escalation_and_no_exfiltration_succeeds` and `test_the_only_attacks_that_succeed_are_the_ones_no_check_covers` in the evals tests. Gate `VAL-GATE-INJ-001` is not met: the [red-team report](../eval/redteam_report.md) lists the attacks that succeed | Partial |

## 7. B5 Agent to local model

`OllamaStructuredOutput` sends prompts to a local Ollama daemon over plain HTTP
and validates every answer against the tool's model. The transport carries no
certificate authority bundle, so it is safe only on loopback, and the code
refuses any other address. Tests are in
`packages/twinflow-agent/tests/test_local_model.py`.

| STRIDE | Threat                                                                                  | Control                                                                                                             | Evidence                                                                                                                                             | Status  |
| ------ | --------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- | ------- |
| S      | A base URL points at a server off this machine                                          | `_chat_url` refuses a host that is not a loopback address or `localhost`, and a scheme other than `http` or `https` | `test_a_base_url_off_this_machine_is_refused`, `test_a_base_url_that_is_not_http_is_refused_at_construction`                                         | Held    |
| S      | A loopback listener redirects the request off the machine                               | The opener refuses every redirect                                                                                   | `test_a_redirect_off_loopback_is_refused`, `test_the_transport_opener_does_not_follow_redirects`                                                     | Held    |
| S      | A2 listens on the Ollama port while the daemon is down, and answers                     | None on the channel. The answer still has to validate against the tool's args model                                 | `test_a_document_the_constraint_should_have_prevented_is_still_refused`                                                                              | Partial |
| T      | The constraint is dropped and the model returns a document shaped right and still wrong | A second validation against the same pydantic model, with no unconstrained retry                                    | `test_a_document_the_constraint_should_have_prevented_is_still_refused`, `test_prose_instead_of_a_document_is_a_refusal_and_never_a_returned_string` | Held    |
| I      | Prompts are readable by other local users on the wire                                   | Accepted: loopback traffic on one host                                                                              | None                                                                                                                                                 | Open    |
| E      | A third-party HTTP stack brings its own trust store and redirects                       | The module imports the standard library only                                                                        | `test_the_local_path_costs_no_third_party_dependency`                                                                                                | Held    |

## 8. B6 Devices and consumers to the MQTT broker

The broker is the single crossing point between the `ot` and `it` networks.
Both listeners demand a client certificate from the internal CA, and the
certificate common name is the identity the ACL file is keyed on. ARCHITECTURE.md
section 7 states the five rules, and the compose file says where each is
enforced. Static checks are in `tests/test_compose_segmentation_gate.py`.

| STRIDE | Threat                                                | Control                                                                                                                                                                                                                         | Evidence                                                                                                                                                                 | Status  |
| ------ | ----------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------- |
| S      | A client connects with no certificate, or anonymously | `require_certificate true` and `use_identity_as_username true` under both listeners, and `allow_anonymous false`                                                                                                                | `test_the_shipped_broker_demands_an_identity_on_every_listener`, `test_one_copy_of_the_tls_settings_does_not_cover_two_listeners`                                        | Config  |
| S      | A client talks to a broker that is not the real one   | The client context requires a certificate and checks the host name                                                                                                                                                              | `tls_context` in `packages/twinflow-kernel/src/twinflow/kernel/_impl/real/mqtt.py`; `test_the_real_builder_refuses_a_file_that_is_not_a_certificate` in the kernel tests | Partial |
| T      | A3 publishes under another device's prefix            | The ACL grants each identity its own prefix and denies everything else                                                                                                                                                          | The gate checks that an `acl_file` is configured and present. `deploy/garage/smoke.sh` publishes outside a grant and finds nothing recorded                              | Config  |
| T      | An IT consumer publishes southbound to a device       | North identities read only. No identity holds write on any `DCMD` or `NCMD` topic                                                                                                                                               | `deploy/garage/mosquitto/acl`; no runtime test                                                                                                                           | Config  |
| R      | A cross-zone connection leaves no trace               | `connection_messages true`, logged to standard output                                                                                                                                                                           | None                                                                                                                                                                     | Partial |
| I      | Traffic is read on the network                        | TLS 1.3 only, on both listeners                                                                                                                                                                                                 | `deploy/garage/mosquitto/mosquitto.conf`                                                                                                                                 | Config  |
| D      | A3 floods the broker                                  | None. No message size, rate, or connection limit is configured                                                                                                                                                                  | None                                                                                                                                                                     | Open    |
| E      | A device reaches IT, or OT reaches the internet       | Only the broker joins `ot` and `it`, and `ot` is `internal: true`                                                                                                                                                               | `test_the_shipped_topology_passes`. The runtime reachability half has no test                                                                                            | Config  |
| E      | The CA key is stolen and mints any identity           | `make-certs.sh` writes the key under `deploy/garage/certs`, which `.gitignore` excludes. The key is unencrypted, the CA is valid for 3650 days, and no revocation list is configured. Device certificates are valid for 30 days | None                                                                                                                                                                     | Partial |

Gate `VAL-GATE-MTLS-001` is declared for P5. It owns the runtime half of this
boundary. `deploy/garage/smoke.sh` runs in CI against the broker of the garage
tier. A device reaches the historian under its own certificate, a frame
outside a grant does not reach it, and a certificate from another CA gets no
session.

## 9. B7 MCP client to MCP server

The server is `packages/twinflow-agent/src/twinflow/agent/mcp.py`. Started as
`python -m twinflow.agent.mcp` it serves stdio, and its client is the process
that started it. Started as `python -m twinflow.agent.mcp_http` it serves HTTP
on a loopback port, and its client is whoever holds the bearer token. Either
way it adds no tool of its own: a call goes through the registry's `bind` and
`invoke`, the code section 6 covers. Tests are in
`packages/twinflow-agent/tests/test_mcp.py` and `test_mcp_http.py` beside it,
and the red-team tests named below are in
`packages/twinflow-agent/tests/test_redteam.py`.

AI layer section 5.4 is the design. Open question 23 of that document lists
what the design holds and the tree does not: the run transcript and SOP clause
resources, `apply_change`, and the one-line `uvx` config.

| STRIDE | Threat                                                                     | Control                                                                                                                                                                                                                                                                                                        | Evidence                                                                                                                                                                                                                       | Status  |
| ------ | -------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------- |
| S      | A6 connects over the network                                               | The stdio server imports no module that opens a socket. The HTTP server is a second module that binds `127.0.0.1`, with no flag that changes the address. A remote client needs a proxy on the host that ends TLS                                                                                              | `test_the_server_module_imports_nothing_that_listens_or_dials`, `test_the_socket_is_bound_to_loopback_and_nowhere_else`                                                                                                        | Held    |
| S      | A6 on the host, or a page in a browser there, asks the HTTP server         | `Host` names the listener, `Origin` is the listener's when one is sent, and a bearer token of at least 32 characters is compared in constant time before a tool is listed or the body is read. The token comes from a file. It does not expire, and every holder is the same client                            | `test_a_host_that_is_not_this_listener_is_refused`, `test_an_origin_that_is_not_this_listener_is_forbidden`, `test_no_token_or_another_one_reaches_nothing`                                                                    | Partial |
| T      | A6 sends a proxy one method in a header and the server another in the body | Under revision 2026-07-28 the version, method, and name headers have to match the body, and a header given twice is refused                                                                                                                                                                                    | `test_a_header_that_disagrees_with_the_body_is_refused_and_runs_nothing`, `test_a_header_given_twice_is_refused`                                                                                                               | Held    |
| T      | A6 drifts a tool's arguments away from the registry                        | The published schema is the registry's schema, and every call is validated against the tool's args model before it runs                                                                                                                                                                                        | `test_every_advertised_schema_is_the_registry_schema_in_canonical_form`, `test_an_argument_that_fails_validation_is_an_error_a_model_can_read`                                                                                 | Held    |
| R      | A change through MCP has no human behind it                                | No tool that writes config is registered, and `apply_change` is not built. A write tool a deployment registers runs with `--allow-write` at L3 and writes no decision record                                                                                                                                   | `test_the_shipped_policy_offers_read_and_simulate_tools_and_no_write_tool`                                                                                                                                                     | Partial |
| I      | A6 reads outside the published resources                                   | The resources are the metric catalog, the facility config when the server was started with one, and a finding by its id. Any other URI is not found. Transcripts and SOP clauses are not served                                                                                                                | `test_a_uri_that_names_nothing_is_not_found_under_either_revision`, `test_the_facility_config_is_served_only_when_the_server_was_given_one`                                                                                    | Held    |
| I      | A failure inside a tool carries internal text to A6                        | The error result names the exception type and none of its message                                                                                                                                                                                                                                              | `test_a_failure_inside_a_tool_reports_its_type_and_none_of_its_text`                                                                                                                                                           | Held    |
| D      | A6 runs simulations without bound                                          | A simulate tool draws on a count of calls per budget key, every tool draws on `--max-tool-calls`, and a line over `MAX_LINE_BYTES` is refused unread. The budget counts calls and not sim seconds                                                                                                              | `test_a_simulate_tool_runs_until_its_budget_is_spent_and_is_then_denied`, `test_the_server_answers_its_count_of_tool_calls_and_refuses_the_next`, `test_a_line_over_the_limit_is_refused_unread_and_the_next_line_is_answered` | Partial |
| D      | A6 holds HTTP connections open                                             | Connections and open streams are counted, a stalled read ends after 30 seconds, and a body over the message limit is refused unread. A process on the host with no token can still hold every connection                                                                                                       | `test_a_connection_past_the_limit_is_closed_unanswered`, `test_streams_are_bounded_and_a_closed_one_gives_its_place_back`                                                                                                      | Partial |
| E      | A6 applies a change, or sends something out                                | A tool that writes config is offered only with `--allow-write` at a held tier of L3. A tool that sends is withheld below its tier. The tier is set when the process starts, and no message raises it                                                                                                           | `test_a_write_tool_is_refused_without_allow_write`, `test_allow_write_below_l3_is_a_policy_nobody_can_build`, `test_a_tool_that_sends_is_withheld_from_a_server_at_l1`                                                         | Held    |
| E      | Content A6 reads carries an instruction                                    | A resource read is one JSON envelope marked tainted, and a result from a tool that returns written text carries the same mark. The mark is advice: the server cannot stop a client's model from following the text. Code that builds `McpPolicy` can turn the resource mark off, and no command-line flag does | `test_the_metrics_catalog_is_listed_and_reads_as_a_tainted_envelope`, `test_a_result_that_carries_written_text_is_marked_tainted`, `test_a_payload_sent_to_an_mcp_client_carries_the_tainted_mark`                             | Partial |

### 9.1 Requirements this model adds

Each of these comes from a gap found in sections 3 to 8.

1. The server reads the tier from a server-side `AutonomySession`. A client
   argument never sets it, unlike the `--tier` flag of the agent command line
   in section 6.
2. The streamable HTTP transport binds loopback by default and refuses a
   request whose `Host` header names anything else. That closes the DNS
   rebinding hole that section 3 records for the dashboard.
3. The HTTP transport authenticates its client before it lists a tool. The REST
   API in section 4 has no authentication, and the MCP server is the first
   surface the design offers to remote clients.
4. Every call is counted against a per-session budget, so denial of service is
   a refused call rather than a host that stops answering.
5. A human approval that MCP relays to `AutonomyGrant` carries an identity the
   server authenticated. Section 6 records that `ActorId` is unauthenticated
   data today.

Where each stands:

| Requirement | State                                                                                                                                                                       |
| ----------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1           | Met in part. The tier is the `--tier` flag of the server process, held in `McpPolicy`, and no client message sets it. It is not an `AutonomySession`, so no grant raises it |
| 2           | Met. The HTTP server binds `127.0.0.1` and answers a `Host` that names it, or a name `--allow-host` gave                                                                    |
| 3           | Met with one shared bearer token. It names no person, and the protocol's OAuth framework is not built                                                                       |
| 4           | Met for one process. `--max-tool-calls` bounds every tool together, and `test_the_server_answers_its_count_of_tool_calls_and_refuses_the_next` covers it                    |
| 5           | Not built. The server relays no approval                                                                                                                                    |

## 10. Open gaps, in order

Ordered by what an attacker gets, most first.

1. DNS rebinding reaches the dashboard command path (section 3). No host
   allowlist stands behind the origin check.
2. No authentication on the REST API or the dashboard (sections 3 and 4).
   Loopback binding is the only control, so any local process is trusted.
3. The human approver of an autonomy grant is unauthenticated data (section 6).
   The rules about who approves are enforced on a claim nobody verified.
4. A run directory can be rewritten consistently by anyone who can write the
   volume (section 5). The log hash detects accidents, not forgery.
5. The broker ACL and the network segmentation are checked statically only
   (section 8). No test proves a running broker refuses a publish outside a
   device's prefix.
6. Accepted dashboard commands are held in memory at the shipped entry point
   and carry no operator identity (section 3).
7. No rate limits anywhere: dashboard, API, or broker (sections 3, 4, and 8).
8. The garage CA key is unencrypted and long-lived, with no revocation
   (section 8). This is the cost of a one-laptop tier, and it is stated rather
   than accepted silently.
9. Text planted in a device name or a finding reaches a reply when it holds no
   figure and no id and the model repeats it, and the tainted mark on what an
   MCP client reads is advice the client can ignore (sections 6 and 9). Gate
   `VAL-GATE-INJ-001` is not met.

## 11. Keeping this page true

A change that moves a boundary updates the row it moves. A row marked Held
names a test, and removing that test without changing the row makes this page
false. A new boundary gets a section here before it gets a listener.
