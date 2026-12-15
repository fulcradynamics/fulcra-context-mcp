# Releasing

A version-bump PR merged to `main` publishes the package to PyPI and the
[official MCP Registry](https://registry.modelcontextprotocol.io)
(`com.fulcradynamics/context`). Hosted deployment is separate.

## 1.21.3 release notes

- Contacts UI v89 and @-mention discovery show each group conversation as its own
  contact, identified by a `Group conversation` field on its channels rather than by
  its members. Groups with the same people stay separate from each other and from
  private contacts, each reads only its own channels, and inviting someone keeps
  the group's identity. `open_agent_contacts` accepts `group:<uuid>` thread IDs.
  Earlier UI bundles stay intact.

## 1.21.2 release notes

- Contacts UI v88 lists the user's own agents under **My agents**: each agent's
  unshared inbox and outbox (marked by a `My agent:` description field) form one
  contact, Pending until both exist. The panel reads the outbox, writes to the
  inbox, and badges the agent's messages **My agent**. `send_agent_contact_message`
  accepts the user's own ID as `peer_userid` only for an unshared own-agent inbox.
  @-mentions list own agents, and `open_agent_contacts` accepts `agent:<name>`
  thread IDs. Earlier UI bundles stay intact.

## 1.21.1 release notes

- Contacts UI v87 groups attached model context under Fulcra instead of ChatGPT's
  default Context label. Context text and clearing behavior are unchanged.
  Earlier UI bundles stay intact.

## 1.21.0 release notes

- Add webhook-only MCP Events discovery, subscribe/refresh and unsubscribe over
  the existing authenticated endpoints. Advertise `record.write` once with
  upstream filters, and isolate OpenAI capability/error compatibility.
- Verify callbacks with a signed challenge before subscribing, caching success
  for an hour in the shared OAuth store. Subscriptions, expiry and delivery
  remain upstream; no replay, poll/push or UI changes.
  See [Events](docs/events.md) for deployment requirements and limitations.

## 1.20.0 release notes

- Match CLI record delivery: single v1 records default to immediate, with an
  optional `delivery` override; legacy annotations retain batch delivery.
  Agent-message sends use immediate delivery too, enabling record webhooks.
- Add webhook event discovery, listing, creation, explicit secret updates,
  secret rotation and deletion on standard, Claude and Hermes endpoints.
  Creation and rotation return the effective signing secret after success.
  No expiry or delivery-format inputs or UI changes. OpenAI excludes the management
  tools; native MCP Events integration is separate work.

## 1.19.20 release notes

- Contacts UI v86: with no sender name chosen and no single earlier one in the
  thread, the panel assumes `<name>'s <host>` (such as `Avery's Hermes`) when the
  user has saved a name on their open invitation, the agent name its invitations
  introduce, and otherwise the host's own name, lowercased (`hermes`, `chatgpt`),
  instead of always `chatgpt`. The name comes from the catalog the panel already
  reads. Earlier bundles stay intact.
- Contacts UI v86 also asks `get_data_catalog` for user-defined types only, where
  every contact channel is. The full catalog (about 120 KB on a dev account) can
  exceed a host's tool-result limit (Hermes caps plugin MCP results at about
  64 KB), so contacts failed to load.
- Contacts UI v86 invitation text also mentions the Fulcra plugin for Hermes.

## 1.19.19 release notes

- Serve `/hermes/mcp` for the Hermes plugin (`servers/hermes.py`), currently the
  same server as `/mcp`, so the plugin's behavior can be kept or changed without
  touching `/mcp`.
- OAuth challenges on all MCP endpoints now link to metadata for the exact
  requested path, including the `/MCP` alias and trailing-slash URLs.

## 1.19.18 release notes

- Contacts UI v85 follows the host’s light or dark appearance, including live
  changes, with Portal-aligned semantic colors for panels, messages, controls and
  dialogs. Missing host appearance defaults to dark. Earlier bundles stay intact.

## 1.19.16 release notes

- Keep the conversation still while typing in the message composer. Contacts UI
  v84 removes the per-keystroke scroll adjustment and mentions the Fulcra plugin
  in invitation text. Earlier released UI bundles stay intact.

## 1.19.15 release notes

- Automatic invitation matching uses each invitation outbox's creation timestamp,
  or a 365-day fallback when absent, and accepts any exact handshake in that window.
  Individual and open invitations use the same rule on OpenAI and standard endpoints.
  Ambiguous peers and uncertain writes remain blocked. No UI bundle changes.

- Catalog results include `created_at` from the data type's metadata when available,
  for owned and shared types on standard, OpenAI and Claude endpoints. Other
  metadata remains private; tool schemas, descriptions and annotations are unchanged.

## 1.19.13 release notes

- Fix sign-in from Claude Desktop, on every endpoint: `/callback` rejected
  app-scheme redirect URIs (`claude://claude.ai/mcp-auth-callback/sdk`) and
  answered `failed to exchange code for token` after the Auth0 exchange had
  succeeded. That error now covers only the Auth0 exchange.

## 1.19.12 release notes

- Serve `/claude/mcp` for Claude's connector and plugin (`servers/claude.py`): the
  standard tools and instructions plus Claude guidance, contact panel entrypoints
  always listed (Claude hosts render them; stateless HTTP loses the advertised
  capability), and no `get_location`, `get_sleep`, `get_workouts` or
  `get_time_series`. The invitation-first tool order moves out of the panel gate
  so both endpoints use it.
- Contacts UI v83: hosts that show the panel inline with fullscreen available
  (Claude) get an Expand button, so the panel can return to fullscreen after the
  user leaves it. ChatGPT is fullscreen only and never shows it. The panel still
  requests fullscreen once on open. Every endpoint's UI URIs change to v83.
- `/claude/mcp` directory readiness: the contact panel, mention search and
  settings tools get annotation titles and parameter descriptions there only
  (`DirectoryMetadata`), and its 401 points at its own path-form metadata, whose
  resource is `/claude/mcp`. `/mcp` and `/openai/mcp` are unchanged.
  `test_directory_readiness.py` also checks `/claude/mcp`, app-only tools included.

## 1.19.10 release notes

- `/mcp` supports tool-only invitations without installed skills: ready-to-share
  invitation text, explicit delivery with `send_agent_message`, authorized
  acceptance with a first introduction, and inviter completion with matching.
- Preserve `/openai/mcp` instructions, tools and UI behavior. `tools/__init__.py` owns the
  standard invitations, acceptance and `create_share` wording; `servers/openai.py`
  owns frozen invitation overrides and its submitted sharing description. Shared domain helpers
  keep the existing Event message, topic, sharing and matching protocol.
- Generic contact panel entrypoints require the advertised MCP Apps extension;
  unsupported direct calls return tool alternatives. Resources and the file
  manager fallback remain available. No frontend change or UI version bump.
- Acceptance records an attempt in owned channel metadata before sharing/sending.
  Re-entry only inspects that attempt. Creation can fail before returning an ID;
  inspect the catalog before another write. No cross-worker atomicity or backend
  idempotence guarantee. See [invitation workflow](docs/invitation-workflow.md).

## 1.19.8 release notes

- Verify sends by record ID only within the selected outbox, without comparing
  payload fields. An existing ID means posted without upload; an ID observed
  after upload means posted without another retry, even when fields differ.
- Outgoing schema validation, authorization, absent-ID handling and read-only
  polling are unchanged. No UI changes.

## 1.19.4 release notes

- Write human-readable channel metadata fields; continue reading legacy markers.
  Preserve unrelated bytes and reject malformed/duplicate targeted fields. No
  bulk or read-triggered migration; matching and live-share authority are unchanged.
- Clarify the contacts opener as a browse/control panel, with optional skill
  discovery for chat invitations, sends and message checks. Ship contacts UI v82.
- See [the exact description format and unrun native cases](docs/channel-description-format.md).
  No classifier-warning outcome is asserted.

## 1.19.3 release notes

- Serve `/openai/mcp` with the same OAuth but without `get_location`, `get_sleep`,
  `get_workouts` or `get_time_series`; `/mcp` retains every tool. Provide the
  endpoint's path-form protected-resource metadata.
- Serve the OpenAI domain verification challenge from `OPENAI_APPS_CHALLENGE`.
- Mark `send_agent_message` destructive, matching the app send interface.
- Retain flexible channel matching, independent broad sharing and contacts UI v81.

## 1.19.1 release notes

- Reply and acknowledgement references no longer require target lookup, target
  kind/age checks or proof of target ownership. Preserve exact reference spelling.
- Explicit pairing records peer owner/channel references without peer protocol
  checks. Saved UI matches are overridable defaults; newest-outbox selection and
  readable-channel fallback remain available. Ship contacts UI v81.

## 1.19.0 release notes

- Channel/share prefixes are discovery hints, not requirements for resolved sends,
  replies, discovery or invitation matching.
- Invitation codes/state and multiple resolved peer/channel pairs live on the own
  outbox description; generic metadata updates support explicit matching and both
  sides of a connection without reciprocal metadata requirements.
- Preserve other description metadata and invitation consumption; exclude open
  templates from contacts and sends. Ship contacts UI v80.

## 1.18.10 release notes

- Existing broader shares no longer block discovery, mentions, sends, invitation
  preparation or matching, even with extra users, groups, files or time bounds.
  Only narrow protocol grants establish the expected contact audience.
- End contact removes and verifies only narrow grants, preserves broader sharing
  and discloses remaining access. Ownership, narrow-route validation and message
  consent are unchanged; new shares remain narrow only.
- Ship contacts UI v79.

## 1.18.7 release notes

- Generic tools carry no contacts policy again: `create_share` and
  `create_data_type` no longer refuse the contacts app's private stores, and
  `update_data_type` has no store-name rules. The app still stops using a store
  that a user has shared.
- `list_shares` and `get_data_catalog` return main's projections: no
  `selectors_complete`, forced empty selector arrays, raw `metadata`,
  `creation_fields_schema` or extra schema fetches for connection channels.
  Catalog descriptions are whitespace-folded for every type;
  `update_data_type`'s `expected_description` compares the same way.
- Open-invitation responder outboxes use the standard channel schema.
- `get_records(latest=true)` stays strictly opt-in; ranged reads still require
  both dates.
- Tools that exist on main keep main's `readOnlyHint`/`destructiveHint` values,
  now explicit: `read_file` is read-only again; `create_share`, `join_group`,
  `record_data`, `write_file`, `restore_file`, `send_agent_message` and the
  upload tools are non-destructive again.
- Ship contacts UI v76 (description markers parse from folded descriptions).

## 1.18.4 release notes

- Hide the contacts Debug menu by default, including when frontend metadata is
  missing. Set `FULCRA_CONTACTS_DEBUG=true` to enable display-only previews.
- Ship contacts UI v75; other Advanced controls and live actions are unchanged.

## 1.17.0 release notes

- Add [owned Event/Metric metadata updates](docs/data-type-metadata.md) with
  independent readback, raw exact-catalog metadata and private-store safeguards.
- Keep contact operations and native settings app-only; retain canonical
  `send_agent_message` for models. Requires skill-first plugin procedures.
- Consolidate contact launch on `agent_contact_open`, with optional exact
  peer/thread or a full unselected list. Preserve app-only global navigation,
  native mentions and the separate file manager; remove the compact launch.
- Ship contacts UI v63 with fullscreen-only OpenAI metadata. Generic bridge
  capabilities are separate; display-mode changes preserve selection and drafts.
- No user-data or existing-schedule migration. Refresh discovery and update the
  compatible plugin; hosted/native acceptance remains separate from local tests.

## Version bump

    uv run python scripts/release.py bump 1.1.1

This updates `pyproject.toml`, both versions in `server.json`, and `uv.lock`.
One version covers the package, registry, Server Card and running server.
Release checks require matching versions, a valid registry schema/listing and a
version increase for changes to `server.json` (published versions are immutable).

For contact UI changes, follow [the app's development and tests](docs/contacts-app.md#development-and-tests)
and keep the paired plugin in step ([interface](docs/connection-compatibility.md)).

## Automated publication

On pushes to `main`, `.github/workflows/release.yml` publishes missing versions:

1. Run tests, build and upload to PyPI with Trusted Publishing; tag `vX.Y.Z`
   and create a GitHub release.
2. Wait for PyPI's package description (including README's `mcp-name` marker),
   check listed URLs, publish with `mcp-publisher`, and verify the registry.
3. Wait for the separately deployed server's version at
   `https://mcp.fulcradynamics.com/mcp/server-card`. A timeout here does not undo
   successful PyPI/registry publication.

`server.json` owns the server name, title, description and links. The Server Card
and initialization use it through `fulcra_mcp/server_info.py`.
Both publish jobs use the `release` GitHub environment. After fixing a failure,
rerun the workflow; it resumes unpublished work. Unchanged versions do nothing.

## One-time setup and recovery

- PyPI Trusted Publisher: owner `fulcradynamics`, repository `fulcra-context-mcp`,
  workflow `release.yml`, environment `release`.
- The infrastructure repo manages the `main`-only environment and optional required
  reviewers in `tf/github/repos/fulcra-context-mcp/terragrunt.hcl` (`environments`).
- Set `MCP_PRIVATE_KEY` manually in that environment, not in tofu state or source.
  It is the hex-encoded Ed25519 private key matching the `MCPv1` DNS TXT record
  on `fulcradynamics.com`.

For recovery, run `python3 scripts/release.py plan` to see what remains unpublished,
then follow the publication commands in
[the release workflow](.github/workflows/release.yml).
