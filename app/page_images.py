"""Identify explicit, numbered screenshots of one multi-page document."""
from __future__ import annotations

import re
from pathlib import Path


_PAGE_NAME = re.compile(r"^page-(\d+)$", re.IGNORECASE)
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}


def numbered_page_groups(directory: Path) -> list[tuple[Path, ...]]:
    """Return unambiguous page-001..N image series in one directory."""
    numbered: dict[int, list[Path]] = {}
    try:
        paths = directory.iterdir()
        for path in paths:
            match = _PAGE_NAME.fullmatch(path.stem)
            if path.is_file() and path.suffix.lower() in _IMAGE_SUFFIXES and match:
                numbered.setdefault(int(match.group(1)), []).append(path)
    except OSError:
        return []

    if len(numbered) < 2 or sorted(numbered) != list(range(1, max(numbered) + 1)):
        return []
    if any(len(paths) != 1 for paths in numbered.values()):
        return []
    return [tuple(numbered[index][0] for index in sorted(numbered))]


def numbered_page_group(path: Path) -> tuple[Path, ...] | None:
    """Return a complete page series only when called through its first page."""
    match = _PAGE_NAME.fullmatch(path.stem)
    if not match or int(match.group(1)) != 1:
        return None
    for group in numbered_page_groups(path.parent):
        if group[0] == path:
            return group
    return None
