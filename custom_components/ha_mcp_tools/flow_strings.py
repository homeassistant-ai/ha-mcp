"""The translations Core's flow formatter is handed for a flow step.

Home Assistant formats a flow step for its LLM tools with
``homeassistant.components.llm.flow.format_result``, from translations its
config and repairs tools pick (``_async_finalize_flow_step`` in
``config/llm.py``, the fix-flow formatting in ``repairs/llm.py``). The
selection made here, for what ``flow_step.py`` adds beside Core's step and
for the declared forms ``flow_outline.py`` formats, follows it, except that a fix
flow's texts are read under the issue's own domain, as the Repairs dialog
reads them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from homeassistant.components.llm.flow import format_result

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


async def translations(
    hass: HomeAssistant, category: str, domains: set[str]
) -> dict[str, str]:
    from homeassistant.helpers import translation

    return await translation.async_get_translations(
        hass, hass.config.language or "en", category, domains
    )


async def format_form(
    hass: HomeAssistant, domain: str, category: str, step_id: str, schema: Any
) -> list[dict[str, Any]]:
    """A declared form's fields as Core formats a form it shows."""
    from homeassistant.data_entry_flow import FlowResultType

    formatted = format_result(
        {
            "type": FlowResultType.FORM,
            "flow_id": "",
            "handler": domain,
            "step_id": step_id,
            "data_schema": schema,
        },
        await translations(hass, category, {domain}),
        f"component.{domain}.{category}",
    )
    return cast(list[dict[str, Any]], formatted["fields"])


def flow_domain(
    hass: HomeAssistant, manager_name: str, handler: Any
) -> tuple[str, str] | None:
    """The integration a config, options or subentry flow belongs to, and
    the strings category (with a subentry type) its texts live under."""
    if manager_name == "config":
        return (handler, "config") if isinstance(handler, str) else None
    entry_id, category = handler, "options"
    if manager_name == "subentries":
        if not isinstance(handler, list | tuple) or len(handler) != 2:
            return None
        entry_id, category = handler[0], f"config_subentries.{handler[1]}"
    entry = hass.config_entries.async_get_entry(str(entry_id))
    return None if entry is None else (entry.domain, category)


async def flow_strings(
    hass: HomeAssistant, manager_name: str, handler: Any, translation_key: str | None
) -> tuple[dict[str, str], str] | None:
    """The translations and the base prefix a flow's step texts live under;
    ``None`` when its integration is not known. ``translation_key`` is a
    Repairs issue's."""
    if manager_name == "repairs":
        if not isinstance(handler, str) or translation_key is None:
            return {}, ""
        # Read under the issue's own domain, as the Repairs dialog reads a
        # fix flow's texts.
        trans = await translations(hass, "issues", {handler})
        return trans, f"component.{handler}.issues.{translation_key}.fix_flow"
    found = flow_domain(hass, manager_name, handler)
    if found is None:
        return None
    domain, path = found
    category = path.partition(".")[0]
    domains = {domain, "homeassistant"} if category == "config" else {domain}
    trans = await translations(hass, category, domains)
    return trans, f"component.{domain}.{path}"
