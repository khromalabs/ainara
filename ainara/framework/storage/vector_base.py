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


from abc import ABC, abstractmethod
from typing import List, Dict, Any, Optional

import numpy as np

# --- Score-space contract ------------------------------------------------
#
# Every vector collection in this framework is written and queried in
# ONE canonical score space, defined here:
#
#   1. Embeddings are L2-UNIT-NORMALIZED on write (add_documents) and
#      the query vector is unit-normalized on read (search*).
#   2. Collections use the squared-L2 distance metric (Chroma default).
#      Between unit vectors, squared L2 = 2 - 2*cos(distance), so
#      similarity_from_distance() recovers the true cosine similarity
#      in [-1, 1] with ONE shared conversion.
#
# Consumers must NEVER convert distances by hand (the historical
# `1 - dist/2` duplicated here and there is how an unnormalized index
# silently invalidated every score in the system for over a year).
# Import and use VectorStorageBackend.similarity_from_distance.
#
# Changing anything in this contract (metric, normalization, embedding
# model) invalidates every existing collection: bump the recipe in
# ainara/framework/vector_recipe.py so the mirror rebuilds, and run
# scripts/test_vector_similarity_space.py.

SCORE_SPACE_VERSION = "l2-unit"


def to_unit_vector(vector) -> list:
    """Project a raw embedding onto the unit sphere (contract step 1).

    Zero vectors are returned unchanged (degenerate input; the
    similarity they produce is meaningless but the write must not
    crash)."""
    arr = np.asarray(vector, dtype=float)
    norm = float(np.linalg.norm(arr))
    if norm == 0.0:
        return arr.tolist()
    return (arr / norm).tolist()


class VectorStorageBackend(ABC):
    """Abstract base class for vector storage backends.

    Fused backends (e.g. the lexical-coverage boost wrapper) may attach
    a transient `_lexical_cov` key to each result's metadata dict —
    read-path only, never persisted, never set by pure-dense backends.
    Consumers gating on scores use it to distinguish a lexically-
    anchored candidate from unrelated noise."""

    @staticmethod
    def similarity_from_distance(distance: float) -> float:
        """Cosine similarity from a raw collection distance (contract
        step 2). The SINGLE conversion point: valid because every
        stored and queried vector is unit-normalized (see the
        score-space contract above this class)."""
        return 1.0 - (float(distance) / 2.0)

    @abstractmethod
    def add_documents(self, documents: List[Dict[str, Any]]) -> List[str]:
        """Add documents to the vector store."""
        pass

    @abstractmethod
    def search(
        self,
        query: str,
        limit: int = 5,
        filter_dict: Optional[Dict[str, Any]] = None,
        start_ts: Optional[float] = None,
        end_ts: Optional[float] = None,
        ts_key: str = "timestamp_ts",
    ) -> List[Dict[str, Any]]:
        """Search for similar documents.

        start_ts/end_ts: optional Unix-epoch bounds (inclusive) on the
        documents' `ts_key` numeric metadata (default "timestamp_ts").
        Results are ranked WITHIN the window (top `limit` among the
        documents that fall inside it), not globally and then filtered.
        """
        pass

    @abstractmethod
    def search_with_scores(
        self,
        query: str,
        limit: int = 5,
        filter_dict: Optional[Dict[str, Any]] = None,
        start_ts: Optional[float] = None,
        end_ts: Optional[float] = None,
        ts_key: str = "timestamp_ts",
    ) -> List[tuple[Dict[str, Any], float]]:
        """Search for similar documents and return their scores."""
        pass

    @abstractmethod
    def delete(self, ids: List[str]) -> None:
        """Delete documents by their IDs."""
        pass

    @abstractmethod
    def reset(self) -> None:
        """Delete all data from the storage."""
        pass

    @abstractmethod
    def count(self) -> int:
        """Returns the total number of documents in the vector store."""
        pass
