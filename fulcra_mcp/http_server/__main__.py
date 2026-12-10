"""`python -m fulcra_mcp.http_server`: serve every MCP server variant over HTTP."""

import sys

from ..settings import settings


def main():
    if not settings.hosted:
        # Without a hosted environment there's no OAuth: the server would act
        # as the local operator's Fulcra login for anyone who can reach it.
        sys.exit(
            "FULCRA_ENVIRONMENT is stdio; set a hosted environment to serve HTTP, "
            "or run `fulcra-context-mcp` for stdio."
        )
    from .app import serve
    from .asgi import app

    serve(app)


if __name__ == "__main__":
    main()
