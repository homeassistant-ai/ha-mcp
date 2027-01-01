"""Errors the Home Assistant clients raise."""

from typing import Any

import httpx

from .._vendor.websockets.exceptions import (
    ConnectionClosed,
    InvalidProxyStatus,
    InvalidStatus,
    WebSocketException,
)
from ..error_wording import config_resource_not_found


class HomeAssistantError(Exception):
    """Base exception for Home Assistant API errors."""


class HomeAssistantConnectionError(HomeAssistantError):
    """Connection error to Home Assistant."""

    @property
    def timed_out(self) -> bool:
        """Whether the transport reported a timeout while awaiting Home Assistant."""
        cause = self.__cause__
        if isinstance(cause, HomeAssistantConnectionError):
            return cause.timed_out
        return isinstance(
            cause, (TimeoutError, httpx.TimeoutException, HomeAssistantCommandTimeout)
        )

    @property
    def closed_after_send(self) -> bool:
        """For a WebSocket command: whether the connection was lost once the command
        was, or may have been, sent. A command that stops Home Assistant or this
        server ends so when it worked."""
        return not isinstance(self, HomeAssistantCommandNotSent) and not self.timed_out


class HomeAssistantResponseTooLarge(HomeAssistantConnectionError):
    """A WebSocket closed because a message exceeded its size limit."""


def websocket_close_error_type(
    close: BaseException | None,
) -> type[HomeAssistantConnectionError]:
    """Either peer can close with 1009 when a message exceeds its size limit."""
    if isinstance(close, ConnectionClosed) and any(
        frame and frame.code == 1009 for frame in (close.rcvd, close.sent)
    ):
        return HomeAssistantResponseTooLarge
    return HomeAssistantConnectionError


class HomeAssistantNotReached(HomeAssistantConnectionError):
    """An answer that shows the request did not reach Home Assistant: a
    redirect, which the client does not follow."""


class HomeAssistantCommandNotSent(HomeAssistantConnectionError):
    """A WS command that provably never left the process.

    Raised, among others, by the entry guards (socket not ready) of
    ``send_command``, ``subscribe_events``, ``subscribe_command`` and
    ``send_command_collecting``, by ``send_json_message`` when no socket is
    left to send on, and by ``run_ws_command`` when it cannot obtain a
    client (raised from the acquisition error, so a rejected token survives as
    ``__cause__``).
    A subclass of ``HomeAssistantConnectionError``, so broad handlers are unaffected,
    yet a write consumer can catch it FIRST: the write provably never happened, so a
    legacy first fire cannot double-apply. Check ``__cause__`` before such a fallback:
    resending a rejected token over REST adds a 401 toward Home Assistant's IP ban. A
    ``websocket.send()`` failure is NOT this type: it does not prove the frame was
    untransmitted (bytes may already be on the socket when the close surfaces), so
    the WebSocket client's methods re-raise the original exception
    (``run_ws_command`` wraps it in a ``HomeAssistantConnectionError``, the
    original as ``__cause__``) and the consumer treats it as ambiguous. A post-send
    socket close (mid-await) likewise raises a plain ``HomeAssistantConnectionError``
    (the close handler sets it on the pending future), so type alone distinguishes
    never-sent from sent-then-dropped/ambiguous.
    """


class HomeAssistantAuthError(HomeAssistantError):
    """Authentication error with Home Assistant.

    Sibling of ``HomeAssistantAPIError`` (not a subclass). The codebase has
    ``except HomeAssistantAPIError`` sites (ws_waiters polling, among
    others) that deliberately rely on auth errors NOT
    matching so they can propagate to a paired
    ``except (HomeAssistantConnectionError, HomeAssistantAuthError): raise``
    block. Subclassing AuthError under APIError silently swallowed those
    auth errors as part of the local "this entity is not registered yet"
    polling logic. Sites that specifically need to catch both must list
    them explicitly (see ``_get_supervisor_log`` and
    ``_get_system_service_log`` in ``log_sources_supervisor.py``).
    """


class HomeAssistantAdminRequiredError(HomeAssistantAuthError):
    """An admin-only request refused because the token's user is not an admin.

    A REST request is refused locally, never sent: Home Assistant would answer
    401 and count it toward its IP ban (#2546). A service call is refused by
    Home Assistant over WebSocket, where a refusal is not counted.
    """


class HomeAssistantAPIError(HomeAssistantError):
    """API error from Home Assistant."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        response_data: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.response_data = response_data

    @property
    def config_not_found(self) -> bool:
        """Whether Core's config API says the id does not exist: 404 on a read,
        400 "Resource not found" on a delete."""
        return self.status_code == 404 or (
            self.status_code == 400 and config_resource_not_found(self.response_data)
        )


class ConfigRejected(HomeAssistantAPIError):
    """Core's config editor refused an item's config, or the key it was sent
    under (``key_refused``). A 400, as Core's config API answers it."""

    def __init__(
        self,
        message: str,
        errors: list[dict[str, Any]] | None = None,
        *,
        key_refused: bool = False,
    ):
        super().__init__(message, 400, {"errors": errors})
        self.key_refused = key_refused


class SceneIdNotAnEntityError(HomeAssistantAPIError):
    """``scene.<id>`` is no registered entity, while storage key ``<id>`` holds a
    scene. A 404, so a backup snapshot reads the call's target as absent; the
    scene tools report it as a refusal."""

    def __init__(self, identifier: str, storage_key: str):
        super().__init__(
            f"{identifier} is no registered entity, but storage key "
            f"'{storage_key}' holds a scene; pass '{storage_key}' for it",
            status_code=404,
        )
        self.identifier = identifier
        self.storage_key = storage_key


def http_failure_status(error: BaseException) -> int | None:
    """HTTP status of a refused request or WebSocket upgrade, including its cause."""
    if isinstance(error, HomeAssistantAPIError):
        return error.status_code
    if isinstance(error, (httpx.HTTPStatusError, InvalidStatus, InvalidProxyStatus)):
        return error.response.status_code
    if isinstance(error, HomeAssistantConnectionError) and error.__cause__ is not None:
        return http_failure_status(error.__cause__)
    return None


# Stands in for the text of a refusal that came without one.
_NO_REASON = "Home Assistant refused the command without giving a reason"


class HomeAssistantCommandError(HomeAssistantError):
    """WebSocket command returned success=False.

    Raised by ``WebSocketClient.send_command`` when Home Assistant responds
    with ``{type: "result", success: False}``.

    ``code`` carries HA's structured WebSocket error code (the ``code`` field
    of the response ``error`` object — e.g. ``"unknown_command"``,
    ``"invalid_format"``) when available, so routing decisions can key off the
    stable code rather than pattern-matching the human-readable message. It
    defaults to ``None`` for exceptions raised without a code (older raise
    sites, string error payloads, or direct construction in tests), which
    keeps the single-positional-argument constructor backward-compatible.
    A ``TemplateRenderError`` carries Core's ``template_error`` also when Core
    reported the failure as an event, which has no code.

    The ``translation_*`` fields are Core's, when it sent them.
    ``empty_error_message`` marks a refusal whose message was blank, which is
    what a lost Supervisor acknowledgement looks like over Core's bridge.
    """

    def __init__(
        self,
        message: str,
        code: str | None = None,
        *,
        translation_key: str | None = None,
        translation_domain: str | None = None,
        translation_placeholders: dict[str, Any] | None = None,
        empty_error_message: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.translation_key = translation_key
        self.translation_domain = translation_domain
        self.translation_placeholders = translation_placeholders
        self.empty_error_message = empty_error_message

    def reworded(self, message: str) -> HomeAssistantCommandError:
        """The same refusal under another message."""
        return HomeAssistantCommandError(
            message,
            self.code,
            translation_key=self.translation_key,
            translation_domain=self.translation_domain,
            translation_placeholders=self.translation_placeholders,
            empty_error_message=self.empty_error_message,
        )

    def refusal_fields(self) -> dict[str, Any]:
        """Core's code and the native fields it sent beside the message."""
        fields: dict[str, Any] = {"error_code": self.code}
        if self.empty_error_message:
            fields["empty_error_message"] = True
        if self.translation_key is not None:
            fields["translation_key"] = self.translation_key
        if self.translation_domain is not None:
            fields["translation_domain"] = self.translation_domain
        if self.translation_placeholders is not None:
            fields["translation_placeholders"] = self.translation_placeholders
        return fields

    @classmethod
    def from_ws_error(cls, error: Any) -> HomeAssistantCommandError:
        """Core's refusal in its own words, with the native fields it sent."""
        if not isinstance(error, dict):
            return cls(str(error) or _NO_REASON)
        sent = error.get("message")
        message = sent if isinstance(sent, str) else ""
        key, domain, placeholders = (
            error.get(field)
            for field in (
                "translation_key",
                "translation_domain",
                "translation_placeholders",
            )
        )
        return cls(
            message if message.strip() else _NO_REASON,
            error.get("code"),
            translation_key=key if isinstance(key, str) else None,
            translation_domain=domain if isinstance(domain, str) else None,
            translation_placeholders=(
                placeholders if isinstance(placeholders, dict) else None
            ),
            empty_error_message=isinstance(sent, str) and not sent.strip(),
        )


class TemplateRenderError(HomeAssistantCommandError):
    """Core's failure of a ``render_template``: the error it reported, or its
    refusal of the command with Core's own code. ``warnings`` are the template
    warnings Core sent before it."""

    def __init__(
        self,
        message: str,
        code: str | None = "template_error",
        *,
        warnings: list[str] | None = None,
        **native: Any,
    ) -> None:
        super().__init__(message, code, **native)
        self.warnings = warnings or []


class TemplateRenderTimeout(HomeAssistantError):
    """Core sent no verdict on a ``render_template`` within the render's own
    timeout. The socket is healthy, so this is not one of ``NO_ANSWER_ERRORS``.
    ``warnings`` are the template warnings Core sent before."""

    def __init__(self, message: str, warnings: list[str] | None = None) -> None:
        super().__init__(message)
        self.warnings = warnings or []


class HomeAssistantCommandTimeout(HomeAssistantError):
    """WebSocket ``send_command`` timed out waiting for HA's response.

    A missing response is distinct from a command refusal. Callers that
    specifically want to handle the WS round-trip timeout (e.g. short-lived
    waiter cleanup that should swallow a timeout instead of masking the real
    wait result) catch this type directly. Replaces a bare ``Exception("Command timeout")``
    string-match pattern (#1382 Patch76 review).
    """


# Exception classes that are evidence no answer came back from Home Assistant,
# as opposed to Home Assistant answering with a rejection. ``OSError`` covers
# ``ConnectionResetError``; ``WebSocketException`` covers the
# ``ConnectionClosed`` family that ``send_command`` re-raises unwrapped;
# ``HomeAssistantCommandTimeout`` covers a socket that is still open but has
# stopped answering, which leaves a caller just as blind as a closed one. A
# template that sent no verdict (``TemplateRenderTimeout``) is not here: Core
# took the command and the socket answers.
NO_ANSWER_ERRORS = (
    HomeAssistantConnectionError,
    HomeAssistantCommandTimeout,
    OSError,
    WebSocketException,
)
