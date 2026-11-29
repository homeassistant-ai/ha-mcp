"""Run manual diagnostics with the same Core fixtures and isolation as the unit suite."""

pytest_plugins = ["tests.src.unit.conftest", "tests.src.timed_out_task"]
