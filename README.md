## fulcra-context-mcp: An MCP server to access your Fulcra Context data

<!-- mcp-name: com.fulcradynamics/context -->

This is an MCP server that provides tools and resources to call the Fulcra API using [`fulcra-api`](https://github.com/fulcradynamics/fulcra-api-python).

There is a public instance of this server running at `https://mcp.fulcradynamics.com/mcp`. The OpenAI plugin connects to `https://mcp.fulcradynamics.com/openai/mcp`, which excludes webhook management and `get_location`, `get_sleep`, `get_workouts` and `get_time_series`. Claude's connector and plugin connect to `https://mcp.fulcradynamics.com/claude/mcp`: the `/mcp` tools without those four data tools, with the contact panels always offered. The Hermes plugin connects to `https://mcp.fulcradynamics.com/hermes/mcp`, currently the same as `/mcp`. See [https://docs.fulcradynamics.com/](https://docs.fulcradynamics.com/) to get started quickly. This repo is primarily for users who need to run the server locally, want to see under the hood, or want to help contribute.

`fulcra-context-mcp` runs it as a local MCP server using the stdio transport.  `python -m fulcra_mcp.http_server`, with `FULCRA_ENVIRONMENT` set to a hosted environment (anything but `stdio`), runs it as a remote server using the Streamable HTTP transport.  It handles the OAuth2 callback, but doesn't leak the exchanged tokens to MCP clients.  Instead, it maintains a mapping table and runs its own OAuth2 service between MCP clients.

Set `OPENAI_APPS_CHALLENGE` to the OpenAI plugin portal's domain verification token to serve it at `/.well-known/openai-apps-challenge`; unset, that path returns 404.

### Remote Connection using Proxy

There is a public instance of this server running at `https://mcp.fulcradynamics.com/`.  Point your OAuth2-capable MCP clients at that.

### Local Connection

Example Claude Desktop config using `uvx`:
```
{
    "mcpServers": {
        "fulcra_context": {
            "command": "uvx",
            "args": [
                "fulcra-context-mcp@latest"
            ]
        }
    }
}
```

### Model-facing tools

MCP discovery provides the current tool schemas and descriptions. Contact and
metadata tools include:

- `open_agent_contacts`: open Agents I Know, optionally targeting an exact peer
  user ID or discovered multiparty thread ID. Opening is read-only; rendering
  requires a host with MCP Apps support.
- `update_data_type`: update an owned active v1 Event/Metric type's name or
  description with user authorization and independent readback. It does not
  change schemas, records or shares; uncertain writes require reconciliation.
- `update_profile`: set or remove the user's handle, a unique public name such as
  `alice`. Not on `/openai/mcp`. Tools taking another user's ID to read their data
  or share with them accept a handle too, and `get_user_info(user=...)` turns one
  into the other.
- `accept_agent_invitation` on `/mcp`: with the user's authorization, create or
  reuse an empty response channel, share it narrowly with the exact inviter and
  post the supplied first introduction. Inspect uncertain outcomes read-only;
  saved attempts never automatically send/share again.
- `match_agent_invitations` on `/mcp`: complete user-prepared invitations using
  first-message codes and actual incoming-share owners, not message claims.
- `create_agent_invitation`: create an owned single-person channel and secure
  persisted invitation code, optionally sharing only that outbox with a supplied
  exact recipient ID. No message is sent. On `/mcp`, the result also includes full
  `invitation_text` and an explicit delivery next step; skills are optional.
  Reconcile errors before another call; do not fall back to generic creation.
  See [the invitation workflow and host-capability boundary](docs/invitation-workflow.md).
  `/openai/mcp` keeps its existing plugin contract and invitation UI.

App-only implementation tools are not part of the public model-facing reference.

### Record delivery

Like the CLI, `record_data` defaults to immediate delivery for a single v1
record, including user-defined Event and Metric records. Immediate delivery
emits `record.write` events for matching webhook subscriptions as well as normal
ingestion. Set `delivery="batch"` to defer ingestion without webhook events.
Legacy annotations default to batch; `delivery="immediate"` requires v1.
Agent-message sends also use immediate delivery; posted still means own
readback, not peer receipt or webhook-delivery confirmation.

### Webhook management

On the standard, Claude and Hermes endpoints (and local stdio), use
`get_webhook_events` to discover event names and their argument JSON Schemas,
then `create_webhook` with `url`, `event`, optional `arguments` and `secret`.
Supply a matching filter object, not the schema itself. The API validates filters and access to
another user's shared records. Only subscribe to delivery URLs the user authorizes.

`list_webhooks` returns subscriptions and IDs, but never their signing secrets.
Use an ID as `webhook_id` with `update_webhook` (requires `secret`),
`rotate_webhook_secret` or `delete_webhook`.
Creation securely generates a secret when omitted; rotation always generates
one. Both return the effective secret after success: save it securely and update
the receiver's signature verifier. The previous secret is replaced immediately.
Creating the same URL/event/arguments refreshes the existing subscription and
replaces its secret too. Updates and rotation change only the secret; deletion
is permanent. Expiry and delivery-format controls are not exposed.

### Debugging / Developer Tools

- [Local MCP variants and secure tunnels](docs/local-tunnel.md): run the standard, OpenAI, or Claude server over stdio with local test credentials; includes exact tunnel profile commands.
- [Agents I Know MCP App](docs/contacts-app.md): UI behavior and testing. The HTML ships with this server, not a separate plugin server.

- Both the [MCP Inspector](https://modelcontextprotocol.io/docs/tools/inspector) and [mcp-remote](https://github.com/geelen/mcp-remote) tools can be useful in debugging.

#### Viewing Tools

Every MCP client is different, but many abbreviate tool and parameter descriptions for summaries. To avoid confusing client models, keep the initial descriptions short (full description in one line, around 80 characters).

While developing locally, the `scripts/simulate_tools.py` script simulates what this might look like to an MCP client:
```
FULCRA_ENVIRONMENT=stdio uv run python scripts/simulate_tools.py --command "uv run fulcra-context-mcp"
```

## MCP Events

Webhook-only `events/list`, `events/subscribe` and `events/unsubscribe` use the
existing authenticated endpoints. The catalog contains `record.write` with
upstream filters; OpenAI has a separate capability profile. Callbacks are
verified with a signed challenge before subscribing. See [Events](docs/events.md)
for the lifecycle, deployment prerequisites and initial limitations. No poll or
push delivery.

## Bugs / Feature Requests

Please feel free to reach out via [the GitHub repo for this project](https://github.com/fulcradynamics/fulcra-context-mcp) or [join our Discord](https://discord.com/invite/aunahVEnPU) to reach out directly.  Email also works (`support@fulcradynamics.com`).

<a href="https://glama.ai/mcp/servers/@fulcradynamics/fulcra-context-mcp">
  <img width="380" height="200" src="https://glama.ai/mcp/servers/@fulcradynamics/fulcra-context-mcp/badge" />
</a>
