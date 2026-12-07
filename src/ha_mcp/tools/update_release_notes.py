"""The release notes ``ha_manage_updates(action="get")`` and the Marketplace's
repository info return for one update."""

import logging
import re
from typing import Any

import httpx

from ..client.exceptions import HomeAssistantConnectionError
from .helpers import core_error_message

logger = logging.getLogger(__name__)

GITHUB_API_HEADERS = {
    "User-Agent": "HomeAssistant-MCP-Server",
    "Accept": "application/vnd.github+json",
}

# Core's codes for an entity without release notes and for an unknown entity.
_NO_NOTES_CODES = frozenset({"not_supported", "not_found"})
# Also Core's refusal for an unavailable entity or a failed notes read.
_ANSWERED_CODES = _NO_NOTES_CODES | {"home_assistant_error"}
_GITHUB_RELEASE = re.compile(
    r"https://github\.com/([^/]+)/([^/]+)/releases(?:/tag)?/([^/?#]+)"
)
_CHANGELOG_FILES = (
    "CHANGELOG.md",
    "RELEASES.md",
    "RELEASE_NOTES.md",
    "docs/releases/{tag}.md",
    "docs/CHANGELOG.md",
)
# Shorter than this, a changelog file is a placeholder rather than notes.
_MIN_CHANGELOG_LENGTH = 50
# Longer notes are returned in pages of this size, so a whole changelog (an
# app's changelog ran to 338,590 characters, #3301) fits in one tool result.
MAX_RELEASE_NOTES_LENGTH = 40_000


def _rate_limited(response: httpx.Response) -> bool:
    return bool(response.headers.get("X-RateLimit-Remaining") == "0")


def http_problem(what: str, response: httpx.Response) -> str:
    problem = f"{what} answered HTTP {response.status_code}"
    if _rate_limited(response):
        problem += " (GitHub's API rate limit is used up)"
    return problem


def _paged(notes: str | None, offset: int = 0) -> dict[str, Any]:
    """``release_notes`` from ``offset`` on, at most ``MAX_RELEASE_NOTES_LENGTH``
    characters; a page that is not the whole notes gets a ``warnings`` entry, and
    ``release_notes_next_offset`` when more follows."""
    if not notes or (offset == 0 and len(notes) <= MAX_RELEASE_NOTES_LENGTH):
        return {"release_notes": notes}
    end = min(offset + MAX_RELEASE_NOTES_LENGTH, len(notes))
    warning = (
        f"release_notes holds characters {min(offset, end):,} to {end:,} of "
        f"{len(notes):,}."
    )
    page: dict[str, Any] = {"release_notes": notes[offset:end]}
    if end < len(notes):
        page["release_notes_next_offset"] = end
        warning += (
            " The rest (in a changelog, the older releases) follows from "
            f"ha_manage_updates(action='get') on this update with "
            f"release_notes_offset={end}."
        )
    return {**page, "warnings": [warning]}


def entity_release_notes(result: dict[str, Any], offset: int = 0) -> dict[str, Any]:
    """Core's answer as ``release_notes`` (one page, see ``_paged``) plus each
    other non-empty field (the translated ``messages``) under a ``release_notes_``
    prefix; for a page, also ``warnings``, for the caller's top-level warnings."""
    return {
        **_paged(result.get("release_notes"), offset),
        **{
            f"release_notes_{key}": value
            for key, value in result.items()
            if key != "release_notes" and value not in (None, [], {}, "")
        },
    }


async def release_notes_fields(
    client: Any,
    entity_id: str,
    attributes: dict[str, Any],
    *,
    is_core: bool,
    language: str | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    """Core's release notes for the entity, else GitHub's, else a hint, with
    the other fields of Core's answer (``release_notes_messages``) either way;
    Core's refusal (other than having no notes) as ``release_notes_error``.
    Notes past the limit come one page at a time, from ``offset`` (``_paged``).
    """
    reply = await _core_release_notes(client, entity_id, language)
    fields: dict[str, Any] = {}
    if reply and reply.get("success"):
        fields.update(entity_release_notes(reply["result"], offset))
        notes = fields.pop("release_notes")
        # A page past the end is empty, yet the notes are Core's.
        if reply["result"].get("release_notes"):
            return {
                **fields,
                "release_notes": notes,
                "release_notes_source": "websocket",
            }

    if (
        reply
        and not reply.get("success")
        and reply.get("error_code") not in _NO_NOTES_CODES
    ):
        fields["release_notes_error"] = {
            "code": reply.get("error_code"),
            "message": core_error_message(reply.get("error", "")),
        }
    release_url = attributes.get("release_url")
    core_version = attributes.get("latest_version") if is_core else None
    problems: list[str] = []
    found = await _github_release_notes(release_url, core_version, problems)
    if found:
        notes, source = found
        fields.update(_paged(notes, offset), release_notes_source=source)
    else:
        fields["release_notes_hint"] = _hint(release_url, problems)
    return fields


async def _core_release_notes(
    client: Any, entity_id: str, language: str | None
) -> dict[str, Any] | None:
    """Read the release notes in the requested language."""
    message = {"type": "update/release_notes", "entity_id": entity_id}
    try:
        reply: dict[str, Any] = await client.send_websocket_message(
            message if language is None else {**message, "language": language},
            expected_error_codes=_ANSWERED_CODES,
        )
    except HomeAssistantConnectionError as e:
        logger.debug(f"update/release_notes unanswered for {entity_id}: {e}")
        return None
    return reply


def _hint(release_url: str | None, problems: list[str]) -> str:
    hint = "Release notes could not be fetched automatically"
    hint += f" ({'; '.join(problems)})." if problems else "."
    if release_url:
        hint += f" View them at: {release_url}"
    return hint


async def _github_release_notes(
    release_url: str | None, core_version: str | None, problems: list[str]
) -> tuple[str, str] | None:
    """The GitHub release body or changelog file, with where it came from;
    a used-up rate limit goes into ``problems``."""
    match = _GITHUB_RELEASE.match(release_url or "")
    if not match and not core_version:
        return None
    async with httpx.AsyncClient(
        timeout=15.0, headers={"User-Agent": GITHUB_API_HEADERS["User-Agent"]}
    ) as http:
        if match:
            owner, repo, tag = match.groups()
            body = await _release_body(http, owner, repo, tag, problems)
            if body:
                return body, "github_api"
            changelog = await _changelog_file(http, owner, repo, tag)
            if changelog:
                return changelog, "github_raw"
        if core_version:
            body = await _release_body(
                http, "home-assistant", "core", core_version, problems
            )
            if body:
                return body, "github_api"
    return None


async def _release_body(
    http: httpx.AsyncClient, owner: str, repo: str, tag: str, problems: list[str]
) -> str | None:
    url = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}"
    try:
        response = await http.get(url, headers=GITHUB_API_HEADERS)
        release = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError) as e:
        logger.debug(f"GitHub release {url} not read: {e}")
        return None
    if response.status_code == 403 and _rate_limited(response):
        problems.append(
            http_problem(f"GitHub's release {owner}/{repo} {tag}", response)
        )
    body = release.get("body") if isinstance(release, dict) else None
    return str(body) if body else None


async def _changelog_file(
    http: httpx.AsyncClient, owner: str, repo: str, tag: str
) -> str | None:
    for path in _CHANGELOG_FILES:
        url = f"https://raw.githubusercontent.com/{owner}/{repo}/{tag}/{path.format(tag=tag)}"
        try:
            response = await http.get(url)
        except httpx.HTTPError as e:
            logger.debug(f"Changelog {url} not read: {e}")
            continue
        if response.status_code == 200 and len(response.text) > _MIN_CHANGELOG_LENGTH:
            return response.text
    return None
