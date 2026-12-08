"""Core's own formatted flow step, for comparing with the step a tool returns.

Core's flow tools (``homeassistant.components.config.llm``) format a step with
``llm.flow.format_result`` and the translations below; the flow tools return
that step under ``step`` with only the documented keys added.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.llm.flow import format_result
from homeassistant.config_entries import ConfigFlowResult, SubentryFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowManager
from homeassistant.helpers.translation import async_get_translations

# Keys the flow tools add beside Core's, from Core's translations.
STEP_ADDITIONS = frozenset({"submit", "menu_option_descriptions"})
FIELD_ADDITIONS = frozenset({"option_labels", "field_labels"})


async def core_formatted_step(
    hass: HomeAssistant,
    result: ConfigFlowResult | SubentryFlowResult,
    domain: str,
    *,
    subentry_type: str | None = None,
) -> dict[str, Any]:
    """``result`` as Core's config flow tool formats it for ``domain``."""
    language = hass.config.language
    translation_domain = result.get("translation_domain") or domain
    if subentry_type is None:
        category = "config"
        domains = {domain, translation_domain, "homeassistant"}
        base_prefix = f"component.{translation_domain}.config"
    else:
        category = "config_subentries"
        domains = {domain, translation_domain}
        base_prefix = (
            f"component.{translation_domain}.config_subentries.{subentry_type}"
        )
    translations = await async_get_translations(hass, language, category, domains)
    titles = await async_get_translations(hass, language, "title", {domain})
    return dict(
        format_result(
            result,
            translations,
            base_prefix,
            fallback_title=titles.get(f"component.{domain}.title"),
        )
    )


async def core_view_of_open_flow(
    hass: HomeAssistant,
    manager: FlowManager[Any, Any, Any],
    flow_id: str,
    domain: str,
    *,
    subentry_type: str | None = None,
) -> dict[str, Any]:
    """The step the open flow ``flow_id`` is at, shown again by Core and formatted."""
    shown = await manager.async_configure(flow_id)
    return await core_formatted_step(hass, shown, domain, subentry_type=subentry_type)


def _fields_without_additions(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            key: _fields_without_additions(value) if key == "schema" else value
            for key, value in field.items()
            if key not in FIELD_ADDITIONS
        }
        for field in fields
    ]


def without_additions(step: dict[str, Any]) -> dict[str, Any]:
    """``step`` without the keys the flow tools add beside Core's."""
    core = {key: value for key, value in step.items() if key not in STEP_ADDITIONS}
    if isinstance(core.get("fields"), list):
        core["fields"] = _fields_without_additions(core["fields"])
    return core


def assert_is_cores_step(
    step: dict[str, Any], core: dict[str, Any], *, same_flow: bool
) -> None:
    """``step`` holds every key and value of Core's ``core`` and adds only
    the documented keys. Two flows Core started separately differ in id."""
    ours = without_additions(step)
    if not same_flow:
        flow_id = ours.pop("flow_id")
        assert isinstance(flow_id, str)
        core = {key: value for key, value in core.items() if key != "flow_id"}
    assert ours == core
