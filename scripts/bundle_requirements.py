"""Standalone-only requirements on HA-MCP's direct dependency edges."""

STANDALONE_ONLY_EXTRAS = {
    # FastMCP's embedded session store uses the memory backend.
    "py-key-value-aio": frozenset({"filetree", "keyring"}),
}

# Only the FastMCP CLI uses Cyclopts. The vendored FastMCP client converts
# email-formatted JSON schemas using Pydantic's EmailStr, which needs
# email-validator; the embedded server never performs that conversion.
STANDALONE_ONLY_PACKAGES = frozenset({"cyclopts", "email-validator"})
