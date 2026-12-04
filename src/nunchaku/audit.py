"""Append audit events without letting the file grow forever.

Gateway and runner write this file from different processes, so the rotation is
best-effort: a concurrent append may land between the read and the rewrite.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

MAX_BYTES = 256_000
KEEP_LINES = 200


def append(path: Path, record: dict[str, Any], *, max_bytes: int = MAX_BYTES,
           keep: int = KEEP_LINES) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    if path.stat().st_size > max_bytes:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-keep:]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
