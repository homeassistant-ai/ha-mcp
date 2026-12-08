"""The uvicorn the in-process server runs on: ha-mcp's vendored copy.

Home Assistant loads the shared ``uvicorn`` before ha-mcp's install can
upgrade it on disk, and a server on that copy dropped every connection
(issue #3335, see ``scripts/vendor_uvicorn.py``). The component cannot import
``ha_mcp._vendor`` itself, so it takes these from here.
"""

from ha_mcp._vendor.uvicorn import Config, Server

__all__ = ["Config", "Server"]
