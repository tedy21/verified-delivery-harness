"""What every pipeline needs, whoever the client is."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any


def git_commit(repo: Path) -> tuple[str, bool]:
    try:
        sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                             check=True).stdout.strip()
        dirty = bool(subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True,
                                    text=True).stdout.strip())
        return sha, dirty
    except (OSError, subprocess.CalledProcessError):
        return "0" * 40, True


ClientFactory = Callable[[str, str], Any]  # (mcp_url, token) -> WorldClient-like


def _save_catalog(client: Any, path: Path) -> None:
    """Ask a WorldClient to save its tools/list (with output schemas) as run evidence; others are left alone."""
    if hasattr(client, "catalog_path"):
        client.catalog_path = path


def app_class(module: Any) -> Any:
    """The app in a hand-written product's app/desk.py, whatever it is called: the one class there that takes deliveries."""
    own = [c for c in vars(module).values() if isinstance(c, type) and c.__module__ == module.__name__ and callable(getattr(c, "handle", None))]
    if len(own) != 1:
        raise TypeError(f"app/desk.py must hold exactly one class with a handle method, found {len(own)}")
    return own[0]
