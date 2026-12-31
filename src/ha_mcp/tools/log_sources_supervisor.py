"""Supervisor-backed log sources served by ``ha_get_logs``.

App (add-on) container logs and the Supervisor-managed system services.
Separate from ``log_sources`` because these two reach Home Assistant through
Supervisor rather than Core, and carry the whole token/role error vocabulary
that follows from it. Mixed into ``LogTools`` (``tools_logs``).

Split out of ``tools_utility`` under `.gemini/styleguide.md` § Tool
Consolidation and Module Size.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal, NoReturn

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from .._version import is_running_in_addon
from ..client.error_log_journald import JournaldFetch, JournaldPage, range_header
from ..client.journal_window import (
    WindowRestart,
    fetch_range,
    parse_window_token,
    read_logs_page,
    read_logs_window,
    window_start,
)
from ..client.rest.logs import MIN_LOG_WINDOW_LINES
from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantConnectionError,
)
from ..errors import ErrorCode, create_error_response
from .helpers import exception_to_structured_error, raise_tool_error
from .log_common import (
    DEFAULT_LOG_LIMIT,
    MAX_LIMIT,
    SUPERVISOR_SEARCH_WINDOW_LINES,
    _addon_auth_error_suggestions,
    _coerce_limit,
)
from .supervisor_log_reader import (
    component_journal_page,
    format_params,
    journal_fallback_warning,
    journal_name,
    proxy_refused_path,
)


class SupervisorLogSourcesMixin:
    """App (add-on) and system-service logs, fetched through Supervisor.

    ``_client`` is supplied by the host class (``LogTools``); this mixin adds
    no state of its own.
    """

    _client: Any

    def _range_reader(
        self, path: str, warnings: list[str], log_format: str | None = None
    ) -> JournaldFetch:
        async def fetch(range_: str) -> JournaldPage:
            page = await component_journal_page(
                self._client,
                journal_name(path),
                whole=True,
                range=range_,
                **format_params(log_format),
            )
            if page is not None:
                return page
            warning = await journal_fallback_warning(
                self._client,
                "the journal range was read through the Supervisor API",
            )
            if warning not in warnings:
                warnings.append(warning)
            return await fetch_range(self._client, path, range_)

        return fetch

    @staticmethod
    def _window_call(
        source: str,
        slug: str,
        hours_back: int,
        limit: int,
        offset: str | None = None,
        log_format: str | None = None,
    ) -> str:
        """A copyable page read of the window, continuing from ``offset`` if given."""
        call = (
            f"ha_get_logs(source={source!r}, slug={slug!r}, "
            f"hours_back={hours_back}, order='oldest', limit={limit}"
        )
        if offset is not None:
            call += f", offset={offset!r}"
        if log_format:
            call += f", log_format={log_format!r}"
        return call + ")"

    async def _journal_page(
        self,
        source: str,
        slug: str,
        path: str,
        hours_back: int | None,
        order: Literal["newest", "oldest"] | None,
        limit: int,
        offset: int | str,
        now: datetime | None,
        log_format: str | None = None,
    ) -> dict[str, Any]:
        """One page of the window, oldest-first, served by the journal and continued by token.

        The first page starts at the window's first entry, or an integer
        ``offset`` entries in. A later page passes the ``next_offset`` token
        back: it carries the window's start, the first entry of the page
        before and a skip from it, so the window does not move between calls.
        The journal serves a window oldest-first only, so ``order='newest'``
        is answered oldest-first with a warning.
        """
        read_at = now or datetime.now(UTC)
        resume = None
        warnings: list[str] = []
        if order == "newest":
            warnings.append(
                "A time window (hours_back) is served oldest-first: the journal "
                "selects it from its start and pages forward. order='newest' was "
                "not applied; omit hours_back for the newest lines."
            )
        if isinstance(offset, str):
            resume = parse_window_token(offset)
            if resume.path != path:
                raise_tool_error(
                    create_error_response(
                        ErrorCode.VALIDATION_INVALID_PARAMETER,
                        f"This 'offset' token continues the log of '{resume.path}'"
                        f", not '{path}'; pass the slug it came from, or start "
                        "a new read without the token",
                    )
                )
            if hours_back is not None and hours_back != resume.hours_back:
                warnings.append(
                    f"hours_back={hours_back} does not match the window this "
                    f"'offset' token continues (hours_back={resume.hours_back}, "
                    f"from {resume.since.isoformat(timespec='seconds')}); the "
                    "token's window is kept. Start a new read without the "
                    "token for a different window."
                )
            since, hours_back = resume.since, resume.hours_back
        else:
            assert hours_back is not None  # routed here only with hours_back
            since = window_start(read_at, hours_back)
        try:
            page = await read_logs_page(
                self._client,
                path,
                since,
                hours_back,
                limit,
                resume,
                offset if isinstance(offset, int) else 0,
                fetch=self._range_reader(path, warnings, log_format),
            )
        except WindowRestart as e:
            raise_tool_error(
                create_error_response(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    str(e),
                    context={"source": source, "slug": slug},
                    suggestions=[
                        "Start a new read without 'offset': "
                        + self._window_call(
                            source, slug, hours_back, limit, log_format=log_format
                        )
                    ],
                )
            )
        data: dict[str, Any] = {
            "success": True,
            "source": source,
            "slug": slug,
            "log": "\n".join(page.lines),
            "total_lines": len(page.lines),
            "returned_lines": len(page.lines),
            "limit": limit,
            "order": "oldest",
            "offset": offset,
            "hours_back": hours_back,
            "window_start": since.isoformat(timespec="seconds"),
            "read_at": read_at.isoformat(timespec="seconds"),
            "has_more": page.has_more,
        }
        if warnings:
            data["warnings"] = warnings
        if page.next_token is not None:
            data["next_offset"] = page.next_token
            data["pagination_hint"] = (
                "More entries of the window follow. To continue, use: "
                + self._window_call(
                    source, slug, hours_back, limit, page.next_token, log_format
                )
            )
        return data

    async def _journal_window(
        self,
        path: str,
        hours_back: int,
        now: datetime | None,
        log_format: str | None = None,
    ) -> tuple[list[str], dict[str, Any], int]:
        """The window's entries up to the cap, fields describing the read, and the cap.

        The journal selects the window (``realtime=`` Range) from its start
        to the journal's end. ``window_complete`` says whether every entry of
        the window was read; a window too large to read whole also says so in
        a warning, so a partial search is not mistaken for a whole one.
        ``read_at`` is when the read started: entries logged while it ran are
        included.
        """
        read_at = now or datetime.now(UTC)
        since = window_start(read_at, hours_back)
        warnings: list[str] = []
        read = await read_logs_window(
            self._client, path, since, self._range_reader(path, warnings, log_format)
        )
        fields: dict[str, Any] = {
            "hours_back": hours_back,
            "window_start": since.isoformat(timespec="seconds"),
            "read_at": read_at.isoformat(timespec="seconds"),
            "window_complete": read.complete,
        }
        if not read.complete:
            warnings.append(
                f"The {hours_back}-hour window holds more than {read.cap} "
                f"entries; only the newest {read.cap} were searched, so older "
                "entries in the window were not."
            )
        if warnings:
            fields["warnings"] = warnings
        return read.lines, fields, read.cap

    def _search_paging(
        self,
        source: str,
        slug: str,
        fields: dict[str, Any],
        cap: int,
        unreturned: int,
        limit: int,
        log_format: str | None = None,
    ) -> dict[str, Any]:
        """``has_more`` and a hint for a search of the window, which offset does not page."""
        complete = fields["window_complete"]
        paging: dict[str, Any] = {"has_more": unreturned > 0 or not complete}
        if not complete:
            start = self._window_call(
                source, slug, fields["hours_back"], limit, log_format=log_format
            )
            paging["pagination_hint"] = (
                f"Only the newest {cap} entries of the window were searched; "
                "its older entries cannot be searched in one read. To read the "
                f"whole window page by page from its first entry, without "
                f"search, use: {start}"
            )
        elif unreturned:
            paging["pagination_hint"] = (
                f"{unreturned} more matching lines in this window; raise limit "
                f"(max {MAX_LIMIT}) or narrow 'search'."
            )
        return paging

    async def _service_tail(
        self,
        path: str,
        lines: int,
        read_tail: Callable[[int], Awaitable[str]],
        log_format: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        # Supervisor reads its ``lines`` parameter as this same range. A
        # one-entry range starts at the journal's head, so two are asked for.
        page = await component_journal_page(
            self._client,
            journal_name(path),
            whole=True,
            range=range_header(max(lines, MIN_LOG_WINDOW_LINES)),
            **format_params(log_format),
        )
        if page is not None:
            return page.text, {}
        warning = await journal_fallback_warning(
            self._client,
            "the journal was read through the Supervisor API",
        )
        return await read_tail(lines), {"warnings": [warning]}

    async def _read_service_log(
        self,
        source: str,
        slug: str,
        path: str,
        limit: int | None,
        search: str | None,
        order: Literal["newest", "oldest"] | None,
        hours_back: int | None,
        offset: int | str,
        now: datetime | None,
        read_tail: Callable[[int], Awaitable[str]],
        log_format: str | None = None,
    ) -> dict[str, Any]:
        """The log of an app or system service, by one of three routes.

        Without ``hours_back``: the newest lines, read through ``read_tail``
        (Supervisor's tail, sized to ``limit`` or the search window). With
        ``hours_back`` (or a ``next_offset`` token) and no search: one page of
        the window, oldest-first, served by the journal, so any part of the
        window can be reached. With ``hours_back`` and a search: the whole
        window, up to ``MAX_ENTRIES`` entries, searched, newest matches shown;
        ``offset`` does not apply there.
        """
        effective_limit = _coerce_limit(
            limit, default=DEFAULT_LOG_LIMIT, suggestion_example="100"
        )
        if not search and (hours_back is not None or isinstance(offset, str)):
            return await self._journal_page(
                source,
                slug,
                path,
                hours_back,
                order,
                effective_limit,
                offset,
                now,
                log_format,
            )

        order = order or "newest"
        window: dict[str, Any] = {}
        cap = 0
        if hours_back is not None:
            lines, window, cap = await self._journal_window(
                path, hours_back, now, log_format
            )
        else:
            # Supervisor's /logs endpoints default to their last 100 lines,
            # so the tail is sized to the caller's limit (found via #1721's
            # e2e), or to the search window when filtering.
            log_text, window = await self._service_tail(
                path,
                max(effective_limit, SUPERVISOR_SEARCH_WINDOW_LINES)
                if search
                else effective_limit,
                read_tail,
                log_format,
            )
            lines = log_text.splitlines() if log_text else []

        filters_applied: dict[str, str] = {}
        if search:
            search_lower = search.lower()
            lines = [ln for ln in lines if search_lower in ln.lower()]
            filters_applied["search"] = search

        total_lines = len(lines)
        # The newest lines of what was read; 'order' sets their direction.
        lines = lines[-effective_limit:]
        if order == "newest":
            lines = list(reversed(lines))

        data: dict[str, Any] = {
            "success": True,
            "source": source,
            "slug": slug,
            "log": "\n".join(lines),
            "total_lines": total_lines,
            "returned_lines": len(lines),
            "limit": effective_limit,
            "order": order,
        }
        if filters_applied:
            data["filters_applied"] = filters_applied
        data.update(window)
        if hours_back is not None:
            data.update(
                self._search_paging(
                    source,
                    slug,
                    window,
                    cap,
                    total_lines - len(lines),
                    effective_limit,
                    log_format,
                )
            )
        return data

    async def _get_supervisor_log(
        self,
        slug: str,
        limit: int | None = None,
        search: str | None = None,
        order: Literal["newest", "oldest"] | None = None,
        hours_back: int | None = None,
        offset: int | str = 0,
        now: datetime | None = None,
        log_format: str | None = None,
    ) -> dict[str, Any]:
        """Fetch app (add-on) container logs; the routes are ``_read_service_log``'s.

        The tail goes through ``HomeAssistantClient.get_addon_logs``, and the
        ``hours_back`` window through ``journal_window``; both branch on
        ``is_running_in_addon()``: inside the app container they hit
        Supervisor directly at ``http://supervisor/addons/<slug>/logs`` (the
        HA-Core proxy at ``/api/hassio/addons/<slug>/logs`` rejects the
        Supervisor token there — see #1116); on non-addon installs they use
        the HA-Core proxy. Both return ``text/plain``.
        """
        try:
            return await self._read_service_log(
                "supervisor",
                slug,
                f"addons/{slug}",
                limit,
                search,
                order,
                hours_back,
                offset,
                now,
                lambda lines: self._client.get_addon_logs(slug, lines=lines),
                log_format,
            )

        except ToolError:
            raise
        except HomeAssistantAuthError as e:
            # Listed before HomeAssistantAPIError because AuthError is a sibling,
            # not a subclass — without this explicit clause the 401 from
            # _supervisor_logs_get / _raw_request propagates raw to FastMCP and
            # surfaces without a structured `code` field.
            #
            # Suggestions branch on is_running_in_addon(): addon installs go
            # direct to Supervisor (the failure mode is a missing/rotated
            # SUPERVISOR_TOKEN), non-addon installs hit HA Core's hassio
            # proxy with the user's LLA (the failure mode is a non-admin or
            # expired LLA — SUPERVISOR_TOKEN doesn't even apply).
            exception_to_structured_error(
                e,
                context={"source": "supervisor", "slug": slug},
                suggestions=_addon_auth_error_suggestions(),
            )
        except HomeAssistantAPIError as e:
            status = e.status_code
            context = {"source": "supervisor", "slug": slug, "status": status}
            if status == 400:
                # Supervisor-side rejection — not caller validation. The default
                # `exception_to_structured_error` path would map 400 →
                # VALIDATION_INVALID_PARAMETER, which reads as "caller passed
                # bad input"; a downstream proxy rejection is better modelled
                # as SERVICE_CALL_FAILED.
                raise_tool_error(
                    create_error_response(
                        ErrorCode.SERVICE_CALL_FAILED,
                        str(e),
                        context=context,
                        suggestions=[
                            (
                                f"Supervisor rejected the request for '{slug}' — "
                                "verify slug format or that the app (add-on) is installed "
                                "and running"
                            ),
                            "Use ha_get_app() to list installed app slugs",
                            "Ensure Supervisor is available (HA OS or Supervised install)",
                        ],
                    )
                )
            if status == 404:
                first_suggestion = f"App (add-on) '{slug}' not found or not installed"
            else:
                first_suggestion = f"Verify app (add-on) slug '{slug}' is correct"
            exception_to_structured_error(
                e,
                context=context,
                suggestions=[
                    first_suggestion,
                    "Use ha_get_app() to list installed app slugs",
                    "Ensure Supervisor is available (HA OS or Supervised install)",
                ],
            )
        except (
            HomeAssistantConnectionError,
            TimeoutError,
            OSError,
        ) as e:
            exception_to_structured_error(
                e,
                context={"source": "supervisor", "slug": slug},
                suggestions=[
                    "Check Home Assistant connection",
                    f"Verify app slug '{slug}' is correct",
                    "Use ha_get_app() to list installed app slugs",
                    "Ensure Supervisor is available (HA OS or Supervised install)",
                ],
            )
            raise  # unreachable: exception_to_structured_error always raises
        return None  # py/mixed-returns: explicit terminal; error handlers above always raise (NoReturn), unreachable

    async def _handle_system_service_api_error(
        self, e: HomeAssistantAPIError, service: str
    ) -> NoReturn:
        """Raise a structured error for a Supervisor per-service-logs failure.

        Branches on HTTP status: 403 (role/permission, addon vs. non-addon
        remediation differs), 404 (service not exposed on this HA OS version;
        the non-addon branch keeps a failed supervision probe distinct from a
        confirmed unsupervised install), else falls through to a generic
        Supervisor-error message.
        """
        status = e.status_code
        context = {"source": "system_service", "slug": service, "status": status}
        if status == 403:
            # In-addon: Supervisor returns 403 when the addon's hassio_role
            # is below 'manager'. Non-addon: HA Core's hassio proxy returns
            # 403 when the LLA's user lacks admin — completely different
            # remediation. Branch on the gate accordingly.
            if is_running_in_addon():
                suggestions = [
                    "Addon's hassio_role must be 'manager' or higher to "
                    + "read /<service>/logs",
                    "Verify the addon was reinstalled after the role bump "
                    + "took effect",
                ]
            else:
                suggestions = [
                    "The Long-Lived Access Token must belong to a user "
                    + "with admin privileges",
                    "Generate a new LLAT under an admin account and set "
                    + "HOMEASSISTANT_TOKEN to it",
                ]
            exception_to_structured_error(
                e,
                context=context,
                suggestions=suggestions,
            )
        if status == 404:
            if is_running_in_addon():
                # The request went straight to Supervisor, so a 404 is
                # Supervisor's own answer: the service is not exposed.
                suggestions = [
                    (
                        f"Service '{service}' not found at "
                        f"http://supervisor/{service}/logs — Supervisor may "
                        "not expose it on this HA OS version"
                    ),
                ]
            else:
                await self._client._is_supervised_install()
                if self._client._supervised_detected is True:
                    suggestions = [
                        (
                            f"Service '{service}' not found at "
                            f"http://supervisor/{service}/logs — Supervisor may "
                            "not expose it on this HA OS version"
                        ),
                    ]
                elif self._client._supervised_detected is False:
                    suggestions = [
                        (
                            "These log sources need a Supervisor-managed install "
                            "(Home Assistant OS or Supervised); this instance is "
                            "not managed by Supervisor"
                        ),
                    ]
                else:
                    # The probe could not confirm either way (transport
                    # failure leaves the flag None); do not assert the
                    # instance is unmanaged.
                    suggestions = [
                        (
                            "Supervisor management could not be confirmed (the "
                            "probe failed): the instance may be unsupervised or "
                            "this HA OS version may not expose the service"
                        ),
                    ]
            exception_to_structured_error(
                e,
                context=context,
                suggestions=suggestions,
            )
        exception_to_structured_error(
            e,
            context=context,
            suggestions=[
                f"The request for /{service}/logs failed",
                "Ensure Supervisor is available (HA OS or Supervised install)",
            ],
        )

    async def _get_system_service_log(
        self,
        service: str,
        limit: int | None = None,
        search: str | None = None,
        order: Literal["newest", "oldest"] | None = None,
        hours_back: int | None = None,
        offset: int | str = 0,
        now: datetime | None = None,
        log_format: str | None = None,
    ) -> dict[str, Any]:
        """Fetch HA system-service logs; the routes are ``_read_service_log``'s.

        The tail goes through
        ``HomeAssistantClient._get_system_service_logs`` and the
        ``hours_back`` window through ``journal_window``; both gate on
        ``is_running_in_addon()``: addon installs hit Supervisor directly at
        ``http://supervisor/<service>/logs`` (requires ``hassio_role: manager``
        in the addon manifest), non-addon installs use the HA Core proxy at
        ``/api/hassio/<service>/logs`` (requires an admin LLA).
        """
        try:
            return await self._read_service_log(
                "system_service",
                service,
                service,
                limit,
                search,
                order,
                hours_back,
                offset,
                now,
                lambda lines: self._client._get_system_service_logs(
                    service, lines=lines
                ),
                log_format,
            )

        except ToolError:
            raise
        except HomeAssistantAuthError as e:
            # Listed before HomeAssistantAPIError because AuthError is a sibling,
            # not a subclass — without this explicit clause the 401 from
            # _supervisor_logs_get / _raw_request propagates raw to FastMCP and
            # surfaces without a structured `code` field.
            #
            # Core's proxy also answers 401 for a path it does not serve.
            if await proxy_refused_path(self._client):
                raise_tool_error(
                    create_error_response(
                        ErrorCode.RESOURCE_NOT_FOUND,
                        f"Home Assistant serves no logs for a system service named '{service}'.",
                        context={"source": "system_service", "slug": service},
                        suggestions=[
                            "Check the service name, e.g. host, supervisor or core"
                        ],
                    )
                )
            # Suggestions branch on is_running_in_addon() (see _get_supervisor_log
            # for the rationale): SUPERVISOR_TOKEN suggestions only make sense
            # inside the addon container; non-addon installs need admin-LLA hints.
            exception_to_structured_error(
                e,
                context={"source": "system_service", "slug": service},
                suggestions=_addon_auth_error_suggestions(),
            )
        except HomeAssistantAPIError as e:
            await self._handle_system_service_api_error(e, service)
        except (
            HomeAssistantConnectionError,
            TimeoutError,
            OSError,
        ) as e:
            exception_to_structured_error(
                e,
                context={"source": "system_service", "slug": service},
                suggestions=[
                    "Check Home Assistant connection",
                    "Ensure Supervisor is available (HA OS or Supervised install)",
                ],
            )
            raise  # unreachable: exception_to_structured_error always raises
        return None  # py/mixed-returns: explicit terminal; error handlers above always raise (NoReturn), unreachable
