"""ASGI middleware for the hosted server. Each takes the paths it applies to."""

import json

import structlog
from starlette.datastructures import MutableHeaders

logger = structlog.getLogger(__name__)


# OpenAI sends an invalid token_endpoint_auth_method, so we ignore that with this
# middleware.
class OpenAIWorkaroundMiddleware:
    def __init__(self, app, mounts, register_paths):
        self.app = app
        self.mounts = frozenset(mounts)
        self.register_paths = frozenset(register_paths)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Rewrite /mcp to /mcp/ so the Starlette mount passes "/" to the sub-app.
        # In place, as Starlette's routing changes the scope, so the middleware
        # outside sees the route that served the request (see first_byte.py).
        if scope["path"] in self.mounts:
            scope["path"] += "/"

        if scope["path"] in self.register_paths:
            logger.info(
                "Intercepted /register request (ASGI). Attempting to modify 'token_endpoint_auth_method'."
            )

            body_chunks = []
            more_body = True
            while more_body:
                message = await receive()
                if message["type"] != "http.request":
                    logger.warning(
                        f"Unexpected ASGI message type '{message['type']}' received while reading body for /register."
                    )

                    if (
                        not body_chunks and message.get("body") is None
                    ):  # No body part in first message
                        logger.warning(
                            "No body found in first message for /register. Bypassing modification."
                        )

                        # Need to make sure the message we just consumed is passed on
                        async def pass_through_receive():
                            yield message  # The message we just consumed
                            while True:
                                yield await (
                                    receive()
                                )  # Subsequent messages from original stream

                        await self.app(scope, pass_through_receive(), send)
                        return

                body_chunks.append(message.get("body", b""))
                more_body = message.get("more_body", False)
                if message["type"] == "http.disconnect":  # Client disconnected
                    logger.warning(
                        "Client disconnected while reading body for /register."
                    )
                    return

            original_body_bytes = b"".join(body_chunks)
            new_body_bytes = original_body_bytes

            if original_body_bytes:
                try:
                    body_str = original_body_bytes.decode("utf-8")
                    data = json.loads(body_str)

                    if (
                        isinstance(data, dict)
                        and data.get("token_endpoint_auth_method")
                        == "client_secret_basic"
                    ):
                        data["token_endpoint_auth_method"] = "client_secret_post"
                        new_body_bytes = json.dumps(data).encode("utf-8")
                        # Removed the line: new_body_bytes = bytes() which was a bug
                        logger.info(
                            "Successfully modified 'token_endpoint_auth_method' to 'client_secret_post' for /register request (ASGI)."
                        )
                    else:
                        logger.info(
                            "'token_endpoint_auth_method' was not 'client_secret_basic' or key not present in /register request body (ASGI). No changes made."
                        )

                except json.JSONDecodeError:
                    logger.warning(
                        "Request body for /register was not valid JSON (ASGI). Proceeding with original body.",
                        exc_info=True,
                    )
                except UnicodeDecodeError:
                    logger.warning(
                        "Request body for /register could not be decoded as UTF-8 (ASGI). Proceeding with original body.",
                        exc_info=True,
                    )
                except Exception:
                    logger.error(
                        "An unexpected error occurred while trying to modify the request body for /register (ASGI). Proceeding with original body.",
                        exc_info=True,
                    )
            else:
                logger.info(
                    "Request body for /register is empty (ASGI). No modification attempted."
                )

            sent_synthetic_body = False

            async def new_receive_for_app():
                nonlocal sent_synthetic_body
                if not sent_synthetic_body:
                    sent_synthetic_body = True
                    return {
                        "type": "http.request",
                        "body": new_body_bytes,
                        "more_body": False,
                    }
                else:
                    return await receive()

            await self.app(scope, new_receive_for_app, send)

        else:
            await self.app(scope, receive, send)


class PathFormChallengeMiddleware:
    """Point each mounted endpoint's 401 at metadata for the exact request path."""

    ROOT_DOCUMENT = '/.well-known/oauth-protected-resource"'

    def __init__(self, app, paths):
        self.app = app
        self.paths = frozenset(paths)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in self.paths:
            await self.app(scope, receive, send)
            return

        path = scope["path"]

        async def rewriting_send(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                challenge = headers.get("www-authenticate")
                if challenge:
                    headers["www-authenticate"] = challenge.replace(
                        self.ROOT_DOCUMENT, f'/.well-known/oauth-protected-resource{path}"')
            await send(message)

        await self.app(scope, receive, rewriting_send)


class MCPErrorLoggingMiddleware:
    """Log the body of 4xx responses on the MCP endpoint.

    The transport returns JSON-RPC errors for bad requests without logging why;
    the Cloud Run request log only shows the status. A small bounded capture
    makes "why does this client get 400s" answerable from logs.
    """

    MAX_BODY = 1024

    def __init__(self, app, paths):
        self.app = app
        self.paths = frozenset(paths)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in self.paths:
            await self.app(scope, receive, send)
            return

        path = scope["path"]  # as requested, before any rewrite inside
        status = 0
        chunks: list[bytes] = []
        captured = 0

        async def logging_send(message):
            nonlocal status, captured
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and 400 <= status < 500:
                body = message.get("body", b"")
                if captured < self.MAX_BODY:
                    chunks.append(body[: self.MAX_BODY - captured])
                    captured += len(body)
                if not message.get("more_body", False):
                    logger.warning(
                        "mcp_http_client_error",
                        status=status,
                        method=scope.get("method"),
                        path=path,
                        body=b"".join(chunks).decode("utf-8", errors="replace"),
                    )
            await send(message)

        await self.app(scope, receive, logging_send)
