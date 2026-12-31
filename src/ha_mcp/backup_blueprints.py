"""Blueprint backups (#2329): ``blueprint_<domain>`` for each domain that keeps them.

``ha_manage_blueprints`` can unlink a blueprint file that Core will not rebuild
(``action="delete"``) or overwrite one (``action="save"``), so the pre-write
snapshot is the only way back. The id is the blueprint's path inside
``blueprints/<domain>/`` (e.g. ``user/motion.yaml``) and the snapshot holds the
raw YAML text: Core stores blueprints as files, and ``blueprint/save`` takes the
same text back.
"""

from __future__ import annotations

import re
from functools import partial
from typing import Any

from .backup_diff import _TEXT_KIND
from .backup_engine.handlers import (
    DomainHandler,
    HandlerFamily,
)
from .tools.blueprint_sources import resolve_blueprint_source


async def _fetch_blueprint(client: Any, path: str, domain: str) -> Any:
    """Fetch a blueprint's YAML for snapshotting, best copy first.

    Delegates to the shared tier ladder in ``tools.blueprint_sources`` — the
    one ``ha_manage_blueprints(action="get")`` falls back to — but only its
    installed-file tiers: the embedded read, the component's ``blueprint_get``
    text, and the tools entry's ``read_file``. The ``source_url`` re-fetch
    ``get`` may fall back to is deliberately NOT a snapshot source: it is what
    the author publishes now, so a restore from it could silently write
    different YAML than the delete or overwrite destroyed.

    ``None`` means there is nothing to snapshot (no installed-file tier could
    serve it); the decorator logs that skip and the write proceeds
    un-backed-up, which is the best-effort contract.
    """
    found = await resolve_blueprint_source(client, domain, path, source_url=None)
    return found.text


async def _restore_blueprint(client: Any, path: str, config: Any, domain: str) -> Any:
    """Re-install a captured blueprint via ``blueprint/save``."""
    message: dict[str, Any] = {
        "type": "blueprint/save",
        "domain": domain,
        "path": path,
        "yaml": str(config),
        "allow_override": True,
    }
    return await client.run_ws_command(message) or {}


# A blueprint domain becomes a directory name in the snapshot's file reads, so
# only one that is a single plain name gets a handler (HA-MCP's path jail).
_BLUEPRINT_SNAPSHOT_DOMAIN = re.compile(r"blueprint_(\w+)", re.ASCII)
_PATTERN = "blueprint_<domain>"


def _handler(domain: str) -> DomainHandler | None:
    match = _BLUEPRINT_SNAPSHOT_DOMAIN.fullmatch(domain)
    if match is None:
        return None
    return DomainHandler(
        domain,
        partial(_fetch_blueprint, domain=match[1]),
        partial(_restore_blueprint, domain=match[1]),
        kind=_TEXT_KIND,
    )


async def _domains(_client: Any) -> list[str]:
    # The tools ask Core, through the component, which domains keep blueprints.
    # The pattern is listed here, not as the family's placeholder, to keep its
    # sorted place among the domains.
    return [_PATTERN]


FAMILY = HandlerFamily(_handler, _domains)
