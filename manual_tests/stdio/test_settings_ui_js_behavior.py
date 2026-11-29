"""Manual Local stdio diagnostics."""

from __future__ import annotations

from tests.src.unit._js_harness import (
    _assert_clean_init,
    run_script,
)
from tests.src.unit._settings_ui_dom import (
    DEFAULT_FETCHES,
    MIN_DOM,
)
from tests.src.unit.test_settings_ui_js_behavior import _footer_text


class TestVersionFooter:
    def test_installation_method_rendered_from_settings_info(
        self,
        settings_script: str,
    ) -> None:
        fetches = {
            **DEFAULT_FETCHES,
            "/api/settings/info": {
                "status": 200,
                "json": {
                    "is_addon": False,
                    "is_sidecar": True,
                    "deployment_mode": "sidecar",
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
        assert _footer_text(result) == "ha-mcp 8.2.0 · installation: sidecar"

    def test_server_mode_labels_stay_raw_when_footer_phrase_is_localized(
        self,
        settings_script: str,
    ) -> None:
        from ha_mcp.settings_ui import build_payload, serialize_payload

        catalog = build_payload("fr")
        catalog["messages"].update(
            {
                "footer.installation": "mode d’installation : {method}",
                "footer.deployment.sidecar": "accompagnement",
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
                    "is_sidecar": True,
                    "deployment_mode": "sidecar",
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
        assert _footer_text(result) == ("ha-mcp 8.2.0 · mode d’installation : sidecar")
