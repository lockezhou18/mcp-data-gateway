"""dgw — gateway operator CLI.

Subcommand dispatcher for utilities that don't belong in the launch
script. Today: ``dgw lint``. Future: ``dgw probe``, ``dgw scaffold``.

Usage::

    dgw lint [paths...]      # source linter (catches bugs caught twice)
    dgw lint --strict        # warnings → exit 1

The console script ``dgw`` is wired in pyproject.toml's [project.scripts].
"""
from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]

    parser = argparse.ArgumentParser(
        prog="dgw",
        description="data-gateway-mcp operator CLI",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("lint", help="Lint source-protocol adapters", add_help=False)

    if not argv:
        parser.print_help()
        return 2
    cmd = argv[0]
    rest = argv[1:]

    if cmd == "lint":
        from . import lint
        return lint.main(rest)
    elif cmd in ("-h", "--help"):
        parser.print_help()
        return 0
    else:
        print(f"dgw: unknown subcommand {cmd!r}", file=sys.stderr)
        parser.print_help(sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
