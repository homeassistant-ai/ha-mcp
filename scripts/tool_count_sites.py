"""The places the repository states the tool count or the minimum Home Assistant
version, and writing them there.

``extract_tools.py`` writes them in the run that writes the tool catalog
(``sync-tool-docs.yml``), so nobody types either number there by hand.
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# The file, and the number by the words around it.
COUNT_SITES: dict[str, tuple[str, ...]] = {
    "docs/tool-discovery.md": (
        r"(?<=catalog \(~)\d+(?= tools\))",
        r"(?<=instead of )\d+(?=\.)",
    ),
    ".env.example": (r"(?<=catalog \(~)\d+(?= tools\))",),
    "docs/FAQ.md": (r"(?<=\| )\d+(?= comprehensive tools \|)",),
    "site/src/pages/faq.astro": (r"(?<=>)\d+(?= comprehensive tools<)",),
    "site/src/pages/index.astro": (r"\d+(?= tools across \d+ categories)",),
    "site/src/scripts/setup-wizard/client-configs.js": (r"(?<=adds )\d+(?= tools)",),
    "site/src/scripts/setup-wizard/ui-clients.js": (r"(?<=all )\d+(?= tools at once)",),
    "tests/uat/stories/TODO.md": (r"\d+(?=-tool codebase)",),
}

# The same for the minimum version, which can be a beta (``2026.12.0b0``). The
# site, built from the stable tag, reads ``hacs.json`` itself.
MINIMUM_SITES: dict[str, tuple[str, ...]] = {
    "README.md": (
        r"(?<=You need \*\*Home Assistant )[\w.]+(?= or newer)",
        r"(?<=HA-MCP needs Home Assistant )[\w.]+(?= or newer)",
    ),
    "docs/FAQ.md": (r"(?<=recommended, Home Assistant )[\w.]+(?= or newer)",),
    "docs/in-process-server.md": (
        r"(?<=The minimum is Home Assistant )[\w.]+(?=\.\s)",
    ),
}


def minimum_home_assistant() -> str:
    """The oldest Home Assistant the stable release installs on. ``hacs.json``
    can already hold the next release's."""
    config = (REPO_ROOT / "homeassistant-addon/config.yaml").read_text(encoding="utf-8")
    (minimum,) = re.findall(r'^homeassistant: "?([\w.]+)"?$', config, re.MULTILINE)
    return str(minimum)


def update_counts(count: int, relative: str, *, content: str | None = None) -> str:
    """The file at ``relative`` with ``count`` at each of its ``COUNT_SITES``."""
    return _write(str(count), relative, COUNT_SITES[relative], content)


def update_minimum(minimum: str, relative: str, *, content: str | None = None) -> str:
    """The file at ``relative`` with ``minimum`` at each of its ``MINIMUM_SITES``."""
    return _write(minimum, relative, MINIMUM_SITES[relative], content)


def _write(
    value: str, relative: str, patterns: tuple[str, ...], content: str | None
) -> str:
    """A site whose words are gone fails instead of being skipped."""
    text = (
        content
        if content is not None
        else (REPO_ROOT / relative).read_text(encoding="utf-8")
    )
    for pattern in patterns:
        text, found = re.subn(pattern, value, text)
        if not found:
            raise ValueError(
                f"{relative} no longer has the words {pattern!r} looks for; "
                "update scripts/tool_count_sites.py"
            )
    return text
