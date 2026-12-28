"""Report the installed distributions that Core pins in this official image."""

from __future__ import annotations

import json
from importlib.metadata import distribution, distributions
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


def image_contract() -> dict[str, object]:
    core = distribution("homeassistant")
    installed = {
        canonicalize_name(dist.metadata["Name"]): dist.version
        for dist in distributions()
    }
    constraints = Path("/usr/src/homeassistant/homeassistant/package_constraints.txt")
    requirements = [*(core.requires or ()), *constraints.read_text().splitlines()]
    pinned = set()
    for line in requirements:
        if not (line := line.partition("#")[0].strip()) or line.startswith("-"):
            continue
        requirement = Requirement(line)
        if requirement.marker and not requirement.marker.evaluate():
            continue
        name = canonicalize_name(requirement.name)
        if name in installed and any(
            spec.operator in {"==", "==="} and spec.version == installed[name]
            for spec in requirement.specifier
        ):
            pinned.add(name)
    return {
        "core": core.version,
        "exact": sorted(pinned),
        "installed": sorted(installed),
    }


if __name__ == "__main__":
    print(json.dumps(image_contract(), sort_keys=True))
