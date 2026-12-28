"""Manual Local stdio diagnostics."""

import json
import subprocess

from tests.addon.docker_build import python_base_args


class TestDockerBuild:
    def test_default_command_is_the_stdio_entry_point(self):
        """``docker run -i IMAGE`` starts ha-mcp itself, not a removed config file."""
        subprocess.run(
            ["docker", "build", "-t", "ha-mcp-stdio-test", *python_base_args(), "."],
            check=True,
        )
        result = subprocess.run(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                "{{json .Config.Cmd}}",
                "ha-mcp-stdio-test",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == ["ha-mcp"]
