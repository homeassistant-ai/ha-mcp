"""Generate the Python source changes needed to run wheels in a private package."""

from __future__ import annotations

import importlib.util
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from types import ModuleType
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

PREFIX = "custom_components.ha_mcp_tools._bundled"

type _Rewrites = dict[str | re.Pattern[str], str]

# Only relocate builtin targets. Third-party Pygments entry points resolve
# through their owning distributions.
_PYGMENTS: _Rewrites = {
    re.compile(
        r"""(['"])pygments\.(lexers|formatters|styles)\."""
    ): rf"\1{PREFIX}.pygments.\2.",
}
_RULES: dict[str, _Rewrites] = {
    "pygments/lexers/_mapping.py": _PYGMENTS,
    "pygments/formatters/_mapping.py": _PYGMENTS,
    "pygments/styles/_mapping.py": _PYGMENTS,
    "pygments/styles/__init__.py": _PYGMENTS,
    "opentelemetry/util/_importlib_metadata.py": {
        "from importlib.metadata import entry_points as original_entry_points": (
            "from custom_components.ha_mcp_tools.bundled_server "
            "import private_entry_points as original_entry_points"
        ),
    },
    # Config.load resolves these by string; keep operators' public logger names.
    "uvicorn/config.py": {
        re.compile(
            r'"uvicorn\.(protocols|loops|lifespan|logging)\.'
        ): rf'"{PREFIX}.uvicorn.\1.',
    },
    "beartype/claw/_importlib/clawimpmain.py": {
        re.compile(
            r"\A.*?\ndef add_beartype_pathhook\(\) -> None:"
            r".*?\ndef remove_beartype_pathhook\(\) -> None:.*\Z",
            re.DOTALL,
        ): (
            "from custom_components.ha_mcp_tools.bundled_beartype import (\n"
            "    add_beartype_pathhook, remove_beartype_pathhook,\n)\n"
        ),
    },
    # Redirect only the private loader's bytecode reads and writes.
    "beartype/claw/_importlib/_clawimpload.py": {
        re.compile(
            r"        # Temporarily monkey-patch.*?"
            r"                cache_from_source_original\)",
            re.DOTALL,
        ): "        return super().get_code(fullname)",
        "from importlib.machinery import SourceFileLoader": (
            "from custom_components.ha_mcp_tools.bundled_beartype "
            "import BundledSourceLoader as SourceFileLoader"
        ),
    },
    # The AST transformer creates this import after Python source was rewritten.
    "beartype/claw/_ast/_kind/clawastmodule.py": {
        "module_name='beartype.claw.": f"module_name='{PREFIX}.beartype.claw.",
    },
    "ha_mcp/tools/registry.py": {'"ha_mcp.tools"': f'"{PREFIX}.ha_mcp.tools"'},
    "ha_mcp/_version.py": {
        re.compile(r"def get_version\(\) -> str:.*?(?=def _owns_ha_mcp)", re.DOTALL): (
            "def get_version() -> str:\n"
            "    from custom_components.ha_mcp_tools.const import BUNDLED_SERVER_VERSION\n"
            "    return BUNDLED_SERVER_VERSION\n\n\n"
        ),
    },
}


def load_script(name: str) -> ModuleType:
    """Load a sibling generator when isolated Python omits the scripts directory."""
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).with_name(f"{name}.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def package_names(wheels: Iterable[Path]) -> frozenset[str]:
    """Include single-module wheels and namespace packages such as ruamel."""
    names = set()
    for wheel in wheels:
        with ZipFile(wheel) as archive:
            for member in archive.namelist():
                top = member.partition("/")[0].removesuffix(".py")
                if top.isidentifier() and member.endswith(".py"):
                    names.add(top)
    return frozenset(names)


def _require_modules(missing: set[str], context: str) -> None:
    if missing:
        member = min(missing)
        anchor = next(iter(_RULES[member]))
        raise ValueError(f"{context}: missing {member} for rewrite {anchor!r}")


def write_relocations(wheels: list[Path], output: Path) -> None:
    """Keep locked wheel bytes intact and ship only the changed source beside them."""
    generator = load_script("vendor_fastmcp")
    names = package_names(wheels)
    for_import = re.compile(r"\b(?:" + "|".join(sorted(names)) + r")\b")
    written: dict[str, str] = {}
    platform_rules: dict[str, set[str]] = {}
    for wheel in wheels:
        with ZipFile(wheel) as archive:
            members = archive.namelist()
            rules = _RULES.keys() & members
            distribution = wheel.name.partition("-")[0]
            previous = platform_rules.setdefault(distribution, rules)
            _require_modules(
                previous ^ rules, f"Platform wheels for {distribution} disagree"
            )
            for member in members:
                if not member.endswith(".py"):
                    continue
                source = archive.read(member).decode("utf-8")
                if member not in _RULES and not for_import.search(source):
                    continue
                new = generator.rewrite_imports(source, top_level=names, prefix=PREFIX)
                for anchor, replacement in _RULES.get(member, {}).items():
                    pattern = (
                        re.compile(re.escape(anchor))
                        if isinstance(anchor, str)
                        else anchor
                    )
                    new, count = pattern.subn(replacement, new)
                    if not count:
                        raise ValueError(f"{member}: missing rewrite anchor {anchor!r}")
                if new == source:
                    continue
                if written.setdefault(member, new) != new:
                    raise ValueError(
                        f"Platform-specific Python source differs in {member}"
                    )
    _require_modules(_RULES.keys() - written.keys(), "Component bundle")
    with ZipFile(output, "w") as archive:
        for member, source in sorted(written.items()):
            entry = ZipInfo(member)
            entry.compress_type = ZIP_DEFLATED
            archive.writestr(entry, source.encode())
