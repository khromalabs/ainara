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


import logging
import os
import uuid
from typing import Any, Dict, List, Optional

import numpy as np

os.environ["CUDA_VISIBLE_DEVICES"] = ""

from .vector_base import (
    SCORE_SPACE_VERSION,
    VectorStorageBackend,
    to_unit_vector,
)

from ainara.framework.config import config

try:
    import chromadb
    from fastembed import TextEmbedding

    VECTOR_DB_AVAILABLE = True
except ImportError:
    VECTOR_DB_AVAILABLE = False

logger = logging.getLogger(__name__)


class ChromaVectorStorage(VectorStorageBackend):
    """Direct ChromaDB implementation for semantic search"""

    def __init__(
        self,
        vector_db_path: str = None,
        embedding_model: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        collection_name: str = "persona-default",
        **kwargs,
    ):
        """
        Initialize ChromaDB vector storage

        Args:
            vector_db_path: Path to vector database
            embedding_model: Model to use for embeddings
            collection_name: Name of the collection
        """
        if not VECTOR_DB_AVAILABLE:
            raise ImportError(
                "Vector storage dependencies not installed. Run: pip install"
                " chromadb fastembed"
            )

        self.vector_db_path = vector_db_path
        os.makedirs(vector_db_path, exist_ok=True)

        self.collection_name = collection_name

        # Initialize embeddings
        self.embedding_model = TextEmbedding(
            model_name=embedding_model,
            cache_dir=config.get("cache.directory"),
        )

        # Initialize ChromaDB client and collection
        self.client = chromadb.PersistentClient(
            path=vector_db_path,
            settings=chromadb.Settings(anonymized_telemetry=False),
        )
        self.collection = self.client.get_or_create_collection(
            name=collection_name
        )

        logger.info(
            f"Vector storage initialized at {vector_db_path} with collection"
            f" {collection_name}"
        )

        # Mechanical score-space probe (vector_base contract): detect a
        # collection built under a different contract (unnormalized
        # vectors, different embedding model/pooling) LOUDLY at startup
        # instead of silently invalidating every similarity score. One
        # embed call; runs only when the collection is non-empty.
        self._verify_score_space()

    def _verify_score_space(self) -> bool:
        """Verify the live collection follows the score-space contract:
        stored vectors are unit-normalized AND re-embedding a stored
        text reproduces its direction (catches both a stale unnormalized
        index and embedding-model drift). Logs CRITICAL and returns
        False on violation; never raises."""
        try:
            if self.collection.count() == 0:
                return True
            got = self.collection.get(
                limit=1, include=["documents", "embeddings"]
            )
            stored = np.asarray(got["embeddings"][0], dtype=float)
            norm = float(np.linalg.norm(stored))
            fresh = to_unit_vector(
                next(self.embedding_model.embed([got["documents"][0]]))
            )
            direction = float(
                np.dot(stored, np.asarray(fresh)) / (norm + 1e-12)
            )
            if abs(norm - 1.0) > 0.01:
                logger.critical(
                    "SCORE SPACE VIOLATION in collection %r: stored"
                    " vectors are not unit-normalized (norm=%.3f). Every"
                    " similarity score against this collection is"
                    " invalid — the mirror needs a rebuild (bump the"
                    " vector recipe, family versions in"
                    " vector_recipe.FAMILY_RECIPES)."
                    " score_space=%s",
                    self.collection_name, norm, SCORE_SPACE_VERSION,
                )
                return False
            if direction < 0.95:
                logger.critical(
                    "SCORE SPACE VIOLATION in collection %r: stored"
                    " vector does not reproduce its text under the"
                    " current embedding model (cos=%.3f). The embedding"
                    " model or pooling changed after this index was"
                    " built — bump the vector recipe to force a rebuild."
                    " score_space=%s",
                    self.collection_name, direction, SCORE_SPACE_VERSION,
                )
                return False
            return True
        except Exception:
            # The probe is an enhancement, never a gate: a failure to
            # verify must not break storage (fail to silence is wrong
            # here, but failing the constructor is worse).
            logger.exception(
                "SCORE SPACE probe failed on collection %r; treating as"
                " passed.", self.collection_name,
            )
            return True

    def add_text(self, text: str, metadata: Dict[str, Any]) -> str:
        """Add a single text to vector database"""
        doc = {"page_content": text, "metadata": metadata}
        ids = self.add_documents([doc])
        return ids[0] if ids else None

    def add_documents(self, documents: List[Dict[str, Any]]) -> List[str]:
        """
        Add multiple documents to vector database

        Args:
            documents: List of document dictionaries, each with 'page_content' and 'metadata'

        Returns:
            List of document IDs
        """
        if not documents:
            return []

        texts = [doc["page_content"] for doc in documents]
        metadatas = [doc["metadata"] for doc in documents]
        # ChromaDB requires string IDs
        ids = [meta.get("id", str(uuid.uuid4())) for meta in metadatas]

        # ChromaDB can't handle non-primitive types in metadata, so we stringify complex values
        for meta in metadatas:
            for key, value in meta.items():
                if not isinstance(value, (str, int, float, bool)):
                    meta[key] = str(value)

        embeddings = [
            # Score-space contract (vector_base): write unit vectors.
            to_unit_vector(e)
            for e in self.embedding_model.embed(texts)
        ]

        self.collection.upsert(
            embeddings=embeddings,
            documents=texts,
            metadatas=metadatas,
            ids=ids,
        )

        return ids

    def _date_where_clauses(
        self,
        start_ts: Optional[float],
        end_ts: Optional[float],
        ts_key: str = "timestamp_ts",
    ) -> List[Dict[str, Any]]:
        """Epoch date bounds as Chroma `where` clauses. Range
        operators only work on numeric metadata, so the bounds filter
        on the numeric epoch mirror named by `ts_key` ("timestamp_ts"
        for chat logs, "created_ts" for memories), never on ISO-string
        metadata."""
        clauses = []
        if start_ts is not None:
            clauses.append({ts_key: {"$gte": start_ts}})
        if end_ts is not None:
            clauses.append({ts_key: {"$lte": end_ts}})
        return clauses

    def _combine_where(
        self,
        filter_dict: Optional[Dict[str, Any]],
        start_ts: Optional[float],
        end_ts: Optional[float],
        ts_key: str = "timestamp_ts",
    ) -> Optional[Dict[str, Any]]:
        """Merge caller metadata filters with epoch date bounds."""
        clauses = self._date_where_clauses(start_ts, end_ts, ts_key)
        if not clauses:
            return filter_dict if filter_dict else None
        if filter_dict:
            clauses.insert(0, filter_dict)
        return clauses[0] if len(clauses) == 1 else {"$and": clauses}

    def search(
        self,
        query: str,
        limit: int = 5,
        filter_dict: Optional[Dict[str, Any]] = None,
        start_ts: Optional[float] = None,
        end_ts: Optional[float] = None,
        ts_key: str = "timestamp_ts",
    ) -> List[Dict[str, Any]]:
        """
        Search for similar texts

        Args:
            query: Search query
            limit: Maximum number of results
            filter_dict: Optional metadata filters for ChromaDB's 'where' clause
            start_ts: Optional Unix-epoch lower bound (inclusive) on
                `ts_key` metadata; results ranked within the window
            end_ts: Optional Unix-epoch upper bound (inclusive) on
                `ts_key` metadata

        Returns:
            List of search results
        """
        query_embedding = [
            # Score-space contract (vector_base): query unit vectors.
            to_unit_vector(e)
            for e in self.embedding_model.embed([query])
        ]

        results = self.collection.query(
            query_embeddings=query_embedding,
            n_results=limit,
            where=self._combine_where(
                filter_dict, start_ts, end_ts, ts_key
            ),
        )

        # Convert to standard format
        formatted_results = []
        # The result structure from chromadb is a dict of lists
        if results and results["ids"]:
            for i, doc_id in enumerate(results["ids"][0]):
                metadata = results["metadatas"][0][i]
                formatted_results.append(
                    {
                        "id": doc_id,
                        "timestamp": metadata.get("timestamp", "unknown"),
                        "role": metadata.get("role", "unknown"),
                        "content": results["documents"][0][i],
                        "metadata": metadata,
                        "similarity": self.similarity_from_distance(
                            results["distances"][0][i]
                        ),
                    }
                )
        return formatted_results

    def search_with_scores(
        self,
        query: str,
        limit: int = 5,
        filter_dict: Optional[Dict[str, Any]] = None,
        start_ts: Optional[float] = None,
        end_ts: Optional[float] = None,
        ts_key: str = "timestamp_ts",
    ) -> List[tuple[Dict[str, Any], float]]:
        """
        Search for similar texts and return documents with their distance scores.

        Args:
            query: Search query
            limit: Maximum number of results
            filter_dict: Optional metadata filters for ChromaDB's 'where' clause
            start_ts: Optional Unix-epoch lower bound (inclusive) on
                `ts_key` metadata
            end_ts: Optional Unix-epoch upper bound (inclusive) on
                `ts_key` metadata

        Returns:
            List of tuples, where each tuple contains a result dictionary and its distance score.
        """
        query_embedding = [
            # Score-space contract (vector_base): query unit vectors.
            to_unit_vector(e)
            for e in self.embedding_model.embed([query])
        ]

        results = self.collection.query(
            query_embeddings=query_embedding,
            n_results=limit,
            where=self._combine_where(
                filter_dict, start_ts, end_ts, ts_key
            ),
        )

        # Convert to standard format. `content` is included so
        # consumers (e.g. the lexical-coverage boost in the storage
        # wrapper) can score the document text without a second fetch.
        formatted_results_with_scores = []
        # The result structure from chromadb is a dict of lists
        if results and results["ids"]:
            for i, doc_id in enumerate(results["ids"][0]):
                metadata = results["metadatas"][0][i]
                distance = results["distances"][0][i]
                result_doc = {
                    "metadata": metadata,
                    "content": results["documents"][0][i],
                }
                formatted_results_with_scores.append((result_doc, distance))
        return formatted_results_with_scores

    def delete(self, ids: List[str]) -> None:
        """
        Delete documents by ID

        Args:
            ids: List of IDs to delete
        """
        if not ids:
            return
        self.collection.delete(ids=ids)

    def reset(self) -> None:
        """Delete and recreate the collection."""
        logger.info(f"Resetting Chroma collection: {self.collection_name}")
        self.client.delete_collection(name=self.collection_name)
        self.collection = self.client.get_or_create_collection(
            name=self.collection_name
        )
        logger.info(f"Collection {self.collection_name} has been reset.")

    def count(self) -> int:
        """Returns the total number of documents in the collection."""
        return self.collection.count()

    def close(self):
        """Close vector database"""
        # The PersistentClient in ChromaDB handles persistence automatically.
        # No explicit close or persist method is typically needed.
        pass
