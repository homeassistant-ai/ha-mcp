"""The comparison a translation has to survive, in one place.

Two callers ask the same question and must not answer it differently. The
merge-time check in ``tests/src/unit/ci/test_locale_parity.py`` asks it of the
catalogs already on disk; ``translate_locales._validate`` asks it of every
string the engine produces, before it is accepted.

Keeping one implementation is not tidiness. The CI check exists because the
sync will not revisit a key whose English still hashes the same, so a fault
that lands is frozen; the engine-side call exists so that the fault does not
land in the first place, because a partial run that trips the merge gate is
held back whole and re-planned the next day. Two copies of these rules would
mean the engine accepting exactly what the gate later refuses -- red every
morning, no forward progress, until someone hand-edits a catalog.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import unicodedata
from collections import Counter
from functools import cache, partial
from pathlib import Path
from typing import Any

# Both calls into the pipeline below name a sibling script, and importing this
# module does not put `scripts/` on the path -- `translate_locales` does that
# for its own siblings. A caller that imported the rules by file path got a
# clean import and a ModuleNotFoundError at the first comparison, so the
# directory is added here. Appended rather than prepended: what is missing is
# never on the path already, and prepending would let a future
# `scripts/<stdlib-name>.py` shadow the standard library process-wide.
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.append(str(_SCRIPTS_DIR))


@cache
def _pipeline() -> Any:
    """The translation engine's own module, whose rules these two arms reuse.

    Loaded from the sibling path rather than by name. A plain import resolves
    against the whole search path, so a ``translate_locales.py`` in the
    caller's working directory or anywhere earlier on it wins -- and the two
    arms below would then be asking a stranger what the untranslatable names
    are.

    A module already registered under that name is reused only when it IS the
    sibling: the engine imports this one, and re-executing it would give the
    process two copies with separate state. Reusing the entry unchecked put
    the hole back one level up -- a stranger loaded first still answered --
    so the origin is compared before the entry is trusted. A stranger keeps
    its slot; the sibling is loaded under a private name beside it, because
    evicting a module another importer is holding is not this module's call.
    """
    sibling = _SCRIPTS_DIR / "translate_locales.py"
    registered = sys.modules.get("translate_locales")
    if (
        registered is not None
        and Path(getattr(registered, "__file__", "") or "").resolve()
        == sibling.resolve()
    ):
        return registered
    name = "translate_locales" if registered is None else "_locale_rules_pipeline"
    if (loaded := sys.modules.get(name)) is not None:
        return loaded
    spec = importlib.util.spec_from_file_location(name, sibling)
    if spec is None or spec.loader is None:  # pragma: no cover - unreachable
        raise ImportError(f"cannot load translate_locales from {_SCRIPTS_DIR}")
    module = importlib.util.module_from_spec(spec)
    # Registered before execution: the engine's own module-level imports run
    # during exec_module, and one of them can reach back here.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# A digit run preceded by a letter or another digit belongs to an identifier
# ("Z2M", "MQTT5"), not to a claim about quantity, so it is not a number a
# translation owes. A trailing unit is deliberately left out of the token:
# a locale that writes "5 тыс." for "5K" still matches on the digits, while
# "46K" where the English says 90% and 5K still reports as changed.
#
# Separators inside a number are kept as GROUP BOUNDARIES rather than deleted.
# Deleting them tolerates locale punctuation but also erases the difference
# between the "4.5:1" contrast ratio, a live English string, and "45:1", and
# between a version such as "1.2.4" and "12.4". Comparing the tuple of groups keeps
# "4.5" and "4,5" equal while "45" stays a different number.
_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9])\d+(?:[.,   ]\d+)*")
# A magnitude suffix is part of the claim: "5K" and "5M" share their digits.
_MAGNITUDE_RE = re.compile(r"(?<![A-Za-z0-9])(\d+)([KMGT])(?![A-Za-z])")
# English and translated suffixes may use a space and a fullwidth sign.
_PERCENT_RE = re.compile(r"(?<![A-Za-z0-9])(\d+)\s?[%％]")
# Match the whole amount when comparing Turkish prefix and suffix forms.
# Otherwise "%90,5" could satisfy "5%" when both numbers occur in the text.
_TR_SUFFIX_PERCENT_RE = re.compile(rf"({_NUMBER_RE.pattern})\s?[%％](?!\d)")
_TR_PREFIX_PERCENT_RE = re.compile(rf"(?<!\d)%({_NUMBER_RE.pattern})")
# A storage unit is part of the claim too: "1-256 MB" and "1-256 GB" differ by
# three orders of magnitude while the digits match.
_COMPOUND_UNIT_RE = re.compile(
    r"(?<![A-Za-z0-9])(\d+)\s*([A-Za-zА-Яа-я]{2})(?![A-Za-zА-Яа-я])"
)
_KNOWN_UNITS = frozenset({"KB", "MB", "GB", "TB"})
# The same four units as the catalogs may spell them. Russian transliterates
# the prefix and abbreviates "байт"; French sets "o" for "octet". Two of the
# eight are live -- the shipped catalogs write "МБ" once and "Mo" once, beside
# eight ASCII "MB" -- and the rest are those two vocabularies at the other
# magnitudes, listed so a catalog reaching for one is compared rather than
# waved through. A token outside the table stays uncomparable, which is the
# safe arm.
_LOCALISED_UNITS = {
    "КБ": "KB",
    "МБ": "MB",
    "ГБ": "GB",
    "ТБ": "TB",
    "Ko": "KB",
    "Mo": "MB",
    "Go": "GB",
    "To": "TB",
}


# A localised spelling is matched regardless of case -- "Гб" and "go" are
# ordinary renderings of table entries -- with one exception the corpus
# forces: "to" is an English word, and `custom_components/ha_mcp_tools/
# translations/en.json` ships "9584 to", which case-folding would read as
# terabytes. The Cyrillic entries have no such collision.
_CASE_COLLIDING_UNITS = frozenset({"to"})
_LOCALISED_UNITS_FOLDED = {
    spelling.casefold(): canonical
    for spelling, canonical in _LOCALISED_UNITS.items()
    if spelling.casefold() not in _CASE_COLLIDING_UNITS
}


def _canonical_unit(unit: str) -> str | None:
    """One storage unit as its English spelling, or None if not comparable."""
    if unit.upper() in _KNOWN_UNITS:
        return unit.upper()
    if unit in _LOCALISED_UNITS:
        return _LOCALISED_UNITS[unit]
    return _LOCALISED_UNITS_FOLDED.get(unit.casefold())


# "N > 0" and "N < 0" are opposite conditions with identical numbers.
_COMPARISON_RE = re.compile(r"([A-Za-z_]\w*)\s*([<>]=?)\s*(\d+)")
# A range is an ordered claim, and reversing it leaves the digits untouched:
# "Range 1-600" and "Range 600-1" hold the same multiset while the second
# names a lower bound above its upper one. The endpoints are spelled by
# reference to the number pattern rather than repeated, so a grouped bound
# ("1 024") keeps reading as one endpoint here too, and every dash a catalog
# might set counts -- hyphen through em dash. A ratio is the same ordered
# claim behind a different separator, and the corpus ships one: the "4.5:1"
# contrast ratio every catalog carries. Reversing it to "1:4,5" leaves the
# digits untouched exactly as a reversed range does, so a colon counts here
# too -- both the ASCII one and the fullwidth colon a CJK catalog may set.
_ORDERED_PAIR_RE = re.compile(
    rf"({_NUMBER_RE.pattern})\s*([-‐-―:：])\s*({_NUMBER_RE.pattern})(?![A-Za-z0-9])"
)
_GROUP_SEPARATOR_RE = re.compile(r"[.,   ]")

# Tokens a reader has to type, search for, or find on disk. Prose slashes
# ("read/write") are not paths, hence the requirement that a path start at a
# separator; a bare word is not an identifier, hence the required underscore.
# Files come FIRST inside the literal pattern below: with snake_case ahead of
# them, "tool_policy.json" tokenised as "tool_policy" plus ".json", and neither
# half is the name a reader has to find. "*" belongs in the stem for
# "packages/*.yaml". Spelled here rather than inline so the reverse check can
# ask for this shape alone without a second copy of it to keep in step.
# The stem is ASCII on purpose, and non-empty. `\w` matches ideographs and
# Cyrillic, so a string that sets no space around the name hands the reverse
# arm "在configuration.yaml" -- a file nobody wrote, built around one the
# English does mention -- and an empty stem makes a bare "（.yaml 文件）" a
# file name. No shipped catalog writes either shape today (measured: zero
# adjacent CJK-or-Cyrillic-to-Latin runs, zero bare extensions), so this is
# hardening for what the engine can propose, not a repair of the corpus.
# The cost is one direction of coverage: a filename with a non-ASCII stem,
# "конфигурация.yaml", is no longer seen as invented either.
_FILE_PATTERN = r"[A-Za-z0-9_.~*/-]+\.(?:yaml|yml|json|py|md|txt)"
_FILE_RE = re.compile(_FILE_PATTERN)

_LITERAL_RE = re.compile(
    rf"""(?:
        {_FILE_PATTERN}                         # files: configuration.yaml
      | [a-z][a-z0-9]*(?:_[a-z0-9]+)+           # snake_case: enable_tool_search
      | [A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+           # ALL_CAPS: DISABLED_TOOLS
      | (?<![\w/<])~?/[\w.*-]+(?:/[\w.*-]+)*    # paths: /api/settings/features
        # A hidden name has no extension and no leading separator, so neither
        # the file arm nor the path arm sees it, and the dotted-identifier arm
        # below is blocked by the leading dot. The live case is ".storage",
        # which the component tells readers the deny floor blocks: without
        # this alternative a translation dropping that name reports nothing,
        # from any arm. It sits after the file and path arms so a name inside
        # a path ("~/.ha-mcp/x") or in front of an extension stays whole, and
        # it takes its own dotted continuation, so ".env" is not split out of
        # ".env.local" and then reported against a translation that kept it.
      | (?<![\w./-])\.[a-z][a-z0-9_-]*(?:\.[a-z0-9_-]+)*(?!\w)  # .storage
      | [a-z][a-z0-9+.-]*://\S*                 # any scheme, bare one included
      | (?<![\w.])[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+(?![\w])  # group.set
      | (?<!\w)[A-Za-z][A-Za-z_]*\d+(?!\w)      # Jinja2, alert2
        # A repository slug, both halves hyphenated. That shape is what keeps
        # "read/write", "enable/disable" and "re-add/refresh" out -- prose
        # pairs a slash without hyphenating both sides. A slug that hyphenates
        # neither would slip through; none ships today.
      | (?<![\w/])[a-z0-9]+(?:-[a-z0-9]+)+/[a-z0-9]+(?:-[a-z0-9]+)+(?![\w/])
      | (?<!\w)[A-Z][a-z0-9]+(?:[A-Z][A-Za-z0-9]*)+(?!\w)  # WebSocket, Z2M
    )""",
    re.X,
)

# An exact argument a caller has to pass: yaml_path='automation'. The word
# alone is ordinary prose a locale should translate, so only the quoted form
# counts -- and the parameter name is captured with it, because the value on
# its own says nothing about which argument it belongs to: "scope='snapshot',
# action='delete'" and "scope='delete', action='snapshot'" share both values
# and describe opposite calls.
_QUOTED_ASSIGNMENT_RE = re.compile(r"(?<![\w])([a-z_]+\s*=\s*'[^']+')")

# Latin abbreviations the dotted-identifier arm would otherwise claim. Prose,
# not names: no reader types "e.g" into anything.
_PROSE_ABBREVIATIONS = frozenset({"e.g", "i.e"})


def _canonical_number(token: str) -> tuple[str, ...]:
    """One number as its groups, with thousands grouping folded away.

    A separator followed by groups of exactly three digits is grouping, not a
    boundary: English ships `10000`, `1440` and `65535`, and a locale writing
    `10.000` states the same number. Anything else keeps its groups, so the
    "4.5:1" ratio and a version such as "1.2.4" stay distinct from "45" and
    "12.4".
    A decimal written to exactly three places is the ambiguous case and folds
    with the thousands; no English string has one.
    """
    groups = _GROUP_SEPARATOR_RE.split(token)
    if (
        len(groups) > 1
        and len(groups[0]) <= 3
        and all(len(group) == 3 for group in groups[1:])
    ):
        return ("".join(groups),)
    return tuple(groups)


def _numbers(text: str) -> Counter[tuple[str, ...]]:
    return Counter(_canonical_number(token) for token in _NUMBER_RE.findall(text))


_ENGLISH_NUMBER_WORDS = {
    word: str(value)
    for value, word in enumerate(
        [
            "zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
        ]
    )
}
_ENGLISH_NUMBER_WORD_RE = re.compile(
    rf"\b({'|'.join(_ENGLISH_NUMBER_WORDS)})\b", re.IGNORECASE
)


def _spelled_numbers(english: str) -> Counter[tuple[str, ...]]:
    """The numbers the English writes as words, as the digits a locale may use.

    "Five wrong PINs within five minutes" states two fives, and Korean writes
    them "5회" and "5분". Only the English side is read: a digit the English
    sets must come back as that digit, while a number it spells out may come
    back as a word or as digits, so no locale's number words are needed.
    """
    return Counter(
        (_ENGLISH_NUMBER_WORDS[word.lower()],)
        for word in _ENGLISH_NUMBER_WORD_RE.findall(english)
    )


def _attaches_a_word(digits: str, translated: str) -> bool:
    """Whether the translation writes a word onto these digits.

    The discriminator between a unit spelled out and a unit dropped. Only
    horizontal whitespace may separate the two -- a newline or any punctuation
    means the word belongs to the next sentence, not to this number -- and the
    word is any letter run, in any script, because the spellings that have to
    pass here are "гигабайт", "megabajtów" and "tys." rather than a list this
    module could keep current.
    """
    return (
        re.search(rf"(?<![A-Za-z0-9]){re.escape(digits)}[^\S\n]*[^\W\d_]", translated)
        is not None
    )


def _storage_units_carried(digits: str, translated: str) -> set[str]:
    """The storage units this translation attaches to these digits.

    EVERY occurrence of the digits, not the first one: "jusqu'a 256 Go puis
    256 MB" carries the unit on its second, and settling on the first reported
    a correct translation as a contradiction while missing this arm's own case.
    One occurrence spelling the unit right is the translation carrying the
    claim. A spelling outside the table stays uncomparable and is left out,
    which is the safe arm.
    """
    return {
        canonical
        for match in re.finditer(
            rf"(?<![A-Za-z0-9]){re.escape(digits)}\s*([A-Za-zА-Яа-я]{{2}})"
            r"(?![A-Za-zА-Яа-я])",
            translated,
        )
        if (canonical := _canonical_unit(match.group(1))) is not None
    }


def _magnitude_suffixes_carried(digits: str, translated: str) -> set[str]:
    """The magnitude suffixes this translation writes straight onto these digits.

    Same every-occurrence rule as the storage arm: "bis zu 5x schneller, etwa
    5K Token" is a correct translation whose *first* run of these digits
    carries an unrelated letter, and reading only that one turned it red --
    post-merge that blocks the push for the whole run.

    The whole attached letter run is the suffix, not its first letter. "5KB"
    is five kilobytes where "5K" is five thousand, and reading only the "K"
    accepted the one for the other; a run that is not the expected suffix is
    a different claim, so it reports. Truncating the run instead of comparing
    it is worse than the gap it closes -- the arm then also stops seeing "5M"
    stated as "5KB", which it catches today.
    """
    return {
        match.group(1).upper()
        for match in re.finditer(
            rf"(?<![A-Za-z0-9]){re.escape(digits)}([A-Za-z]+)", translated
        )
    }


def _unit_fault(
    digits: str,
    expected: str,
    carried: set[str],
    translated: str,
    *,
    claim: str,
) -> str | None:
    """What one digits-and-unit claim contradicts, or None.

    The two unit arms ask the same three-way question and differ only in what
    counts as a unit, so the decision lives here once: a translation carrying
    some unit for these digits must carry the right one, and a translation
    carrying none has dropped it -- unless it attached a word instead, which is
    a unit spelled out.
    """
    if carried:
        return None if expected in carried else claim
    if not _attaches_a_word(digits, translated):
        return f"{claim} dropped"
    return None


def _lost_percentages(english: str, translated: str, locale: str | None) -> set[str]:
    if locale != "tr":
        return {
            f"{digits}%"
            for digits in _PERCENT_RE.findall(english)
            if not re.search(rf"(?<![A-Za-z0-9]){digits}\s?[%％]", translated)
        }

    carried = {
        _canonical_number(amount)
        for pattern in (_TR_PREFIX_PERCENT_RE, _TR_SUFFIX_PERCENT_RE)
        for amount in pattern.findall(translated)
    }
    return {
        f"{amount}%"
        for amount in _TR_SUFFIX_PERCENT_RE.findall(english)
        if _canonical_number(amount) not in carried
    }


def _lost_magnitudes(english: str, translated: str, locale: str | None) -> list[str]:
    """Magnitude suffixes the translation contradicts or drops.

    A unit is part of the claim, and the value comparison cannot see it: "5K"
    and "5M" carry the same digits, and so do "90%" and a bare "90". The
    percent sign is required, including when Turkish puts it first. Requiring a
    magnitude suffix outright would be wrong, though: Polish writes
    "5 tys." and Russian "5 тыс." for it, and both are correct. So the suffix
    is only compared when the translation itself puts a letter straight
    onto those digits -- six of the nine catalogs do, Polish and Russian spell
    it out, and the Italian value is one this branch deletes for the sync to
    rewrite.

    A storage unit is compared in the alphabet the catalog writes it in, not
    only in Latin: "предел 1-256 ГБ" and "limite de 1-256 Go" both state
    gigabytes where the English says megabytes, and while the filter that
    keeps a *correct* localised spelling from reporting was in place, so was
    the blind spot for a wrong one.

    Both suffix arms ask whether ANY occurrence of the digits carries the
    right unit, rather than settling on the first. The first occurrence is not
    necessarily the matching one -- "bis zu 5x schneller, etwa 5K Token" is
    faithful and reported, "jusqu'a 256 Go puis 256 MB" contradicts the
    English and did not.

    A translation that attaches nothing at all to the digits -- "Grenze ist
    1-256" for "limit is 1-256 MB" -- states a bound without its unit, and
    reports. A spelled-out unit is not a dropped one and is silent:
    "предел 1-256 гигабайт" attaches a word to the digits, which is what
    separates it from the bare bound. Only horizontal space may sit between,
    so "256. Die Grenze" is still a drop -- that word starts a sentence rather
    than naming a unit. A word that is neither ("1-256 pro Datei") passes, and
    that is the tolerance this rule keeps: it reports the shape nothing else
    can carry, not every wrong one.
    """
    contradicted = set()
    for digits, unit in _COMPOUND_UNIT_RE.findall(english):
        if unit.upper() not in _KNOWN_UNITS:
            continue
        fault = _unit_fault(
            digits,
            unit.upper(),
            _storage_units_carried(digits, translated),
            translated,
            claim=f"{digits} {unit}",
        )
        if fault:
            contradicted.add(fault)
    for name, operator, digits in _COMPARISON_RE.findall(english):
        # The threshold ends where its number ends, and it starts where its
        # name starts: unbounded, "N > 5" is satisfied by "N > 50" and by
        # "MIN > 5". The right-hand boundary refuses a grouping separator
        # followed by more digits too, since "5.000" and "5 000" are the
        # likelier translation artefact than "50" -- those separators are the
        # ones the number pattern already knows, referenced rather than
        # respelled.
        if not re.search(
            rf"(?<!\w){re.escape(name)}\s*{re.escape(operator)}\s*"
            rf"{re.escape(digits)}(?!\d|{_GROUP_SEPARATOR_RE.pattern}\d)",
            translated,
        ):
            contradicted.add(f"{name} {operator} {digits}")
    contradicted.update(_lost_percentages(english, translated, locale))
    for digits, suffix in _MAGNITUDE_RE.findall(english):
        fault = _unit_fault(
            digits,
            suffix.upper(),
            _magnitude_suffixes_carried(digits, translated),
            translated,
            claim=f"{digits}{suffix}",
        )
        if fault:
            contradicted.add(fault)
    return sorted(contradicted)


def _reversed_ordered_pairs(english: str, translated: str) -> list[str]:
    """Ordered number pairs the translation states back to front.

    A range is an ordered claim that the value comparison is blind to: both
    endpoints of "Range 1-600" are still present in "Range 600-1", so the
    number multiset balances while the text now names a floor above its
    ceiling.

    Only an actual inversion reports. A catalog is free to write "von 1 bis
    600" instead of setting a dash, and its numbers stay guarded by the value
    comparison either way; demanding the dash form back would fail a correct
    rendering rather than a wrong one.

    A ratio is the same claim with a colon for a dash: "4.5:1" and "1:4,5"
    hold the same two numbers, and the second states a contrast threshold no
    checker would ever set. The separator the English used is carried into
    the report so a ratio is not named as a range.

    Zero yield is not zero exposure, which is why this arm outlived a pass
    that cut the arms nothing had fired on: 22 shipped English strings carry
    an ordered pair -- every timeout, retry and size bound in the advanced
    settings, plus the contrast ratio -- and each one is a bound a reader
    acts on. Nothing else can see an inversion: the digits are identical in
    both directions, so neither multiset, magnitudes nor literals report it.

    Equal endpoints need no exclusion of their own, and an explicit one stood
    here until a mutation showed it could not change a result: "5-5" reversed
    is itself, so "the reversal is present" and "the original is not" cannot
    both hold for it.
    """
    translated_bounds = {
        (_canonical_number(low), _canonical_number(high))
        for low, _, high in _ORDERED_PAIR_RE.findall(translated)
    }
    return sorted(
        {
            f"{low}{':' if separator in ':：' else '-'}{high}"
            for low, separator, high in _ORDERED_PAIR_RE.findall(english)
            if (bounds := (_canonical_number(low), _canonical_number(high)))
            # A pair the translation also states the right way round is not
            # inverted -- "1-600 (nicht 600-1)" carries both, and demanding
            # the wrong one be absent would report a rendering that spells the
            # mistake out to warn against it.
            and bounds[::-1] in translated_bounds
            and bounds not in translated_bounds
        }
    )


def _show_numbers(counted: Counter[tuple[str, ...]]) -> list[str]:
    return sorted(".".join(groups) for groups in counted.elements())


def parity_fault(
    english: str,
    translated: str,
    *,
    locale: str | None = None,
    tolerated_losses: Counter[tuple[str, ...]] | None = None,
    tolerated_additions: Counter[tuple[str, ...]] | None = None,
) -> str:
    """Everything one English/translated pair contradicts, or "" if nothing.

    One function rather than an expression inline in the test, because the
    set of arms it runs is itself a thing that can be broken: dropping any
    one of them from the sum leaves every shipped pair green -- the corpus is
    clean, so an arm that stops being called reports nothing and looks
    identical to an arm that found nothing.
    ``test_the_comparison_runs_every_arm`` holds each one to a case it must
    report, which only works if there is a single place they are summed.

    The engine and the merge gate ask exactly this, with no setting between
    them. A string the engine accepts and the merge gate refuses lands as a
    backfilled key no later run re-queues, and from then on the whole push is
    held back every day; a string the engine refuses costs that one key a
    retry. So anything the merge gate would name is refused at acceptance.

    Numbers compare as multisets in both directions. A digit the translation
    adds passes when the English spells that number out, so "five minutes" may
    come back as "5분"; a digit the English sets must come back as a digit.
    """
    losses = tolerated_losses if tolerated_losses is not None else Counter()
    additions = tolerated_additions if tolerated_additions is not None else Counter()
    lost_numbers = (_numbers(english) - _numbers(translated)) - losses
    gained_numbers = (
        (_numbers(translated) - _numbers(english)) - _spelled_numbers(english)
    ) - additions
    lost = (
        _lost_literals(english, translated)
        + _lost_magnitudes(english, translated, locale)
        + _reversed_ordered_pairs(english, translated)
        + _localised_hardcoded_name(english, translated)
        + _invented_files(english, translated)
    )
    return ", ".join(
        part
        for part in (
            f"numbers lost {_show_numbers(lost_numbers)}" if lost_numbers else "",
            f"numbers added {_show_numbers(gained_numbers)}" if gained_numbers else "",
            f"identifiers dropped {lost}" if lost else "",
        )
        if part
    )


@cache
def _untranslatable_names() -> frozenset[str]:
    """On-screen names our own Python hardcodes, which must stay English.

    Read from the pipeline at runtime instead of copied, so this check cannot
    drift away from ``translate_locales._untranslatable_name_dropped``, the
    guard that rejects engine output localising one.
    """
    return frozenset(_pipeline()._hardcoded_ui_names())


def _without_sentence_punctuation(literal: str) -> str:
    """A literal with the prose punctuation it swallowed removed.

    A path and a URI both run to the next space, so "see /api/x." and
    "at skill://y)" carry the sentence's period or bracket into the token, and
    requiring it verbatim fails a translation that keeps the literal but ends
    its sentence differently.

    An ellipsis is left alone: ``/api/webhook/...`` is the one live English
    literal ending in punctuation, and there the dots are part of what the
    reader is shown, not the end of a sentence.
    """
    if literal.endswith("..."):
        return literal
    return literal.rstrip(".,;:!?)]}\"'»”")


def _occurrences(literal: str, text: str) -> int:
    """How often the text contains this literal as a whole token.

    Substring, but not *any* substring: the match may not continue into
    another identifier character, so "enable_tool_search_old" no longer counts
    as carrying `enable_tool_search`, nor "configuration.yaml.bak" as carrying
    `configuration.yaml`. A hyphen or a case change is a different matter --
    German writes "/data-Volume" and Swedish "/data-volymen", and both carry
    the original intact. A dotted extension does not count either, so
    "configuration.yaml.bak" is a different file -- and so is
    "other.configuration.yaml", so a dot is excluded on the left as well --
    while a sentence-ending period after the name is not part of the token and
    still matches.

    Counted rather than merely found, because an English string is free to
    name the same identifier twice and four shipped ones do.
    """
    return len(
        re.findall(
            r"(?<![A-Za-z0-9_.])"
            + re.escape(literal)
            + r"(?![A-Za-z0-9_]|\.[A-Za-z0-9])",
            text,
        )
    )


def _carries(literal: str, translated: str) -> bool:
    """Whether the translation contains this literal at all."""
    return _occurrences(literal, translated) > 0


def _lost_literals(english: str, translated: str) -> list[str]:
    """English literals absent from the translation, as substrings.

    Substring rather than token equality on purpose: German writes
    "/data-Volume" and Swedish "/data-volymen" and "skill://-resurs", which
    tokenise as different literals while carrying the original intact.
    Re-extracting from the translation reports every one of them as a loss;
    asking whether the English literal is still findable reports none.

    Both arms go through ``_occurrences``, so an argument is held to the same
    boundary rule as an identifier: with plain containment, "scope='snapshots'"
    satisfies "scope='snapshot'" while naming a different value.

    Hardcoded on-screen names are left to ``_localised_hardcoded_name``, which
    applies the pipeline's own rule to them. Excluding them here is structural
    rather than load-bearing: every name it lists is several words long and
    none tokenises as a literal, so the filter removes nothing today. It is
    what keeps a name that later gains an extractable shape from reporting
    twice under two different descriptions.

    Occurrences are counted, not just found. Four shipped English strings
    name an identifier twice -- ``ha_get_skill_guide`` in the
    strict-best-practices help, ``skill_content`` in the one beside it,
    ``ChatGPT`` in two notices -- and asking only whether the name survives
    *somewhere* accepts a translation that corrupts one of the two.
    """
    protected = _untranslatable_names()
    candidates = {
        stripped
        for literal in _LITERAL_RE.findall(english)
        if (stripped := _without_sentence_punctuation(literal))
        and stripped not in protected
        and stripped not in _PROSE_ABBREVIATIONS
    } | set(_QUOTED_ASSIGNMENT_RE.findall(english))
    lost = []
    for literal in candidates:
        # The extraction and the boundary rule can disagree -- ".env" is
        # extracted out of ".env.local", which the boundary rule then refuses
        # to find in its own English. A zero there would make every comparison
        # against it vacuously true and the literal unreportable for good, so
        # it falls back to demanding the name once, which is what the presence
        # test demanded before counting existed.
        expected = _occurrences(literal, english) or 1
        kept = _occurrences(literal, translated)
        if kept >= expected:
            continue
        # A name that survives in part is not a name that vanished, and the
        # maintainer reading the failure would otherwise grep the catalog,
        # find the literal, and have nothing to go on.
        lost.append(literal if kept == 0 else f"{literal} (kept {kept} of {expected})")
    return sorted(lost)


def _invented_files(english: str, translated: str) -> list[str]:
    """Config files the translation names and its English does not.

    Literal parity is otherwise one-directional: it asks what the English has
    that the translation lost, so a translation naming a file of its own
    passes. That is how three catalogs kept describing ``packages/*.yaml`` and
    ``themes/*.yaml`` for a tool whose English stopped naming either -- the
    English literal they *did* carry was still there, and nothing looked at
    the rest.

    Only files, deliberately, and the measurement is why. Asking the same
    question of every literal shape reported 62 rows on the catalogs as they
    stood before the repair below: six real ones and 56 correct translations.
    German, Dutch and Swedish compound with a slash ("Schreib-/Schreib-Tools"),
    which the path arm reads as a literal the English never had, and Swedish
    abbreviates "till exempel" as "t.ex" -- with the six repaired those 56 are
    all that shape still reports. A file name has no such prose form: a catalog
    that names one is naming a file on the reader's disk, and restricted to
    that, the same question reported exactly the six, across three keys.

    A dropped duplicate is the other half of the number arm's multiset rule
    and is not implemented here: no shipped English string names the same file
    twice, so the arm would be structurally empty rather than verified, and
    the reverse direction is what the live corpus actually needed.
    """
    return sorted(
        {
            stripped
            for literal in _FILE_RE.findall(translated)
            if (stripped := _without_sentence_punctuation(literal))
            and not _carries(stripped, english)
        }
    )


def _localised_hardcoded_name(english: str, translated: str) -> list[str]:
    """The on-screen name this translation localised away, if any.

    The pipeline already refuses engine output that translates one of these,
    but that gate only ever runs while *accepting* new output. A catalog edited
    by hand, or one pinned before the name existed, is never re-read by it:
    the baseline still matches, so the sync plans no rewrite, and a reader is
    left hunting for an entry title the integration does not display. Asking
    the same question of the pinned pairs costs one call and needs no second
    rule -- ``translate_locales`` owns it, and it is called rather than copied
    so the two cannot drift apart.
    """
    dropped = _pipeline()._untranslatable_name_dropped(english, translated)
    return [dropped] if dropped is not None else []


# What a right-to-left catalog leaves alone: an isolate already placed, inline
# code (the settings UI isolates it itself), any other tag, the ``**``
# emphasis markers, a whole Markdown link, label references and placeholders.
_BIDI_KEEP_RE = re.compile(
    r"(\u2066.*?\u2069|<code>.*?</code>|<[^>]*>|\*\*|\[%key:[^%]*%\]"
    r"|\[[^\]]*\]\([^)]*\)|\{[^}]*\})",
    re.S,
)
# shortcut: Hebrew and Arabic script blocks stand in for bidi classes R and AL,
# which covers every right-to-left language Home Assistant offers.
_RTL = "\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufeff"
_WORD_CHAR = rf"[^\s{_RTL}\u200f]"
_WORD = rf"{_WORD_CHAR}+"
_LETTERED = rf"(?={_WORD_CHAR}*[^\W_{_RTL}]){_WORD}"
# A run spans left-to-right words joined by spaces, from the first to the last
# word with a letter or digit, and is judged and isolated as one unit:
# isolating one word of a phrase that renders as written moves it to the
# other end of the phrase.
_NON_RTL_RUN_RE = re.compile(
    rf"{_LETTERED}(?:(?:[^\S\n]+{_WORD})*[^\S\n]+{_LETTERED})?|{_WORD}"
)


def _reorders(token: str, before: str, after: str) -> bool:
    """Whether ``token`` shows out of order in a right-to-left paragraph.

    A reduced Unicode bidi algorithm (UAX #9) for one token with no
    right-to-left letter, whose neighbours have the direction ``before`` and
    ``after``: a single ``.``, ``,``, ``:`` or ``/`` between digits joins them
    (W4), digits after a letter of the token run left to right (W7), and
    punctuation or a space keeps its place only between two left-to-right
    sides (N1, N2).
    ``-`` and ``%`` never join digits here: after an Arabic letter they do not
    (W2), so such a token counts as reordering in every right-to-left script.
    A token with no letter and no ``:`` or ``/`` is a number, which the
    paragraph shows in its own reading order: left alone.
    """
    kinds = [unicodedata.bidirectional(char) for char in token]
    if "L" not in kinds and not {":", "/"} & set(token):
        return False
    for index in range(1, len(kinds) - 1):
        if kinds[index - 1 : index + 2] == ["EN", "CS", "EN"]:
            kinds[index] = "EN"
    shape, strong = before, before
    for kind in kinds:
        if kind == "L":
            strong = "L"
            shape += "L"
        elif kind == "EN":
            shape += "L" if strong == "L" else "E"
        else:
            shape += "n"
    shape += after
    return bool(re.search("[LE]", shape[1:-1])) and any(
        shape[run.start() - 1] + shape[run.end()] != "LL"
        for run in re.finditer("n+", shape)
    )


def _isolate_run(
    run: re.Match[str], placeholder_before: bool, placeholder_after: bool
) -> str:
    """One run of ``isolate_ltr_runs``, isolated if it would reorder.

    ``placeholder_before``/``placeholder_after``: a placeholder sits on that
    side of the text the run was found in.
    """
    found, start = run.group(), run.start()
    # with unequal « and » counts the marks at the run's edges stay outside:
    # unlike a bracket, bidi does not pair a quote mark with its partner
    quotes = "«»" if found.count("«") != found.count("»") else ""
    head = found.lstrip("(\"'" + quotes)
    if start and not run.string[start - 1].isspace():
        # a hyphen glued to a prefix letter (ב-http://) belongs to the prefix
        head = head.removeprefix("-")
    token = head.rstrip(".,;:!?)\"'" + quotes)
    stripped = head[len(token) :]
    if stripped[:2] in ("..", "::"):
        # an ellipsis or a trailing :: is part of the token (fe80::)
        token += stripped[: len(stripped) - len(stripped.lstrip(stripped[0]))]
    lead, tail = found[: len(found) - len(head)], head[len(token) :]
    at_start = start == 0 and not lead
    at_end = run.end() == len(run.string) and not tail
    before = "L" if placeholder_before and at_start else "R"
    after = "L" if placeholder_after and at_end else "R"
    if not _reorders(token, before, after):
        return found
    # a bracket pair does not pair across the isolate: keep both inside
    if tail[:1] == ")" and token.count("(") > token.count(")"):
        token, tail = token + ")", tail[1:]
    if lead[-1:] == "(" and token.count(")") > token.count("("):
        lead, token = lead[:-1], "(" + token
    return f"{lead}\u2066{token}\u2069{tail}"


def isolate_ltr_runs(text: str) -> str:
    """``text`` with every left-to-right token that would reorder isolated.

    Such a token (``https://``, ``[::1]``, ``2001:db8::/32``) goes between
    U+2066 and U+2069; punctuation around it stays outside, where the
    paragraph's direction places it. A placeholder beside a token counts as
    left-to-right on that side, as its value usually is; any other kept span
    counts as right-to-left.
    """
    pieces = _BIDI_KEEP_RE.split(text)
    for index in range(0, len(pieces), 2):
        isolate = partial(
            _isolate_run,
            placeholder_before=index > 0 and pieces[index - 1].startswith("{"),
            placeholder_after=index + 1 < len(pieces)
            and pieces[index + 1].startswith("{"),
        )
        pieces[index] = _NON_RTL_RUN_RE.sub(isolate, pieces[index])
    return "".join(pieces)


def isolated(locale: str, text: str) -> str:
    """``text`` run through ``isolate_ltr_runs`` if ``locale``'s settings
    catalog sets ``meta.dir`` to ``rtl``, else unchanged."""
    pipeline = _pipeline()
    meta = pipeline._load_json(pipeline.LOCALES_DIR / f"{locale}.json").get("meta", {})
    return isolate_ltr_runs(text) if meta.get("dir") == "rtl" else text
