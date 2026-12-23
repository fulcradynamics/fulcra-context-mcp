"""Per-user asyncio locks, for state kept where storage has no compare-and-swap.

A data type's description is updated by reading it, changing it and writing it
back; two overlapping updates lose one. A lock makes one user's updates in this
process take turns (other processes, the CLI and skills are not covered: callers
verify by readback). Users never wait on each other.
"""

import asyncio
import weakref

# A lock belongs to the event loop it's used on (the server has one; some tests
# run several). Held or awaited locks are referenced by their waiters, so an
# idle user's lock is simply dropped.
_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, weakref.WeakValueDictionary[tuple, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def user_lock(name: str, api) -> asyncio.Lock:
    """The ``name`` lock for ``api``'s authenticated user. Not re-entrant."""
    try:
        user = api.get_fulcra_userid()
    except Exception:  # noqa: BLE001 - the caller's own identity check reports it
        user = None
    locks = _locks.setdefault(asyncio.get_running_loop(), weakref.WeakValueDictionary())
    key = (name, user if isinstance(user, str) else None)
    lock = locks.get(key)
    if lock is None:
        lock = locks[key] = asyncio.Lock()
    return lock
