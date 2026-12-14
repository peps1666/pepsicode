"""Run PepsiCode as an ACP stdio server via ``python -m pepsicode.acp``."""

from __future__ import annotations

import argparse

from pepsicode.acp.server import run_acp_stdio


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="pepsicode - Agent Client Protocol (ACP) stdio server")
    parser.add_argument(
        "--log-level",
        default="WARNING",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Set logging level (default: WARNING)",
    )
    parser.add_argument(
        "--cwd",
        default=None,
        help="Default workspace directory when session/new omits cwd",
    )
    args = parser.parse_args(argv)
    return run_acp_stdio(cwd=args.cwd, log_level=args.log_level)


if __name__ == "__main__":
    raise SystemExit(main())
