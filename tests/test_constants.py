"""
Test constants shared across test modules.

This module centralizes test configuration values to ensure consistency
across all test environments.
"""

import os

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

# Home Assistant Docker image for E2E/performance/UAT tests.
# Keep in sync with .github/workflows/e2e-tests.yml and pr.yml.
# HA_TEST_IMAGE in the environment overrides the pin: the container beta
# lane (.github/workflows/e2e-beta-tests.yml) points it at the current
# beta Core image resolved at run time.
# renovate: datasource=docker depName=ghcr.io/home-assistant/home-assistant
_DEFAULT_HA_TEST_IMAGE = "ghcr.io/home-assistant/home-assistant:2027.1.0b0"
HA_TEST_IMAGE = os.environ.get("HA_TEST_IMAGE", _DEFAULT_HA_TEST_IMAGE)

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
