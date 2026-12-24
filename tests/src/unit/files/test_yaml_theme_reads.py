"""Unit tests for which theme files Home Assistant reads.

A theme edit or a whole-file restore is checked against the themes Core's
own loader and package merge read from the file; one Core does not read is
undone and refused. The service runs on a real ``hass`` whose config
directory is the test's ``tmp_path``.
"""

from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import async_mock_service

from .._config_dir_yaml import write_config_files
from .._edit_yaml import EditYaml, make_edit_yaml

# Core loads themes only from what ``frontend: themes:`` reads.
_THEMES_FOLDER = "frontend:\n  themes: !include_dir_merge_named themes\n"


@pytest.fixture
async def edit_yaml(hass: HomeAssistant) -> EditYaml:
    """Call ``ha_mcp_tools.edit_yaml_config`` the way ha-mcp does."""
    return await make_edit_yaml(hass)


class TestThemesCoreReads:
    """A theme counts only where Core's loader reads it from the file."""

    @pytest.mark.parametrize(
        ("files", "target"),
        [
            ({"configuration.yaml": _THEMES_FOLDER}, "themes/.hidden.yaml"),
            ({"configuration.yaml": _THEMES_FOLDER}, "themes/.foo/bar.yaml"),
            (
                {
                    "configuration.yaml": (
                        "homeassistant:\n  packages: !include_dir_named pkgs\n"
                    ),
                    "pkgs/secrets.yaml": (
                        "frontend:\n  themes: !include_dir_merge_named ../themes\n"
                    ),
                },
                "themes/new.yaml",
            ),
            (
                {
                    "configuration.yaml": (
                        "homeassistant:\n  packages: !include_dir_named pkgs\n"
                    ),
                    "pkgs/look.yaml": (
                        "frontend:\n  themes: !include_dir_merge_named ../themes/a\n"
                    ),
                    "pkgs/sub/look.yaml": (
                        "frontend:\n  themes: !include_dir_merge_named ../../themes/b\n"
                    ),
                },
                "themes/a/new.yaml",
            ),
        ],
        ids=["dotfile", "dot-folder", "secrets-package", "package-name-taken"],
    )
    async def test_a_theme_core_skips_is_undone(
        self,
        hass: HomeAssistant,
        edit_yaml: EditYaml,
        tmp_path: Path,
        files: dict[str, str],
        target: str,
    ) -> None:
        """Core's folder walk skips a dot-prefixed file or folder and
        secrets.yaml, and keeps one package of a name; a theme written where
        Core does not read it is taken back out."""
        await write_config_files(hass, files)

        result = await edit_yaml(
            {
                "file": target,
                "action": "add",
                "yaml_path": "Hidden",
                "content": "primary-color: '#000000'",
            }
        )

        assert result["success"] is False
        assert result["error_code"] == "file_unsupported"
        assert "does not read theme 'Hidden'" in result["error"]
        assert not (tmp_path / target).exists()

    async def test_a_theme_home_assistant_refuses_is_not_written(
        self, hass: HomeAssistant, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        """A theme Home Assistant's own theme schema rejects is refused with
        its reason; it is not reported as written and reloaded while the
        frontend never lists it."""
        await write_config_files(hass, {"configuration.yaml": _THEMES_FOLDER})

        result = await edit_yaml(
            {
                "file": "themes/new.yaml",
                "action": "add",
                "yaml_path": "Broken",
                "content": "modes: {}",
            }
        )

        assert result["success"] is False
        assert "modes" in result["error"]
        assert not (tmp_path / "themes/new.yaml").exists()

    async def test_a_theme_file_frontend_themes_does_not_read_is_refused(
        self, hass: HomeAssistant, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        """Core loads themes only from what ``frontend: themes:`` reads, so a
        theme written anywhere else would never show up."""
        await write_config_files(
            hass,
            {"configuration.yaml": _THEMES_FOLDER.replace(" themes\n", " mine\n")},
        )

        result = await edit_yaml(
            {
                "file": "themes/dark.yaml",
                "action": "add",
                "yaml_path": "dark",
                "content": "primary-color: red",
            }
        )

        assert result["success"] is False
        assert result["error_code"] == "file_unsupported"
        assert "frontend: themes:" in result["error"]
        assert not (tmp_path / "themes" / "dark.yaml").exists()

    async def test_removing_a_theme_core_does_not_read_is_refused(
        self, hass: HomeAssistant, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        await write_config_files(
            hass,
            {
                "configuration.yaml": _THEMES_FOLDER.replace(" themes\n", " mine\n"),
                "themes/dark.yaml": "dark:\n  primary-color: red\n",
            },
        )

        result = await edit_yaml(
            {
                "file": "themes/dark.yaml",
                "action": "remove",
                "yaml_path": "dark",
            }
        )

        assert result["success"] is False
        assert "does not read theme 'dark'" in result["error"]
        assert (tmp_path / "themes" / "dark.yaml").read_text() == (
            "dark:\n  primary-color: red\n"
        )

    @pytest.mark.parametrize(
        "content",
        ["dark:\n  primary-color: blue\n", "dark: {primary-color: red}\n"],
        ids=["other-theme", "same-theme-spelled-otherwise"],
    )
    async def test_a_whole_theme_file_core_does_not_read_is_refused(
        self, hass: HomeAssistant, edit_yaml: EditYaml, tmp_path: Path, content: str
    ) -> None:
        await write_config_files(
            hass,
            {
                "configuration.yaml": _THEMES_FOLDER.replace(" themes\n", " mine\n"),
                "themes/dark.yaml": "dark:\n  primary-color: red\n",
            },
        )

        result = await edit_yaml(
            {
                "file": "themes/dark.yaml",
                "action": "replace_file",
                "yaml_path": "",
                "content": content,
            }
        )

        assert result["success"] is False
        assert "does not read theme 'dark'" in result["error"]
        assert (tmp_path / "themes" / "dark.yaml").read_text() == (
            "dark:\n  primary-color: red\n"
        )

    async def test_a_restore_is_refused_for_a_theme_another_file_overrides(
        self, hass: HomeAssistant, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        """Each theme the restored file defines must be read from it: one a
        later file of the folder overrides is not, though another theme is."""
        stored = "dark:\n  primary-color: red\n"
        await write_config_files(
            hass,
            {
                "configuration.yaml": _THEMES_FOLDER,
                "themes/a.yaml": stored,
                "themes/b.yaml": "dark:\n  primary-color: blue\n",
            },
        )

        result = await edit_yaml(
            {
                "file": "themes/a.yaml",
                "action": "replace_file",
                "yaml_path": "",
                "content": "dark:\n  primary-color: green\nonly-a:\n  primary-color: red\n",
            }
        )

        assert result["success"] is False
        assert "does not read theme 'dark'" in result["error"]
        assert (tmp_path / "themes" / "a.yaml").read_text() == stored

    async def test_a_whole_theme_file_restores_into_an_emptied_bound_file(
        self, hass: HomeAssistant, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        """Removing a file's last theme leaves ``{}``, which Core reads no
        theme from until the restore writes one back."""
        await write_config_files(
            hass,
            {"configuration.yaml": _THEMES_FOLDER, "themes/night.yaml": "{}\n"},
        )

        result = await edit_yaml(
            {
                "file": "themes/night.yaml",
                "action": "replace_file",
                "yaml_path": "",
                "content": "night:\n  primary-color: blue\n",
            }
        )

        assert result["success"] is True, result
        assert "blue" in (tmp_path / "themes" / "night.yaml").read_text()

    async def test_an_emptied_theme_file_restores_over_a_bound_file(
        self, hass: HomeAssistant, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        """A backup taken after the last theme was removed holds ``{}``."""
        await write_config_files(
            hass,
            {
                "configuration.yaml": _THEMES_FOLDER,
                "themes/night.yaml": "night:\n  primary-color: blue\n",
            },
        )

        result = await edit_yaml(
            {
                "file": "themes/night.yaml",
                "action": "replace_file",
                "yaml_path": "",
                "content": "{}\n",
            }
        )

        assert result["success"] is True, result
        assert (tmp_path / "themes" / "night.yaml").read_text() == "{}\n"

    @pytest.mark.parametrize("stored", ["{}\n", "{}", ""])
    async def test_an_emptied_theme_file_restores_again(
        self, hass: HomeAssistant, edit_yaml: EditYaml, tmp_path: Path, stored: str
    ) -> None:
        """A ``{}`` backup restored over a file that holds no theme changes
        nothing Core reads, however the file spells it."""
        await write_config_files(
            hass,
            {"configuration.yaml": _THEMES_FOLDER, "themes/night.yaml": stored},
        )

        result = await edit_yaml(
            {
                "file": "themes/night.yaml",
                "action": "replace_file",
                "yaml_path": "",
                "content": "{}\n",
            }
        )

        assert result["success"] is True, result

    @pytest.mark.parametrize(
        ("action", "yaml_path", "content"),
        [
            ("replace_file", "", "dark:\n  primary-color: blue\n"),
            ("add", "dusk", "primary-color: blue"),
        ],
        ids=["whole file", "key edit"],
    )
    async def test_a_refused_theme_write_puts_back_the_files_bytes(
        self,
        hass: HomeAssistant,
        edit_yaml: EditYaml,
        tmp_path: Path,
        action: str,
        yaml_path: str,
        content: str,
    ) -> None:
        """The undo writes back what the file held, CRLF line endings too."""
        await write_config_files(
            hass,
            {"configuration.yaml": _THEMES_FOLDER.replace(" themes\n", " mine\n")},
        )
        stored = b"dark:\r\n  primary-color: red\r\n"
        theme_file = tmp_path / "themes" / "dark.yaml"
        theme_file.parent.mkdir(parents=True, exist_ok=True)
        theme_file.write_bytes(stored)

        result = await edit_yaml(
            {
                "file": "themes/dark.yaml",
                "action": action,
                "yaml_path": yaml_path,
                "content": content,
            }
        )

        assert result["success"] is False
        assert result["error_code"] == "file_unsupported"
        assert theme_file.read_bytes() == stored

    @pytest.mark.parametrize(
        ("target", "written"), [("themes/b.yaml", True), ("themes/a.yaml", False)]
    )
    async def test_a_theme_two_files_define_is_read_from_the_one_core_keeps(
        self,
        hass: HomeAssistant,
        edit_yaml: EditYaml,
        tmp_path: Path,
        target: str,
        written: bool,
    ) -> None:
        """Core merges the folder in file order and keeps the later value."""
        reload_calls = async_mock_service(hass, "frontend", "reload_themes")
        await write_config_files(
            hass,
            {
                "configuration.yaml": _THEMES_FOLDER,
                "themes/a.yaml": "dark:\n  primary-color: red\n",
                "themes/b.yaml": "dark:\n  primary-color: blue\n",
            },
        )

        result = await edit_yaml(
            {
                "file": target,
                "action": "replace",
                "yaml_path": "dark",
                "content": "primary-color: green",
            }
        )

        assert result["success"] is written, result
        assert ("green" in (tmp_path / target).read_text()) is written
        assert bool(reload_calls) is written

    async def test_a_configuration_core_cannot_read_leaves_the_theme_written(
        self, hass: HomeAssistant, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        """Nothing tells whether the theme is read, and the post-write check
        reports the configuration."""
        await write_config_files(
            hass,
            {
                "configuration.yaml": (
                    "homeassistant:\n  packages: !include_dir_named pkgs\n"
                    + _THEMES_FOLDER
                ),
            },
        )
        (tmp_path / "pkgs").mkdir()
        (tmp_path / "pkgs" / "latin1.yaml").write_bytes(b"name: caf\xe9\n")

        result = await edit_yaml(
            {
                "file": "themes/dark.yaml",
                "action": "add",
                "yaml_path": "dark",
                "content": "primary-color: red",
            }
        )

        assert result["success"] is True, result
        assert "dark:" in (tmp_path / "themes" / "dark.yaml").read_text()

    async def test_a_package_merge_core_cannot_make_leaves_the_theme_written(
        self, hass: HomeAssistant, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        """Core's package merge fails on a scalar theme a package gives a
        mapping for: as for a configuration that does not load, nothing tells
        whether the theme is read."""
        await write_config_files(
            hass,
            {
                "configuration.yaml": (
                    "homeassistant:\n  packages: !include_dir_named pkgs\n"
                    "frontend:\n  themes:\n    dark: red\n"
                ),
                "pkgs/look.yaml": (
                    "frontend:\n  themes: !include_dir_merge_named ../themes\n"
                ),
            },
        )

        result = await edit_yaml(
            {
                "file": "themes/dark.yaml",
                "action": "add",
                "yaml_path": "dark",
                "content": "primary-color: red",
            }
        )

        assert result["success"] is True, result
        assert "dark:" in (tmp_path / "themes" / "dark.yaml").read_text()

    async def test_a_theme_file_frontend_themes_includes_is_written(
        self, hass: HomeAssistant, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        """``!include`` reads a file whatever its name; only the
        ``!include_dir_*`` walk skips a dot-prefixed one."""
        await write_config_files(
            hass,
            {
                "configuration.yaml": "frontend:\n  themes: !include themes/.all.yaml\n",
                "themes/.all.yaml": "dark:\n  primary-color: red\n",
            },
        )

        result = await edit_yaml(
            {
                "file": "themes/.all.yaml",
                "action": "add",
                "yaml_path": "light",
                "content": "primary-color: white",
            }
        )

        assert result["success"] is True, result
        assert "light:" in (tmp_path / "themes" / ".all.yaml").read_text()

    @pytest.mark.parametrize(
        ("files", "target"),
        [
            (
                {
                    "configuration.yaml": "frontend: !include themes/frontend.yaml\n",
                    "themes/frontend.yaml": "themes: !include_dir_merge_named sub\n",
                },
                "themes/sub/new.yaml",
            ),
            (
                {
                    "configuration.yaml": (
                        "homeassistant:\n  packages: !include_dir_named pkgs\n"
                    ),
                    "pkgs/look.yaml": (
                        "frontend:\n  themes: !include_dir_merge_named ../themes/pkg\n"
                    ),
                },
                "themes/pkg/new.yaml",
            ),
            (
                {
                    "configuration.yaml": "frontend:\n  themes: !include themes/all.yaml\n",
                    "themes/all.yaml": "{}\n",
                },
                "themes/all.yaml",
            ),
            (
                {
                    "configuration.yaml": (
                        "homeassistant:\n  packages: !include_dir_merge_named pkgs\n"
                    ),
                    "pkgs/all.yaml": (
                        "look:\n  frontend:\n"
                        "    themes: !include_dir_merge_named ../themes/pkg\n"
                    ),
                },
                "themes/pkg/new.yaml",
            ),
            (
                {
                    "configuration.yaml": "frontend:\n  themes: !include themes/link.yaml\n",
                    "themes/link.yaml": "!include all.yaml\n",
                    "themes/all.yaml": "dark:\n  primary-color: red\n",
                },
                "themes/all.yaml",
            ),
        ],
        ids=[
            "folder-of-an-included-file",
            "folder-of-a-package",
            "emptied-include",
            "folder-of-merged-packages",
            "chained-include",
        ],
    )
    async def test_a_theme_file_core_reads_is_written(
        self,
        hass: HomeAssistant,
        edit_yaml: EditYaml,
        tmp_path: Path,
        files: dict[str, str],
        target: str,
    ) -> None:
        """Core resolves a folder against the file that binds it, reads the
        themes a package binds, keeps reading an included file that holds no
        theme yet, and follows an include of an include."""
        await write_config_files(hass, files)

        result = await edit_yaml(
            {
                "file": target,
                "action": "add",
                "yaml_path": "light",
                "content": "primary-color: white",
            }
        )

        assert result["success"] is True, result
        assert "light:" in (tmp_path / target).read_text()

    @pytest.mark.parametrize(
        ("variables", "written"),
        [("primary-color: green", False), ("accent-color: green", True)],
        ids=["leaf-core-keeps-from-the-configuration", "leaf-only-the-package-sets"],
    )
    async def test_a_package_theme_counts_where_core_keeps_its_leaves(
        self,
        hass: HomeAssistant,
        edit_yaml: EditYaml,
        tmp_path: Path,
        variables: str,
        written: bool,
    ) -> None:
        """Core merges a package's theme into the configuration's one leaf by
        leaf and keeps the configuration's value where both set a leaf."""
        await write_config_files(
            hass,
            {
                "configuration.yaml": (
                    "homeassistant:\n  packages: !include_dir_named packages\n"
                    "frontend:\n  themes:\n    dark:\n      primary-color: red\n"
                ),
                "packages/look.yaml": (
                    "frontend:\n  themes: !include_dir_merge_named ../themes\n"
                ),
                "themes/dark.yaml": "dark:\n  border-radius: 4px\n",
            },
        )

        result = await edit_yaml(
            {
                "file": "themes/dark.yaml",
                "action": "replace",
                "yaml_path": "dark",
                "content": variables,
            }
        )

        assert result["success"] is written, result
        assert ("green" in (tmp_path / "themes" / "dark.yaml").read_text()) is written

    @pytest.mark.parametrize(
        "configuration",
        [
            "frontend:\n  themes:\n    dark: !include themes/dark.yaml\n",
            "frontend:\n  themes: !include_dir_named themes\n",
        ],
        ids=["included-under-a-theme", "named-folder"],
    )
    async def test_a_file_of_one_themes_variables_is_not_edited_as_themes(
        self,
        hass: HomeAssistant,
        edit_yaml: EditYaml,
        tmp_path: Path,
        configuration: str,
    ) -> None:
        """A file included under a theme's name, or one of a folder bound with
        ``!include_dir_named``, holds that theme's variables; a theme added to
        it would be a variable Core refuses."""
        await write_config_files(
            hass,
            {
                "configuration.yaml": configuration,
                "themes/dark.yaml": "primary-color: red\n",
            },
        )

        result = await edit_yaml(
            {
                "file": "themes/dark.yaml",
                "action": "add",
                "yaml_path": "dark",
                "content": "primary-color: blue",
            }
        )

        assert result["success"] is False
        assert result["error_code"] == "file_unsupported"
        assert (tmp_path / "themes" / "dark.yaml").read_text() == "primary-color: red\n"
