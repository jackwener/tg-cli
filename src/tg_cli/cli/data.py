"""Data commands — export, purge."""

import asyncio
import json
import os
import re
import sys

import click
from rich.console import Console
from rich.text import Text

from ..console import console
from ..db import MessageDB
from ._chat import resolve_chat_id_or_print
from ._output import default_structured_format, dump_structured, emit_error, error_payload
from ._sync import sync_chat_and_resolve

_SENDER_COLORS = (
    "cyan",
    "green",
    "magenta",
    "yellow",
    "blue",
    "bright_cyan",
    "bright_green",
)
_MEDIA_PLACEHOLDER_RE = re.compile(
    r"^\[(?:sticker(?:\s.*)?|photo|video|voice|audio|gif|document|file:\s.*|"
    r"location|contact|poll|webpage|media:\s.*)\]$"
)


def _sender_color(msg: dict) -> str:
    key = msg.get("sender_id")
    if key is None:
        key = sum(ord(ch) for ch in (msg.get("sender_name") or "Unknown"))
    return _SENDER_COLORS[abs(int(key)) % len(_SENDER_COLORS)]


def _expand_raw_json(msgs: list[dict]) -> list[dict]:
    """Parse JSON-encoded raw_json strings into objects for structured export."""
    expanded: list[dict] = []
    for msg in msgs:
        item = dict(msg)
        raw = item.get("raw_json")
        if isinstance(raw, str):
            try:
                item["raw_json"] = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                pass
        expanded.append(item)
    return expanded


def _format_export_line_rich(msg: dict) -> Text:
    """Format a single exported message with ANSI colors without Rich markup parsing."""
    ts = (msg.get("timestamp") or "")[:19]
    sender = msg.get("sender_name") or "Unknown"
    reply_id = msg.get("reply_to_msg_id")
    text_value = msg.get("content") or ""

    line = Text()
    line.append(f"[{ts}] ", style="dim")
    line.append(sender, style=f"bold {_sender_color(msg)}")
    if reply_id is not None:
        line.append(f" (↩{reply_id})", style="dim")
    line.append(": ")
    if text_value and _MEDIA_PLACEHOLDER_RE.match(text_value):
        line.append(text_value, style="italic yellow")
    else:
        line.append(text_value)
    return line


@click.group("data")
def data_group():
    """Data management commands (registered at top-level)."""


@data_group.command("export")
@click.argument("chat")
@click.option("-f", "--format", "fmt", type=click.Choice(["text", "json", "yaml"]), default="text")
@click.option("-o", "--output", "output_file", help="Output file path")
@click.option("--hours", type=int, help="Only export last N hours")
@click.option("-n", "--limit", type=int, default=None, help="Max messages to fetch/export")
@click.option(
    "--offline",
    "--no-sync",
    "offline",
    is_flag=True,
    help="Read local cache only without syncing from Telegram",
)
def export(
    chat: str,
    fmt: str,
    output_file: str | None,
    hours: int | None,
    limit: int | None,
    offline: bool,
):
    """Export messages from CHAT (ID, @username, username, or name).

    Automatically resolves and incrementally syncs from Telegram unless --offline is set.
    """
    with MessageDB() as db:
        matches = db.find_chats(chat)
        if len(matches) > 1:
            resolve_chat_id_or_print(db, chat)
            return
        local_chat_id = matches[0]["chat_id"] if matches else None

    chat_id = local_chat_id
    if not offline:
        fetch_limit = limit if limit is not None else 5000
        try:
            chat_id, _ = asyncio.run(sync_chat_and_resolve(chat, limit=fetch_limit))
        except Exception as exc:
            if local_chat_id is not None:
                console.print(
                    f"[yellow]⚠ Could not sync '{chat}' from Telegram ({exc}); "
                    "exporting local cache.[/yellow]"
                )
            else:
                if emit_error(
                    "chat_not_found",
                    f"Could not find or sync chat '{chat}': {exc}",
                    as_json=fmt == "json",
                    as_yaml=fmt == "yaml",
                ):
                    raise SystemExit(1) from None
                console.print(f"[red]Could not find or sync chat '{chat}': {exc}[/red]")
                return
    elif chat_id is None:
        with MessageDB() as db:
            chat_id = resolve_chat_id_or_print(db, chat)
            if chat_id is None:
                return

    export_limit = limit if limit is not None else 100000
    with MessageDB() as db:
        msgs = db.get_recent(chat_id=chat_id, hours=hours, limit=export_limit)

    if not msgs:
        structured_fmt = (
            fmt
            if fmt in {"json", "yaml"}
            else default_structured_format(as_json=False, as_yaml=False)
        )
        if structured_fmt in {"json", "yaml"} and output_file is None:
            payload = error_payload("no_messages", f"No messages found for '{chat}'.")
            click.echo(dump_structured(payload, fmt=structured_fmt))
            raise SystemExit(1) from None
        console.print(f"[yellow]No messages found for '{chat}'.[/yellow]")
        return

    if fmt in {"json", "yaml"}:
        content = dump_structured(_expand_raw_json(msgs), fmt=fmt)
    else:
        lines = []
        for msg in msgs:
            ts = (msg.get("timestamp") or "")[:19]
            sender = msg.get("sender_name") or "Unknown"
            reply_id = msg.get("reply_to_msg_id")
            reply_suffix = f" (↩{reply_id})" if reply_id is not None else ""
            text = msg.get("content") or ""
            lines.append(f"[{ts}] {sender}{reply_suffix}: {text}")
        content = "\n".join(lines)

    if output_file:
        with open(output_file, "w", encoding="utf-8") as f:
            f.write(content)
        console.print(f"[green]✓[/green] Exported {len(msgs)} messages to {output_file}")
    elif fmt == "text" and sys.stdout.isatty() and not os.getenv("NO_COLOR"):
        stdout_console = Console(markup=False, soft_wrap=True)
        for msg in msgs:
            stdout_console.print(_format_export_line_rich(msg))
    else:
        click.echo(content)


@data_group.command("purge")
@click.argument("chat")
@click.option("-y", "--yes", is_flag=True, help="Skip confirmation")
def purge(chat: str, yes: bool):
    """Delete all stored messages for CHAT."""
    with MessageDB() as db:
        chat_id = resolve_chat_id_or_print(db, chat)
        if chat_id is None:
            return

        if not yes:
            count = db.count(chat_id)
            if not click.confirm(f"Delete {count} messages from chat {chat_id}?"):
                return

        deleted = db.delete_chat(chat_id)
    console.print(f"[green]✓[/green] Deleted {deleted} messages")
