"""File writes keep stored bytes, and report what Home Assistant needs after them.

Kept apart from ``test_custom_component_file_edits.py``, which covers the edit
matching itself.
"""

import os
import sys
from pathlib import Path
from typing import Any

import pytest
from homeassistant.components.homeassistant import services as homeassistant_services
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.template import MAX_CUSTOM_TEMPLATE_SIZE
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import async_mock_service

from custom_components.ha_mcp_tools import (
    SERVICE_DELETE_FILE,
    SERVICE_READ_FILE,
    SERVICE_WRITE_FILE,
    file_ops,
    file_post_action,
)
from custom_components.ha_mcp_tools.file_ops import (
    edit_file_sync,
    refusal_text,
    write_text_atomic,
)

from .._edit_yaml import EditYaml, make_edit_yaml
from .._file_services import make_file_service

needs_symlinks = pytest.mark.skipif(
    sys.platform == "win32", reason="creating symlinks needs privileges on Windows"
)


def _edit(old: str, new: str) -> dict[str, str]:
    return {"old": old, "new": new}


def _replace_file(path: str, content: str) -> dict[str, str]:
    return {
        "file": path,
        "action": "replace_file",
        "yaml_path": "",
        "content": content,
    }


async def _write_template(hass: HomeAssistant, rel_path: str, size: int = 1) -> None:
    """Put a ``size``-byte template file at ``rel_path`` in the config dir."""
    path = Path(hass.config.path(rel_path))

    def write() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)

    await hass.async_add_executor_job(write)


@pytest.fixture
async def edit_yaml(hass: HomeAssistant) -> EditYaml:
    return await make_edit_yaml(hass)


class TestWholeFileReplace:
    async def test_a_sibling_tmp_file_survives(
        self, hass: HomeAssistant, edit_yaml: EditYaml
    ) -> None:
        """The swap used a fixed foo.tmp, which deleted a file of that name."""
        themes = Path(hass.config.config_dir) / "themes"
        themes.mkdir()
        target = themes / "foo.yaml"
        target.write_text("a: 1\n")
        sibling = themes / "foo.tmp"
        sibling.write_text("keep me")

        result = await edit_yaml(_replace_file("themes/foo.yaml", "a: 2\n"))

        assert result["success"] is True, result
        assert target.read_text() == "a: 2\n"
        assert sibling.read_text() == "keep me"
        assert sorted(p.name for p in themes.iterdir()) == ["foo.tmp", "foo.yaml"]

    async def test_a_missing_file_is_created_with_its_folder(
        self, hass: HomeAssistant, edit_yaml: EditYaml
    ) -> None:
        target = Path(hass.config.config_dir) / "themes" / "new.yaml"

        result = await edit_yaml(_replace_file("themes/new.yaml", "a: 1\r\n"))

        assert result["success"] is True
        assert target.read_bytes() == b"a: 1\r\n"
        assert result["size"] == 6

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    async def test_the_file_mode_survives(
        self, hass: HomeAssistant, edit_yaml: EditYaml
    ) -> None:
        themes = Path(hass.config.config_dir) / "themes"
        themes.mkdir()
        target = themes / "foo.yaml"
        target.write_text("a: 1\n")
        os.chmod(target, 0o640)

        result = await edit_yaml(_replace_file("themes/foo.yaml", "a: 2\n"))

        assert result["success"] is True, result
        assert target.stat().st_mode & 0o777 == 0o640

    @needs_symlinks
    async def test_a_symlink_stays_a_link(
        self, hass: HomeAssistant, edit_yaml: EditYaml
    ) -> None:
        themes = Path(hass.config.config_dir) / "themes"
        themes.mkdir()
        real = themes / "real.yaml"
        real.write_text("a: 1\n")
        link = themes / "link.yaml"
        link.symlink_to(real)

        result = await edit_yaml(_replace_file("themes/link.yaml", "a: 2\n"))

        assert result["success"] is True, result
        assert link.is_symlink()
        assert real.read_text() == "a: 2\n"

    def test_a_failed_new_write_leaves_no_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "new.yaml"
        real_open = open

        class _FailingWrite:
            def __init__(self, handle: Any) -> None:
                self.handle = handle

            def __enter__(self) -> _FailingWrite:
                return self

            def __exit__(self, *_exc: object) -> None:
                self.handle.close()

            def close(self) -> None:
                self.handle.close()

            def write(self, _data: bytes) -> int:
                raise OSError("disk full")

        monkeypatch.setattr(
            file_ops,
            "open",
            lambda *args, **kwargs: _FailingWrite(real_open(*args, **kwargs)),
            raising=False,
        )

        with pytest.raises(OSError, match="disk full"):
            write_text_atomic(target, "a: 1")

        assert not target.exists()


class TestLineEndingsAsStored:
    async def test_read_can_keep_crlf(self, hass: HomeAssistant) -> None:
        call = await make_file_service(hass)
        target = Path(hass.config.config_dir) / "www" / "card.js"
        target.parent.mkdir()
        target.write_bytes(b"one\r\ntwo\r\n")

        kept = await call(
            SERVICE_READ_FILE, {"path": "www/card.js", "keep_line_endings": True}
        )
        shown = await call(SERVICE_READ_FILE, {"path": "www/card.js"})

        assert kept["success"] is True
        assert shown["success"] is True
        assert kept["content"] == "one\r\ntwo\r\n"
        assert shown["content"] == "one\ntwo\n"

    async def test_write_stores_line_endings_as_sent(self, hass: HomeAssistant) -> None:
        """A restore of a CRLF snapshot must write CRLF back, on any OS."""
        call = await make_file_service(hass)
        target = Path(hass.config.config_dir) / "www" / "card.js"

        result = await call(
            SERVICE_WRITE_FILE,
            {"path": "www/card.js", "content": "one\r\ntwo\n", "overwrite": True},
        )

        assert result["success"] is True
        assert target.read_bytes() == b"one\r\ntwo\n"


class TestLineEndingRefusals:
    def test_an_edit_of_line_endings_only_is_refused(self, tmp_path: Path) -> None:
        """Compared after translation, this edit would save nothing; compared
        before, it was refused as identical to 'new'."""
        target = tmp_path / "a.txt"
        target.write_bytes(b"alpha\r\nbeta\r\n")

        result = edit_file_sync(target, [_edit("beta\n", "beta\r\n")])

        assert result["_error"] == "line_endings_only"
        assert target.read_bytes() == b"alpha\r\nbeta\r\n"

    def test_a_miss_in_a_mixed_file_says_the_file_is_mixed(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "a.txt"
        target.write_bytes(b"one\r\ntwo\r\nthree\n")

        result = edit_file_sync(target, [_edit("one\ntwo", "x")])

        assert result == {
            "_error": "old_not_found",
            "edit_index": 0,
            "line_endings": "mixed",
        }
        reason = result.pop("_error")
        assert "mixes CRLF and LF" in refusal_text(reason, "a.txt", result)

    def test_a_single_line_miss_in_a_mixed_file_stays_generic(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "a.txt"
        target.write_bytes(b"one\r\ntwo\n")

        result = edit_file_sync(target, [_edit("missing", "x")])

        assert "line_endings" not in result

    def test_a_multi_line_old_matches_lines_stored_with_its_ending(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "a.txt"
        target.write_bytes(b"one\r\ntwo\nthree\n")

        edit_file_sync(target, [_edit("two\nthree", "TWO\nTHREE")])

        assert target.read_bytes() == b"one\r\nTWO\nTHREE\n"


# Every field a refusal can carry, so each template is rendered once.
_REFUSAL_FIELDS = {
    "edit_index": 1,
    "invalid_edit_indexes": [1],
    "matches": 2,
    "parent": "/share",
}


@pytest.mark.parametrize("reason", file_ops.REFUSALS)
def test_every_refusal_renders(reason: str) -> None:
    """A missing field or template would raise KeyError inside the service."""
    text = refusal_text(reason, "www/a.css", dict(_REFUSAL_FIELDS))

    assert "{" not in text


def test_every_refusal_reason_has_a_template() -> None:
    source = Path(file_ops.__file__).read_text(encoding="utf-8")
    reasons = {
        line.split('"_error": "')[1].split('"')[0]
        for line in source.splitlines()
        if '"_error": "' in line
    }

    assert reasons == set(file_ops.REFUSALS)


class TestAfterFileWrite:
    @pytest.mark.parametrize("path", ["themes/rev.yaml", "themes/sub/rev.yml"])
    async def test_a_theme_is_reloaded(self, hass: HomeAssistant, path: str) -> None:
        reload_calls = async_mock_service(hass, "frontend", "reload_themes")

        info = await file_post_action.after_file_write(hass, path)

        assert len(reload_calls) == 1
        assert reload_calls[0].data == {}
        assert info == {
            "post_action": "reload_performed",
            "reload_service": "frontend.reload_themes",
        }

    async def test_a_failed_custom_template_reload_is_reported(
        self, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Core's reload handler can report a failure after the write."""
        assert await async_setup_component(hass, "homeassistant", {})

        async def fail_reload(_hass: HomeAssistant) -> None:
            raise HomeAssistantError("reload boom")

        monkeypatch.setattr(
            homeassistant_services, "async_load_custom_templates", fail_reload
        )

        info = await file_post_action.after_file_write(hass, "custom_templates/x.jinja")

        assert info["post_action"] == "reload_available"
        assert info["reload_service"] == "homeassistant.reload_custom_templates"
        assert info["reload_error"] == "reload boom"

    async def test_a_custom_template_is_reloaded(self, hass: HomeAssistant) -> None:
        assert await async_setup_component(hass, "homeassistant", {})
        await _write_template(hass, "custom_templates/sub/rev.jinja")

        info = await file_post_action.after_file_write(
            hass, "custom_templates/sub/rev.jinja"
        )

        assert info == {
            "post_action": "reload_performed",
            "reload_service": "homeassistant.reload_custom_templates",
        }

    @pytest.mark.parametrize(
        ("name", "size"),
        [("rev.txt", 10), ("rev.jinja", MAX_CUSTOM_TEMPLATE_SIZE + 1)],
        ids=["not-jinja", "too-large"],
    )
    async def test_a_template_cores_loader_did_not_load_is_flagged(
        self, hass: HomeAssistant, name: str, size: int
    ) -> None:
        """The reload runs, and a file Core's template loader does not hold
        after it is named."""
        assert await async_setup_component(hass, "homeassistant", {})
        await _write_template(hass, f"custom_templates/{name}", size)

        info = await file_post_action.after_file_write(hass, f"custom_templates/{name}")

        assert info["post_action"] == "reload_performed"
        assert info["reload_service"] == "homeassistant.reload_custom_templates"
        [warning] = info["warnings"]
        assert name in warning

    async def test_a_dashboard_file_names_its_dashboard(
        self, hass: HomeAssistant
    ) -> None:
        assert await async_setup_component(
            hass,
            "lovelace",
            {
                "lovelace": {
                    "dashboards": {
                        "rev-2976": {
                            "mode": "yaml",
                            "filename": "dashboards/rev.yaml",
                            "title": "Rev",
                        },
                        "other-dash": {
                            "mode": "yaml",
                            "filename": "dashboards/other.yaml",
                            "title": "Other",
                        },
                    }
                }
            },
        )

        info = await file_post_action.after_file_write(hass, "dashboards/rev.yaml")

        assert [row["url_path"] for row in info["dashboards"]] == ["rev-2976"]
        assert info["dashboards"][0]["mode"] == "yaml"
        assert info["dashboards"][0]["title"] == "Rev"
        assert set(info) == {"dashboards"}

    @pytest.mark.parametrize("name", ["main.yaml", "main.txt"])
    async def test_a_dashboard_file_outside_dashboards_is_tied_to_its_dashboard(
        self, hass: HomeAssistant, tmp_path: Path, name: str
    ) -> None:
        """A write names the dashboard the file backs, and a delete warns that
        the dashboard stops loading. Core loads a file with any suffix."""
        (tmp_path / "yaml_dash").mkdir()
        entry = {"mode": "yaml", "title": "Mine", "filename": f"yaml_dash/{name}"}
        assert await async_setup_component(
            hass, "lovelace", {"lovelace": {"dashboards": {"my-yaml": entry}}}
        )
        files = await make_file_service(hass, allowed="yaml_dash")
        path = {"path": f"yaml_dash/{name}"}

        written = await files(SERVICE_WRITE_FILE, {**path, "content": "views: []\n"})
        deleted = await files(SERVICE_DELETE_FILE, path)

        assert [row["url_path"] for row in written["dashboards"]] == ["my-yaml"]
        assert "my-yaml" in deleted["warnings"][0]

    async def test_an_unused_dashboard_file_is_flagged(
        self, hass: HomeAssistant
    ) -> None:
        assert await async_setup_component(hass, "lovelace", {"lovelace": {}})

        info = await file_post_action.after_file_write(hass, "dashboards/rev.yaml")

        assert "No YAML dashboard names dashboards/rev.yaml" in info["warnings"][0]

    async def test_an_absolute_path_inside_the_config_dir_counts(
        self,
        hass: HomeAssistant,
    ) -> None:
        """A custom directory can name the config dir by its absolute path."""
        assert await async_setup_component(hass, "homeassistant", {})
        await _write_template(hass, "custom_templates/rev.jinja")
        path = str(Path(hass.config.config_dir) / "custom_templates" / "rev.jinja")

        info = await file_post_action.after_file_write(hass, path)

        assert info == {
            "post_action": "reload_performed",
            "reload_service": "homeassistant.reload_custom_templates",
        }

    async def test_unreadable_dashboards_claim_nothing(
        self, hass: HomeAssistant
    ) -> None:
        """Without Core's dashboards nothing was checked, so nothing is said."""

        info = await file_post_action.after_file_write(hass, "dashboards/rev.yaml")

        assert info == {}

    @pytest.mark.parametrize("www_at_start", [False, True])
    async def test_a_www_file_local_does_not_serve_yet_is_flagged(
        self, hass: HomeAssistant, www_at_start: bool
    ) -> None:
        """Core registers /local/ at startup, and only if www/ existed then."""
        if www_at_start:
            (Path(hass.config.config_dir) / "www").mkdir()
        assert await async_setup_component(hass, "frontend", {})

        info = await file_post_action.after_file_write(hass, "www/sub/card.js")

        if www_at_start:
            assert info == {}
        else:
            assert "/local/sub/card.js" in info["warnings"][0]

    @pytest.mark.parametrize(
        "path", ["www/card.js", "/share/themes/x.yaml", "themes/readme.md"]
    )
    async def test_other_files_need_nothing(
        self, hass: HomeAssistant, path: str
    ) -> None:
        reload_calls = async_mock_service(hass, "frontend", "reload_themes")

        assert await file_post_action.after_file_write(hass, path) == {}
        assert reload_calls == []


async def test_an_edit_reports_the_theme_reload(
    hass: HomeAssistant,
) -> None:
    call = await make_file_service(hass)
    themes = Path(hass.config.config_dir) / "themes"
    themes.mkdir()
    target = themes / "rev.yaml"
    target.write_text("rev:\n  primary-color: red\n")
    reload_calls = async_mock_service(hass, "frontend", "reload_themes")

    response = await call(
        file_ops.SERVICE_EDIT_FILE,
        {"path": "themes/rev.yaml", "edits": [_edit("red", "blue")]},
    )

    assert response is not None
    assert response["success"] is True
    assert response["post_action"] == "reload_performed"
    assert target.read_text() == "rev:\n  primary-color: blue\n"
    assert len(reload_calls) == 1


class TestAfterFileDelete:
    async def test_a_deleted_theme_is_reloaded(self, hass: HomeAssistant) -> None:
        reload_calls = async_mock_service(hass, "frontend", "reload_themes")

        info = await file_post_action.after_file_delete(hass, "themes/rev.yaml")

        assert len(reload_calls) == 1
        assert info["reload_service"] == "frontend.reload_themes"

    async def test_a_deleted_custom_template_is_reloaded(
        self, hass: HomeAssistant
    ) -> None:
        assert await async_setup_component(hass, "homeassistant", {})

        info = await file_post_action.after_file_delete(
            hass, "custom_templates/rev.jinja"
        )

        assert info == {
            "post_action": "reload_performed",
            "reload_service": "homeassistant.reload_custom_templates",
        }

    async def test_a_dashboard_left_without_its_file_is_named(
        self, hass: HomeAssistant
    ) -> None:
        assert await async_setup_component(
            hass,
            "lovelace",
            {
                "lovelace": {
                    "dashboards": {
                        "rev-2976": {
                            "mode": "yaml",
                            "filename": "dashboards/rev.yaml",
                            "title": "Rev",
                        }
                    }
                }
            },
        )

        info = await file_post_action.after_file_delete(hass, "dashboards/rev.yaml")

        assert "rev-2976" in info["warnings"][0]

    @pytest.mark.parametrize(
        ("url", "path"),
        [
            ("/local/sub/card.js?v=2", "www/sub/card.js"),
            ("/local/my%20card.js", "www/my card.js"),
            ("/local/./old/../card.js", "www/card.js"),
            (
                "/hacsfiles/button-card/button-card.js?hacstag=1",
                "www/community/button-card/button-card.js",
            ),
        ],
    )
    async def test_a_resource_left_without_its_file_is_named(
        self, hass: HomeAssistant, hass_storage: dict[str, Any], url: str, path: str
    ) -> None:
        """Storage-mode resources are read from disk on first use."""
        other_origin = f"https://cdn.example{url}"
        hass_storage["lovelace_resources"] = {
            "version": 1,
            "key": "lovelace_resources",
            "data": {
                "items": [
                    {"id": "a", "type": "module", "url": url},
                    {"id": "b", "type": "module", "url": "/local/other.js"},
                    {"id": "c", "type": "module", "url": other_origin},
                ]
            },
        }
        assert await async_setup_component(hass, "lovelace", {"lovelace": {}})

        info = await file_post_action.after_file_delete(hass, path)

        assert url in info["warnings"][0]
        assert "/local/other.js" not in info["warnings"][0]
        assert other_origin not in info["warnings"][0]

    async def test_resources_that_cannot_be_read_are_reported(
        self, hass: HomeAssistant, hass_storage: dict[str, Any]
    ) -> None:
        # Core refuses a store newer than its own version.
        hass_storage["lovelace_resources"] = {
            "version": 99,
            "key": "lovelace_resources",
            "data": {"items": []},
        }
        assert await async_setup_component(hass, "lovelace", {"lovelace": {}})

        info = await file_post_action.after_file_delete(hass, "www/card.js")

        assert "could not be read" in info["warnings"][0]

    @pytest.mark.parametrize(
        "path",
        [
            "www/unused.js",
            "dashboards/unused.yaml",
            "themes/readme.md",
            "custom_templates/notes.txt",
            "/share/themes/x.yaml",
        ],
    )
    async def test_a_file_nothing_loads_needs_nothing(
        self, hass: HomeAssistant, path: str
    ) -> None:
        assert await async_setup_component(hass, "lovelace", {"lovelace": {}})
        reload_calls = async_mock_service(hass, "frontend", "reload_themes")

        assert await file_post_action.after_file_delete(hass, path) == {}
        assert reload_calls == []


async def test_a_delete_reports_the_theme_reload(hass: HomeAssistant) -> None:
    call = await make_file_service(hass)
    themes = Path(hass.config.config_dir) / "themes"
    themes.mkdir()
    (themes / "rev.yaml").write_text("rev:\n  primary-color: red\n")
    reload_calls = async_mock_service(hass, "frontend", "reload_themes")

    response = await call(SERVICE_DELETE_FILE, {"path": "themes/rev.yaml"})

    assert response["success"] is True
    assert response["post_action"] == "reload_performed"
    assert len(reload_calls) == 1
