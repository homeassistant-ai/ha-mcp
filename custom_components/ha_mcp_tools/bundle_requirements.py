"""Dependency extras used by standalone HA-MCP clients and omitted when embedded."""

# The vendored FastMCP client converts email-formatted JSON schemas using
# Pydantic's EmailStr. The embedded server never performs that conversion.
STANDALONE_ONLY_EXTRAS = {"pydantic": frozenset({"email"})}
