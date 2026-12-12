"""Standalone-only requirements on HA-MCP's direct dependency edges."""

# The vendored FastMCP client converts email-formatted JSON schemas using
# Pydantic's EmailStr. The embedded server never performs that conversion.
STANDALONE_ONLY_EXTRAS = {
    "pydantic": frozenset({"email"}),
    # FastMCP's embedded session store uses the memory backend.
    "py-key-value-aio": frozenset({"filetree", "keyring"}),
}

# Only the FastMCP CLI uses Cyclopts.
STANDALONE_ONLY_PACKAGES = frozenset({"cyclopts"})
