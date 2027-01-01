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
_SHARES = tuple(weight / sum(WEIGHTS) for weight in WEIGHTS)
# A word matches a text when at most this share of it has to change.
_THRESHOLD = 0.3
_WORD = re.compile(r"[^ ]+")
# Fuse.js matches a longer word in pieces of this many characters.
_PIECE = 32
# The letters Unicode does not take a mark off, as Fuse.js reads them.
_PLAIN = str.maketrans(
    {"ł": "l", "đ": "d", "ø": "o", "ħ": "h", "ŧ": "t", "ı": "i", "ß": "ss"}
)


def _fold(text: str) -> str:
    """Lower case, without the marks on letters."""
    decomposed = unicodedata.normalize("NFD", text.lower())
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return plain.translate(_PLAIN)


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
    in one counts, which is its weight, and more for a text of few words."""
    folded: dict[str, tuple[str, float]] = {}
    rows = []
    for item_id, labels in items:
        read: _Read = []
        for label, share in zip(labels, _SHARES, strict=True):
            if not label:
                continue
            if label not in folded:
                words = len(_WORD.findall(label)) or 1
                folded[label] = (_fold(label), round(1 / math.sqrt(words), 3))
            text, length = folded[label]
            read.append((text, share * length))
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
            totals[item_id] = totals.get(item_id, 0.0) - math.log(
                score or sys.float_info.min
            )
        if not matched:
            return []
    every = [item_id for item_id, count in hits.items() if count == len(words)]
    return sorted(every, key=lambda item_id: -totals[item_id])
