# Ainara AI Companion Framework Project
# Copyright (C) 2025 Rubén Gómez - khromalabs.org
#
# This file is dual-licensed under:
# 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
#    (See the included LICENSE_LGPL3.txt file or look into
#    <https://www.gnu.org/licenses/lgpl-3.0.html> for details)
# 2. Commercial license
#    (Contact: rgomez@khromalabs.org for licensing options)
#
# You may use, distribute and modify this code under the terms of either license.
# This notice must be preserved in all copies or substantial portions of the code.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
# Lesser General Public License for more details.

"""Lexical-coverage boost wrapper for vector storage backends.

Bi-encoder retrieval (the framework's MiniLM 384-dim embeddings) is
structurally weak at rare-term and morphological-variant anchoring: in
a long conversational message the salient rare word contributes a small
share of the embedding, and the query's dominant terms pull similarity
toward other "on-topic" messages. Case study and design rationale:
docs/proposals/recall-retrieval-lexical-gap.md.

This wrapper adds a DETERMINISTIC, framework-computed second ranking
signal on top of the dense one:

1. Content terms are extracted from the query mechanically (stopword
   drop + light es/en stemming + accent folding).
2. Every fetched document is scored by IDF-weighted term coverage:
   which fraction of the query's content terms it lexically contains
   (same stemming, prefix-tolerant so "peluquer" matches
   peluquero/peluquería), with each term weighted by its rarity in the
   fetched window — so the salient rare anchor outweighs common terms
   every on-topic distractor shares.
3. Final order = dense similarity + scale * IDF-weighted coverage.
   A document that is dense-strong AND lexically complete stays on
   top; a lexically-anchored near-miss (the classic bi-encoder
   casualty) climbs; zero coverage leaves the dense order untouched.

The score-space contract is NOT touched: returned similarities and
distances stay the backend's true dense values. The boost affects
ORDER only — consumers that threshold on scores keep their thresholds.

The computed IDF-weighted coverage survives the call as a transient
`_lexical_cov` key on each result's metadata dict — read-path only,
never persisted, underscore-prefixed so it cannot collide with skill
or framework keys. Consumers that gate on scores (the GREEN semantic
floor) use it to tell a lexically-anchored near-miss apart from
unrelated noise; backends without fusion simply never set the key.

Wrapped inside get_vector_backend(), so every consumer of the corpora
(Deep Recall, GREEN's reflex tier, contextual injection) inherits it.
"""

import math
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from ainara.framework.storage.vector_base import VectorStorageBackend

# How many candidates to fetch from the inner backend per requested
# result: the boost can only reorder what dense retrieval surfaced, so
# the wrapper over-fetches to give near-miss documents the chance to
# climb. Embedding cost is per-QUERY, not per-candidate, so this is
# cheap.
OVERFETCH_FACTOR = 4

# Tokens shorter than this are never treated as content terms.
MIN_TERM_LEN = 3

# Light-stem floor: a suffix is only stripped if the remaining stem is
# at least this long.
MIN_STEM_LEN = 4

# Prefix-tolerance window for the morphological-variant bridge
# (peluquero/peluquería share the 8-char prefix "peluquer"). Five
# chars minimum so short false cognates do not bridge (agencia does
# NOT match agentes: LCP "agen" = 4 < 5).
MIN_PREFIX_LEN = 5
MIN_PREFIX_RATIO = 0.75

# Final-score blend: dense similarity + scale * idf_coverage.
# Chosen by the golden-set sweep (scripts/evaluation/recall_benchmark/):
# 0.3-0.5 all reach hit@3 = 1.00 with the regression-control case
# intact; 0.4 keeps headroom for noisier real corpora where partial-
# coverage distractors are denser than the synthetic ones.
DEFAULT_SCALE = 0.4

# Light es/en suffix table, longest first; ONE strip pass, floor-guarded.
_SUFFIXES = (
    "aciones", "amiento", "imiento", "adoras", "adores", "adora",
    "ador", "ancias", "ancia", "encias", "encia", "mente", "idades",
    "idad", "ando", "iendo", "able", "ible", "istas", "ista", "acion",
    "ciones", "cion", "oso", "osa", "osos", "osas", "iras", "ira",
    "ias", "ia", "ing", "ed", "ly", "ar", "er", "ir", "es", "os",
    "as", "s",
)

# Compact es+en stopword set — function words that must never anchor
# coverage scoring.
_STOPWORDS = frozenset({
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "at", "for",
    "with", "about", "is", "are", "was", "were", "be", "been", "it",
    "its", "this", "that", "these", "those", "i", "you", "he", "she",
    "we", "they", "me", "him", "her", "us", "them", "my", "your", "his",
    "our", "their", "what", "which", "who", "whom", "when", "where",
    "why", "how", "not", "no", "do", "does", "did", "done", "have",
    "has", "had", "will", "would", "can", "could", "should", "shall",
    "may", "might", "must", "there", "here", "as", "by", "from", "so",
    "if", "then", "than", "too", "very", "just", "but", "because",
    "el", "la", "los", "las", "un", "una", "unos", "unas", "y", "o",
    "de", "del", "al", "en", "con", "por", "para", "sin", "sobre",
    "que", "qué", "quien", "quién", "como", "cómo", "cuando", "cuándo",
    "donde", "dónde", "es", "son", "era", "eran", "fue", "ser", "estar",
    "está", "esta", "estás", "yo", "tu", "tú", "el", "ella", "ellos",
    "ellas", "nosotros", "vosotros", "usted", "ustedes", "mi", "mis",
    "tu", "tus", "su", "sus", "nuestro", "nuestra", "muy", "mas", "más",
    "tambien", "también", "pero", "porque", "si", "sí", "no", "ya",
    "hay", "ha", "han", "he", "hemos", "habia", "había", "le", "les",
    "lo", "se", "me", "te", "nos", "os", "todo", "toda", "todos",
    "todas", "otro", "otra", "otros", "otras", "ese", "esa", "eso",
    "este", "esta", "esto", "aquel", "aquella", "hace", "hasta",
})

_TOKEN_SPLIT = re.compile(r"[^\w]+", re.UNICODE)


def _strip_accents(text: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFD", text)
        if unicodedata.category(ch) != "Mn"
    )


def light_stem(token: str) -> str:
    """Light es/en stem: accent-fold, lowercase, strip ONE suffix from
    the table (longest applicable first) if the stem stays above the
    floor. Deterministic and cheap — deliberately NOT a real stemmer;
    the prefix-tolerance in _terms_match bridges what it misses."""
    tok = _strip_accents(token.lower())
    for suffix in _SUFFIXES:
        if tok.endswith(suffix) and len(tok) - len(suffix) >= MIN_STEM_LEN:
            return tok[: -len(suffix)]
    return tok


def content_terms(query: str) -> List[str]:
    """Mechanical content-term extraction: tokenize, drop stopwords and
    short tokens, light-stem, dedupe (order preserved)."""
    terms = []
    seen = set()
    for raw in _TOKEN_SPLIT.split(query):
        if len(raw) < MIN_TERM_LEN or raw.lower() in _STOPWORDS:
            continue
        stemmed = light_stem(raw)
        if len(stemmed) < MIN_TERM_LEN or stemmed in seen:
            continue
        seen.add(stemmed)
        terms.append(stemmed)
    return terms


def _terms_match(query_stem: str, doc_stem: str) -> bool:
    """Prefix-tolerant lexical match between two light stems: exact or
    one-prefix-of-other, or a shared prefix that is both long enough
    and dominant over the shorter stem (bridges peluquero/peluquería
    where the light stemmer alone cannot)."""
    if query_stem == doc_stem:
        return True
    shorter, longer = sorted((query_stem, doc_stem), key=len)
    if longer.startswith(shorter):
        return True
    lcp = 0
    for a, b in zip(query_stem, doc_stem):
        if a != b:
            break
        lcp += 1
    return (
        lcp >= MIN_PREFIX_LEN
        and lcp >= MIN_PREFIX_RATIO * len(shorter)
    )


def coverage(query_terms: List[str], text: str) -> float:
    """Fraction of the query's content terms lexically present in
    `text` (mechanical, framework-computed). 1.0 = full match. Empty
    query terms → 0.0 (no anchor, no boost anywhere)."""
    if not query_terms:
        return 0.0
    doc_stems = {
        light_stem(raw) for raw in _TOKEN_SPLIT.split(text)
        if len(raw) >= MIN_TERM_LEN
    }
    matched = 0
    for q in query_terms:
        if any(_terms_match(q, d) for d in doc_stems):
            matched += 1
    return matched / len(query_terms)


def idf_coverage(
    query_terms: List[str],
    doc_stem_sets: List[frozenset],
) -> List[float]:
    """IDF-weighted term coverage for every document in the fetched
    window (BM25-style rarity weighting, computed over the window).

    Unweighted coverage treats "the salient rare word" and a ubiquitous
    word the same; the proposal's diagnosis is that the RARE anchor is
    what bi-encoder geometry loses, so its match must outweigh common
    terms shared by every on-topic distractor. Each term's weight is
    its window rarity; each document's score is the weighted fraction
    of query terms it lexically contains, in [0, 1]."""
    n = len(doc_stem_sets)
    if not query_terms or n == 0:
        return [0.0] * n
    weights = []
    for term in query_terms:
        matches = sum(
            1 for stems in doc_stem_sets
            if any(_terms_match(term, d) for d in stems)
        )
        weights.append(math.log(1.0 + (n - matches + 0.5) / (matches + 0.5)))
    total_weight = sum(weights) or 1.0
    scores = []
    for stems in doc_stem_sets:
        matched_weight = sum(
            w for term, w in zip(query_terms, weights)
            if any(_terms_match(term, d) for d in stems)
        )
        scores.append(matched_weight / total_weight)
    return scores


class LexicalBoostStorage(VectorStorageBackend):
    """Wrapper fusing the dense ranking with a deterministic
    IDF-weighted lexical-coverage score on top of any
    VectorStorageBackend. See the module docstring for the rationale
    and the score-space guarantees."""

    def __init__(self, inner: VectorStorageBackend, scale: float = DEFAULT_SCALE):
        self.inner = inner
        self.scale = scale

    # --- boost core --------------------------------------------------

    def _rerank(
        self,
        query: str,
        items: List[Tuple[Dict[str, Any], float, Any]],
        limit: int,
    ) -> List[Tuple[Dict[str, Any], float, Any]]:
        """Reorder (doc, dense_similarity, original) items by dense
        similarity + scale * IDF-weighted coverage. Returns the top
        `limit` items with the ORIGINAL dense similarity and original
        payload (raw distance etc.) untouched — the score-space
        contract is never modified, only the ORDER."""
        terms = content_terms(query)
        if not terms or not items:
            for doc, _, _ in items:
                doc.setdefault("metadata", {})["_lexical_cov"] = 0.0
            return items[:limit]
        stem_sets = []
        for doc, _, _ in items:
            text = doc.get("content") or doc.get("metadata", {}).get(
                "content", ""
            )
            stem_sets.append(frozenset(
                light_stem(raw) for raw in _TOKEN_SPLIT.split(text)
                if len(raw) >= MIN_TERM_LEN
            ))
        covs = idf_coverage(terms, stem_sets)
        decorated = []
        for (doc, similarity, original), cov in zip(items, covs):
            # Transient fusion-signal contract (see module docstring):
            # the coverage rides on the result so score-gating consumers
            # can exempt lexically-anchored candidates.
            doc.setdefault("metadata", {})["_lexical_cov"] = cov
            score = similarity + self.scale * cov
            decorated.append((score, doc, similarity, original))
        # Sort by fused score desc; keeping (similarity, original) in
        # the tuple means ties resolve by dense order (stable input).
        decorated.sort(key=lambda item: -item[0])
        return [
            (doc, similarity, original)
            for _, doc, similarity, original in decorated[:limit]
        ]

    def _similarity(self, distance: float) -> float:
        # Score-space contract (vector_base): the SINGLE conversion
        # point, inherited from the abstract base.
        return VectorStorageBackend.similarity_from_distance(distance)

    def _fetch(self, limit: int) -> int:
        # Over-fetch to give near-miss documents room to climb, but
        # never ask the backend for more than it holds (Chroma warns).
        try:
            total = self.inner.count()
        except Exception:
            total = 0
        if total:
            return min(limit * OVERFETCH_FACTOR, total)
        return limit * OVERFETCH_FACTOR

    # --- boosted reads -----------------------------------------------

    def search(
        self,
        query: str,
        limit: int = 5,
        filter_dict: Optional[Dict[str, Any]] = None,
        start_ts: Optional[float] = None,
        end_ts: Optional[float] = None,
        ts_key: str = "timestamp_ts",
    ) -> List[Dict[str, Any]]:
        results = self.inner.search(
            query,
            limit=self._fetch(limit),
            filter_dict=filter_dict,
            start_ts=start_ts,
            end_ts=end_ts,
            ts_key=ts_key,
        )
        items = [
            # Chroma's search() reports the already-converted dense
            # similarity in the doc (score-space contract).
            (doc, doc.get("similarity", 0.0), None)
            for doc in results
        ]
        return [
            doc for doc, _, _ in self._rerank(query, items, limit)
        ]

    def search_with_scores(
        self,
        query: str,
        limit: int = 5,
        filter_dict: Optional[Dict[str, Any]] = None,
        start_ts: Optional[float] = None,
        end_ts: Optional[float] = None,
        ts_key: str = "timestamp_ts",
    ) -> List[Tuple[Dict[str, Any], float]]:
        pairs = self.inner.search_with_scores(
            query,
            limit=self._fetch(limit),
            filter_dict=filter_dict,
            start_ts=start_ts,
            end_ts=end_ts,
            ts_key=ts_key,
        )
        items = [
            # Score-space contract (vector_base): recover true cosine
            # from the raw distance; return the raw distance untouched.
            (doc, self._similarity(distance), distance)
            for doc, distance in pairs
        ]
        return [
            (doc, original)
            for doc, _, original in self._rerank(query, items, limit)
        ]

    # --- mechanical pass-throughs ------------------------------------

    def add_documents(self, documents: List[Dict[str, Any]]) -> List[str]:
        return self.inner.add_documents(documents)

    def delete(self, ids: List[str]) -> None:
        return self.inner.delete(ids)

    def reset(self) -> None:
        return self.inner.reset()

    def count(self) -> int:
        return self.inner.count()

    def close(self):
        return self.inner.close()

    def __getattr__(self, name: str) -> Any:
        # Delegate anything unknown (e.g. backend-specific attributes)
        # to the wrapped backend.
        return getattr(self.inner, name)
