"""Module entry point for `python -m sea_reef`."""

from __future__ import annotations

if __name__ == "__main__":
    try:
        from sea_reef import main

        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
