"""Write a staged app repository into a directory, replacing an earlier staging."""

from __future__ import annotations

import shutil
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path


def _clear(out: Path, marker: str) -> None:
    """Empty a previous staging of ``out``, keeping its ``.git``."""
    leftovers = [child for child in out.iterdir() if child.name != ".git"]
    manifest = out / "repository.yaml"
    if leftovers and not (
        manifest.is_file() and manifest.read_text().startswith(marker)
    ):
        sys.exit(
            f"{out} is not an earlier staging of this script; refusing to empty it"
        )
    for child in leftovers:
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()


def replace_staging(
    out: Path, repo_root: Path, marker: str, stage: Callable[[Path], None]
) -> None:
    """Fill ``out`` through ``stage``; ``marker`` opens a staging's repository.yaml."""
    if out.is_relative_to(repo_root):
        sys.exit(f"{out} is inside the checkout it copies; stage outside it")
    out.mkdir(parents=True, exist_ok=True)
    # Build first, so a failed staging leaves the previous one in place.
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        stage(Path(tmp))
        _clear(out, marker)
        for child in Path(tmp).iterdir():
            shutil.move(child, out / child.name)
