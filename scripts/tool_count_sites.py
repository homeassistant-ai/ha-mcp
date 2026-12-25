"""The places the repository states the tool count, and writing it there.

``extract_tools.py`` writes them in the run that writes the tool catalog
(``sync-tool-docs.yml``), so a new tool needs no number typed by hand anywhere.
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# The file, and the number by the words around it.
COUNT_SITES: dict[str, tuple[str, ...]] = {
    "README.md": (r"(?<=catalog \(~)\d+(?= tools\))", r"(?<=instead of )\d+(?=\.)"),
    ".env.example": (r"(?<=catalog \(~)\d+(?= tools\))",),
    "docs/FAQ.md": (r"(?<=\| )\d+(?= comprehensive tools \|)",),
    "site/src/pages/faq.astro": (r"(?<=>)\d+(?= comprehensive tools<)",),
    "site/src/pages/index.astro": (r"\d+(?= tools across \d+ categories)",),
    "site/src/scripts/setup-wizard/client-configs.js": (r"(?<=adds )\d+(?= tools)",),
    "site/src/scripts/setup-wizard/ui-clients.js": (r"(?<=all )\d+(?= tools at once)",),
    "tests/uat/stories/TODO.md": (r"\d+(?=-tool codebase)",),
}


def update_counts(count: int, relative: str, *, content: str | None = None) -> str:
    """The file at ``relative`` with ``count`` written at each of its
    ``COUNT_SITES``; a site whose words are gone fails instead of being skipped."""
    text = (
        content
        if content is not None
        else (REPO_ROOT / relative).read_text(encoding="utf-8")
    )
    for pattern in COUNT_SITES[relative]:
        text, found = re.subn(pattern, str(count), text)
        if not found:
            raise ValueError(
                f"{relative} no longer states the tool count where "
                f"{pattern!r} looks for it; update COUNT_SITES"
            )
    return text
