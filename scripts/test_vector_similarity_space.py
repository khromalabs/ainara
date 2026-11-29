#!/usr/bin/env python
"""Guard tests for the vector score-space contract.

The 2026-11 incident: collections held unnormalized embeddings while
the retrieval code converted squared-L2 distances to cosine with
`1 - dist/2` (only valid for unit vectors). The semantic injection
floor then pruned 100% of candidates on EVERY retrieval for days
("pruned 60/60" x 259 in the logs) and Deep Recall could never return
a memory. These tests pin the contract so the failure class is loud
and mechanical instead of silent:

1. similarity_from_distance recovers true cosine on unit vectors.
2. ChromaVectorStorage writes unit vectors and scores sane similarities.
3. The startup probe (_verify_score_space) detects a contract-violating
   collection.
4. The recipe marker records the score-space epoch.
5. The injection-floor circuit breaker trips on sustained 100% prunes
   and restores on any healthy retrieval.

Run: python scripts/test_vector_similarity_space.py
"""

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from ainara.framework.storage.vector_base import (  # noqa: E402
    SCORE_SPACE_VERSION,
    VectorStorageBackend,
    to_unit_vector,
)


def _unit(v):
    v = np.asarray(v, dtype=float)
    return v / np.linalg.norm(v)


class TestSimilarityConversion(unittest.TestCase):
    def test_identical_vectors(self):
        self.assertAlmostEqual(
            VectorStorageBackend.similarity_from_distance(0.0), 1.0
        )

    def test_orthogonal_vectors(self):
        # ||a-b||^2 = 2 for orthogonal unit vectors -> similarity 0
        self.assertAlmostEqual(
            VectorStorageBackend.similarity_from_distance(2.0), 0.0
        )

    def test_opposite_vectors(self):
        self.assertAlmostEqual(
            VectorStorageBackend.similarity_from_distance(4.0), -1.0
        )

    def test_roundtrip_recovers_cosine(self):
        rng = np.random.default_rng(7)
        for _ in range(20):
            a = _unit(rng.normal(size=384))
            b = _unit(rng.normal(size=384))
            dist = float(np.sum((a - b) ** 2))
            self.assertAlmostEqual(
                VectorStorageBackend.similarity_from_distance(dist),
                float(np.dot(a, b)),
                places=10,
            )

    def test_to_unit_vector(self):
        v = to_unit_vector([3.0, 0.0, 4.0])
        self.assertAlmostEqual(np.linalg.norm(v), 1.0)
        self.assertAlmostEqual(v[0], 0.6)
        self.assertEqual(to_unit_vector([0.0, 0.0]), [0.0, 0.0])


try:
    from ainara.framework.storage.chroma import ChromaVectorStorage

    CHROMA_AVAILABLE = True
except ImportError:
    CHROMA_AVAILABLE = False


@unittest.skipUnless(CHROMA_AVAILABLE, "chromadb/fastembed not installed")
class TestChromaScoreSpace(unittest.TestCase):
    """End-to-end contract check on a throwaway collection."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.storage = ChromaVectorStorage(
            vector_db_path=os.path.join(cls._tmp.name, "vector_db"),
            collection_name="score-space-test",
        )
        cls.storage.add_documents(
            [
                {
                    "page_content": "The plan is to migrate the token"
                    " from Solana to Arbitrum.",
                    "metadata": {"id": "t1", "topic": "migration"},
                },
                {
                    "page_content": "Bananas are a good source of"
                    " potassium for breakfast.",
                    "metadata": {"id": "t2", "topic": "food"},
                },
                {
                    "page_content": "The migration plan includes a"
                    " snapshot and a 1:1 airdrop to holders.",
                    "metadata": {"id": "t3", "topic": "migration"},
                },
            ]
        )

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_stored_vectors_are_unit(self):
        got = self.storage.collection.get(include=["embeddings"])
        norms = [
            float(np.linalg.norm(np.asarray(e)))
            for e in got["embeddings"]
        ]
        for norm in norms:
            self.assertAlmostEqual(norm, 1.0, places=5)

    def test_identical_text_scores_near_one(self):
        hits = self.storage.search(
            "The plan is to migrate the token from Solana to Arbitrum.",
            limit=1,
        )
        self.assertEqual(hits[0]["metadata"]["id"], "t1")
        self.assertGreater(hits[0]["similarity"], 0.99)

    def test_related_text_beats_unrelated(self):
        hits = self.storage.search(
            "cual es el plan para migrar el token a Arbitrum", limit=3
        )
        ids = [h["metadata"]["id"] for h in hits]
        self.assertIn("t3", ids[:2])
        self.assertLess(
            hits[0]["similarity"], 1.0
        )  # never a fake perfect score
        for h in hits:
            self.assertLessEqual(h["similarity"], 1.0 + 1e-9)
            self.assertGreaterEqual(h["similarity"], -1.0 - 1e-9)

    def test_startup_probe_passes_on_contracted_collection(self):
        self.assertTrue(self.storage._verify_score_space())

    def test_startup_probe_detects_unnormalized_collection(self):
        # Simulate the pre-fix index: unnormalized stored vectors.
        col = self.storage.collection
        got = col.get(include=["embeddings"])
        raw = [np.asarray(e) * 3.7 for e in got["embeddings"]]
        col.update(
            ids=got["ids"],
            embeddings=[e.tolist() for e in raw],
        )
        try:
            self.assertFalse(self.storage._verify_score_space())
        finally:
            col.update(
                ids=got["ids"],
                embeddings=[
                    to_unit_vector(e) for e in got["embeddings"]
                ],
            )


class TestRecipeMarkerScoreSpace(unittest.TestCase):
    def test_marker_records_score_space_epoch(self):
        from ainara.framework import vector_recipe

        with tempfile.TemporaryDirectory() as tmp:
            # No marker at all -> stale.
            self.assertFalse(
                vector_recipe.is_current(tmp, "chat", "model-x")
            )
            self.assertIn(
                "recipe version",
                vector_recipe.stale_reason(tmp, "chat", "model-x"),
            )
            # Mark current -> current, with the score space recorded.
            vector_recipe.mark_current(tmp, "chat", "model-x")
            self.assertTrue(
                vector_recipe.is_current(tmp, "chat", "model-x")
            )
            marker = vector_recipe.read_marker(tmp)
            self.assertEqual(marker["score_space"], SCORE_SPACE_VERSION)
            # A score-space change must invalidate the marker.
            with patch.object(
                vector_recipe, "SCORE_SPACE_VERSION", "future-space"
            ):
                self.assertFalse(
                    vector_recipe.is_current(tmp, "chat", "model-x")
                )
                self.assertIn(
                    "score space",
                    vector_recipe.stale_reason(tmp, "chat", "model-x"),
                )


class TestSemanticFloorBreaker(unittest.TestCase):
    def _breaker(self):
        from ainara.framework.green_memories import _SemanticFloorBreaker

        return _SemanticFloorBreaker(streak_limit=5)

    def test_active_by_default(self):
        self.assertTrue(self._breaker().active)

    def test_zero_total_is_ignored(self):
        b = self._breaker()
        for _ in range(10):
            self.assertIsNone(b.record(0, 0))
        self.assertTrue(b.active)

    def test_partial_prune_resets_streak(self):
        b = self._breaker()
        for _ in range(4):
            self.assertIsNone(b.record(60, 60))
        b.record(59, 60)  # kept one: healthy
        self.assertIsNone(b.record(60, 60))
        self.assertIsNone(b.record(60, 60))
        self.assertIsNone(b.record(60, 60))
        self.assertIsNone(b.record(60, 60))
        self.assertTrue(b.active)  # never reached the limit

    def test_trips_after_sustained_full_prune(self):
        b = self._breaker()
        results = [b.record(60, 60) for _ in range(5)]
        self.assertIsNone(results[0])
        self.assertEqual(results[-1], "fail_open")
        self.assertFalse(b.active)

    def test_restores_on_healthy_retrieval(self):
        b = self._breaker()
        for _ in range(5):
            b.record(60, 60)
        self.assertEqual(b.record(10, 60), "restored")
        self.assertTrue(b.active)


if __name__ == "__main__":
    unittest.main()
