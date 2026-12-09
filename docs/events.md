# MCP Events (webhook delivery)

Events are protocol methods, not tools. The initial catalog mirrors the webhook
API: one `record.write` event, filtered by `data_types`, `tags`, `sources` and
optional `fulcra_userid`. Its payload is `{data_type, record}`. It is not one
event definition per Fulcra data type.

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
or fragments, and a `whsec_` secret encoding 24–64 bytes. The backend checks
filters and data access and verifies a signed, single-use challenge **before**
persisting an active subscription. It selects `callback_verification: "mcp_events"`
on creation; ordinary API clients default to `"none"`. Unsupported creation
options are rejected by the backend; there is no separate capability preflight.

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
queue. Callback verification uses that same restricted HTTP client. Successful
verification is cached for one hour per owner, URL and signing secret within each
input-service instance; changing filters does not cause another challenge during
that window, but a new signing secret does.

## Deployment and remaining limitations

Deploy input-service's callback-verification support before using subscriptions.
The existing network-origin SSRF risk for internal Cloud Run destinations is
**not fixed here**: isolate both verification and final delivery from the VPC
before treating arbitrary callback URLs as production-safe.

Deliberately deferred: replay/poll/push, list-change notifications, webhook
termination notices on access revocation, delivery-status telemetry, overlapping
old/new key signatures during rotation, and shared verification caching,
concurrent-challenge coalescing and destination rate limits. The backend still
rechecks data access at delivery and drops unauthorized deliveries; it does not
yet send a standard `terminated` control envelope. Actual native ChatGPT
subscription/agent activation remains an acceptance step, separate from tests.

## Tests

- `uv run pytest tests/test_events.py tests/test_webhook_tools.py tests/test_endpoint.py tests/test_openai_endpoint.py`
  exercises actual SDK protocol dispatch, raw HTTP capability responses and
  hosted authentication rejection, with offline upstream responses.
- input-service's PostgreSQL-backed webhook tests exercise signed callback
  verification, refresh, queue dispatch, actual local HTTP delivery and deletion.
  Receiver tests intentionally inject a loopback-capable client; production uses
  its existing non-public-address rejection and disabled redirects/proxies.
