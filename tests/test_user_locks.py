"""Per-user locks: one user's read-modify-write updates take turns; users never wait on each other."""

import asyncio
from unittest.mock import Mock

from fulcra_mcp.user_locks import user_lock


def api_for(user):
    api = Mock()
    api.get_fulcra_userid.return_value = user
    return api


async def test_one_users_updates_take_turns():
    order = []

    async def update(tag):
        async with user_lock("test", api_for("a")):
            order.append(f"{tag} start")
            await asyncio.sleep(0.01)
            order.append(f"{tag} end")

    await asyncio.gather(update("first"), update("second"))
    assert order == ["first start", "first end", "second start", "second end"]


async def test_different_users_and_names_do_not_wait():
    held = user_lock("test", api_for("a"))
    async with held:
        for other in (user_lock("test", api_for("b")), user_lock("other", api_for("a"))):
            assert other is not held
            await asyncio.wait_for(other.acquire(), timeout=1)
            other.release()
        # The same user and name share the lock while it's in use.
        assert user_lock("test", api_for("a")) is held


async def test_an_unknown_identity_still_gets_a_lock():
    api = Mock()
    api.get_fulcra_userid.side_effect = ValueError("no token")
    async with user_lock("test", api):
        pass
