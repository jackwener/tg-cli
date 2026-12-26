"""Let positional CHAT arguments be negative numeric Telegram IDs.

Click treats any token starting with "-" as an option, so "tg history -1002059364160"
fails with "No such option: -1". NegativeIdCommand moves bare negative integers
("-100...") out of option parsing by placing every positional argument after a "--"
separator, while leaving option values such as "-n -1" untouched.
"""

from __future__ import annotations

import re

import click

_NEGATIVE_INT = re.compile(r"-\d+")


def _option_arity(command: click.Command, ctx: click.Context) -> dict[str, int]:
    """Map every option spelling to the number of value tokens it consumes."""
    arity: dict[str, int] = {}
    for param in command.get_params(ctx):
        if not isinstance(param, click.Option):
            continue
        takes = 0 if (param.is_flag or param.count) else param.nargs
        for spelling in (*param.opts, *param.secondary_opts):
            arity[spelling] = takes
    return arity


def separate_negative_ids(command: click.Command, ctx: click.Context, args: list[str]) -> list[str]:
    """Return args with positional arguments moved behind "--" when needed."""
    arity = _option_arity(command, ctx)
    options: list[str] = []
    positionals: list[str] = []
    found = False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            positionals.extend(args[i + 1 :])
            break
        if arg.startswith("-") and arg != "-" and not _NEGATIVE_INT.fullmatch(arg):
            options.append(arg)
            name, eq, _ = arg.partition("=")
            if arg.startswith("--"):
                takes = 0 if eq else arity.get(name, 0)
            elif arg in arity:
                takes = arity[arg]
            else:
                takes = 0  # attached value such as -n5, or a flag cluster
            for _ in range(takes):
                if i + 1 < len(args):
                    i += 1
                    options.append(args[i])
            i += 1
            continue
        if _NEGATIVE_INT.fullmatch(arg):
            found = True
        positionals.append(arg)
        i += 1
    if not found:
        return args
    return [*options, "--", *positionals]


class NegativeIdCommand(click.Command):
    """Command that accepts negative numeric IDs as positional arguments."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        return super().parse_args(ctx, separate_negative_ids(self, ctx, list(args)))
