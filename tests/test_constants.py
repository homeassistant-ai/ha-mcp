"""
Test constants shared across test modules.

This module centralizes test configuration values to ensure consistency
across all test environments.
"""

import json
import os
import re
from pathlib import Path

# Long-lived access token for test Home Assistant instance
# This token is embedded in tests/initial_test_state/.storage/auth
# Expires: 2035 (10+ years from token creation)
TEST_TOKEN = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiIxOTE5ZTZlMTVkYjI0Mzk2YTQ4YjFiZTI1MDM1YmU2YSIsImlhdCI6MTc1NzI4OTc5NiwiZXhwIjoyMDcyNjQ5Nzk2fQ.Yp9SSAjm2gvl9Xcu96FFxS8SapHxWAVzaI0E3cD9xac"

# LLAT for a seeded non-admin user (``system-users`` group). Used to
# verify end-to-end that HA core refuses non-admin callers of the
# admin-only ``ha_mcp_tools`` services. The user, refresh_token, and
# jwt_key entries that back this JWT live alongside the admin entries in
# ``tests/initial_test_state/.storage/auth``.
NON_ADMIN_TEST_TOKEN = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiIzNzkyOTc5YzdiYTdlNjAwMDU2NjJlMjJjNzgzOGNmOCIsImlhdCI6MTc1NzI4OTc5NiwiZXhwIjoyMDcyNjQ5Nzk2fQ.LGH1CMs-3ML7YkY14FctNiHSenDGLjjW8wAB_MlZ7VU"

# Home Assistant Docker image for E2E/performance/UAT tests: this pin, or a newer
# hacs.json minimum (core_to_test). Run as a script, this file prints the version.
# Keep the pin in sync with .github/workflows/e2e-tests.yml and pr.yml.
# HA_TEST_IMAGE in the environment overrides both: the container beta
# lane (.github/workflows/e2e-beta-tests.yml) points it at the current
# beta Core image resolved at run time.
# renovate: datasource=docker depName=ghcr.io/home-assistant/home-assistant
_DEFAULT_HA_TEST_IMAGE = "ghcr.io/home-assistant/home-assistant:2026.12.4"


def core_to_test(pin: str) -> str:
    """The pinned Core, or the minimum in ``hacs.json`` while that is newer.

    Renovate moves the pin once Core releases, and that starts a stable release.
    A minimum raised to a beta before then is tested on the minimum: HA-MCP does
    not install on the pinned Core any more.
    """
    hacs = json.loads((Path(__file__).parents[1] / "hacs.json").read_text("utf-8"))
    return max(pin, hacs["homeassistant"], key=_core_order)


def _core_order(version: str) -> tuple[int, ...]:
    """``2027.1.0.dev1`` sorts before ``2027.1.0b0``, and that before ``2027.1.0``."""
    parts = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:(b|\.dev)(\d+))?", version)
    if parts is None:
        raise ValueError(f"Not a Home Assistant Core version: {version}")
    *release, stage, number = parts.groups()
    rank = (".dev", "b", None).index(stage)
    return (*map(int, release), rank, int(number or 0))


_image, _, PINNED_CORE_VERSION = _DEFAULT_HA_TEST_IMAGE.rpartition(":")
TEST_CORE_VERSION = core_to_test(PINNED_CORE_VERSION)
HA_TEST_IMAGE = os.environ.get("HA_TEST_IMAGE", f"{_image}:{TEST_CORE_VERSION}")

# Node image that runs the Z-Wave JS servers on zwave-js's mock controller
# (tests/zwave_mock packages) and the matter.js lights, in a dev environment
# and the radio E2E tests.
# renovate: datasource=docker depName=public.ecr.aws/docker/library/node
ZWAVE_MOCK_IMAGE = "public.ecr.aws/docker/library/node:22.23.5-slim"

# Matter Server that runs beside the virtual Matter lights, in a Docker dev
# environment (.github/dev-ha-env/run_emulators.py) and the radio E2E tests.
# renovate: datasource=docker depName=ghcr.io/matter-js/matterjs-server
MATTER_SERVER_IMAGE = "ghcr.io/matter-js/matterjs-server:1.6.1"

# Test user credentials (for UI access)
TEST_USER = "mcp"
TEST_PASSWORD = "mcp"

if __name__ == "__main__":
    print(TEST_CORE_VERSION)
