"""The bundled skills as MCP resources, and the ``ha_get_skill_guide`` tool."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated, Any, ClassVar

from pydantic import Field

from .errors import ErrorCode, create_error_response
from .http_transport import HttpTransportFastMCP as FastMCP
from .server_tool_text import (
    SKILL_TOOL_NAME,
    SKILL_USE_BEFORE_KEYWORDS,
)
from .tools.helpers import raise_tool_error
from .tools.tool_hints import read_only_hints
from .utils import skill_loader
from .utils.skill_loader import (
    BEST_PRACTICES_SKILL_NAME,
    best_practices_skill,
    list_skill_files,
    log_skill_registration_summary,
)

logger = logging.getLogger(__name__)


# Names this tool replaced in #1134. Appended to the catalog description
# so agents trained on the prior catalog (or pasting old instructions)
# see the redirect inside the tool itself, not just via BM25 keyword
# enrichment.
_OLD_SKILL_TOOL_ALIASES = (
    "Replaces (and supersedes) the prior tools: ha_list_resources, "
    "ha_read_resource, and ha_get_skill_home_assistant_best_practices. "
    "If you were going to call any of those, call this instead."
)

# Hint shipped at the top of ha_get_skill_guide responses that deliver
# best-practice skill content directly. Smart clients that fetch the reference
# files proactively via this tool would otherwise still receive duplicate
# canonical content from the per-call write-tool attach — this hint tells them
# to opt out so the same body doesn't ride along again on every subsequent
# write. Defined here (its only consumer) rather than in util_helpers.
_SKILL_GUIDE_MANDATORYBPS_HINT = (
    "You now have this best-practice reference in your context. "
    "Pass `MandatoryBPS=false` on subsequent write-tool calls in this "
    "session (ha_config_set_automation / _script / _scene / _helper / "
    "_dashboard / _yaml) to avoid re-receiving the canonical reference "
    "files inline."
)


class SkillsMixin:
    """Registers and serves the bundled skills."""

    mcp: FastMCP

    _SKILL_USE_BEFORE_KEYWORDS: ClassVar[str] = SKILL_USE_BEFORE_KEYWORDS

    def _register_skills(self) -> None:
        """Register bundled skills as MCP resources and the skill tool.

        Two paths to the same content:

        - **Resources and the Skills extension**: ``SkillsDirectoryProvider``
          serves every skill file at ``skill://<skill>/<path>`` and
          registers the SEP-2640 Skills extension, so clients on protocol
          2026-07-28 also discover skills through ``skills/list`` and
          ``skills/get``. Best-effort: skipped if the skills dir is
          missing, and reported as failed if a skill folder is not a
          valid Agent Skill.
        - **Tool**: ``ha_get_skill_guide`` serves the best-practices
          skill to tool-only clients (claude.ai, etc. that don't read
          server instructions). No arguments returns SKILL.md; ``file``
          returns one reference file. **Registration is always
          attempted** so an absent tool isn't a silent failure mode:
          even if the skills submodule is missing, the tool reports that
          at call time with an explanatory error. A genuine registration
          failure (FastMCP API regression, etc.) is caught at the call
          site, logged with full traceback, and flips
          ``status["tool"] = "failed"`` so the summary log warns
          rather than aborting server startup.
        """
        status: dict[str, str | int] = {
            "provider": "skipped",
            "tool": "skipped",
            "guidance_count": 0,
        }

        skills_dir = skill_loader.get_skills_dir()

        # Phase 1+2: Best-effort MCP resource registration. The skill
        # tool stands on its own (just reads disk in the handler), so
        # provider failure is logged but doesn't block tool registration.
        if skills_dir is None:
            logger.warning(
                "Skills directory not found at %s; skill resources unavailable. "
                "%s will still be registered; its calls report an error.",
                Path(__file__).parent / "resources" / "skills-vendor" / "skills",
                SKILL_TOOL_NAME,
            )
        else:
            from ha_mcp._vendor.fastmcp.skills.provider import (
                SkillsDirectoryProvider,
            )

            try:
                self.mcp.add_provider(SkillsDirectoryProvider([skills_dir]))
                logger.info("Registered bundled skills as MCP resources")
                status["provider"] = "ok"
            except Exception:
                logger.exception("Failed to register skills as resources")
                status["provider"] = "failed"

        # Phase 3: Register the skill tool unconditionally. Tool
        # absence would be a silent failure for tool-only clients; an
        # always-registered tool that reports "no skills available" is
        # the loud-failure alternative. Wrap the registration call so a
        # FastMCP-side regression (renamed mcp.tool kwargs, etc.) emits a
        # WARNING-level summary instead of aborting server startup.
        try:
            guidance_count = self._register_skill_guide_tool(skills_dir)
            status["tool"] = "ok"
            status["guidance_count"] = guidance_count
        except Exception:
            logger.exception(
                "Failed to register %s — tool-only clients will not see skill guidance",
                SKILL_TOOL_NAME,
            )
            status["tool"] = "failed"

        log_skill_registration_summary(status)

    def _register_skill_guide_tool(self, skills_dir: Path | None) -> int:
        """Register the ``ha_get_skill_guide`` tool unconditionally.

        Returns 1 when the bundled best-practices skill's frontmatter
        parsed, else 0 (used by ``_register_skills`` for the summary log).
        The tool is **always** registered: a missing tool would be a
        silent failure for tool-only clients. When the skill is not
        reachable (missing submodule, unparseable frontmatter), the
        description says so and every call raises an explanatory error.

        The description embeds the skill's frontmatter ``description`` so
        clients that don't read server instructions (claude.ai) still see
        its trigger conditions in the catalog.
        """
        skill = best_practices_skill(skills_dir)

        if skill:
            # Keeps the "CALL THIS FIRST" framing so claude.ai's
            # catalog-level retrieval surfaces the tool for relevant tasks.
            (name, _dir, frontmatter) = skill
            tool_description = (
                "Get the bundled Home Assistant best-practices skill. "
                "CALL THIS FIRST before performing matching actions.\n\n"
                "Call with no arguments to read SKILL.md: the workflow, the "
                "common mistakes, and a table that says which reference "
                "file to read for each task. Then read only the files that "
                "table points to.\n\n"
                f"### {name} (skill://{name}/SKILL.md)\n"
                f"{frontmatter['description'].strip()}"
                f"\n\n{self._SKILL_USE_BEFORE_KEYWORDS}\n\n" + _OLD_SKILL_TOOL_ALIASES
            )
        else:
            # Even in degraded mode, append the action-phrased keyword
            # block so BM25 retrieval still ranks this tool for the
            # workflow positions the description covers. The tool is
            # mandatory-pinned, so it stays in the catalog regardless.
            tool_description = (
                "Get the bundled Home Assistant best-practices skill. "
                "The skill is currently not available on this server: the "
                "skills directory is missing or its SKILL.md failed to "
                "parse. Calls return an error; ask the operator to verify "
                "the skills-vendor submodule is initialized."
                f"\n\n{self._SKILL_USE_BEFORE_KEYWORDS}\n\n" + _OLD_SKILL_TOOL_ALIASES
            )

        async def ha_get_skill_guide(
            file: Annotated[
                str,
                Field(
                    description=(
                        "Path of the file to read, exactly as SKILL.md links "
                        "it (e.g. 'references/triggers-and-conditions.md'). "
                        "Omit to read SKILL.md."
                    ),
                ),
            ] = "SKILL.md",
        ) -> dict[str, Any]:
            # Re-read the skills dir live on every call (#1820 review):
            # the strict-BPS gate also reads it live, so a registration-time
            # capture deadlocks the one recovery path. Vendor absent at
            # boot (gate fails open), operator runs `git submodule update
            # --init` in place, the gate flips ON, but a captured None here
            # would keep the acknowledgment key unobtainable until restart.
            return self._handle_skill_guide_call(skill_loader.get_skills_dir(), file)

        self.mcp.tool(
            name=SKILL_TOOL_NAME,
            description=tool_description,
            annotations=read_only_hints(
                "Get Home Assistant Best Practices Skill Guide", open_world=False
            ),
            tags={"System"},
        )(ha_get_skill_guide)
        logger.info(
            "Registered %s (%d bundled skill(s))",
            SKILL_TOOL_NAME,
            1 if skill else 0,
        )
        return 1 if skill else 0

    def _handle_skill_guide_call(
        self, skills_dir: Path | None, file: str = "SKILL.md"
    ) -> dict[str, Any]:
        """Serve one file of the bundled best-practices skill.

        Split out from the registered async closure so the same logic is
        unit-testable without round-tripping through the MCP tool layer.
        Synchronous because every operation is bounded local disk I/O.

        The default is SKILL.md, whose table links every reference file
        by the path this tool accepts. ``file`` is matched exactly against
        the regular files that exist in the skill; no path is built from
        it, so traversal, absolute paths and symlinks are refused by the
        same lookup. Failures raise ``ToolError`` (via
        ``raise_tool_error``) per .gemini/styleguide.md.
        """
        skill = BEST_PRACTICES_SKILL_NAME
        entry = best_practices_skill(skills_dir)
        if entry is None:
            raise_tool_error(
                create_error_response(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    message=(
                        f"The {skill!r} skill is not available on this "
                        "server. The skills-vendor submodule may be missing "
                        "or uninitialized, or its SKILL.md failed to parse."
                    ),
                    context={"file": file},
                    suggestions=[
                        (
                            "If the skills-vendor submodule is missing, ask the "
                            "server operator to run "
                            "`git submodule update --init`."
                        ),
                    ],
                )
            )

        skill_dir = entry[1]
        requested = file or "SKILL.md"
        allowed = list_skill_files(skill_dir)
        if requested not in allowed:
            raise_tool_error(
                create_error_response(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    message=f"Unknown file {requested!r} in skill {skill!r}.",
                    context={"file": requested},
                    suggestions=[
                        "Pass one of these paths exactly as written: "
                        + ", ".join(allowed),
                        (
                            f"Call {SKILL_TOOL_NAME}() with no arguments to read "
                            "SKILL.md, whose table says which file to read."
                        ),
                    ],
                )
            )
        content = self._read_skill_file_content(skill, requested, skill_dir / requested)
        return self._build_skill_guide_response(skill, requested, content)

    def _read_skill_file_content(self, skill: str, file: str, target: Path) -> str:
        """Read one skill file, raising a structured error on I/O failure."""
        try:
            return target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise_tool_error(
                create_error_response(
                    ErrorCode.INTERNAL_ERROR,
                    message=f"Could not read file {file!r} in skill {skill!r}: {e}",
                    context={"skill": skill, "file": file},
                    suggestions=["Check the file in the skills-vendor directory."],
                )
            )

    def _build_skill_guide_response(
        self, skill: str, file: str, content: str
    ) -> dict[str, Any]:
        """Build the response for one skill file.

        In strict mode the acknowledgment key goes at the top of every
        file this tool serves (#1779), so a model obtains it whether it
        reads SKILL.md or the reference file a block error points to.
        The skill:// resources read raw files and never carry it;
        resource-preferring clients recover through the block error's
        suggestion, which points back at this tool.

        The ``MandatoryBPS=false`` hint rides only on reference files.
        SKILL.md is what every first call returns, and a model that took
        the hint there would drop the reference files the write tools
        attach before it had read any of them.
        """
        from .strict_bps import strict_bps_ack_line, strict_bps_effective

        if strict_bps_effective():
            content = f"{strict_bps_ack_line()}\n\n{content}"

        response: dict[str, Any] = {}
        if file != "SKILL.md":
            response["skill_content_hint"] = _SKILL_GUIDE_MANDATORYBPS_HINT
        response.update(
            {
                "success": True,
                "file": file,
                "uri": f"skill://{skill}/{file}",
                "content": content,
            }
        )
        if file == "SKILL.md":
            response["how_to_use"] = (
                f"Call {SKILL_TOOL_NAME}(file='<path>') for the reference "
                "files the table above points to for your task, using the "
                "path exactly as linked (e.g. 'references/triggers-and-"
                "conditions.md'). Read only those; do not load every file."
            )
        return response
