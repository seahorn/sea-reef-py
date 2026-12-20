"""sea-reef: a store of verification goals and the claims made about them."""

from __future__ import annotations

from collections.abc import Sequence

__version__ = "0.1.0"


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for sea-reef."""
    try:
        from sea_reef.cli import main as cli_main

        return cli_main(argv)
    except KeyboardInterrupt:
        return 130
