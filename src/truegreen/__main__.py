"""CLI entrypoint for `python -m truegreen`."""

from __future__ import annotations

from .matrix import main


if __name__ == "__main__":
    raise SystemExit(main())
