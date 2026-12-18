"""Logging configuration for pepsicode Python."""

from __future__ import annotations

import logging
import sys

from pepsicode.config import PEPSI_CODE_DIR

LOG_FILE = PEPSI_CODE_DIR / "pepsicode.log"
CONSOLE_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
FILE_FORMAT = "%(asctime)s [%(levelname)s] %(name)s %(filename)s:%(lineno)d: %(message)s"


def setup_logging(level: str = "WARNING", log_to_file: bool = True, log_to_console: bool = True) -> logging.Logger:
    log_level = getattr(logging, level.upper(), logging.WARNING)
    if log_to_file:
        PEPSI_CODE_DIR.mkdir(parents=True, exist_ok=True)
    root_logger = logging.getLogger("pepsicode")
    root_logger.setLevel(log_level)
    root_logger.propagate = False
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)
        handler.close()
    if log_to_file:
        fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter(FILE_FORMAT))
        root_logger.addHandler(fh)
    if log_to_console:
        ch = logging.StreamHandler(sys.stderr)
        ch.setLevel(log_level)
        ch.setFormatter(logging.Formatter(CONSOLE_FORMAT))
        root_logger.addHandler(ch)
    if not root_logger.handlers:
        root_logger.addHandler(logging.NullHandler())
    for noisy_lib in ("urllib3", "httpx", "openai"):
        logging.getLogger(noisy_lib).setLevel(logging.WARNING)
    root_logger.info("Logging initialized (level=%s, file=%s, console=%s)", level, log_to_file, log_to_console)
    return root_logger


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"pepsicode.{name}")
