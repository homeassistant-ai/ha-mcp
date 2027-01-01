"""Fail when a change adds or edits a handwritten copy of a Home Assistant rule.

``scripts/native_contract_scan.py`` finds the copies (#2632, "CI enforcement").
Copies that were already there are grandfathered in
``tests/src/unit/native_contract_baseline.json``, grouped by file: the entries
not marked ``frozen`` are what is left to replace. HA-MCP's own policies and
vocabulary that the scan also matches are in
``tests/src/unit/native_contract_exceptions.yml``, each with a reason.

- A finding on neither list fails. Each is keyed by its file, the definition
  around it and its exact expression, so a grandfathered copy cannot be
  edited or moved to another definition or file: it can only be removed.
- A grandfathered finding in a file the pull request changes fails: whoever
  edits the file converts every copy listed in it, so a rework cannot leave one
  behind. A file the pull request does not change keeps its entries, and a
  listed ``discarded-reply`` stays while its own call is not edited or moved
  (``KEPT_ON_CHANGE``).
- Copies in a route for installations without the component (a
  ``no_component_only`` function, or a function or class the exceptions file
  lists under ``frozen_routes``) are listed with ``frozen``. Those routes are
  frozen: they keep what they have and need no conversion, but a new copy in
  them fails like any other.
- An exception or frozen route that matches nothing fails. An exception names
  one expression and a route one function or class, never a whole file.
- The baseline only shrinks. A pull request does not edit it: after the merge,
  ``.github/workflows/sync-ratchet-baselines.yml`` runs this script without
  options, which drops the entries whose copy is gone or was moved to the
  exceptions, and never adds one. ``--base`` checks the findings against the
  baseline that sync would write from the base commit, so a removed copy cannot
  come back before the sync.
- The one way to add entries is ``--rebaseline``, for a pull request that
  changes the scan or the installed Core: code already on the base commit that
  the new scan or Core's new values match may be listed. ``--base`` refuses any
  other added entry.

``--staged --check`` (the commit hook) judges the staged content against
``HEAD`` the way ``--base`` judges a pull request, and writes nothing.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

sys.path.insert(0, str(Path(__file__).resolve().parent))

import module_size_ratchet  # type: ignore[import-not-found]
import native_contract_scan as scan  # type: ignore[import-not-found]

REPO_ROOT = Path(__file__).resolve().parents[1]
BASELINE_NAME = "tests/src/unit/native_contract_baseline.json"
EXCEPTIONS_NAME = "tests/src/unit/native_contract_exceptions.yml"
EXCEPTION_FIELDS = ("path", "rule", "symbol", "expr", "reason")
ROUTE_FIELDS = ("path", "symbol", "reason")
# What a pull request changes when the scan's matches can change under code
# it does not touch: the scan itself, or the Core it reads (uv.lock pins it).
RESCAN_FILES = frozenset(
    {
        "scripts/native_contract_scan.py",
        "scripts/native_contract_ratchet.py",
        "scripts/discarded_reply.py",
        "uv.lock",
    }
)
BASELINE_FIELDS = ("rule", "symbol", "expr")
# A listed finding of these rules stays when other code in its file changes: the
# list is worked off on its own. Editing or moving the call itself still fails.
KEPT_ON_CHANGE = frozenset({scan.DISCARDED_REPLY})

# Every fix goes through the component first, as #2632 asks; the
# no-component routes are frozen and never the target.
FIX: dict[str, str] = {
    scan.CORE_VALUE: (
        "read the value or the decision from Core through a component bridge "
        "to the Core object that owns it"
    ),
    scan.STRING_LIST: (
        "read the list through the component from the Core schema, registry "
        "or collection it copies"
    ),
    scan.REFUSAL: (
        "let Core (through the component) refuse and pass its own error on; "
        "suggestions may be added beside it"
    ),
    scan.JUDGED_READ: (
        "send the input and pass Core's verdict on; keep the comparison only "
        "where Home Assistant gives no verdict of its own"
    ),
    scan.RESULT_PROSE: (
        "return what Core answers through the component; hints and pointers "
        "beside Core's own warning or error are fine, but never in its place "
        "or claiming Home Assistant behaviour that was not read from it"
    ),
    scan.FRONTEND_INTERNALS: (
        "use what the frontend offers its own app: an element's public "
        "properties, events and contexts, or a named export; or read the value "
        "from Core. A private member or the minified source changes with any "
        "frontend release"
    ),
    scan.DISCARDED_REPLY: (
        "keep what Home Assistant answered and return it, with the tool's own "
        "fields and hints beside it; a call it answers with nothing, or one "
        "sent only to see whether it refuses, has no answer to return and may "
        "be an exception"
    ),
}
if set(FIX) != set(scan.RULES):
    raise RuntimeError("every rule of native_contract_scan needs its FIX text")


def load_baseline(text: str) -> Counter[scan.Key]:
    """The grandfathered findings, counted by key."""
    entries: Any = module_size_ratchet.load_baseline(text)
    keys: Counter[scan.Key] = Counter()
    for path, listed in entries.items():
        for number, entry in enumerate(listed, 1):
            if not isinstance(entry, dict) or not all(
                isinstance(entry.get(field), str) for field in BASELINE_FIELDS
            ):
                raise ValueError(
                    f"{BASELINE_NAME}: entry {number} of {path} needs "
                    f"{', '.join(BASELINE_FIELDS)}; write the file with this script"
                )
            keys[scan.Key(path, entry["rule"], entry["symbol"], entry["expr"])] += 1
    return keys


class Reviewed:
    """The exceptions file: kept expressions and frozen routes."""

    def __init__(self, text: str, problems: list[str]) -> None:
        data = yaml.safe_load(text) or {}
        if not isinstance(data, dict) or set(data) - {"exceptions", "frozen_routes"}:
            problems.append(
                f"{EXCEPTIONS_NAME}: holds only `exceptions` and `frozen_routes`"
            )
            data = {}
        self.keys: set[scan.Key] = set()
        self.routes: set[tuple[str, str]] = set()
        for number, entry in enumerate(data.get("exceptions") or [], 1):
            fields = _entry(entry, EXCEPTION_FIELDS, f"exception {number}", problems)
            if fields is None:
                continue
            if fields["rule"] not in scan.RULES:
                problems.append(
                    f"{EXCEPTIONS_NAME} exception {number}: unknown rule {fields['rule']!r}"
                )
            key = scan.Key(
                fields["path"], fields["rule"], fields["symbol"], fields["expr"]
            )
            if key in self.keys:
                problems.append(f"{EXCEPTIONS_NAME} exception {number}: repeated")
            self.keys.add(key)
        for number, entry in enumerate(data.get("frozen_routes") or [], 1):
            fields = _entry(entry, ROUTE_FIELDS, f"frozen route {number}", problems)
            if fields is None:
                continue
            if fields["symbol"] == "<module>":
                problems.append(
                    f"{EXCEPTIONS_NAME} frozen route {number}: names a function "
                    "or class, never a whole file"
                )
                continue
            self.routes.add((fields["path"], fields["symbol"]))

    def route_of(self, finding: scan.Finding) -> tuple[str, str] | None:
        """The frozen route ``finding`` sits in, if any."""
        for path, symbol in self.routes:
            if finding.path == path and (
                finding.symbol == symbol or finding.symbol.startswith(f"{symbol}.")
            ):
                return path, symbol
        return None

    def frozen(self, finding: scan.Finding) -> bool:
        return finding.frozen or self.route_of(finding) is not None


def _entry(
    entry: object, names: tuple[str, ...], where: str, problems: list[str]
) -> dict[str, str] | None:
    """An entry's fields, each a one-line non-empty string, or None."""
    if not isinstance(entry, dict) or set(entry) != set(names):
        problems.append(f"{EXCEPTIONS_NAME} {where}: needs exactly {', '.join(names)}")
        return None
    if not all(isinstance(entry[name], str) and entry[name].strip() for name in names):
        problems.append(f"{EXCEPTIONS_NAME} {where}: every field is a non-empty string")
        return None
    if "\n" in entry["reason"].strip():
        problems.append(f"{EXCEPTIONS_NAME} {where}: the reason is one line")
    return {name: str(entry[name]) for name in names}


def baseline_text(findings: list[scan.Finding], reviewed: Reviewed) -> str:
    """The baseline file for ``findings``, grouped by file in line order."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for finding in sorted(findings, key=lambda f: (f.path, f.line, f.rule, f.expr)):
        entry: dict[str, Any] = {
            "line": finding.line,
            "rule": finding.rule,
            "symbol": finding.symbol,
            "expr": finding.expr,
        }
        if finding.detail:
            entry["why"] = finding.detail
        if reviewed.frozen(finding):
            entry["frozen"] = True
        grouped.setdefault(finding.path, []).append(entry)
    return json.dumps(grouped, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def lowered(
    baseline: Counter[scan.Key], findings: list[scan.Finding], reviewed: Reviewed
) -> list[scan.Finding]:
    """The findings the baseline still covers and no exception keeps: what
    the sync writes."""
    remaining = Counter(baseline)
    kept: list[scan.Finding] = []
    for finding in findings:
        if finding.key not in reviewed.keys and remaining[finding.key] > 0:
            remaining[finding.key] -= 1
            kept.append(finding)
    return kept


def violations(
    findings: list[scan.Finding],
    allowed: Counter[scan.Key],
    reviewed: Reviewed,
    changed: set[str],
    on_base: Counter[scan.Key] | None = None,
) -> list[str]:
    """One message per finding the lists do not allow, and per stale entry.

    ``on_base`` counts the findings the base commit's code gives under this
    scan; a disallowed one among them is code the scan or Core newly matches.
    """
    problems: list[str] = []
    found = {finding.key for finding in findings}
    problems.extend(
        f"{EXCEPTIONS_NAME}: no {rule} finding in {path} ({symbol}) is "
        f"`{expr}` any more; remove the exception"
        for path, rule, symbol, expr in sorted(reviewed.keys - found)
    )
    routes_used = {reviewed.route_of(finding) for finding in findings} - {None}
    remaining = Counter(allowed)
    # Base copies the base list already covers are not newly matched.
    unlisted = Counter(on_base or {}) - allowed
    for finding in findings:
        if finding.key in reviewed.keys:
            continue
        where = f"{finding.path}:{finding.line} ({finding.symbol})"
        detail = f" [{finding.detail}]" if finding.detail else ""
        if remaining[finding.key] <= 0:
            if unlisted[finding.key] > 0:
                unlisted[finding.key] -= 1
                problems.append(
                    f"{where}: {finding.rule} `{finding.expr}`{detail} is on the "
                    "base commit but newly matched (the scan or the installed "
                    "Core changed); list it with `python "
                    "scripts/native_contract_ratchet.py --rebaseline`."
                )
                continue
            problems.append(
                f"{where}: new {finding.rule} `{finding.expr}`{detail}. "
                f"Instead, {FIX[finding.rule]}. A grandfathered copy cannot be "
                "edited, only removed."
            )
            continue
        remaining[finding.key] -= 1
        if (
            finding.path in changed
            and finding.rule not in KEPT_ON_CHANGE
            and not reviewed.frozen(finding)
        ):
            problems.append(
                f"{where}: this pull request changes {finding.path}, so its "
                f"grandfathered {finding.rule} `{finding.expr}`{detail} must go: "
                f"{FIX[finding.rule]}."
            )
    problems.extend(
        f"{EXCEPTIONS_NAME}: the frozen route {symbol} in {path} has no finding "
        "any more; remove it"
        for path, symbol in sorted(reviewed.routes - routes_used)
    )
    return problems


def _sources(
    repo: Path, staged: bool = False, ref: str | None = None
) -> dict[str, bytes]:
    sources: dict[str, bytes] = module_size_ratchet.read_sources(repo, staged, ref)
    return {path: text for path, text in sources.items() if scan.in_scope(path)}


def _read(repo: Path, name: str, staged: bool = False, ref: str | None = None) -> str:
    """A file's text, or an empty string when the commit or index lacks it."""
    if ref is not None or staged:
        listed = (
            ("ls-tree", "--name-only", ref, "--", name)
            if ref
            else ("ls-files", "--", name)
        )
        # An absent file lists nothing; a git error raises GitError instead of
        # reading as absent.
        if not module_size_ratchet._git(repo, *listed):
            return ""
    elif not (repo / name).is_file():
        return ""
    text: str = module_size_ratchet.read_text(repo, name, staged, ref)
    return text


def _changed(repo: Path, *args: str) -> set[str]:
    out: bytes = module_size_ratchet._git(repo, "diff", "-z", "--name-only", *args)
    return set(out.decode("utf-8").split("\0")) - {""}


def check_base(repo: Path, ref: str, staged: bool = False) -> list[str]:
    """Compare the checkout, or with ``staged`` the index, with the commit
    ``ref``."""
    module_size_ratchet._git(
        repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"
    )
    vocabularies = scan.core_vocabularies()
    problems: list[str] = []
    reviewed = Reviewed(_read(repo, EXCEPTIONS_NAME, staged), problems)
    head_baseline = load_baseline(_read(repo, BASELINE_NAME, staged) or "{}")
    changed = _changed(repo, "--cached", ref) if staged else _changed(repo, ref)
    base_findings = scan.scan(_sources(repo, ref=ref), vocabularies)
    on_base = Counter(f.key for f in base_findings)
    base_text = _read(repo, BASELINE_NAME, ref=ref)
    if not base_text:
        # A base without a baseline predates the check: nothing to compare,
        # so the head's list is taken as it is.
        print(f"{ref} has no {BASELINE_NAME}; nothing to compare")
        allowed = head_baseline
    else:
        base_reviewed = Reviewed(_read(repo, EXCEPTIONS_NAME, ref=ref), [])
        base_baseline = load_baseline(base_text)
        allowed = Counter(
            f.key for f in lowered(base_baseline, base_findings, base_reviewed)
        )
        gained = head_baseline - base_baseline
        rescan = bool(changed & RESCAN_FILES)
        for key, count in sorted(gained.items()):
            newly_matched = max(0, min(count, on_base[key] - allowed[key]))
            if rescan:
                allowed[key] += newly_matched
            if count > (newly_matched if rescan else 0):
                problems.append(
                    f"{BASELINE_NAME}: {key.path} gained `{key.expr}` "
                    f"({key.rule}). Only code already on the base commit, newly "
                    "matched by a changed scan or Core, may be added "
                    "(`--rebaseline`); remove the copy instead."
                )
        _print_new_reviews(reviewed, base_reviewed)
    findings = scan.scan(_sources(repo, staged=staged), vocabularies)
    problems.extend(violations(findings, allowed, reviewed, changed, on_base))
    # The commit hook and the sync read the head's list: an entry dropped by
    # hand for a copy still there would fail both once this merges.
    still_listed = (
        Counter(f.key for f in lowered(allowed, findings, reviewed)) - head_baseline
    )
    problems.extend(
        f"{BASELINE_NAME}: lost the entry for {key.rule} `{key.expr}` in "
        f"{key.path}, whose copy is still there; the sync drops entries itself."
        for key in sorted(still_listed)
    )
    return problems


def _print_new_reviews(reviewed: Reviewed, base: Reviewed) -> None:
    """Name the exceptions and routes the pull request adds: each is a
    review item (``.gemini/styleguide.md``, Native Core contracts)."""
    for path, rule, symbol, expr in sorted(reviewed.keys - base.keys):
        print(f"new exception to review: {path} ({symbol}) {rule} `{expr}`")
    for path, symbol in sorted(reviewed.routes - base.routes):
        print(f"new frozen route to review: {path} {symbol}")


def lower(repo: Path, staged: bool, check: bool) -> list[str]:
    """Drop the baseline entries whose copy is gone or now excepted (only
    report with ``check``), and return what the lowered lists do not allow.
    The staged content is judged against ``HEAD`` as ``--base`` judges a
    pull request, so the hook accepts no entry CI would refuse."""
    if staged and check:
        return check_base(repo, "HEAD", staged=True)
    problems: list[str] = []
    baseline = load_baseline(_read(repo, BASELINE_NAME, staged) or "{}")
    reviewed = Reviewed(_read(repo, EXCEPTIONS_NAME, staged), problems)
    findings = scan.scan(_sources(repo, staged=staged))
    kept = lowered(baseline, findings, reviewed)
    if not check:
        (repo / BASELINE_NAME).write_text(baseline_text(kept, reviewed), "utf-8")
        for path, rule, _symbol, expr in sorted(
            (baseline - Counter(f.key for f in kept)).elements()
        ):
            print(f"dropped {path}: {rule} `{expr}`")
        print(f"{len(kept)} entries remain")
    problems.extend(
        check_base(repo, "HEAD", staged=True)
        if staged
        else violations(findings, Counter(f.key for f in kept), reviewed, set())
    )
    return problems


def rebaseline(repo: Path) -> list[str]:
    """List every finding no exception keeps. ``--base`` accepts only the
    added entries that are on the base commit and newly matched."""
    problems: list[str] = []
    reviewed = Reviewed(_read(repo, EXCEPTIONS_NAME), problems)
    findings = [f for f in scan.scan(_sources(repo)) if f.key not in reviewed.keys]
    (repo / BASELINE_NAME).write_text(baseline_text(findings, reviewed), "utf-8")
    print(f"{len(findings)} entries listed")
    return problems


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--staged",
        action="store_true",
        help="read the staged content instead of the working tree",
    )
    mode.add_argument(
        "--base",
        metavar="REF",
        help="check the baseline and the files against the base commit REF",
    )
    mode.add_argument(
        "--rebaseline",
        action="store_true",
        help="list every current finding no exception keeps",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="report violations without writing the baseline",
    )
    args = parser.parse_args(argv)
    if args.rebaseline and args.check:
        parser.error("--rebaseline writes the baseline; it takes no --check")
    return args


def main(argv: list[str] | None = None, repo: Path = REPO_ROOT) -> int:
    """With ``--base``, check against that commit; with ``--rebaseline``,
    list every finding. Otherwise lower the baseline (only report with
    ``--check``)."""
    args = _parse_args(argv)
    if args.base:
        problems = check_base(repo, args.base)
    elif args.rebaseline:
        problems = rebaseline(repo)
    else:
        problems = lower(repo, args.staged, args.check)
    if problems:
        print("\n".join(problems), file=sys.stderr)
        print(
            "\nHome Assistant's rules come from Home Assistant (#2632, "
            "docs/agents/native-core-contracts.md). Replace a match with what "
            "Home Assistant serves. One that Home Assistant serves nothing for, "
            "and that guards a case no real client or installation reaches, is "
            "deleted with its test. Only a match that is HA-MCP's own policy or "
            "vocabulary, passes on what Core sent, or is a call with no answer "
            "to return, goes in "
            f"{EXCEPTIONS_NAME} with a one-line reason, once a maintainer "
            "approves it.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
