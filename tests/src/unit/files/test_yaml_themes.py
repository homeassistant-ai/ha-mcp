"""Unit tests for theme file editing in ha_mcp_tools.

The service runs on a real ``hass`` whose config directory is the test's
``tmp_path``. Core loads no ``frontend`` here, so ``frontend.reload_themes``
exists only where a test registers it with ``async_mock_service``.
"""

import asyncio
import threading
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceNotFound
from pytest_homeassistant.common import async_mock_service

from custom_components.ha_mcp_tools.file_ops import file_lock, write_text_atomic

from .._config_dir_yaml import write_config_files
from .._edit_yaml import EditYaml, make_edit_yaml

# Core loads themes only from what ``frontend: themes:`` reads.
_THEMES_FOLDER = "frontend:\n  themes: !include_dir_merge_named themes\n"


@pytest.fixture
async def edit_yaml(hass: HomeAssistant) -> EditYaml:
    """Call ``ha_mcp_tools.edit_yaml_config`` the way ha-mcp does."""
    return await make_edit_yaml(hass)


class TestThemeEditHandler:
    """Component handler tests for themes/*.yaml editing."""

    async def test_theme_add_creates_file_with_theme_key(
        self, hass: HomeAssistant, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        reload_calls = async_mock_service(hass, "frontend", "reload_themes")
        theme_file = tmp_path / "themes" / "dark-theme.yaml"
        theme_file.parent.mkdir(parents=True, exist_ok=True)

        result = await edit_yaml(
            {
                "file": "themes/dark-theme.yaml",
                "action": "add",
                "yaml_path": "dark-theme",
                "content": "primary-color: '#1976D2'\naccent-color: '#FFC107'",
                "backup": False,
            }
        )

        assert result["success"] is True
        assert result["action"] == "add"
        assert result["yaml_path"] == "dark-theme"
        assert result["post_action"] == "reload_performed"
        assert result["reload_service"] == "frontend.reload_themes"

        written = theme_file.read_text()
        assert "dark-theme:" in written
        assert "primary-color: '#1976D2'" in written

        assert len(reload_calls) == 1
        assert reload_calls[0].data == {}

    async def test_a_theme_name_that_is_no_domain_key_is_written(
        self, hass: HomeAssistant, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        """Core's ``domain_key`` refuses a name with a trailing space, which a
        theme may have: the platform lookup skips it instead of failing."""
        async_mock_service(hass, "frontend", "reload_themes")
        (tmp_path / "themes").mkdir(exist_ok=True)

        result = await edit_yaml(
            {
                "file": "themes/dark.yaml",
                "action": "add",
                "yaml_path": "dark ",
                "content": "primary-color: '#1976D2'",
                "backup": False,
            }
        )

        assert result["success"] is True, result
        assert result["post_action"] == "reload_performed"

    async def test_theme_edit_waits_for_the_file_lock(
        self,
        hass: HomeAssistant,
        edit_yaml: EditYaml,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """edit_file can write the same theme; an overlapping read-modify-write
        would undo its change while both report success."""
        (tmp_path / "themes").mkdir()
        lock_asked = asyncio.Event()

        def _asked_lock(hass: HomeAssistant) -> asyncio.Lock:
            lock_asked.set()
            return file_lock(hass)

        monkeypatch.setattr(
            "custom_components.ha_mcp_tools.file_ops.file_lock", _asked_lock
        )
        async with file_lock(hass):
            edit = asyncio.ensure_future(
                edit_yaml(
                    {
                        "file": "themes/dark.yaml",
                        "action": "add",
                        "yaml_path": "dark",
                        "content": "primary-color: red",
                    }
                )
            )
            # The edit either finishes, or asks for the lock and waits on it.
            asked = asyncio.ensure_future(lock_asked.wait())
            await asyncio.wait({edit, asked}, return_when=asyncio.FIRST_COMPLETED)
            asked.cancel()
            assert not edit.done()
            assert not (tmp_path / "themes" / "dark.yaml").exists()
        assert (await edit)["success"] is True
        assert (tmp_path / "themes" / "dark.yaml").exists()

    async def test_cancelled_theme_edit_keeps_the_lock_until_its_write_ends(
        self,
        hass: HomeAssistant,
        edit_yaml: EditYaml,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Its thread keeps writing; a later edit_file must not report success
        before that write overwrites it."""
        (tmp_path / "themes").mkdir()
        writing = asyncio.Event()
        release = threading.Event()

        def _blocked_write(path: Path, text: str) -> None:
            hass.loop.call_soon_threadsafe(writing.set)
            release.wait(timeout=30)
            write_text_atomic(path, text)

        monkeypatch.setattr(
            "custom_components.ha_mcp_tools.write_text_atomic", _blocked_write
        )
        edit = asyncio.ensure_future(
            edit_yaml(
                {
                    "file": "themes/dark.yaml",
                    "action": "add",
                    "yaml_path": "dark",
                    "content": "primary-color: red",
                }
            )
        )
        try:
            async with asyncio.timeout(10):
                await writing.wait()
            edit.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            assert file_lock(hass).locked()
        finally:
            release.set()

        (outcome,) = await asyncio.gather(edit, return_exceptions=True)
        assert isinstance(outcome, asyncio.CancelledError)
        assert not file_lock(hass).locked()
        assert (tmp_path / "themes" / "dark.yaml").exists()

    async def test_theme_add_merges_into_existing_theme(
        self, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        theme_file = tmp_path / "themes" / "dark-theme.yaml"
        theme_file.parent.mkdir(parents=True, exist_ok=True)
        theme_file.write_text(
            "dark-theme:\n  primary-color: '#1976D2'\n  text-color: '#FFFFFF'"
        )

        result = await edit_yaml(
            {
                "file": "themes/dark-theme.yaml",
                "action": "add",
                "yaml_path": "dark-theme",
                "content": "accent-color: '#FFC107'",
                "backup": False,
            }
        )

        assert result["success"] is True

        written = theme_file.read_text()
        assert "primary-color: '#1976D2'" in written
        assert "text-color: '#FFFFFF'" in written
        assert "accent-color: '#FFC107'" in written

    async def test_theme_add_type_mismatch_error(
        self, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        theme_file = tmp_path / "themes" / "bad-theme.yaml"
        theme_file.parent.mkdir(parents=True, exist_ok=True)
        theme_file.write_text("bad-theme: not-a-dict")

        result = await edit_yaml(
            {
                "file": "themes/bad-theme.yaml",
                "action": "add",
                "yaml_path": "bad-theme",
                "content": "primary-color: '#1976D2'",
                "backup": False,
            }
        )

        assert result["success"] is False
        assert "Type mismatch" in result["error"]

    async def test_theme_replace_overwrites_content(
        self, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        theme_file = tmp_path / "themes" / "light-theme.yaml"
        theme_file.parent.mkdir(parents=True, exist_ok=True)
        theme_file.write_text(
            "light-theme:\n  primary-color: '#000000'\n  old-key: old-value"
        )

        result = await edit_yaml(
            {
                "file": "themes/light-theme.yaml",
                "action": "replace",
                "yaml_path": "light-theme",
                "content": "primary-color: '#FFFFFF'\nnew-key: new-value",
                "backup": False,
            }
        )

        assert result["success"] is True

        written = theme_file.read_text()
        assert "primary-color: '#FFFFFF'" in written
        assert "new-key: new-value" in written
        assert "old-key" not in written

    async def test_theme_remove_deletes_theme_key(
        self, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        theme_file = tmp_path / "themes" / "multi-theme.yaml"
        theme_file.parent.mkdir(parents=True, exist_ok=True)
        theme_file.write_text(
            "theme1:\n  primary-color: '#111111'\ntheme2:\n  primary-color: '#222222'"
        )

        result = await edit_yaml(
            {
                "file": "themes/multi-theme.yaml",
                "action": "remove",
                "yaml_path": "theme1",
                "backup": False,
            }
        )

        assert result["success"] is True

        written = theme_file.read_text()
        assert "theme1" not in written
        assert "theme2" in written

    async def test_theme_remove_last_theme_leaves_empty_mapping(
        self, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        theme_file = tmp_path / "themes" / "single-theme.yaml"
        theme_file.parent.mkdir(parents=True, exist_ok=True)
        theme_file.write_text("only-theme:\n  primary-color: '#123456'")

        result = await edit_yaml(
            {
                "file": "themes/single-theme.yaml",
                "action": "remove",
                "yaml_path": "only-theme",
                "backup": False,
            }
        )

        assert result["success"] is True
        # ruamel serializes an empty root mapping as "{}"; both that and a
        # truly empty file parse cleanly under !include_dir_merge_named.
        assert theme_file.read_text().strip() in ("", "{}")

    async def test_theme_add_second_theme_to_existing_file(
        self, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        theme_file = tmp_path / "themes" / "pair.yaml"
        theme_file.parent.mkdir(parents=True, exist_ok=True)
        theme_file.write_text("theme-a:\n  primary-color: '#111111'")

        result = await edit_yaml(
            {
                "file": "themes/pair.yaml",
                "action": "add",
                "yaml_path": "theme-b",
                "content": "primary-color: '#222222'",
                "backup": False,
            }
        )

        assert result["success"] is True
        written = theme_file.read_text()
        assert "theme-a:" in written
        assert "primary-color: '#111111'" in written
        assert "theme-b:" in written
        assert "primary-color: '#222222'" in written

    async def test_theme_remove_not_found_error(
        self, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        theme_file = tmp_path / "themes" / "empty-theme.yaml"
        theme_file.parent.mkdir(parents=True, exist_ok=True)
        theme_file.write_text("other-theme:\n  primary-color: '#000000'")

        result = await edit_yaml(
            {
                "file": "themes/empty-theme.yaml",
                "action": "remove",
                "yaml_path": "nonexistent",
                "backup": False,
            }
        )

        assert result["success"] is False
        assert "not found" in result["error"]

    async def test_theme_content_must_be_mapping(self, edit_yaml: EditYaml) -> None:
        result = await edit_yaml(
            {
                "file": "themes/new-theme.yaml",
                "action": "add",
                "yaml_path": "new-theme",
                "content": "- not\n- a\n- mapping",
                "backup": False,
            }
        )

        assert result["success"] is False
        assert "must be a YAML mapping" in result["error"]

    async def test_theme_dotted_name_rejected(self, edit_yaml: EditYaml) -> None:
        result = await edit_yaml(
            {
                "file": "themes/bad-name.yaml",
                "action": "add",
                "yaml_path": "my.dotted.theme",
                "content": "primary-color: '#000000'",
                "backup": False,
            }
        )

        assert result["success"] is False
        assert "cannot contain dots" in result["error"]

    async def test_theme_empty_name_rejected(self, edit_yaml: EditYaml) -> None:
        result = await edit_yaml(
            {
                "file": "themes/no-name.yaml",
                "action": "add",
                "yaml_path": "",
                "content": "primary-color: '#000000'",
                "backup": False,
            }
        )

        assert result["success"] is False
        assert "non-empty" in result["error"]

    async def test_theme_path_traversal_blocked(self, edit_yaml: EditYaml) -> None:
        result = await edit_yaml(
            {
                "file": "themes/../secrets.yaml",
                "action": "add",
                "yaml_path": "theme",
                "content": "primary-color: '#000000'",
                "backup": False,
            }
        )

        assert result["success"] is False
        assert "not allowed" in result["error"]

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
                "backup": False,
            }
        )

        assert result["success"] is False
        assert result["error_code"] == "file_unsupported"
        assert "does not read theme 'Hidden'" in result["error"]
        assert not (tmp_path / target).exists()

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
                "backup": False,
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
                "backup": False,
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
                "backup": False,
            }
        )

        assert result["success"] is False
        assert "does not read any theme" in result["error"]
        assert (tmp_path / "themes" / "dark.yaml").read_text() == (
            "dark:\n  primary-color: red\n"
        )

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
                "backup": False,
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
                "backup": False,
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
                "backup": False,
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
                "backup": False,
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
                "backup": False,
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
                "backup": False,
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
                "backup": False,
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
                "backup": False,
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
                "backup": False,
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
                "backup": False,
            }
        )

        assert result["success"] is False
        assert result["error_code"] == "file_unsupported"
        assert (tmp_path / "themes" / "dark.yaml").read_text() == "primary-color: red\n"

    async def test_theme_mid_name_dot_allowed(
        self, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        """A dot mid-name (not segment-prefix) is allowed.

        ``themes/my.theme.yaml`` has a dot in the basename, but the segment
        ``my.theme.yaml`` does not START with '.', so HA's loader keeps it and
        the guard must not reject it. Pins the predicate against a regression
        to a naive ``"." in seg`` check.
        """
        theme_file = tmp_path / "themes" / "my.theme.yaml"
        theme_file.parent.mkdir(parents=True, exist_ok=True)

        result = await edit_yaml(
            {
                "file": "themes/my.theme.yaml",
                "action": "add",
                "yaml_path": "MyTheme",
                "content": "primary-color: '#abcdef'",
                "backup": False,
            }
        )

        assert result["success"] is True
        assert theme_file.exists()

    async def test_theme_reload_failure_degrades_gracefully(
        self, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        """Without the frontend loaded, Core has no frontend.reload_themes."""
        theme_file = tmp_path / "themes" / "test-theme.yaml"
        theme_file.parent.mkdir(parents=True, exist_ok=True)

        result = await edit_yaml(
            {
                "file": "themes/test-theme.yaml",
                "action": "add",
                "yaml_path": "test-theme",
                "content": "primary-color: '#000000'",
                "backup": False,
            }
        )

        assert result["success"] is True
        assert result["post_action"] == "reload_available"
        assert result["reload_service"] == "frontend.reload_themes"
        assert result["reload_error"] == str(
            ServiceNotFound("frontend", "reload_themes")
        )

        # The write itself must have landed despite the failed reload.
        assert "primary-color: '#000000'" in theme_file.read_text()

    async def test_theme_nested_directory_supported(
        self, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        theme_file = tmp_path / "themes" / "custom" / "nested-theme.yaml"
        theme_file.parent.mkdir(parents=True, exist_ok=True)

        result = await edit_yaml(
            {
                "file": "themes/custom/nested-theme.yaml",
                "action": "add",
                "yaml_path": "nested-theme",
                "content": "primary-color: '#123456'",
                "backup": False,
            }
        )

        assert result["success"] is True
        assert theme_file.exists()

    async def test_configuration_yaml_still_works(
        self, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        config_file = tmp_path / "configuration.yaml"
        config_file.write_text("homeassistant:\n  name: Home")

        result = await edit_yaml(
            {
                "file": "configuration.yaml",
                "action": "add",
                "yaml_path": "template",
                "content": "- sensor:\n    - name: Test\n      state: 'on'",
                "backup": False,
            }
        )

        assert result["success"] is True

    async def test_packages_yaml_still_works(
        self, edit_yaml: EditYaml, tmp_path: Path
    ) -> None:
        package_file = tmp_path / "packages" / "test.yaml"
        package_file.parent.mkdir(parents=True, exist_ok=True)

        result = await edit_yaml(
            {
                "file": "packages/test.yaml",
                "action": "add",
                "yaml_path": "automation",
                "content": "- id: test\n  alias: Test\n  trigger: []",
                "backup": False,
            }
        )

        assert result["success"] is True
