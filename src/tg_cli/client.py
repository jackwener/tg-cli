"""Telegram client with connection reuse and entity caching."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.tl.types import (
    Channel,
    Chat,
    DocumentAttributeAnimated,
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    MessageMediaContact,
    MessageMediaDocument,
    MessageMediaGeo,
    MessageMediaGeoLive,
    MessageMediaPhoto,
    MessageMediaPoll,
    MessageMediaVenue,
    MessageMediaWebPage,
    User,
)

from .config import (
    get_api_hash,
    get_api_id,
    get_session_path,
    is_default_api_id,
)
from .console import console
from .db import MessageDB

log = logging.getLogger(__name__)

# Telegram Desktop 5.x fingerprint — makes the session look like a real client
_DEVICE_MODEL = "Desktop"
_SYSTEM_VERSION = "macOS 15.3"
_APP_VERSION = "5.12.1"
_LANG_CODE = "en"
_SYSTEM_LANG_CODE = "en-US"

# Progressive sync: limit for first-time chat sync (no prior messages in DB)
_FIRST_SYNC_LIMIT = 500


def _get_sender_name(sender: User | Channel | Chat | None) -> str | None:
    if sender is None:
        return None
    if isinstance(sender, User):
        parts = [sender.first_name or "", sender.last_name or ""]
        name = " ".join(p for p in parts if p)
        return name or sender.username or str(sender.id)
    return getattr(sender, "title", None) or str(sender.id)


def _extract_media_metadata(media: object) -> dict[str, object] | None:
    """Extract concise structured metadata for non-text Telegram media."""
    if media is None:
        return None
    if isinstance(media, MessageMediaPhoto):
        return {"media_type": "photo"}
    if isinstance(media, MessageMediaDocument):
        doc = getattr(media, "document", None)
        attrs = getattr(doc, "attributes", None) or []
        mime_type = getattr(doc, "mime_type", None)

        sticker_attr = None
        animated = False
        video = False
        audio_attr = None
        filename = None
        for attr in attrs:
            if isinstance(attr, DocumentAttributeSticker):
                sticker_attr = attr
            elif isinstance(attr, DocumentAttributeAnimated):
                animated = True
            elif isinstance(attr, DocumentAttributeVideo):
                video = True
            elif isinstance(attr, DocumentAttributeAudio):
                audio_attr = attr
            elif isinstance(attr, DocumentAttributeFilename):
                filename = getattr(attr, "file_name", None)

        if sticker_attr is not None:
            meta: dict[str, object] = {"media_type": "sticker"}
            alt = getattr(sticker_attr, "alt", "") or ""
            if alt:
                meta["sticker_alt"] = alt
            if mime_type == "application/x-tgsticker" or (
                filename and filename.lower().endswith(".tgs")
            ):
                meta["sticker_format"] = "animated"
            elif video or mime_type == "video/webm" or (
                filename and filename.lower().endswith(".webm")
            ):
                meta["sticker_format"] = "video"
            else:
                meta["sticker_format"] = "static"
            stickerset = getattr(sticker_attr, "stickerset", None)
            set_id = getattr(stickerset, "id", None)
            if set_id is not None:
                meta["sticker_set_id"] = str(set_id)
            if filename:
                meta["file_name"] = filename
            if mime_type:
                meta["mime_type"] = mime_type
            return meta

        if animated:
            meta = {"media_type": "gif"}
        elif audio_attr is not None:
            meta = {"media_type": "voice" if getattr(audio_attr, "voice", False) else "audio"}
        elif video:
            meta = {"media_type": "video"}
        else:
            meta = {"media_type": "document"}
        if filename:
            meta["file_name"] = filename
        if mime_type:
            meta["mime_type"] = mime_type
        return meta

    if isinstance(media, (MessageMediaGeo, MessageMediaGeoLive, MessageMediaVenue)):
        return {"media_type": "location"}
    if isinstance(media, MessageMediaContact):
        return {"media_type": "contact"}
    if isinstance(media, MessageMediaPoll):
        return {"media_type": "poll"}
    if isinstance(media, MessageMediaWebPage):
        return {"media_type": "webpage"}
    return {"media_type": type(media).__name__}


def _describe_media(media: object) -> str:
    """Return a concise placeholder label for non-text Telegram media."""
    meta = _extract_media_metadata(media)
    if not meta:
        return ""
    media_type = str(meta.get("media_type") or "")
    if media_type == "sticker":
        alt = str(meta.get("sticker_alt") or "")
        return f"[sticker {alt}]".strip() if alt else "[sticker]"
    if media_type == "document":
        filename = meta.get("file_name")
        return f"[file: {filename}]" if filename else "[document]"
    if media_type in {"photo", "video", "voice", "audio", "gif", "location", "contact", "poll"}:
        return f"[{media_type}]"
    if media_type == "webpage":
        return "[webpage]"
    return f"[media: {media_type}]"


def _extract_message_content(msg: object) -> str:
    """Extract message text or a concise placeholder when a message only carries media."""
    text = getattr(msg, "text", None) or getattr(msg, "message", None) or ""
    if text:
        return text
    media = getattr(msg, "media", None)
    if media is not None:
        return _describe_media(media)
    return ""


_default_api_warned = False


@asynccontextmanager
async def connect() -> AsyncGenerator[TelegramClient, None]:
    """Async context manager for Telegram client — single connection, reuse within scope."""
    global _default_api_warned
    api_id = get_api_id()
    api_hash = get_api_hash()

    if not _default_api_warned and is_default_api_id():
        _default_api_warned = True
        console.print(
            "[yellow]⚠ Using default Telegram Desktop API credentials (api_id=2040).\n"
            "  This increases the risk of account restrictions.\n"
            "  Get your own at https://my.telegram.org and set TG_API_ID / TG_API_HASH.[/yellow]"
        )

    c = TelegramClient(
        get_session_path(),
        api_id,
        api_hash,
        device_model=_DEVICE_MODEL,
        system_version=_SYSTEM_VERSION,
        app_version=_APP_VERSION,
        lang_code=_LANG_CODE,
        system_lang_code=_SYSTEM_LANG_CODE,
    )
    await c.start()
    try:
        yield c
    finally:
        await c.disconnect()


async def list_chats(
    client: TelegramClient,
    chat_type: str | None = None,
) -> list[dict]:
    """List all dialogs (chats/groups/channels) the user has joined."""
    results = []
    async for dialog in client.iter_dialogs():
        entity = dialog.entity
        t = "unknown"
        if isinstance(entity, User):
            t = "user"
        elif isinstance(entity, Chat):
            t = "group"
        elif isinstance(entity, Channel):
            t = "channel" if entity.broadcast else "supergroup"

        if chat_type and t != chat_type:
            continue

        results.append(
            {
                "id": dialog.id,
                "name": dialog.name,
                "type": t,
                "unread": dialog.unread_count,
            }
        )
    return results


async def get_chat_info(client: TelegramClient, chat: str | int) -> dict | None:
    """Get detailed information about a chat."""
    try:
        entity = await client.get_entity(chat)
    except Exception as e:
        log.debug("get_chat_info failed for %s: %s", chat, e)
        return None

    info: dict[str, str] = {}
    info["Title"] = getattr(entity, "title", None) or getattr(entity, "first_name", "") or str(chat)
    info["ID"] = str(entity.id)

    if isinstance(entity, User):
        info["Type"] = "User"
        info["Username"] = f"@{entity.username}" if entity.username else "—"
        info["Phone"] = entity.phone or "—"
    elif isinstance(entity, Chat):
        info["Type"] = "Group"
        info["Members"] = str(getattr(entity, "participants_count", "?"))
    elif isinstance(entity, Channel):
        info["Type"] = "Channel" if entity.broadcast else "Supergroup"
        info["Username"] = f"@{entity.username}" if entity.username else "—"
        try:
            from telethon.tl.functions.channels import GetFullChannelRequest

            full = await client(GetFullChannelRequest(entity))
            info["Members"] = str(full.full_chat.participants_count or "?")
            if full.full_chat.about:
                info["Description"] = full.full_chat.about[:200]
        except Exception as e:
            info["Members"] = "?"
            log.debug("Failed to get full channel info: %s", e)

    return info


async def fetch_history(
    client: TelegramClient,
    chat: str | int,
    limit: int = 1000,
    db: MessageDB | None = None,
    on_progress: Callable[[int], None] | None = None,
    min_id: int = 0,
    batch_delay: float = 0,
) -> int:
    """Fetch historical messages from a chat and store them in the database.

    Args:
        client: Connected TelegramClient instance
        chat: Group name, username, or numeric ID
        limit: Max messages to fetch
        db: Database instance (creates one if None)
        on_progress: Callback invoked every batch with current count
        min_id: Only fetch messages with id > min_id (for incremental sync)
        batch_delay: Seconds to sleep between DB write batches (with ±30% jitter).
            Throttles iter_messages pagination. Set to 0 to disable.
    """
    owns_db = db is None
    if db is None:
        db = MessageDB()

    try:
        entity = await client.get_entity(chat)
        chat_name = (
            getattr(entity, "title", None) or getattr(entity, "first_name", None) or str(chat)
        )
        chat_id = entity.id

        # Lazy sender name resolution — avoids risky iter_participants API
        sender_cache: dict[int, str] = {}

        batch: list[dict] = []
        inserted_count = 0
        BATCH_SIZE = 200

        async for msg in client.iter_messages(entity, limit=limit, min_id=min_id):
            content = _extract_message_content(msg)
            if (
                not content
                and getattr(msg, "text", None) is None
                and getattr(msg, "message", None) is None
            ):
                continue

            # Extract sender name from Telethon's cached _sender (zero API calls)
            sender_name = None
            if msg.sender_id:
                if msg.sender_id in sender_cache:
                    sender_name = sender_cache[msg.sender_id]
                else:
                    # Telethon caches sender in msg._sender from the response
                    cached = getattr(msg, "_sender", None) or getattr(msg, "sender", None)
                    if cached:
                        sender_name = _get_sender_name(cached)
                    if sender_name:
                        sender_cache[msg.sender_id] = sender_name

            ts = msg.date
            if ts and ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)

            media_meta = _extract_media_metadata(getattr(msg, "media", None))
            batch.append(
                dict(
                    chat_id=chat_id,
                    chat_name=chat_name,
                    msg_id=msg.id,
                    sender_id=msg.sender_id,
                    sender_name=sender_name,
                    content=content,
                    timestamp=ts or datetime.now(timezone.utc),
                    raw_json=media_meta,
                )
            )

            if len(batch) >= BATCH_SIZE:
                inserted_count += db.insert_batch(batch)
                batch.clear()
                if on_progress:
                    on_progress(inserted_count)
                # Anti-ban: throttle between pagination batches
                if batch_delay > 0:
                    jitter = batch_delay * random.uniform(-0.3, 0.3)
                    await asyncio.sleep(batch_delay + jitter)

        # Flush remaining
        if batch:
            inserted_count += db.insert_batch(batch)

        return inserted_count
    except FloodWaitError as e:
        console.print(f"[yellow]⚠ Telegram rate limit hit, waiting {e.seconds}s...[/yellow]")
        await asyncio.sleep(e.seconds + random.uniform(1, 3))
        return 0
    finally:
        if owns_db:
            db.close()


async def sync_all(
    client: TelegramClient,
    db: MessageDB,
    limit_per_chat: int = 5000,
    on_chat_done: Callable[[str, int, int], None] | None = None,
    delay: float = 1.0,
    max_chats: int | None = None,
) -> dict[str, int]:
    """Sync all chats in the database using a single connection.

    Args:
        on_chat_done: Callback(chat_name, new_count, total_in_chat)
        delay: Seconds to wait between each chat sync (with ±20% jitter).
            Set to 0 to disable. Helps avoid triggering Telegram rate limits.
        max_chats: Max number of chats to sync per run. None = no limit.

    Returns:
        dict mapping chat_name to new message count
    """
    results: dict[str, int] = {}
    stored_chats = {c["chat_id"]: c for c in db.get_chats()}
    dialog_cache: dict[int, tuple[object, str]] = {}
    try:
        async for dialog in client.iter_dialogs():
            entity = dialog.entity
            dialog_cache[entity.id] = (entity, dialog.name)
    except Exception as e:
        log.debug("Failed to build dialog cache: %s", e)

    items = list(dialog_cache.items())
    if max_chats is not None:
        items = items[:max_chats]
    total = len(items)

    for idx, (chat_id, (entity, dialog_name)) in enumerate(items):
        chat_info = stored_chats.get(chat_id, {})
        chat_name = chat_info.get("chat_name") or dialog_name or str(chat_id)
        last_id = db.get_last_msg_id(chat_id) or 0

        # Progressive sync: use lower limit for first-time chat sync
        effective_limit = limit_per_chat
        if last_id == 0 and limit_per_chat > _FIRST_SYNC_LIMIT:
            effective_limit = _FIRST_SYNC_LIMIT
            log.debug("First sync for %s, limiting to %d messages", chat_name, effective_limit)

        try:
            count = await fetch_history(
                client,
                entity,
                limit=effective_limit,
                db=db,
                min_id=last_id,
            )
            results[chat_name] = count
            if on_chat_done:
                on_chat_done(chat_name, count, chat_info.get("msg_count", 0) + count)
        except FloodWaitError as e:
            console.print(
                f"  [yellow]⚠ {chat_name}: rate limited, waiting {e.seconds}s...[/yellow]"
            )
            await asyncio.sleep(e.seconds + random.uniform(1, 3))
            results[chat_name] = 0
        except Exception as e:
            console.print(f"  [red]✗ {chat_name}: {e}[/red]")
            results[chat_name] = 0

        # Anti-ban: sleep with random jitter between chat syncs
        if delay > 0 and idx < total - 1:
            jitter = delay * random.uniform(-0.2, 0.2)
            await asyncio.sleep(delay + jitter)

    return results


async def listen(
    client: TelegramClient,
    chats: list[str | int] | None = None,
    db: MessageDB | None = None,
):
    """Real-time listen for new messages in specified chats (or all chats)."""
    owns_db = db is None
    if db is None:
        db = MessageDB()

    try:
        me = await client.get_me()
        console.print(f"[green]✓[/green] Logged in as [bold]{me.first_name}[/bold] ({me.phone})")
        console.print("[dim]Listening for messages... Press Ctrl+C to stop.[/dim]")

        @client.on(events.NewMessage(chats=chats))
        async def handler(event):
            msg = event.message
            chat = await event.get_chat()
            sender = await event.get_sender()

            chat_name = (
                getattr(chat, "title", None) or getattr(chat, "first_name", None) or "Unknown"
            )
            sender_name = _get_sender_name(sender)
            content = _extract_message_content(msg)
            media_meta = _extract_media_metadata(getattr(msg, "media", None))

            ts = msg.date
            if ts and ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)

            db.insert_message(
                chat_id=chat.id,
                chat_name=chat_name,
                msg_id=msg.id,
                sender_id=msg.sender_id,
                sender_name=sender_name,
                content=content,
                timestamp=ts or datetime.now(timezone.utc),
                raw_json=media_meta,
            )

            time_str = ts.strftime("%H:%M:%S") if ts else "??:??:??"
            console.print(
                f"[dim]{time_str}[/dim] [cyan]{chat_name}[/cyan] | "
                f"[bold]{sender_name or 'Unknown'}[/bold]: {content[:200]}"
            )

        status = "disconnected"
        try:
            await client.run_until_disconnected()
        except KeyboardInterrupt:
            status = "stopped"
            console.print("\n[yellow]Stopped listening.[/yellow]")
        finally:
            db_count = db.count()
            console.print(f"[green]Total messages in DB: {db_count}[/green]")
        return status
    finally:
        if owns_db:
            db.close()
