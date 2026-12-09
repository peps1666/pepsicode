"""Atomic publication for trusted application state."""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any


def atomic_write_text(
    path: str | Path, content: str, *, encoding: str = "utf-8", newline: str | None = None, fsync: bool = False
) -> None:
    """Write beside the destination and publish only after the file is closed."""
    target = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding=encoding, newline=newline, dir=target.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            if fsync:
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(temporary, target)
    except BaseException:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
        raise


def atomic_write_json(
    path: str | Path,
    payload: Any,
    *,
    indent: int | None = 2,
    ensure_ascii: bool = False,
    trailing_newline: bool = True,
    fsync: bool = False,
) -> None:
    content = json.dumps(payload, indent=indent, ensure_ascii=ensure_ascii)
    atomic_write_text(path, content + ("\n" if trailing_newline else ""), fsync=fsync)
