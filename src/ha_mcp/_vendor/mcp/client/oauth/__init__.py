"""OAuth for MCP clients.

Start with `BrowserAuth`, `ClientCredentialsAuth` or `BearerAuth`. Use `OAuthApp` if your application has many
users or shows the authorization URL in its own UI. Subclass `OAuthSteps` to change a step, or call its methods
directly if you store and refresh tokens yourself.
"""

from ha_mcp._vendor.mcp.client.oauth._app import OAuthApp
from ha_mcp._vendor.mcp.client.oauth._bearer import BearerAuth
from ha_mcp._vendor.mcp.client.oauth._browser import authorize_in_browser
from ha_mcp._vendor.mcp.client.oauth._challenge import Challenge
from ha_mcp._vendor.mcp.client.oauth._errors import (
    AuthorizationFailedError,
    AuthorizationRequiredError,
    OAuthError,
    OAuthUnavailableError,
    PreRegistrationRequiredError,
)
from ha_mcp._vendor.mcp.client.oauth._models import (
    AssertionProvider,
    AuthContext,
    AuthorizationRequest,
    AuthorizationResult,
    AuthorizationServerMetadata,
    AuthStatus,
    Discovery,
    PendingAuthorization,
    RefreshFailure,
    RegisteredClient,
    StoredTokens,
    Tokens,
)
from ha_mcp._vendor.mcp.client.oauth._settings import (
    Grant,
    GrantContext,
    ServerSettings,
    ServerSettingsLookup,
    StepContext,
    client_credentials,
    issuer_hash,
    jwt_bearer,
)
from ha_mcp._vendor.mcp.client.oauth._single_user import BrowserAuth, ClientCredentialsAuth
from ha_mcp._vendor.mcp.client.oauth._steps import OAuthSteps
from ha_mcp._vendor.mcp.client.oauth._stores import FileOAuthStore, InMemoryOAuthStore, OAuthStore, StoreKey
from ha_mcp._vendor.mcp.client.oauth._user_auth import AuthorizationHandler, UserAuth

__all__ = [
    "AssertionProvider",
    "AuthContext",
    "AuthStatus",
    "AuthorizationFailedError",
    "AuthorizationHandler",
    "AuthorizationRequest",
    "AuthorizationRequiredError",
    "AuthorizationResult",
    "AuthorizationServerMetadata",
    "BearerAuth",
    "BrowserAuth",
    "Challenge",
    "ClientCredentialsAuth",
    "Discovery",
    "FileOAuthStore",
    "Grant",
    "GrantContext",
    "InMemoryOAuthStore",
    "OAuthApp",
    "OAuthError",
    "OAuthSteps",
    "OAuthStore",
    "OAuthUnavailableError",
    "PendingAuthorization",
    "PreRegistrationRequiredError",
    "RefreshFailure",
    "RegisteredClient",
    "ServerSettings",
    "ServerSettingsLookup",
    "StepContext",
    "StoreKey",
    "StoredTokens",
    "Tokens",
    "UserAuth",
    "authorize_in_browser",
    "client_credentials",
    "issuer_hash",
    "jwt_bearer",
]
