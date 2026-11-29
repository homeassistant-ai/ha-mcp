"""Manual Local stdio diagnostics."""

from __future__ import annotations

from ha_mcp.settings_ui import dump_tool_metadata_cache
from tests.src.unit._settings_ui_app import settings_world as settings_world
from tests.src.unit.test_settings_ui_tools_api import TOOLS as TOOLS
from tests.src.unit.test_settings_ui_tools_api import _tools as _tools


class TestToolRows:
    async def test_a_cached_row_without_the_beta_label_is_classified_by_its_flag(
        self,
    ) -> None:
        """The sidecar serves rows an older build cached without the label: a
        missing label must not expose a beta tool to conversation agents."""
        dump_tool_metadata_cache(
            [
                {
                    "name": "ha_beta_stub",
                    "tags": [],
                    "disabled_by": "enable_filesystem_tools",
                },
                {
                    "name": "ha_safety_stub",
                    "tags": [],
                    "disabled_by": "enable_security_policy_tool",
                },
                {
                    "name": "ha_stamped_stub",
                    "tags": [],
                    "disabled_by": "enable_filesystem_tools",
                    "disabled_by_beta": False,
                },
                {"name": "ha_plain_tool", "tags": []},
            ]
        )

        exposed = (await _tools())["llm_api"]

        assert exposed == {
            "ha_beta_stub": False,
            "ha_safety_stub": True,
            "ha_stamped_stub": True,
            "ha_plain_tool": True,
        }
