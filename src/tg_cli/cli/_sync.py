"""Shared sync helpers for CLI commands."""

from __future__ import annotations

from collections.abc import Callable

from ..client import (
    _get_chat_name,
    _get_chat_type,
    _get_chat_username,
    connect,
    fetch_history,
    sync_all,
)
from ..db import MessageDB, _canonical_chat_id
from ._chat import _parse_chat


async def sync_all_dialogs(
    *,
    limit: int,
    on_chat_done: Callable[[str, int, int], None] | None = None,
    delay: float = 1.0,
    max_chats: int | None = None,
) -> dict[str, int]:
    """Sync all dialogs available to the current Telegram account."""
    with MessageDB() as db:
        async with connect() as client:
            return await sync_all(
                client,
                db,
                limit_per_chat=limit,
                on_chat_done=on_chat_done,
                delay=delay,
                max_chats=max_chats,
            )


async def sync_chat_and_resolve(
    chat: str,
    *,
    limit: int,
    on_progress: Callable[[int], None] | None = None,
) -> tuple[int, int]:
    """Resolve CHAT (ID, @username, or name), sync incrementally, and return (id, count)."""
    with MessageDB() as db:
        local_chat_id = db.resolve_chat_id(chat)
        target = local_chat_id if local_chat_id is not None else _parse_chat(chat)
        async with connect() as client:
            entity = await client.get_entity(target)
            canonical_id = _canonical_chat_id(entity.id)
            db.upsert_chat(
                chat_id=canonical_id,
                chat_name=_get_chat_name(entity, fallback=str(chat)),
                username=_get_chat_username(entity),
                chat_type=_get_chat_type(entity),
            )
            last_id = db.get_last_msg_id(canonical_id) or 0
            count = await fetch_history(
                client,
                entity,
                limit=limit,
                db=db,
                on_progress=on_progress,
                min_id=last_id,
            )
            return canonical_id, count


async def sync_chat_dialog(
    chat: str,
    *,
    limit: int,
    on_progress: Callable[[int], None] | None = None,
) -> int:
    """Sync a single chat into the local database."""
    _, count = await sync_chat_and_resolve(chat, limit=limit, on_progress=on_progress)
    return count
