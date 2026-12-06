"""Write the stable app's CHANGELOG.md from the root one, each release heading
reduced to its version, followed by a ``_Released <date>_`` line.

Home Assistant shows an app update's release notes from the line that is
exactly ``#* <latest version>`` (any number of ``#``, then a space) to the next
line starting with ``#* <installed version>``, or to the end when none follows,
and the whole changelog when the latest line is missing or either version is
unknown (``SupervisorAddonUpdateEntity.async_release_notes`` in
``homeassistant/components/hassio/update.py``). The root changelog's
``## v9.4.0 (2026-12-03)`` headings match neither, so every app update showed
every release since the first (#3301).

Usage: python3 scripts/app_changelog.py CHANGELOG.md homeassistant-addon/CHANGELOG.md
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

# A release heading as templates/CHANGELOG.md.j2 renders it.
_HEADING = re.compile(r"^## v(\S+) \((\d{4}-\d{2}-\d{2})\)$", re.MULTILINE)


def app_changelog(changelog: str) -> str:
    return _HEADING.sub(r"## \1\n\n_Released \2_", changelog)


if __name__ == "__main__":
    source, target = sys.argv[1:]
    text = Path(source).read_text(encoding="utf-8")
    Path(target).write_text(app_changelog(text), encoding="utf-8")
