"""MCP Client module."""

from ha_mcp._vendor.mcp.client._input_required import InputRequiredRoundsExceededError
from ha_mcp._vendor.mcp.client._middleware import ClientMiddleware, NotificationFilter
from ha_mcp._vendor.mcp.client._transport import Transport
from ha_mcp._vendor.mcp.client.caching import (
    CacheConfig,
    CacheEntry,
    CacheKey,
    CacheMode,
    InMemoryResponseCacheStore,
    ResponseCacheStore,
)
from ha_mcp._vendor.mcp.client.client import Client
from ha_mcp._vendor.mcp.client.context import ClientRequestContext
from ha_mcp._vendor.mcp.client.extension import (
    ClaimContext,
    ClientExtension,
    NotificationBinding,
    ResultClaim,
    UnexpectedClaimedResult,
    advertise,
)
from ha_mcp._vendor.mcp.client.session import ClientSession, IncomingMessage
from ha_mcp._vendor.mcp.shared._middleware import MCPMessage, SendNext

__all__ = [
    "CacheConfig",
    "CacheEntry",
    "CacheKey",
    "CacheMode",
    "ClaimContext",
    "Client",
    "ClientExtension",
    "ClientMiddleware",
    "ClientRequestContext",
    "ClientSession",
    "IncomingMessage",
    "InMemoryResponseCacheStore",
    "InputRequiredRoundsExceededError",
    "MCPMessage",
    "NotificationBinding",
    "NotificationFilter",
    "ResponseCacheStore",
    "ResultClaim",
    "SendNext",
    "Transport",
    "UnexpectedClaimedResult",
    "advertise",
]
