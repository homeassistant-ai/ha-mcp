"""Python wrapper for the JSDOM harness at ``tests/js/harness.mjs``.

Used by the ``test_*_js_behavior.py`` modules under ``tests/src/unit/``
to drive real ``<script>`` bodies through a Node + JSDOM sandbox and
assert on observable side effects (fetches issued, broadcasts emitted,
DOM mutated, ``location.reload`` invoked).

Layered on top of — not a replacement for — the auto-discovery parse
guard in ``test_rendered_scripts_parse.py``. The parse guard is the
cheap canary that catches Python-consumed escape sequences and other
syntax errors; this harness adds behavioural assertions.
"""

from __future__ import annotations

import atexit
import errno
import json
import math
import os
import queue
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

import pytest

# Path to the harness — repo-relative, resolved once at import time.
HARNESS_PATH = Path(__file__).resolve().parents[2] / "js" / "harness.mjs"
BUNDLE_SCRIPT_PATH = HARNESS_PATH.parent / "bundle_script.mjs"
JS_DEPS_DIR = HARNESS_PATH.parent


def _node_binary() -> str:
    """Return the node binary to invoke. Default is PATH-resolved
    ``node``; ``NODE_BINARY`` env var overrides for sandboxed runners
    that pin a specific path.
    """
    return os.environ.get("NODE_BINARY", "node")


def _default_timeout_s() -> float:
    """Per-run node timeout, overridable via ``HA_MCP_JS_HARNESS_TIMEOUT``.

    15s suits CI, where node + jsdom start up in about a second. The first
    run on each pytest worker also pays that start-up, which on slower
    hardware can approach the limit; the override is for that case. An
    unparseable or non-positive override falls back to the default rather
    than failing collection.
    """
    try:
        override = float(os.environ.get("HA_MCP_JS_HARNESS_TIMEOUT", ""))
    except ValueError:
        return 15.0
    return override if math.isfinite(override) and override > 0 else 15.0


def _esbuild_binary() -> Path:
    """Return the esbuild binary path. Default is the project-local
    install from ``tests/js/package-lock.json``; ``ESBUILD_BINARY`` env
    var overrides for environments that supply esbuild elsewhere.
    """
    override = os.environ.get("ESBUILD_BINARY")
    if override:
        return Path(override)
    return JS_DEPS_DIR / "node_modules" / ".bin" / "esbuild"


def _node_available() -> bool:
    return shutil.which(_node_binary()) is not None


def _jsdom_installed() -> bool:
    return (JS_DEPS_DIR / "node_modules" / "jsdom" / "package.json").is_file()


def missing_dep(message: str) -> NoReturn:
    """Skip the calling test, or fail it in CI.

    GitHub Actions sets ``CI=true``. A workflow that lost its install step
    then turns red instead of quietly dropping the coverage.
    """
    if os.environ.get("CI", "").lower() in ("1", "true", "yes"):
        pytest.fail(f"CI: {message}")
    pytest.skip(message)


def skip_if_unsupported() -> None:
    """Skip the calling test when node or jsdom is missing.

    CI installs both in the ``unit-tests`` job
    (``.github/workflows/pr.yml``). Local devs who haven't run
    ``npm install`` in ``tests/js/`` get a skip instead of a confusing
    failure.
    """
    if not _node_available():
        pytest.skip(
            "node not installed — install Node.js to run JS behaviour tests",
            allow_module_level=True,
        )
    if not _jsdom_installed():
        pytest.skip(
            "jsdom not installed — run `npm install` in tests/js/ to enable "
            "JS behaviour tests",
            allow_module_level=True,
        )


@dataclass
class HarnessResult:
    """Side effects observed while the script ran.

    Mirrors the JSON contract documented in ``tests/js/harness.mjs``.
    Methods are convenience matchers — tests can also inspect the raw
    lists directly.
    """

    fetches: list[dict[str, Any]] = field(default_factory=list)
    broadcasts: list[dict[str, Any]] = field(default_factory=list)
    reloads: int = 0
    alerts: list[str] = field(default_factory=list)
    confirms: list[str] = field(default_factory=list)
    console: list[dict[str, Any]] = field(default_factory=list)
    status: str | None = None
    dom: str = ""
    errors: list[str] = field(default_factory=list)

    def fetches_to(self, pattern: str) -> list[dict[str, Any]]:
        """Return every fetch whose URL contains ``pattern`` (substring match)."""
        return [f for f in self.fetches if pattern in f["url"]]

    def broadcasts_of_type(self, type_: str) -> list[dict[str, Any]]:
        """Return every broadcast whose ``data.type`` equals ``type_``."""
        out = []
        for b in self.broadcasts:
            data = b.get("data") or {}
            if isinstance(data, dict) and data.get("type") == type_:
                out.append(b)
        return out


def _assert_clean_init(result: HarnessResult) -> None:
    """Fail loud on a script-init, transpile, invoke or jsdom error.

    A JS behaviour test asserts on side effects (fetches, broadcasts,
    reloads, alerts). When the script throws at init time the side
    effects come back empty, the side-effect assertion fires with a
    misleading message ("expected 1 POST, got 0"), and the actual root
    cause sits in ``result.errors``. Calling this at the top of every
    test surfaces the real error first.
    """
    init_errors = [
        e
        for e in result.errors
        if e.startswith(("script init:", "transpile failure", "invoke:", "jsdom error"))
    ]
    assert not init_errors, f"script failed to initialise: {init_errors}"


def run_script(
    script: str,
    *,
    prelude: str = "",
    invoke: str = "",
    fetch_map: dict[str, dict[str, Any]] | None = None,
    broadcast_events: list[dict[str, Any]] | None = None,
    initial_html: str | None = None,
    settle_ms: int = 120000,
    timeout_s: float | None = None,
    language: str = "js",
    broadcast_channel_unavailable: bool = False,
) -> HarnessResult:
    """Run ``script`` in JSDOM and return observed side effects.

    Parameters mirror the JSON contract in ``tests/js/harness.mjs``.

    ``fetch_map`` keys are URL substrings; values are
    ``{"status": int, "body"?: str, "json"?: any, "headers"?: {...},
    "throw"?: str, "responses"?: [...], "byMethod"?: {...}}``. ``responses`` sequences
    per-call overrides; the last entry sticks after exhaustion. Missing
    routes default to 404.

    ``byMethod`` keys a route by HTTP verb --
    ``{"byMethod": {"GET": ..., "POST": ...}}`` -- each verb getting its
    own independent ``responses`` counter (``default`` covers the rest).
    Use it whenever GET and POST share a URL, so a test targeting the
    POST does not have to hand-count the init GETs and hope that count
    never changes.

    ``invoke`` runs after the script body — use it to call a function
    the script exposes on ``window`` (e.g. ``"await window.restartAddon();"``)
    or to dispatch DOM events.

    ``settle_ms`` is virtual time, not wall time — set generously
    (default covers the 60 s addon-restart probe window with margin).

    ``broadcast_channel_unavailable`` deletes ``window.BroadcastChannel``
    before the script runs, so the production
    ``typeof BroadcastChannel === 'function'`` null-guard branch is
    exercised. Without this, JSDOM always provides BroadcastChannel and
    the guard never fires in tests.
    """
    skip_if_unsupported()

    request = {
        "script": script,
        "prelude": prelude,
        "invoke": invoke,
        "fetchMap": fetch_map or {},
        "broadcastEvents": broadcast_events or [],
        "initialHtml": initial_html or "<!DOCTYPE html><html><body></body></html>",
        "settleMs": settle_ms,
        "language": language,
        "broadcastChannelUnavailable": broadcast_channel_unavailable,
    }

    timeout = _default_timeout_s() if timeout_s is None else timeout_s
    with _worker_lock:
        return HarnessResult(**_harness_worker().run(request, timeout))


class _HarnessWorker:
    """One node process running ``harness.mjs`` for many runs.

    Requests and replies are single JSON lines. Threads drain stdout and
    stderr, so a run's timeout can be enforced and a full stderr pipe never
    blocks node. A run that times out, kills node or garbles the stream
    closes the worker; the next run starts a new one. Each failure shows the
    stderr no earlier failure has shown, so output from a crash between runs
    is not lost.
    """

    def __init__(self) -> None:
        self._cmd = [_node_binary(), str(HARNESS_PATH)]
        # encoding pinned: node emits UTF-8; without it, text=True decodes with
        # the locale codepage (cp1252 on Windows) and the reader thread crashes
        # on the first non-cp1252 char. errors="replace" keeps malformed bytes
        # from killing the reader the same way; they degrade to U+FFFD and
        # surface in the harness's own error reporting.
        self._proc = subprocess.Popen(
            self._cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.closed = False
        self._replies: queue.Queue[str | None] = queue.Queue()
        self._stderr: list[str] = []
        self._reported = 0
        self._stdout_reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._stdout_reader.start()
        self._stderr_reader.start()

    def _read_stdout(self) -> None:
        assert self._proc.stdout is not None
        try:
            for line in self._proc.stdout:
                self._replies.put(line)
        finally:
            # A reader that dies must not look like a slow run.
            self._replies.put(None)

    def _read_stderr(self) -> None:
        assert self._proc.stderr is not None
        for line in self._proc.stderr:
            self._stderr.append(line)

    @property
    def died(self) -> bool:
        """Whether node exited without this worker closing it."""
        return not self.closed and self._proc.poll() is not None

    def run(self, request: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        assert self._proc.stdin is not None
        try:
            self._proc.stdin.write(json.dumps(request) + "\n")
            self._proc.stdin.flush()
            line = self._replies.get(timeout=timeout_s)
        except queue.Empty:
            self.close(kill=True)
            timeout = subprocess.TimeoutExpired(self._cmd, timeout_s)
            timeout.add_note(f"stderr: {self._unreported_stderr()}")
            raise timeout from None
        except OSError as e:
            # node already exited: BrokenPipeError, or EINVAL on Windows.
            if not (isinstance(e, BrokenPipeError) or e.errno == errno.EINVAL):
                self.close(kill=True)
                raise
            line = None
        except BaseException:
            # The reply may still arrive and would answer the next request.
            self.close(kill=True)
            raise
        if line is None:
            self.close()
            raise AssertionError(
                f"JS harness exited {self._proc.returncode}\n"
                f"stderr: {self._unreported_stderr()}"
            )
        try:
            reply = json.loads(line)
        except json.JSONDecodeError:
            reply = None
        if isinstance(reply, dict) and "result" in reply:
            self._reported = len(self._stderr)
            return reply["result"]
        if isinstance(reply, dict) and "error" in reply:
            raise AssertionError(
                f"JS harness failed: {reply['error']}\n"
                f"stderr: {self._unreported_stderr()}"
            )
        self.close(kill=True)
        raise AssertionError(
            f"JS harness reply is neither a result nor an error: {line[:2000]}\n"
            f"stderr: {self._unreported_stderr()}"
        )

    def _unreported_stderr(self) -> str:
        if self._proc.poll() is not None:
            self._stderr_reader.join(timeout=5)
        end = len(self._stderr)
        text = "".join(self._stderr[self._reported : end])
        self._reported = end
        return text

    def close(self, *, kill: bool = False) -> None:
        self.closed = True
        if kill:
            self._proc.kill()
        elif self._proc.stdin is not None and not self._proc.stdin.closed:
            try:
                self._proc.stdin.close()
            except OSError:
                pass  # node already exited
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        # The readers end at EOF once node exits; join them so Core's
        # leftover-thread check sees none.
        self._stdout_reader.join(timeout=5)
        self._stderr_reader.join(timeout=5)

    def death_report(self) -> str:
        """Why node exited between runs, for the run that finds it dead."""
        self.close()
        return (
            f"JS harness exited {self._proc.returncode} between runs\n"
            f"stderr: {self._unreported_stderr()}"
        )


_worker: _HarnessWorker | None = None
_worker_lock = threading.Lock()


def _harness_worker() -> _HarnessWorker:
    """The pytest process's harness worker, started on first use.

    A worker whose node exited between runs fails the run that finds it,
    with node's stderr, rather than being replaced silently.
    """
    global _worker
    if _worker is not None and _worker.died:
        dead, _worker = _worker, None
        raise AssertionError(dead.death_report())
    if _worker is None or _worker.closed:
        _worker = _HarnessWorker()
    return _worker


def start_worker() -> None:
    """Start the process's harness worker now, if it is not already running."""
    with _worker_lock:
        _harness_worker()


def current_worker() -> _HarnessWorker | None:
    """The process's harness worker, if one is running."""
    return _worker


def stop_worker() -> None:
    global _worker
    if _worker is not None:
        _worker.close()
        _worker = None


atexit.register(stop_worker)


def _run_bundle_script(request: dict[str, Any], label: str) -> str:
    skip_if_unsupported()
    proc = subprocess.run(
        [_node_binary(), str(BUNDLE_SCRIPT_PATH)],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"bundle_script failed for {label}: "
            f"stderr={proc.stderr}\nstdout={proc.stdout[:1000]}",
        )
    return proc.stdout


def bundle_inline_script(
    contents: str, resolve_dir: Path, *, define: dict[str, str] | None = None
) -> str:
    """Bundle an Astro page's ``<script>`` body into one classic script.

    Astro bundles a plain ``<script>`` with the modules it imports, so a page
    can keep its behaviour in ``site/src/scripts/`` and ship a two-line entry.
    The harness runs classic scripts only, so this resolves the entry's
    relative imports from ``resolve_dir`` (the page's own directory) with
    esbuild and returns a single IIFE for :func:`run_script`. ``define``
    maps build-time constants such as ``import.meta.env.BASE_URL`` to literal
    values, as Astro does at build.
    """
    request: dict[str, Any] = {"contents": contents, "resolveDir": str(resolve_dir)}
    if define:
        request["define"] = define
    return _run_bundle_script(request, label=str(resolve_dir))


def module_exports(module_path: Path, names: list[str]) -> dict[str, Any]:
    """Return ``{name: value}`` for the named exports of an ES module.

    Bundles ``module_path`` with esbuild and evaluates it, so a test can read
    production data (the setup wizard's ``data.ts`` arrays) instead of
    keeping a copy that drifts. Values must be JSON-serialisable.
    """
    if not names:
        return {}
    contents = f"import {{ {', '.join(names)} }} from './{module_path.name}';\n"
    contents += "".join(f"globalThis.{name} = {name};\n" for name in names)
    request = {
        "contents": contents,
        "resolveDir": str(module_path.parent),
        "names": names,
    }
    return json.loads(_run_bundle_script(request, label=str(module_path)))


def _strip_astro_frontmatter(source: str, *, source_label: str = "<source>") -> str:
    """Drop the leading ``--- ... ---`` block if present.

    Astro frontmatter is TypeScript that runs at build-time, not JS that
    runs in the browser, so any ``<script>`` substring inside a comment
    or string there is not a real script tag. Stripping it before
    searching prevents matches against frontmatter comments.

    Raises ``ValueError`` when frontmatter opens (``---\\n``) but never
    closes — silently returning the source would let the caller find
    bogus ``<script>`` matches inside the frontmatter prose with no
    indication that the frontmatter itself is malformed.
    """
    if not source.startswith("---\n"):
        return source
    close = source.find("\n---\n", 4)
    if close == -1:
        raise ValueError(
            f"{source_label}: Astro frontmatter opens (---) but never closes",
        )
    return source[close + len("\n---\n") :]


def extract_script_body(source: str, *, source_label: str = "<source>") -> str:
    """Return the first non-external inline ``<script>`` body in ``source``.

    Handles both the bare ``<script>`` form used by the settings page
    and attributed forms like Astro's ``<script define:vars={...}>``.
    The body is everything between the opening tag's ``>`` and the next
    ``</script>``. External scripts (``<script src=...></script>``) are
    skipped — they have no inline body to extract. Non-JavaScript data blocks
    such as ``type="application/json"`` are skipped too. Scripts carrying a
    ``data-purpose="…"`` attribute are also skipped: that marker tags
    auxiliary inline snippets (anti-FOUC theme resolver, toggle-binding
    handlers) that are intentionally separate from the page's main
    inline script, so callers asking for "the inline script body" mean
    the main one. Astro frontmatter is skipped before searching so
    ``<script>`` mentions in frontmatter comments don't match.

    ``source_label`` (e.g. a file path) is included in the raised
    ``ValueError`` so callers know which surface was malformed.
    """
    search_source = _strip_astro_frontmatter(source, source_label=source_label)
    for match in re.finditer(r"<script\b([^>]*)>", search_source):
        attrs = match.group(1)
        if re.search(r"\bsrc\s*=", attrs):
            continue
        type_match = re.search(r'\btype\s*=\s*["\']([^"\']+)["\']', attrs)
        if type_match and type_match.group(1).lower() not in {
            "application/javascript",
            "text/javascript",
            "module",
        }:
            continue
        if re.search(r"\bdata-purpose\s*=", attrs):
            continue
        start = match.end()
        end = search_source.find("</script>", start)
        if end == -1:
            raise ValueError(f"{source_label}: unterminated <script> tag")
        return search_source[start:end]
    raise ValueError(f"{source_label}: no inline <script> tag found")


def extract_style_body(source: str, *, source_label: str = "<source>") -> str:
    """Return the first inline ``<style>`` body in ``source``.

    The CSS analogue of :func:`extract_script_body`: the body is everything
    between the bare ``<style>`` opening tag's ``>`` and the next
    ``</style>``. The settings page carries a single inline ``<style>``
    block (no ``<link rel="stylesheet">`` external form to skip), so this
    deliberately stays simpler than the script extractor.

    ``source_label`` is included in the raised ``ValueError`` so callers
    know which surface was malformed.
    """
    match = re.search(r"<style\b[^>]*>", source)
    if match is None:
        raise ValueError(f"{source_label}: no inline <style> tag found")
    start = match.end()
    end = source.find("</style>", start)
    if end == -1:
        raise ValueError(f"{source_label}: unterminated <style> tag")
    return source[start:end]


# ---------------------------------------------------------------------------
# Surface discovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScriptSurface:
    """A single rendered ``<script>`` body discovered in the codebase.

    Auto-discovery — see :func:`discover_script_surfaces` — keeps the
    parse-time guard automatically covering any new UI surface a future
    PR adds, without anyone having to remember to register the file.
    """

    surface_id: str
    source_path: Path
    script: str
    language: str
    """``"js"`` or ``"ts"`` — drives whether the harness transpiles
    before eval (Astro defaults inline ``<script>`` to TypeScript)."""


def _script_attr_language(attrs: str) -> str:
    """Map an Astro ``<script ...>`` attribute string to ``"js"`` / ``"ts"``.

    Astro defaults inline ``<script>`` to TypeScript since v3. The
    ``define:vars`` and ``is:inline`` directives both flip it to JS
    (define:vars injects JSON.parse calls into a JS body; is:inline
    emits the body verbatim). An explicit ``lang="js"`` likewise opts
    out of TS; ``lang="ts"`` is the explicit form matching the default.
    """
    if "define:vars" in attrs or "is:inline" in attrs:
        return "js"
    m = re.search(r"""\blang\s*=\s*['"]([a-z]+)['"]""", attrs)
    if m:
        return "js" if m.group(1).lower() == "js" else "ts"
    return "ts"


def discover_script_surfaces() -> list[ScriptSurface]:
    """Walk the repo for every rendered ``<script>`` surface that ships.

    Returns one entry per surface, in stable order. Future ``<script>``
    surfaces added under ``src/ha_mcp/**/*.py`` (registered in
    ``_PY_RENDERERS`` below) or any ``site/src/**/*.astro`` page are
    picked up automatically, so the parse-time guard extends without
    code changes to the test.

    This includes ``data-purpose`` scripts (anti-FOUC, theme-toggle,
    server-prefs) because they must parse correctly even though they are
    auxiliary to the main script. Each gets a distinct surface ID that
    incorporates the ``data-purpose`` value so test output shows which
    one broke.
    """
    repo_root = Path(__file__).resolve().parents[3]
    surfaces: list[ScriptSurface] = []

    for surface_id, module_name, render in _PY_RENDERERS:
        try:
            module = __import__(module_name, fromlist=["__file__"])
        except ImportError as exc:
            raise RuntimeError(
                f"discover_script_surfaces: cannot import {module_name}: {exc}",
            ) from exc
        assert module.__file__ is not None, module_name
        source_path = Path(module.__file__)
        html = render()
        # Extract the main script body (data-purpose scripts are skipped
        # by extract_script_body, as documented in that function).
        body = extract_script_body(html, source_label=module_name)
        surfaces.append(
            ScriptSurface(
                surface_id=surface_id,
                source_path=source_path,
                script=body,
                language="js",
            ),
        )
        # Now discover every data-purpose script in the same HTML as a
        # separate surface (anti-FOUC, server-prefs, etc.).
        for match in re.finditer(
            r'<script\b[^>]*\bdata-purpose\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</script>',
            html,
            re.DOTALL,
        ):
            purpose = match.group(1)
            script_body = match.group(2)
            surfaces.append(
                ScriptSurface(
                    surface_id=f"{surface_id}_data-purpose-{purpose}",
                    source_path=source_path,
                    script=script_body,
                    language="js",
                ),
            )

    # Astro pages and layouts. The site lives outside the package; walk
    # the static source. Raise rather than silently skip when site/src/
    # is missing — discovery returning a partial result would let a
    # whole-surface regression masquerade as success in the parse test.
    site_dir = repo_root / "site" / "src"
    if not site_dir.is_dir():
        raise RuntimeError(
            f"discover_script_surfaces: expected {site_dir} to exist; "
            "site source missing means no Astro surfaces would be covered",
        )
    for path in sorted(site_dir.rglob("*.astro")):
        text = _strip_astro_frontmatter(
            path.read_text(encoding="utf-8"),
            source_label=str(path.relative_to(repo_root)),
        )
        for match in re.finditer(r"<script\b([^>]*)>", text):
            attrs = match.group(1)
            if re.search(r"\bsrc\s*=", attrs):
                continue
            end = text.find("</script>", match.end())
            if end == -1:
                continue
            body = text[match.end() : end]
            rel = path.relative_to(site_dir).with_suffix("")
            base_id = f"astro_{rel.as_posix().replace('/', '_')}"
            # Check if this is a data-purpose script and incorporate that
            # into the surface ID so we can tell them apart in test output.
            purpose_match = re.search(
                r'\bdata-purpose\s*=\s*["\']([^"\']+)["\']', attrs
            )
            if purpose_match:
                surface_id = f"{base_id}_data-purpose-{purpose_match.group(1)}"
            else:
                surface_id = base_id
            surfaces.append(
                ScriptSurface(
                    surface_id=surface_id,
                    source_path=path,
                    script=body,
                    language=_script_attr_language(attrs),
                ),
            )

    return surfaces


# Python-embedded UI surfaces. Each entry is
# ``(surface_id, importable_module, render_callable)``; the callable
# returns the rendered HTML (a module-level constant or a render
# function invoked with placeholder args). Add a new entry to register
# a new Python-rendered UI for parse coverage.
def _render_settings_html() -> str:
    from ha_mcp.settings_ui import render_settings_html

    return render_settings_html()


def _render_consent_html() -> str:
    from ha_mcp.auth.consent_form import create_consent_html

    return create_consent_html(
        client_id="test-client",
        redirect_uri="https://test.local/cb",
        state="state-x",
        txn_id="txn-y",
    )


_PY_RENDERERS: list[tuple[str, str, Any]] = [
    ("settings_ui", "ha_mcp.settings_ui", _render_settings_html),
    ("consent_form", "ha_mcp.auth.consent_form", _render_consent_html),
]
