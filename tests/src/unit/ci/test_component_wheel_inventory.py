"""Regression checks for inspecting Core and selecting component wheels and page scripts."""

import base64
import contextlib
import hashlib
import io
import json
import shutil
import subprocess
import tarfile
import urllib.error
import urllib.request
from pathlib import Path
from zipfile import ZipFile

import pytest
import quickjs

from scripts import bundle_component as bundle
from scripts import bundle_imports


def test_upstream_module_without_import_target_stops_bundle_generation(tmp_path):
    wheel = tmp_path / "uvicorn.whl"
    with ZipFile(wheel, "w") as archive:
        archive.writestr("uvicorn/config.py", "PROTOCOLS = {}\n")

    with pytest.raises(
        ValueError, match=r"uvicorn/config\.py: missing rewrite anchor .*protocols"
    ):
        bundle_imports.write_relocations([wheel], tmp_path / "private-imports.zip")


def _wheel(path: Path, **members: str) -> Path:
    with ZipFile(path, "w") as archive:
        for member, source in members.items():
            archive.writestr(member.replace("__", "/") + ".py", source)
    return path


def test_a_rewritten_module_must_be_in_every_platform_wheel(tmp_path):
    wheels = [
        _wheel(tmp_path / "uvicorn-1-musl_x86_64.whl", uvicorn__main="X = 1\n"),
        _wheel(tmp_path / "uvicorn-1-musl_aarch64.whl", uvicorn__config="X = 1\n"),
    ]

    with pytest.raises(ValueError, match=r"uvicorn disagree: missing uvicorn/config"):
        bundle_imports.write_relocations(wheels, tmp_path / "private-imports.zip")


def test_one_rewritten_source_must_serve_every_platform(tmp_path):
    wheels = [
        _wheel(tmp_path / "pkg-1-musl_x86_64.whl", pkg__mod="import pkg\nX = 1\n"),
        _wheel(tmp_path / "pkg-1-musl_aarch64.whl", pkg__mod="import pkg\nX = 2\n"),
    ]

    with pytest.raises(ValueError, match=r"source differs in pkg/mod\.py"):
        bundle_imports.write_relocations(wheels, tmp_path / "private-imports.zip")


def test_a_rewrite_whose_module_left_the_bundle_stops_generation(tmp_path):
    wheel = _wheel(tmp_path / "pkg-1-py3-none-any.whl", pkg__mod="import pkg\n")

    with pytest.raises(ValueError, match=r"Component bundle: missing .* for rewrite"):
        bundle_imports.write_relocations([wheel], tmp_path / "private-imports.zip")


def test_the_server_archive_was_built_from_this_checkout(monkeypatch):
    """CI builds this checkout's archive before the tests."""
    from custom_components.ha_mcp_tools.diagnostics import installed_server_source

    # The unit job's container does not own the checkout, and the suite hides
    # the global git config that says it is safe to read.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.directory")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(bundle.ROOT))

    assert installed_server_source() == bundle.server_source(), (
        "bundle/server.whl was not built from this checkout's src/ha_mcp, so the "
        "embedded-server tests would exercise another server. Run "
        "`uv run python scripts/bundle_component.py --check --archives build`."
    )


def test_embedded_inventory_keeps_memory_store_without_cli_and_client_backends():
    pins = set(json.loads(bundle.IMAGE_PINS.read_text())["exact"])
    wheels = bundle.locked_wheels(pins | bundle.SHARED_BOUNDARIES)
    names = {Path(path).name.split("-")[0] for path in wheels}
    assert {"py_key_value_aio", "beartype", "rich", "pygments"} <= names
    assert not names & {
        "email_validator",
        "cyclopts",
        "rich_rst",
        "aiofile",
        "caio",
        "keyring",
    }


def _host_snapshot_at(monkeypatch, snapshot: Path) -> None:
    """Point the fixed path Renovate's host writes the image facts to at ``snapshot``."""
    monkeypatch.setattr(
        bundle,
        "Path",
        lambda path: (
            snapshot if path == "/opt/ha-mcp-image/stable.json" else Path(path)
        ),
    )


def test_inspect_image_reads_docker_even_with_a_matching_host_snapshot(
    tmp_path, monkeypatch
):
    core = "2026.12.1"
    installed = sorted(bundle.SHARED_BOUNDARIES)
    host = tmp_path / "stable.json"
    host.write_text(json.dumps({"core": core, "installed": installed, "exact": []}))
    recorded = tmp_path / "component-image-pins.json"
    recorded.write_text(json.dumps({"core": core, "exact": installed}))
    monkeypatch.setattr(bundle, "IMAGE_PINS", recorded)
    _host_snapshot_at(monkeypatch, host)

    def docker(args, **kwargs):
        assert f"ghcr.io/home-assistant/home-assistant:{core}" in args
        assert (
            kwargs["input"]
            == Path(bundle.__file__).with_name("component_image.py").read_bytes()
        )
        return subprocess.CompletedProcess(
            args,
            0,
            stdout=json.dumps(
                {"core": core, "installed": installed, "exact": installed}
            ).encode(),
        )

    monkeypatch.setattr(subprocess, "run", docker)
    assert bundle.image_pins(core, check=True, inspect_image=True) == set(installed)


def test_a_core_bump_reads_the_image_without_being_asked_to(tmp_path, monkeypatch):
    """Without --inspect-image, a bump that leaves the pins behind must not pass
    on the old version's record."""
    installed = sorted(bundle.SHARED_BOUNDARIES)
    recorded = tmp_path / "component-image-pins.json"
    recorded.write_text(json.dumps({"core": "2026.12.1", "exact": installed}))
    monkeypatch.setattr(bundle, "IMAGE_PINS", recorded)
    _host_snapshot_at(monkeypatch, tmp_path / "no-snapshot.json")
    image = {"core": "2026.12.2", "installed": installed, "exact": installed}
    commands = []

    def docker(args, **kwargs):
        commands.append(args)
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(image).encode())

    monkeypatch.setattr(subprocess, "run", docker)

    with pytest.raises(SystemExit, match="Stale Core image pins"):
        bundle.image_pins("2026.12.2", check=True, inspect_image=False)
    [command] = commands
    assert "ghcr.io/home-assistant/home-assistant:2026.12.2" in command


def test_sdist_only_dependency_identifies_package_and_architecture(
    tmp_path, monkeypatch
):
    (tmp_path / "scripts").mkdir()
    shutil.copy(
        bundle.ROOT / "scripts/check_ha_constraint_alignment.py", tmp_path / "scripts"
    )
    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "ha-mcp"\nversion = "1"\ndependencies = [{name = "sdist-only"}]\n'
        '[[package]]\nname = "sdist-only"\nversion = "1"\nsdist = {url = "https://example.invalid/pkg.tar.gz"}\n'
    )
    monkeypatch.setattr(bundle, "ROOT", tmp_path)
    with pytest.raises(
        ValueError, match=r"No compatible wheel in uv\.lock for sdist-only on x86_64"
    ):
        bundle.locked_wheels({"ruamel-yaml", "voluptuous-openapi"})


def test_a_checkout_without_wheels_passes_the_inventory_check(tmp_path, monkeypatch):
    checkout = tmp_path / "bundle"
    checkout.mkdir()
    shutil.copy(bundle.BUNDLE / "wheels.json", checkout)
    monkeypatch.setattr(bundle, "BUNDLE", checkout)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *args, **kwargs: pytest.fail("The check downloaded a wheel"),
    )
    bundle.refresh_dependencies(check=True, inspect_image=False, fetch=False)
    assert [path.name for path in checkout.iterdir()] == ["wheels.json"]


def _serve(monkeypatch, files):
    """Answer each URL with its bytes. A list answers one open per item, in
    order; an exception in it is raised for that open."""
    requested = []

    def urlopen(url, timeout):
        requested.append(url)
        answer = files[url]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return contextlib.closing(io.BytesIO(answer))

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return requested


def test_fetch_leaves_exactly_the_locked_wheels_in_the_component(tmp_path, monkeypatch):
    monkeypatch.setattr(bundle, "BUNDLE", tmp_path)
    kept, fresh = b"already here", b"downloaded"
    (tmp_path / "common").mkdir()
    (tmp_path / "common/kept-1-py3-none-any.whl").write_bytes(kept)
    (tmp_path / "common/stale-1-py3-none-any.whl").write_bytes(b"old build")
    (tmp_path / "common/dropped-1-py3-none-any.whl").write_bytes(b"no longer pinned")
    urls = {
        name: f"https://files.invalid/{name}" for name in ("kept", "stale", "native")
    }
    requested = _serve(monkeypatch, {urls["stale"]: fresh, urls["native"]: fresh})
    bundle.fetch_wheels(
        {
            "common/kept-1-py3-none-any.whl": (
                urls["kept"],
                hashlib.sha256(kept).hexdigest(),
            ),
            "common/stale-1-py3-none-any.whl": (
                urls["stale"],
                hashlib.sha256(fresh).hexdigest(),
            ),
            "cp314-musl-x86_64/native-1-cp314-cp314-musllinux_1_2_x86_64.whl": (
                urls["native"],
                hashlib.sha256(fresh).hexdigest(),
            ),
        }
    )
    assert sorted(requested) == sorted([urls["stale"], urls["native"]])
    assert {
        path.relative_to(tmp_path).as_posix(): path.read_bytes()
        for path in tmp_path.glob("*/*.whl")
    } == {
        "common/kept-1-py3-none-any.whl": kept,
        "common/stale-1-py3-none-any.whl": fresh,
        "cp314-musl-x86_64/native-1-cp314-cp314-musllinux_1_2_x86_64.whl": fresh,
    }


def test_fetch_refuses_a_wheel_that_does_not_match_the_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(bundle, "BUNDLE", tmp_path)
    url = "https://files.invalid/tampered"
    requested = _serve(monkeypatch, {url: b"tampered"})
    relative = "common/tampered-1-py3-none-any.whl"
    with pytest.raises(ValueError, match="Wheel hash mismatch: " + relative):
        bundle.fetch_wheels(
            {relative: (url, hashlib.sha256(b"published").hexdigest())}, pause=0
        )
    assert not list(tmp_path.glob("*/*.whl"))
    # Another download would bring the same bytes: a mismatch is not retried.
    assert requested == [url]


def test_a_wheel_download_the_network_dropped_once_still_lands(tmp_path, monkeypatch):
    """A CI run died on one dropped TLS connection (UNEXPECTED_EOF_WHILE_READING)."""
    monkeypatch.setattr(bundle, "BUNDLE", tmp_path)
    url = "https://files.invalid/wheel"
    eof = urllib.error.URLError("[SSL: UNEXPECTED_EOF_WHILE_READING]")
    requested = _serve(monkeypatch, {url: [eof, b"published"]})
    relative = "common/wheel-1-py3-none-any.whl"

    bundle.fetch_wheels(
        {relative: (url, hashlib.sha256(b"published").hexdigest())}, pause=0
    )

    assert requested == [url, url]
    assert (tmp_path / relative).read_bytes() == b"published"


def test_a_wheel_the_network_keeps_failing_stops_the_build(tmp_path, monkeypatch):
    monkeypatch.setattr(bundle, "BUNDLE", tmp_path)
    url = "https://files.invalid/wheel"
    failures = [urllib.error.URLError(f"attempt {n}") for n in (1, 2, 3)]
    requested = _serve(monkeypatch, {url: list(failures)})
    relative = "common/wheel-1-py3-none-any.whl"

    with pytest.raises(urllib.error.URLError) as raised:
        bundle.fetch_wheels(
            {relative: (url, hashlib.sha256(b"published").hexdigest())},
            attempts=3,
            pause=0,
        )

    assert raised.value is failures[-1]
    assert requested == [url] * 3
    assert not list(tmp_path.glob("*/*.whl"))


def test_the_release_zip_is_the_tracked_component_with_its_built_bundle(
    tmp_path, monkeypatch
):
    # The unit container runs as another user than the checkout's owner.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.directory")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(bundle.ROOT))
    target = tmp_path / "ha_mcp_tools.zip"
    bundle.write_release_zip(target)
    with ZipFile(target) as archive:
        names = set(archive.namelist())
    inventory = json.loads((bundle.BUNDLE / "wheels.json").read_text())
    built = {
        "wheels.json",
        "server.whl",
        "private-imports.zip",
        "core-js.json",
        "core-js.js",
        "linkedom.json",
        "linkedom.js",
        *inventory,
    }
    # Flat, as the Marketplace extracts it into the integration's directory.
    assert {"manifest.json", "__init__.py"} <= names
    assert {
        name.removeprefix("bundle/") for name in names if "bundle/" in name
    } == built
    assert not [name for name in names if "__pycache__" in name]


def test_the_release_zip_refuses_a_bundle_that_differs_from_its_inventory(
    tmp_path, monkeypatch
):
    incomplete = tmp_path / "bundle"
    incomplete.mkdir()
    listed = ["common/absent-1-py3-none-any.whl"]
    (incomplete / "wheels.json").write_text(json.dumps(listed))
    monkeypatch.setattr(bundle, "BUNDLE", incomplete)
    with pytest.raises(SystemExit, match="differs from its inventory"):
        bundle.write_release_zip(tmp_path / "ha_mcp_tools.zip")
    assert not (tmp_path / "ha_mcp_tools.zip").exists()


_LINKEDOM = bundle.PAGE_SCRIPTS["LINKEDOM"]
_CORE_JS = bundle.PAGE_SCRIPTS["CORE_JS"]
# A linkedom ``worker.js``: an ES module whose exports the bundle makes globals.
_WALK = """    if (shadowRoots.has(element))
      element = shadowRoots.get(element).shadowRoot;
    let {[NEXT]: next, [END]: end} = element;
    while (next !== end) {
      if (next.nodeType === ELEMENT_NODE)
        trigger(next);
      next = next[NEXT];
    }
"""
_WORKER = (
    "export const shared = 1;\n"
    "const connectedCallback = element => {\n"
    + _WALK.replace("trigger", "triggerConnected")
    + "};\nconst disconnectedCallback = element => {\n"
    + _WALK.replace("trigger", "triggerDisconnected")
    + "};\n"
    "function parseHTML() {}\nclass GlobalEvent {}\n"
    "export { parseHTML, GlobalEvent as Event };\n"
)


def _linkedom_tarball(worker: str, member: str = "package/worker.js") -> bytes:
    """An npm tarball whose ``member`` (linkedom's ``worker.js``) is ``worker``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        data = worker.encode()
        info = tarfile.TarInfo(member)
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _integrity(tarball: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(tarball).digest()).decode()


def _pin(bundle_dir: Path, version: str, integrity: str) -> Path:
    pin = bundle_dir / "linkedom.json"
    pin.write_text(json.dumps({"version": version, "integrity": integrity}))
    return pin


def _registry(version: str, tarball: bytes, integrity: str) -> dict[str, bytes]:
    """The npm registry's metadata of linkedom ``version`` and its tarball."""
    metadata = {
        "name": "linkedom",
        "version": version,
        "dist": {"integrity": integrity},
    }
    return {
        f"{bundle.NPM_REGISTRY}/linkedom/{version}": json.dumps(metadata).encode(),
        f"{bundle.NPM_REGISTRY}/linkedom/-/linkedom-{version}.tgz": tarball,
    }


def test_a_refresh_pins_the_registry_integrity_and_bundles_that_linkedom(
    tmp_path, monkeypatch
):
    """A version bump edits only the pin's version: the refresh takes that
    release's integrity from the registry and bundles it as a scoped script."""
    monkeypatch.setattr(bundle, "BUNDLE", tmp_path)
    tarball = _linkedom_tarball(_WORKER)
    pin = _pin(tmp_path, "9.9.9", "sha512-of-the-previous-release")
    requested = _serve(monkeypatch, _registry("9.9.9", tarball, _integrity(tarball)))

    bundle.refresh_page_script(_LINKEDOM, check=False, fetch=True, pause=0)

    assert json.loads(pin.read_text()) == {
        "version": "9.9.9",
        "integrity": _integrity(tarball),
    }
    script = (tmp_path / "linkedom.js").read_text()
    assert script.startswith(
        bundle.PAGE_SCRIPTS["header"](_LINKEDOM, "9.9.9", _integrity(tarball))
    )
    assert "\n(function () {\n" in script
    assert "\nconst shared = 1;" in script
    assert script.endswith(
        "globalThis.__linkedom = {parseHTML: parseHTML, Event: GlobalEvent};\n})();"
    )
    assert len(requested) == 2
    # The bundled release is the pinned one: it is not downloaded again.
    bundle.refresh_page_script(_LINKEDOM, check=False, fetch=True, pause=0)
    assert len(requested) == 3


def test_core_js_is_bundled_as_published(tmp_path, monkeypatch):
    """core-js's build is already a plain script: it ships as is, under the
    release it was made from."""
    monkeypatch.setattr(bundle, "BUNDLE", tmp_path)
    minified = "!function(){globalThis.URL=function(){};}();"
    tarball = _linkedom_tarball(minified, "package/minified.js")
    (tmp_path / "core-js.json").write_text(
        json.dumps({"version": "9.9.9", "integrity": "sha512-of-the-previous"})
    )
    _serve(
        monkeypatch,
        {
            f"{bundle.NPM_REGISTRY}/core-js-bundle/9.9.9": json.dumps(
                {"dist": {"integrity": _integrity(tarball)}}
            ).encode(),
            f"{bundle.NPM_REGISTRY}/core-js-bundle/-/core-js-bundle-9.9.9.tgz": tarball,
        },
    )

    bundle.refresh_page_script(_CORE_JS, check=False, fetch=True, pause=0)

    assert (tmp_path / "core-js.js").read_text() == (
        bundle.PAGE_SCRIPTS["header"](_CORE_JS, "9.9.9", _integrity(tarball)) + minified
    )


def test_a_linkedom_tarball_that_does_not_match_its_integrity_is_refused(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(bundle, "BUNDLE", tmp_path)
    published = _linkedom_tarball(_WORKER)
    _pin(tmp_path, "9.9.9", _integrity(published))
    tampered = _linkedom_tarball(_WORKER + "globalThis.tampered = 1;\n")
    requested = _serve(monkeypatch, _registry("9.9.9", tampered, _integrity(published)))

    with pytest.raises(ValueError, match="does not match its pinned integrity"):
        bundle.refresh_page_script(_LINKEDOM, check=False, fetch=True, pause=0)

    assert not (tmp_path / "linkedom.js").exists()
    # Another download would bring the same bytes: a mismatch is not retried.
    assert requested.count(f"{bundle.NPM_REGISTRY}/linkedom/-/linkedom-9.9.9.tgz") == 1


def test_a_linkedom_write_cut_short_leaves_no_bundle_to_reuse(tmp_path, monkeypatch):
    """The check reads only the bundle's header line: a partial file left by a
    failed write (a full disk) would pass it on the next build."""
    monkeypatch.setattr(bundle, "BUNDLE", tmp_path)
    tarball = _linkedom_tarball(_WORKER)
    _pin(tmp_path, "9.9.9", _integrity(tarball))
    _serve(monkeypatch, _registry("9.9.9", tarball, _integrity(tarball)))
    write_text = Path.write_text

    def cut_short(self, data, *args, **kwargs):
        if self.name not in ("linkedom.js", "linkedom.js.tmp"):
            return write_text(self, data, *args, **kwargs)
        write_text(self, data[:200], *args, **kwargs)
        raise OSError("No space left on device")

    monkeypatch.setattr(Path, "write_text", cut_short)

    with pytest.raises(OSError, match="No space left"):
        bundle.refresh_page_script(_LINKEDOM, check=False, fetch=True, pause=0)

    assert not (tmp_path / "linkedom.js").exists()


def test_the_check_fails_a_pin_whose_integrity_is_not_its_versions(
    tmp_path, monkeypatch
):
    """A pin whose version was raised without its integrity fails the check,
    also over a ``linkedom.js`` bundled from the previous release."""
    monkeypatch.setattr(bundle, "BUNDLE", tmp_path)
    previous = _linkedom_tarball(_WORKER)
    (tmp_path / "linkedom.js").write_text(
        bundle.PAGE_SCRIPTS["build"](_LINKEDOM, previous, "9.9.8", _integrity(previous))
    )
    pin = _pin(tmp_path, "9.9.9", _integrity(previous))
    pinned = pin.read_text()
    released = _linkedom_tarball(_WORKER + "globalThis.released = 1;\n")
    _serve(monkeypatch, _registry("9.9.9", released, _integrity(released)))

    with pytest.raises(SystemExit, match=r"Stale bundle/linkedom\.json"):
        bundle.refresh_page_script(_LINKEDOM, check=True, fetch=True, pause=0)

    assert pin.read_text() == pinned


def test_linkedom_formats_css_numbers_and_leaves_the_page_without_intl():
    """QuickJS has no Intl: linkedom would not load, and one left on the page
    would keep the frontend from installing its own."""
    worker = _WORKER.replace(
        "export { parseHTML",
        'const formatter = new Intl.NumberFormat("en-US", {\n'
        "  useGrouping: false, maximumFractionDigits: 6 });\n"
        "const written = [1.5, 12345, 1 / 3].map(n => formatter.format(n)).join();\n"
        "export { written, parseHTML",
    )
    context = quickjs.Context()
    context.eval(bundle.PAGE_SCRIPTS["dom_from_worker"](worker))

    assert context.eval("__linkedom.written") == "1.5,12345,0.333333"
    assert context.eval("typeof Intl") == "undefined"


def test_a_linkedom_that_connects_its_elements_another_way_is_refused():
    """Bundled as it is, a page would again miss the elements inside others."""
    with pytest.raises(ValueError, match="changed shape"):
        bundle.PAGE_SCRIPTS["dom_from_worker"](
            _WORKER.replace("triggerDisconnected", "other")
        )
