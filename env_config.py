"""Load simple KEY=VALUE settings from the project-local .env file."""

from __future__ import annotations

import os
from collections.abc import Collection
from pathlib import Path


def load_env(path: str | Path | None = None, *, keys: Collection[str] | None = None) -> None:
    env_file = Path(path) if path is not None else Path(__file__).with_name(".env")
    if not env_file.is_file():
        return

    for raw_line in env_file.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = (part.strip() for part in line.split("=", 1))
        if not name or not name.isidentifier():
            continue
        if keys is not None and name not in keys:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(name, value)
