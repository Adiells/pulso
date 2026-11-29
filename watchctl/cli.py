"""``watch`` command-line entry point (scaffold placeholder).

Wave 1 replaces this with the real CLI; for now it only resolves the entry
point declared in ``pyproject.toml`` so the installed script is usable.
"""

from __future__ import annotations

import argparse

from watchctl import __version__


def main(argv: list[str] | None = None) -> int:
    """Run the ``watch`` CLI."""
    parser = argparse.ArgumentParser(
        prog="watch",
        description="Control the WearPro c63C2 smartwatch.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.parse_args(argv)
    parser.print_help()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
