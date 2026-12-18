# MCP Events (webhook delivery)

Events are protocol methods, not tools. Discovery fetches the webhook catalog on
each request and exposes supported events with their upstream argument schemas:

- `record.write`: filters `data_types`, `tags`, `sources` and optional
  `fulcra_userid`; payload `{data_type, record}`.
- `share.received`: no filters (omit `arguments` or use `{}`); notifies direct
  recipients of a new datashare. Its payload contains `datashare_id`,
  `sharing_fulcra_userid`, `sharing_fulcra_user_name`, nullable `time_start` and
  `time_end`, `fulcra_data_types` and `share_all_data`, not recipient permissions.

## Protocol profiles

- Standard `/mcp` (also Claude/Hermes compositions): Events extension for MCP
  `2026-07-28`, advertised as
  `capabilities.extensions["io.modelcontextprotocol/events"]`.
- `/openai/mcp`: the documented OpenAI profile advertises `capabilities.events`
  through both legacy `initialize` and modern `server/discover`. It also uses
  OpenAI's callback-error code (`-32015`, versus the extension's `-32027`).
- Both serve `events/list`, `events/subscribe` and `events/unsubscribe` on their
  existing authenticated MCP endpoint. OpenAI still excludes the ordinary
  webhook-management tools. Poll and push are neither registered nor advertised.

The shared reference is the Events beta specification at
[`c77b843`](https://github.com/modelcontextprotocol/ext-events/blob/c77b84395eff0ae32f53b0516c2214fe276ed050/specification/beta/events/events.mdx).
The host profile is [OpenAI's MCP Events documentation](https://developers.openai.com/plugins/build/mcp-events).
This initial adapter does not claim complete extension conformance.

## Subscription lifecycle

`events/subscribe` takes the event `name`, filter `arguments`, and
`delivery: {mode: "webhook", url, secret}`. Require HTTPS without URL credentials
or fragments, and a `whsec_` secret encoding 24–64 bytes. Before creating the
subscription, the server asks input-service for the ID it would have
(`POST /input/v1/webhook/id`) and verifies the callback with a signed,
single-use challenge carrying that ID; the backend then checks filters and data
access on creation.

Subscriptions, signing keys, expiry, canonical identity and delivery retries
remain in input-service. The response uses its actual ID and expiry, not local
MCP state. Refresh the same subscription to extend expiry or replace its key.
The server grants a finite TTL (one day by default, minimum one minute and
maximum one day), even when no expiry is requested. There is no replay history:
responses contain `cursor: null` and `truncated: false`; replay cursors do not
recover missed events, and `maxAgeMs` has no effect.

`events/unsubscribe` takes the original event, arguments and callback URL, not
an ID. It searches only the authenticated user's webhook subscriptions,
compares the upstream's normalized set-valued filters and deletes the matching
subscription. A missing match returns `NotFound`.

Delivery remains input-service's signed HTTPS POST via its existing Cloud Tasks
queue. Verification (`callback_verification.py`) signs like delivery and is
restricted the same way: it resolves the host, refuses non-public addresses,
connects to the checked address, and follows no redirects or proxies. Successful
verification is cached for one hour per owner, URL and signing secret in the
OAuth state store (Valkey when hosted, shared by all instances); changing
filters does not cause another challenge during that window, but a new signing
secret does.

## Deployment and remaining limitations

Deploy input-service's subscription-ID endpoint before using subscriptions.
For `share.received`, deploy input-service support before user-service publication.
Publication is best effort, group recipients are not notified, and removing a
share does not cancel a notification already queued. Re-read current access
before using the event as a discovery hint.
The network-origin SSRF risk for internal Cloud Run destinations (public
hostnames that accept VPC traffic) is **not fixed here**: isolate both
verification and final delivery from the VPC before treating arbitrary callback
URLs as production-safe.

Deliberately deferred: replay/poll/push, list-change notifications, webhook
termination notices on access revocation, delivery-status telemetry, overlapping
old/new key signatures during rotation, concurrent-challenge coalescing and
destination rate limits. For `record.write`, the backend
rechecks data access at delivery and drops unauthorized deliveries; it does not
yet send a standard `terminated` control envelope. Actual native ChatGPT
subscription/agent activation remains an acceptance step, separate from tests.

## Tests

- `uv run pytest tests/test_events.py tests/test_callback_verification.py tests/test_webhook_tools.py tests/test_endpoint.py tests/test_openai_endpoint.py`
  exercises actual SDK protocol dispatch, raw HTTP capability responses,
  hosted authentication rejection, and signed challenges, caching and address
  checks against an offline receiver.
- input-service's PostgreSQL-backed webhook tests exercise subscription IDs,
  refresh, queue dispatch, actual local HTTP delivery and deletion.
