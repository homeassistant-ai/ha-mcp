"""Manual Local stdio diagnostics."""

from __future__ import annotations

import re

import pytest

from tests.src.unit._js_harness import (
    HarnessResult,
    _assert_clean_init,
    run_script,
)
from tests.src.unit._settings_ui_dom import (
    DEFAULT_FETCHES,
    MIN_DOM,
)


class TestVersionFooter:
    @staticmethod
    def _footer_text(result: HarnessResult) -> str:
        match = re.search(r'id="versionFooterText">([^<]*)</div>', result.dom)
        assert match is not None, (
            f"version footer missing; dom tail: {result.dom[-1500:]}"
        )
        return match.group(1)

    @pytest.mark.parametrize(
        ("deployment_mode", "expected_label"),
        [("sidecar", "sidecar")],
    )
    def test_installation_method_rendered_from_settings_info(
        self,
        settings_script: str,
        deployment_mode: str,
        expected_label: str,
    ) -> None:
        fetches = {
            **DEFAULT_FETCHES,
            "/api/settings/info": {
                "status": 200,
                "json": {
                    "is_addon": deployment_mode == "addon",
                    "is_sidecar": deployment_mode == "sidecar",
                    "deployment_mode": deployment_mode,
                    "instance_id": "test-id",
                    "started_at": 0,
                    "version": "8.2.0",
                },
            },
        }
        result = run_script(
            settings_script,
            initial_html=MIN_DOM,
            fetch_map=fetches,
            invoke="await new Promise(r => setTimeout(r, 200));",
        )
        _assert_clean_init(result)
        assert (
            self._footer_text(result)
            == f"ha-mcp 8.2.0 · installation: {expected_label}"
        )

    @pytest.mark.parametrize(
        ("deployment_mode", "translated_label"),
        [("sidecar", "accompagnement")],
    )
    def test_server_mode_labels_stay_raw_when_footer_phrase_is_localized(
        self,
        settings_script: str,
        deployment_mode: str,
        translated_label: str,
    ) -> None:
        from ha_mcp.settings_ui import build_payload, serialize_payload

        catalog = build_payload("fr")
        catalog["messages"].update(
            {
                "footer.installation": "mode d’installation : {method}",
                f"footer.deployment.{deployment_mode}": translated_label,
            }
        )
        payload = serialize_payload(catalog)
        localized_dom = MIN_DOM.replace(
            "</body>",
            f'<script id="ha-mcp-i18n" type="application/json">{payload}</script>'
            "</body>",
        )
        fetches = {
            **DEFAULT_FETCHES,
            "/api/settings/info": {
                "status": 200,
                "json": {
                    "is_addon": False,
                    "is_sidecar": deployment_mode == "sidecar",
                    "deployment_mode": deployment_mode,
                    "instance_id": "test-id",
                    "started_at": 0,
                    "version": "8.2.0",
                },
            },
        }
        result = run_script(
            settings_script,
            initial_html=localized_dom,
            fetch_map=fetches,
            invoke="await new Promise(r => setTimeout(r, 200));",
        )
        _assert_clean_init(result)
        assert self._footer_text(result) == (
            f"ha-mcp 8.2.0 · mode d’installation : {deployment_mode}"
        )
