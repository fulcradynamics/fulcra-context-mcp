"""Top level MCP applications for vendor-specific contexts (chatgpt, claude, etc)"""

from functools import cache
from importlib import import_module

from fastmcp import FastMCP

VARIANTS = ("fulcra", "openai", "claude", "hermes")


def create_server(variant: str) -> FastMCP:
    """Build one variant's server. Imported on demand, so importing a single
    server module doesn't build or import the others."""
    if variant not in VARIANTS:
        raise ValueError(f"unknown MCP server variant {variant!r}")
    return import_module(f".{variant}", __name__).create_server()


@cache
def all_servers() -> dict[str, FastMCP]:
    """Every variant, built once and shared (the HTTP app serves them all)."""
    return {variant: create_server(variant) for variant in VARIANTS}
