"""Write the stable app's CHANGELOG.md from the root one, each release heading
as ``## <version>`` followed by a ``_Released <date>_`` line: Home Assistant
cuts an app update's release notes at the line that is exactly the version
(``async_release_notes`` in ``homeassistant/components/hassio/update.py``,
#3301).

Usage: python3 scripts/app_changelog.py CHANGELOG.md homeassistant-addon/CHANGELOG.md <version>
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
    source, target, version = sys.argv[1:]
    text = app_changelog(Path(source).read_text(encoding="utf-8"))
    Path(target).write_text(text, encoding="utf-8")
    if not re.search(rf"^## {re.escape(version)}$", text, re.MULTILINE):
        # The tag is already pushed, so warn rather than fail the release.
        print(
            f"::warning::{target} has no '## {version}' heading: Home Assistant "
            "shows the whole changelog as this update's release notes"
        )
