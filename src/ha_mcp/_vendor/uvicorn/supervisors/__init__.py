from __future__ import annotations

from typing import TYPE_CHECKING

from ha_mcp._vendor.uvicorn.supervisors.basereload import BaseReload
from ha_mcp._vendor.uvicorn.supervisors.multiprocess import Multiprocess

if TYPE_CHECKING:
    ChangeReload: type[BaseReload]
else:
    try:
        from ha_mcp._vendor.uvicorn.supervisors.watchfilesreload import WatchFilesReload as ChangeReload
    except ImportError:  # pragma: no cover
        from ha_mcp._vendor.uvicorn.supervisors.statreload import StatReload as ChangeReload

__all__ = ["Multiprocess", "ChangeReload"]
