"""The entities a text finds, searched the way the frontend's quick bar searches.

A copy of the frontend's entity search, not a read of it: the search of
``src/resources/fuseMultiTerm.ts`` over the entity picker's keys
(``src/data/entity/entity_picker.ts``), with Fuse.js's match and score. Running
the frontend's own code for it took seconds in a large home (#3590). A search
only reads, so a copy that falls behind the frontend finds other entities than
the quick bar does and breaks nothing; a unit test compares the two on the
installed frontend.
"""

from __future__ import annotations

import itertools
import math
import re
import sys
import unicodedata
from collections.abc import Iterable, Sequence

# The weight of each text of an entity: its own name, its friendly name, its
# device, the device above that, its area, its domain's title and its ID.
WEIGHTS = (10, 8, 7, 6, 6, 6, 3)
# A word matches a text when at most this share of it has to change.
_THRESHOLD = 0.3
# Fuse.js counts the words of a text between these: tab to carriage return,
# space and no-break space.
_WORD = re.compile(r"[^\t-\r \xa0]+")
# Fuse.js matches a longer word in pieces of this many characters.
_PIECE = 32
# The letters Unicode does not take a mark off, as Fuse.js reads them.
_PLAIN = str.maketrans(
    {"ł": "l", "đ": "d", "ø": "o", "ħ": "h", "ŧ": "t", "ı": "i", "ß": "ss"}
)
# The marks Fuse.js drops (``stripDiacritics``): its own list, which is neither
# Unicode's combining characters nor its mark categories.
_MARKS = re.compile(
    "["
    "\u0300-\u036f\u0483-\u0489\u0591-\u05bd\u05bf\u05c1\u05c2\u05c4\u05c5"
    "\u05c7\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06dc\u06df-\u06e4\u06e7"
    "\u06e8\u06ea-\u06ed\u0711\u0730-\u074a\u07a6-\u07b0\u07eb-\u07f3\u07fd"
    "\u0816-\u0819\u081b-\u0823\u0825-\u0827\u0829-\u082d\u0859-\u085b"
    "\u08d3-\u08e1\u08e3-\u0903\u093a-\u093c\u093e-\u094f\u0951-\u0957"
    "\u0962\u0963\u0981-\u0983\u09bc\u09be-\u09c4\u09c7\u09c8\u09cb-\u09cd"
    "\u09d7\u09e2\u09e3\u09fe\u0a01-\u0a03\u0a3c\u0a3e-\u0a42\u0a47\u0a48"
    "\u0a4b-\u0a4d\u0a51\u0a70\u0a71\u0a75\u0a81-\u0a83\u0abc\u0abe-\u0ac5"
    "\u0ac7-\u0ac9\u0acb-\u0acd\u0ae2\u0ae3\u0afa-\u0aff\u0b01-\u0b03\u0b3c"
    "\u0b3e-\u0b44\u0b47\u0b48\u0b4b-\u0b4d\u0b56\u0b57\u0b62\u0b63\u0b82"
    "\u0bbe-\u0bc2\u0bc6-\u0bc8\u0bca-\u0bcd\u0bd7\u0c00-\u0c04"
    "\u0c3e-\u0c44\u0c46-\u0c48\u0c4a-\u0c4d\u0c55\u0c56\u0c62\u0c63"
    "\u0c81-\u0c83\u0cbc\u0cbe-\u0cc4\u0cc6-\u0cc8\u0cca-\u0ccd\u0cd5\u0cd6"
    "\u0ce2\u0ce3\u0d00-\u0d03\u0d3b\u0d3c\u0d3e-\u0d44\u0d46-\u0d48"
    "\u0d4a-\u0d4d\u0d57\u0d62\u0d63\u0d82\u0d83\u0dca\u0dcf-\u0dd4\u0dd6"
    "\u0dd8-\u0ddf\u0df2\u0df3\u0e31\u0e34-\u0e3a\u0e47-\u0e4e\u0eb1"
    "\u0eb4-\u0eb9\u0ebb\u0ebc\u0ec8-\u0ecd\u0f18\u0f19\u0f35\u0f37\u0f39"
    "\u0f3e\u0f3f\u0f71-\u0f84\u0f86\u0f87\u0f8d-\u0f97\u0f99-\u0fbc\u0fc6"
    "\u102b-\u103e\u1056-\u1059\u105e-\u1060\u1062-\u1064\u1067-\u106d"
    "\u1071-\u1074\u1082-\u108d\u108f\u109a-\u109d\u135d-\u135f"
    "\u1712-\u1714\u1732-\u1734\u1752\u1753\u1772\u1773\u17b4-\u17d3\u17dd"
    "\u180b-\u180d\u1885\u1886\u18a9\u1920-\u192b\u1930-\u193b\u1a17-\u1a1b"
    "\u1a55-\u1a5e\u1a60-\u1a7c\u1a7f\u1ab0-\u1abe\u1b00-\u1b04"
    "\u1b34-\u1b44\u1b6b-\u1b73\u1b80-\u1b82\u1ba1-\u1bad\u1be6-\u1bf3"
    "\u1c24-\u1c37\u1cd0-\u1cd2\u1cd4-\u1ce8\u1ced\u1cf2-\u1cf4"
    "\u1cf7-\u1cf9\u1dc0-\u1df9\u1dfb-\u1dff\u20d0-\u20f0\u2cef-\u2cf1"
    "\u2d7f\u2de0-\u2dff\u302a-\u302f\u3099\u309a\ua66f-\ua672\ua674-\ua67d"
    "\ua69e\ua69f\ua6f0\ua6f1\ua802\ua806\ua80b\ua823-\ua827\ua880\ua881"
    "\ua8b4-\ua8c5\ua8e0-\ua8f1\ua8ff\ua926-\ua92d\ua947-\ua953"
    "\ua980-\ua983\ua9b3-\ua9c0\ua9e5\uaa29-\uaa36\uaa43\uaa4c\uaa4d"
    "\uaa7b-\uaa7d\uaab0\uaab2-\uaab4\uaab7\uaab8\uaabe\uaabf\uaac1"
    "\uaaeb-\uaaef\uaaf5\uaaf6\uabe3-\uabea\uabec\uabed\ufb1e\ufe00-\ufe0f"
    "\ufe20-\ufe2f"
    "]"
)
# The smallest number above zero, which the frontend takes for a score of 0.
_LEAST = math.ulp(0.0)


def _fold(text: str) -> str:
    """Lower case, without the marks on letters."""
    decomposed = unicodedata.normalize("NFD", text.lower())
    return _MARKS.sub("", decomposed).translate(_PLAIN)


def _edits(masks: dict[str, int], length: int, text: str) -> int:
    """The fewest single-character edits that turn the word of ``masks`` into
    some part of ``text`` (Myers' bit-vector algorithm)."""
    full = (1 << length) - 1
    high = 1 << (length - 1)
    plus, minus, edits, fewest = full, 0, length, length
    for ch in text:
        same = masks.get(ch, 0)
        across = same | minus
        down = (((same & plus) + plus) ^ plus) | same
        up = minus | ~(down | plus)
        level = plus & down
        if up & high:
            edits += 1
        elif level & high:
            edits -= 1
        up = (up << 1) & full
        level = (level << 1) & full
        plus = (level | ~(across | up)) & full
        minus = up & across
        fewest = min(fewest, edits)
    return fewest


class _Piece:
    """A word of the search, or one piece of a long one."""

    def __init__(self, word: str) -> None:
        self._word = word
        self._masks: dict[str, int] = {}
        for place, ch in enumerate(word):
            self._masks[ch] = self._masks.get(ch, 0) | (1 << place)
        # With that many edits allowed, one of this many parts of the word is
        # in a matching text unchanged.
        allowed = int(len(word) * _THRESHOLD)
        size, extra = divmod(len(word), allowed + 1)
        cuts = [i * size + min(i, extra) for i in range(allowed + 2)]
        self._parts = [word[a:b] for a, b in itertools.pairwise(cuts)]
        self._close = allowed > 0

    def score(self, text: str) -> float | None:
        """Up to the threshold for a close spelling somewhere in ``text``, None
        for no match."""
        if self._word in text:
            return 0.001
        if not self._close or not any(part in text for part in self._parts):
            return None
        share = _edits(self._masks, len(self._word), text) / len(self._word)
        return share if share <= _THRESHOLD else None


class _Word:
    """One word of the search, and how well each text matches it."""

    def __init__(self, word: str) -> None:
        self._word = word
        starts = [0]
        if len(word) > _PIECE:
            rest = len(word) % _PIECE
            starts = list(range(0, len(word) - rest, _PIECE))
            if rest:
                starts.append(len(word) - _PIECE)
        self._pieces = [_Piece(word[start : start + _PIECE]) for start in starts]
        self._scores: dict[str, float | None] = {}

    def score(self, text: str) -> float | None:
        """0 for the word itself, more for a close spelling somewhere in
        ``text``, None for no match. A long word matches when one piece does,
        and a piece that does not counts as 1."""
        if text not in self._scores:
            self._scores[text] = self._match(text)
        return self._scores[text]

    def _match(self, text: str) -> float | None:
        if text == self._word:
            return 0.0
        scores = [piece.score(text) for piece in self._pieces]
        if all(score is None for score in scores):
            return None
        return sum(1.0 if score is None else score for score in scores) / len(scores)


type _Read = list[tuple[str, float]]


def _read(items: Iterable[tuple[str, Sequence[str | None]]]) -> list[tuple[str, _Read]]:
    """Each item's texts as the search reads them: folded, with how much a match
    in one counts, which is its weight, and more for a text of few words. The
    quick bar gives Fuse.js an index built from its keys, and Fuse.js then
    counts with the weights as given, not with their shares of the sum."""
    folded: dict[str, tuple[str, float]] = {}
    rows = []
    for item_id, labels in items:
        read: _Read = []
        for label, weight in zip(labels, WEIGHTS, strict=True):
            if not label:
                continue
            if label not in folded:
                words = len(_WORD.findall(label)) or 1
                folded[label] = (_fold(label), round(1 / math.sqrt(words), 3))
            text, length = folded[label]
            read.append((text, weight * length))
        rows.append((item_id, read))
    return rows


def _item_score(word: _Word, read: _Read) -> float | None:
    """How well an item matches one word over all its texts; lower is better."""
    score = None
    for text, counts in read:
        matched = word.score(text)
        if matched is None:
            continue
        part = math.pow(matched or sys.float_info.epsilon, counts)
        score = part if score is None else score * part
    return score


def find(query: str, items: Iterable[tuple[str, Sequence[str | None]]]) -> list[str]:
    """The IDs of the ``items`` (``(id, texts)``, the texts in the order of
    ``WEIGHTS``) that match every word of ``query``, the best match first."""
    words = [_Word(_fold(word)) for word in query.lower().split(" ") if word.strip()]
    rows = _read(items)
    if not words:
        return [item_id for item_id, _read_texts in rows]
    if len(words) == 1:
        scored = [
            (score, place, item_id)
            for place, (item_id, read) in enumerate(rows)
            if (score := _item_score(words[0], read)) is not None
        ]
        return [item_id for _score, _place, item_id in sorted(scored)]
    hits: dict[str, int] = {}
    totals: dict[str, float] = {}
    for word in words:
        matched = False
        for item_id, read in rows:
            score = _item_score(word, read)
            if score is None:
                continue
            matched = True
            hits[item_id] = hits.get(item_id, 0) + 1
            totals[item_id] = totals.get(item_id, 0.0) - math.log(score or _LEAST)
        if not matched:
            return []
    every = [item_id for item_id, count in hits.items() if count == len(words)]
    return sorted(every, key=lambda item_id: -totals[item_id])
