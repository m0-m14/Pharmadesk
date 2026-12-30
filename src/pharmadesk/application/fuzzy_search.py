"""Typo-tolerant fallback scoring for catalogue searches.

Exact / indexed ``LIKE`` matching is always attempted first.  Only when it
returns very few rows does the catalogue service fall back to the helpers in
this module.  Scoring is deliberately dependency-free (``difflib``) so the
Windows bundle does not grow for a convenience feature.

Arabic folding (hamza forms, ta-marbuta, alef-maqsura, diacritics) is shared
with the exact search through :func:`pharmadesk.domain.text.fold_search_text`.
"""

from __future__ import annotations

from collections.abc import Sequence
from difflib import SequenceMatcher

from pharmadesk.domain.text import fold_search_text, search_tokens

#: Minimum per-token similarity required to accept a fuzzy match.
FUZZY_THRESHOLD = 0.72
#: Fuzzy matching is skipped for tokens shorter than this unless exact.
FUZZY_MIN_TOKEN_LENGTH = 3
#: Number of exact results below which a query counts as "few".
FUZZY_FEW_RESULTS = 3
#: Cap on fuzzy rows returned by a fallback so UIs stay fast and readable.
FUZZY_MAX_RESULTS = 20


def fuzzy_query_tokens(text_or_tokens: str | Sequence[str]) -> tuple[str, ...]:
    """Return folded query tokens eligible for fuzzy matching.

    Pure numeric queries (barcodes, short codes) and very short queries are
    never fuzzed so exact scanning is never slowed down or diluted.
    """
    if isinstance(text_or_tokens, str):
        tokens = search_tokens(text_or_tokens)
    else:
        tokens = tuple(text_or_tokens)
    if not tokens:
        return ()
    if not any(not token.isdigit() and len(token) >= FUZZY_MIN_TOKEN_LENGTH for token in tokens):
        return ()
    return tokens


def _token_similarity(query: str, candidate: str) -> float:
    if query == candidate:
        return 1.0
    if query.isdigit() or candidate.isdigit():
        return 0.0
    if len(query) < FUZZY_MIN_TOKEN_LENGTH:
        return 0.0
    if min(len(query), len(candidate)) / max(len(query), len(candidate)) < FUZZY_THRESHOLD:
        return 0.0
    matcher = SequenceMatcher(None, query, candidate, autojunk=False)
    if matcher.real_quick_ratio() < FUZZY_THRESHOLD:
        return 0.0
    if matcher.quick_ratio() < FUZZY_THRESHOLD:
        return 0.0
    return matcher.ratio()


class FuzzyMatcher:
    """Score many catalogue rows against one query, memoising token pairs.

    Real catalogues repeat words such as ``500``, ``مجم`` and drug family names
    across hundreds of rows, so caching token-level similarity keeps a fallback
    scan comfortably interactive even on large catalogues.
    """

    def __init__(self, query_tokens: Sequence[str]) -> None:
        self._query_tokens = tuple(query_tokens)
        self._cache: dict[str, dict[str, float]] = {
            token: {} for token in self._query_tokens
        }

    def score_folded(self, folded_fields: Sequence[str]) -> float:
        """Score already-folded catalogue fields against the query tokens."""
        candidate_tokens: list[str] = []
        for field in folded_fields:
            if field:
                candidate_tokens.extend(field.split())
        if not self._query_tokens or not candidate_tokens:
            return 0.0
        total = 0.0
        for query in self._query_tokens:
            cache = self._cache[query]
            best = 0.0
            for candidate in candidate_tokens:
                if candidate == query:
                    best = 1.0
                    break
                cached = cache.get(candidate)
                if cached is None:
                    cached = _token_similarity(query, candidate)
                    cache[candidate] = cached
                if cached > best:
                    best = cached
                    if best >= 1.0:
                        break
            if best < FUZZY_THRESHOLD:
                return 0.0
            total += best
        return total / len(self._query_tokens)


def fuzzy_score_folded(
    query_tokens: Sequence[str], folded_fields: Sequence[str]
) -> float:
    """Score already-folded catalogue fields against folded query tokens.

    Every query token must match at least one field token above the threshold;
    missing numeric tokens (for example ``500``) do not match fuzzily.  The
    returned score is the average per-token best similarity in ``[0, 1]``.
    """
    return FuzzyMatcher(query_tokens).score_folded(folded_fields)


def fuzzy_score(
    query_tokens: Sequence[str], raw_fields: Sequence[str]
) -> float:
    """Score raw (unfolded) text fields; useful for unit tests and callers."""
    folded = tuple(fold_search_text(field) for field in raw_fields)
    return fuzzy_score_folded(query_tokens, folded)


__all__ = [
    "FUZZY_FEW_RESULTS",
    "FUZZY_MAX_RESULTS",
    "FUZZY_MIN_TOKEN_LENGTH",
    "FUZZY_THRESHOLD",
    "FuzzyMatcher",
    "fuzzy_query_tokens",
    "fuzzy_score",
    "fuzzy_score_folded",
]
