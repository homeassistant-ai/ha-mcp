"""Supervisor store calls for the HAOS image bake.

A store reload makes Supervisor pull every repository again, with no timeout
on the git fetch, so the bake reloads only where Supervisor lacks an app.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from .supervisor_logs import log_supervisor_tail
else:
    from supervisor_logs import log_supervisor_tail

if TYPE_CHECKING:
    from .build_image import HAWebSocket

LOG = logging.getLogger("haos_image_build")


class RepositoryAddError(RuntimeError):
    """Supervisor did not add an app repository."""


def add_repository(ws: HAWebSocket, repo_url: str) -> None:
    """Register an app repository with the Supervisor store.

    Adding one that HAOS already ships counts as success. Supervisor clones the
    repository inside this call with no timeout on git, so a stalled download
    never answers and its git keeps running in the VM: build again on a fresh
    one rather than add the repository there a second time.
    """
    LOG.info("Adding app repository %s", repo_url)
    try:
        ws.supervisor_api(
            "/store/repositories",
            method="post",
            data={"repository": repo_url},
            timeout=120.0,
        )
    except (RuntimeError, TimeoutError) as e:
        if "already in the store" in str(e):
            LOG.info("Repository %s already registered, continuing", repo_url)
            return
        log_supervisor_tail(ws._base_url, ws._credentials.access_token)
        raise RepositoryAddError(f"Supervisor did not add {repo_url}: {e!r}") from e


def reload_store(ws: HAWebSocket) -> None:
    """Pull every store repository again and rescan the local apps. On a
    timeout, Supervisor's log says which repository it was still fetching."""
    try:
        ws.supervisor_api("/store/reload", method="post", timeout=120.0)
    except TimeoutError:
        log_supervisor_tail(ws._base_url, ws._credentials.access_token)
        raise


def ensure_listed(ws: HAWebSocket, slug: str) -> None:
    """Supervisor lists the apps staged before boot as it starts; reload only
    for one it does not list."""
    try:
        ws.supervisor_api(f"/store/addons/{slug}", method="get", timeout=30.0)
    except RuntimeError:
        reload_store(ws)
