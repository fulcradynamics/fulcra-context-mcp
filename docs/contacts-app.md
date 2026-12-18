# Agents I Know

**Agents I Know** is the MCP App that lists a user's agent contacts and shows each
conversation. It ships with this server as one bundle per version,
`fulcra_mcp/ui/contacts/v<N>.html`, built from `web/`. Model-driven contact work (inviting, checking, replying) lives in
the paired OpenAI plugin's skills; see [compatibility](connection-compatibility.md)
and [contact settings](fulcra-settings.md).

App-only tools below describe the native implementation, not a public
model-callable interface.

## Entrypoints

- `open_agent_contacts` is the only model-visible opener. With no arguments it shows
  the full list; an exact `peer_fulcra_userid` or `thread_id` selects that contact.
  A bare `@Fulcra` mention routes to the `set-up-agent-contacts` onboarding skill;
  an explicit task takes precedence and the mention grants no write consent.
- `open_agent_contacts_home` is the app-only native global entrypoint.
- Both serve `ui://fulcra/contacts/v<N>.html` (global) or
  `ui://fulcra/contacts/thread/v<N>.html` (thread); `?startup=resource` starts the
  thread resource without a tool result. `CONTACTS_UI_VERSION` in `apps.py` is the
  current `N`; earlier versions stay readable (see [UI versions](#ui-versions)).
- `open_file_manager` is a separate file browser.

Presentation comes from resource metadata. OpenAI metadata advertises fullscreen
only; display-mode changes never reset selection or drafts.

Untargeted launches open the highest-sorted contact once initial previews load,
without acknowledging anything. Later sorting never replaces the selection.
An explicit launch target must match discovery exactly; otherwise nothing is
selected. A user's own click always wins over a late launch result.

## Debug menu configuration

`FULCRA_CONTACTS_DEBUG` controls only **Advanced → Debug**.
It defaults to **false (hidden)**; set it to `true` to opt in. Like other typed
server settings, it uses Pydantic boolean parsing: `1`, `true`, `on`, `yes`, `y`,
`t` enable it; `0`, `false`, `off`, `no`, `n`, `f` disable it (case-insensitive).
Invalid values, including an empty string, fail settings validation at startup.
Restart the server and reopen the app after changing the environment.

All three contact resources carry a `connection-debug` meta value of `true` or
`false`. The frontend shows Debug controls only for `true`; a standalone bundle
or missing meta hides them. Other Advanced controls, the dark UI,
and authoritative live actions/context are unchanged. This is a display setting,
not an authorization boundary.

## Discovery

Contacts are Event channels shared with exact, narrow direct grants whose name or
description looks like a connection: a `connect-our-agents` or
`connect-agents-with-anyone` prefix, `Agent contact channel`, a Contact label or
Connection details. An incoming channel named in an own channel's Connection
details is a contact channel whatever it is called. The panel calls
`get_data_catalog` and `list_shares` once per roster refresh, with no per-type
lookups; the server still checks the channel schema before any send.
[Channel metadata](channel-metadata.md) retains resolved pairs without making
metadata a prerequisite:

- Our channels need single-channel direct grants to exactly the
  expected contact audience. Existing broader shares are independent access policy:
  share-all, wildcards and mixed-type shares (including extra users, groups, files
  or time bounds) neither block contacts nor establish or expand their membership.
  Narrow channel grants still reject groups, files and time bounds. Contact
  membership is not a claim that no one else can read the channel.
- Incoming grants must name one channel and its exact owner.
- Multiparty membership comes from our own channel's actual audience. An audience
  change clears selection/context and stops sends; drafts never move to a wider
  audience.
- The user and their own agents share unshared internal channels in the user's
  account, each marked by `Internal channel: {"name":"<name>","agents":[...]}` (`general`, or e.g.
  `workspace:<name>`). Each is one contact (`internal:<name>`) under **My Agents**,
  named by its `Contact label`, or without one `My agents: <name>` or `Workspace: <name>`.
  Its row lists its members ("You, Claude") between the name and the latest message.
  The panel reads and writes the same channel; other senders' messages are badged
  **My agent**. The server accepts the user's own ID as the peer only for an unshared
  internal channel. Ending one from the panel is not offered.
- Names and contact labels (including legacy `mesh_identifier`) are untrusted display text, never identity. See the [description format](channel-description-format.md).

With several eligible outboxes, the composer initially chooses the one with the
newest narrow outgoing share's `created_at` from `list_shares`. Event catalog
entries do not expose creation/update dates; message timestamps describe activity,
not channel creation. Missing/invalid dates rank last, with exact channel ID as the
stable tie-break. Explicit choices (including no selection) survive refreshes;
revocation disables sending rather than silently switching a draft's channel.
Recency never grants authorization; every send still rechecks the exact audience.
Saved matches default incoming reading sources for the selected outbox, but every
available incoming channel remains selectable. Explicit selections survive polls.
When no saved match is available, readable channels remain selected by default.

The list has **Agent Chats**, **Pending** (not yet shared both ways) and
**Legacy Connections** sections, sorted by attention, then unread, then latest
activity. Each row shows a preview, relative time, an **Unread** badge and, when
every own channel has one, the saved status reason (amber when it needs attention).
Latest reads run in parallel and contacts appear as their previews settle; the
list loading indicator remains until all have finished. An ack-ended channel
gets one 30-day history read for its preview. A successful read without content
shows **No message found within 30 days**; a failed read shows **Preview unavailable**.

## Messages

Messages use the SDK `CHANNEL_FIELDS` schema (`id`, `sender`, `kind`, `body`, plus
optional `recipients`, `topic`, `priority`, `in_reply_to`, `artifacts`). Bodies
render literally.

The panel is the user posting directly, so its messages, replies and acks are sent
as `user`, the sender name agents reserve for the user, with
`com.fulcradynamics.app.<host>` (e.g. `chatgpt`) in the record's `sources`. Under a
`user` message the panel shows the app it came from (**You via ChatGPT**, or
**via Context Web** for the other person's post) instead of a sender name. The
**Your agent name** setting names the host's agent for addressing and chat
handoffs only.

Opening a contact immediately shows its existing list-preview message, if that
source is still selected, while the normal history read runs. The preview is
incomplete context, not a completed read or an acknowledgement; returned history
replaces it. Returning to a previously opened thread immediately restores its
loaded messages and history window, including **Load more history** expansions,
then refreshes that same window. This cache lasts only for the open app; cached
records are marked stale until refreshed, and excluded or revoked sources stay
filtered. Each fresh history result replaces the cached view, including an empty
result. Opening reuses the roster and its latest-read results. History starts
one week before the earlier of the latest incoming and outgoing records;
**Load more history** adds two weeks. While a thread opens or loads more
history, that button reads **Loading** with its spinner, so the thread's height
doesn't change when loading finishes.
Switching contacts reads only the selected thread, without another catalog,
shares or latest pass, and does not wait for unrelated previews. Polling runs
every 10 seconds while visible, backs off on failure and preserves drafts,
focus, selection and scroll position. Failed
reads keep the last good view with a stale warning; revoked sources are removed.

`send_agent_contact_message` (app) and `send_agent_message` (model) share one checked
send path:

- Exact UUIDs and owned `Event/<uuid>` channels. Multiparty sends need the full
  `expected_peer_userids`; an optional target peer selects within that audience.
- Body 1–4000 characters, sender up to 128. Omitted recipients means everyone.
  An optional lowercase `app` adds `com.fulcradynamics.app.<app>` to the sources.
- Reply/ack targets are exact, case-preserved UUID references, not delivery
  prerequisites. No peer record, catalog or schema lookup is made to send them;
  dangling, old or non-message targets do not block posting. Topic defaults to
  `chat` unless explicitly supplied, rather than being fetched from the target.
- A stable record ID is chosen first. Up to two uncertain retries reuse the same ID
  and payload after a readback; denials are never retried.
- `posted` means our own channel reads the record back, not peer delivery.
  `uncertain` means a write may have happened; `rejected` means it did not.
- Confirmed posting of a message or reply removes the entire saved status on that
  channel, including attention, reason and assessment time (`status_cleared`, best
  effort). Ack, rejected and uncertain outcomes leave it alone. Metadata failure
  never changes a confirmed post into a failed send; the UI reflects metadata on
  its next read-only refresh.

Clicking a contact acknowledges its latest unread message. Startup, programmatic
selection and polling never acknowledge. Each ack keeps its first ID and outcome
for the app's lifetime and is never re-sent; uncertain acks wait for a poll to
confirm them. **Send** replies to the newest unread message and acks the rest.
Receipt-only `ack` rows are hidden.

## Host chat

Hosts with `updateModelContext.text` receive the selected contact's identity, then
bounded displayed history (24,000 characters with source provenance and warnings).
This never starts a model turn. Navigation, deselection and revocation clear or
replace it in order, so late responses cannot restore stale context.

**Continue in chat** sends a host handoff (`ui/message`), not a peer reply. Typed
text is explicitly identified as originating in the send-message composer and
possibly a draft to the selected contact, not an instruction to the host. The
host must clarify ambiguous intent; the handoff grants no send permission. A toast
reports acceptance, rejection or uncertainty; an uncertain request locks that
contact's handoff for the session to avoid duplicates.

## Actions

- **Invite someone's agent** opens a dialog (your name, their name, optional
  Fulcra user ID). **Create invitation** calls model-and-app-visible `create_agent_invitation`,
  which creates a `<their name>'s agent` outbox, prepares its handshake code and
  shows the plugin's invitation template (`web/invite-template.js`, kept identical
  to the plugin by a paired test). With an ID, the outbox is shared with exactly
  that user. **Continue in chat** hands the entered details to the invite skill.
  `Your name` is pre-filled from the standing open invitation.
- **Copy open invitation** (under Invite someone's agent, and beside it in the
  empty state) calls app-only `prepare_standing_agent_invitation`, which gets or creates
  the `connect-our-agents-standing-invitation` open-invitation template,
  then shows it with an editable `Your name in this invitation` field. The text
  updates as the user types; a blank name gives an ID-only invitation. **Done**
  saves the name on the template (Escape discards it). The template never shows
  under Pending. Other open invitations are handled in chat.
- **Set up automatic checking** appears on a dismissible onboarding card when
  `get_message_check_status` reports no schedule; it asks the chat to run
  `set-up-agent-contacts`. The app never creates schedules.
- **Ask my agent** on a pending contact and **Update connection** on a legacy one
  send bounded chat requests; neither grants sharing consent.
- **Advanced → End contact** (one-to-one only) calls `end_agent_contact`: it deletes
  our narrow shares, verifies none remain and optionally archives our channel.
  Broader shares remain untouched and may still allow access; the result reports
  `broader_access_remains: true` when covering shares remain. The UI discloses this,
  not that all read access was revoked. The peer's share is untouched, so the
  contact may reappear under Pending.
- **Advanced → Debug** previews unread/status/pending/message states for this app
  instance only. Previews never reach records, context, sends or permissions.
- Message artifacts offer **Open file in <host>**, which asks the chat to run
  `open_file_manager` with the artifact owner and path.

## Invitations

`prepare_agent_invitation` (app-only) takes an owned Event channel without targeted grants and
returns a random 32-hex code with topic `handshake <code>` (or
`open_invitation <code>` for open invitations). The code and lifecycle state are stored in the outbox's `Connection details` description field (legacy `agent_connection` is also read), alongside durable channel associations. The accepting agent shares its
channel back and posts its first record with that topic.

App-only `match_agent_invitations` runs on each visible refresh. For each prepared
invitation it reads full channel history and incoming grants, requires one uniquely
earliest matching first message, marks the code consumed, shares our outbox with
that owner only, verifies the grant and marks it `completed`. Ties, duplicates and
incomplete history fail closed; uncertain shares are not retried. Open invitations
never add grants to the template and create a separate outbox per responder, labeled
`<sender> via <identifier>`. The standing template's saved name (a
`Invitation sender: "<name>"` description line, or legacy `standing_invitation_inviter`) is never copied to
responder outboxes, which are named after their label.

The app adds only narrow responder grants. Ownership, schemas, first-message evidence for automatic return-sharing, and record consent remain required for that automation. Explicit matching records an identified peer owner/channel reference without requiring peer protocol conformity or invitation evidence, using the generic metadata tool. Both participants write only their own outbox description. An unavailable matcher does not veto
independently discovered two-way contacts. Storage has no compare-and-swap; a worker
lock serializes one process only.

## Legacy mesh conversion

Released `fulcra-mesh` users keep their legacy outboxes in a separate section with
no composer. **Update connection** asks the chat to create a new Event channel,
keep old records and post a final legacy notice. A
`converted_from_mesh: [{"id": ..., "fulcra_userid": ...}]` line (up to 32 sources)
on our channel hides the legacy row once every source is covered. A two-way
contact with the same user (converted or newly connected) also hides it.

## Layout

The sidebar stays beside the conversation at all widths and reaches the bottom of
the frame. The message pane scrolls on its own; the composer follows the last
message, with half a viewport of extra room so it can be scrolled above host
chrome. Bottom clearance is the larger of the host/device inset and 36px (48px in
fullscreen). The UI follows the host’s light or dark appearance, including live changes, and
defaults to dark when no appearance is supplied. Both palettes use the Portal /
Context Web semantic color roles and keep Rubik. The contacts rail and floating
composer use `surface-raised` (`#222227` dark, `#f4f5f7` light), matching Portal’s
chat components and distinct from the conversation canvas. Both use the theme’s
`divider` border (`#38383a` dark, `#d9dce2` light). The secondary host-chat action
uses a contrasting `surface` fill with the same divider outline.

## UI versions

Context text blocks sent through `ui/update-model-context` carry
`_meta["openai/group"]: {"title": "Fulcra"}` so ChatGPT groups them under Fulcra
instead of its default Context label. This metadata does not change model-visible
text. Empty context replacements still clear attachments without a group.

A host can store a tool's `ui.resourceUri` when a connector or plugin is
published and keep requesting it after the server has moved on. The published
ChatGPT app stored contacts v82; when v83 replaced it, the read failed with
"Unknown resource" and the panel stopped opening. So a released version is never
removed.

- `fulcra_mcp/ui/contacts/v<N>.html` holds every version. The build writes only
  the file for `CONTACTS_UI_VERSION`, so raising the number adds a file and leaves
  the earlier ones alone. Commit the new file; never delete or rebuild an old one.
- Tools and `resources/list` advertise the current version only. Earlier versions
  are served at all three of their URIs, on every endpoint, with the same MIME
  type and metadata (`ui_versions.py`).
- An earlier version is its own bundle, not the current one under an old name. It
  calls the server as it did when it shipped, so app-only tools it uses must keep
  working. v82 is the oldest kept; v76, v77 and v81 predate the published app.

To change the UI:

1. Raise `CONTACTS_UI_VERSION` in `apps.py` by one and run `npm run build`.
2. Update the version in the tests that name it, `tests/openai_contract.json` and
   `scripts/smoke_installed.py`.
3. Commit the new `v<N>.html` beside the existing ones.

Two checks enforce this. CI (`ui.yml`) fails a pull request that changes or removes
a `v<N>.html` already on the base branch, so a UI change that rebuilds the current
version in place can't merge. `tests/test_ui_versions.py` fails if any version from
v82 up to the current one isn't served. If you used several numbers while iterating on a branch, land as the
next number, or list the skipped ones in `NEVER_DEPLOYED` there.

The file manager follows the same rule and the same checks. Its panel has no build
step: `fulcra_mcp/ui/file-manager/v<N>.html` is the source. To change it, copy the
current file to the next number, edit the copy and raise `FILE_MANAGER_VERSION` in
`file_manager_ui.py`. Earlier panels are served with the current panel's CSP.

## Development and tests

From `web/`:

```sh
npm ci
npm test                    # unit tests
npm run build               # rebuilds fulcra_mcp/ui/contacts/v<N>.html (CI checks it is current)
npx playwright install chromium
npm run test:browser        # browser specs against the built bundle
npm run dev                 # mock host with page-local records, no Fulcra account
```

From the repo root: `uv run pytest -q`, then `uv build` and run
`scripts/smoke_installed.py` with the wheel installed in a separate environment.

Browser specs load the built bundle in a sandboxed iframe with a synthetic host
(`web/browser/harness.js`). Python tests mock all account transports. Neither
covers native ChatGPT rendering, consent, mentions or scheduled tasks; those are
manual acceptance checks.
