# Ainara AI Companion Framework Project
# Copyright (C) 2025 Rubén Gómez - khromalabs.org
#
# This file is dual-licensed under:
# 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
#    (See the included LICENSE_LGPL3.txt file or look into
#    <https://www.gnu.org/licenses/lgpl-3.0.html for details)
# 2. Commercial license
#    (Contact: rgomez@khromalabs.org for licensing or further information)
#
# You may use, distribute and modify this code under the terms of either license.
# This notice must be preserved in all copies or substantial portions of the code.

"""Mechanical wide-ground bootstrap planning for GREEN memories.

One-time heal of the topic vocabulary's fragmentation (the live store
carried ~1 topic per 2-3 memories, 78% of labels minted exactly once):
labels snap onto ESTABLISHED wide grounds mechanically, and the residue
clusters among itself for LLM naming.

This module is PURE: it takes labels, counts and precomputed label
embeddings and returns a deterministic plan (relabel map + residue
clusters). Store access, LLM naming and write-back live in
``green_memories.GREENMemories._bootstrap_grounds``; the dry-run
simulator (``scripts/evaluation/grounds_bootstrap_simulator.py``)
exercises this module against a copy of the real store.

Design: docs/architecture/green-memories-consolidation.md ("Wide
grounds" — registry starts derived; grounds are wide, inclusive concepts; the snap direction
always points at an established label, so the procedure is
proliferation-proof by construction).
"""

from typing import Dict, List, Tuple

import numpy as np


def normalize_rows(vectors: np.ndarray) -> np.ndarray:
    """Unit-normalize rows (cosine via dot product afterwards)."""
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / (norms + 1e-9)


def cosine_matrix(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Pairwise cosine similarity between rows of a and rows of b."""
    return a @ b.T


def plan_ground_bootstrap(
    label_counts: Dict[str, int],
    vectors: np.ndarray,
    labels_order: List[str],
    established_min_count: int = 5,
    snap_min_similarity: float = 0.6,
    residue_cluster_min_similarity: float = 0.7,
) -> Dict:
    """Plan the wide-ground relabeling for a fragmented topic vocabulary.

    Args:
        label_counts: {topic label: number of current memories}.
        vectors: embedding matrix index-aligned with ``labels_order``.
        labels_order: the distinct topic labels, same order as vectors.
        established_min_count: a label backed by at least this many
            memories is an ESTABLISHED wide ground (snap target).
        snap_min_similarity: a non-established label snaps onto its
            nearest established ground at or above this cosine.
        residue_cluster_min_similarity: union-find threshold among the
            unsnapped labels (candidates for LLM naming).

    Returns:
        {
            "relabel_map": {label: established wide ground} (mechanical
                snaps only),
            "residue_clusters": [[label, ...], ...] (clusters of >= 2
                unsnapped labels, largest first — LLM naming input),
            "residue_singletons": [label, ...] (unsnapped, unclustered —
                keep their labels as-is),
            "established": [label, ...] (largest first),
            "snap_similarity_histogram": {bucket: count} (diagnostic:
                best-established-similarity distribution of snapped
                labels),
        }
    """
    if len(labels_order) != len(vectors):
        raise ValueError(
            "labels_order and vectors must be index-aligned"
            f" ({len(labels_order)} vs {len(vectors)})"
        )
    established = sorted(
        (label for label in labels_order
         if label_counts[label] >= established_min_count),
        key=lambda label: (-label_counts[label], label),
    )
    established_set = set(established)

    result: Dict = {
        "relabel_map": {},
        "residue_clusters": [],
        "residue_singletons": [],
        "established": established,
        "snap_similarity_histogram": {},
    }
    non_established = [
        label for label in labels_order if label not in established_set
    ]
    if not established or not non_established:
        return result

    vectors = normalize_rows(np.asarray(vectors, dtype=np.float32))
    index = {label: i for i, label in enumerate(labels_order)}
    est_idx = [index[label] for label in established]
    est_vecs = vectors[est_idx]

    residue: List[str] = []
    for label in non_established:
        vec = vectors[index[label]]
        sims = cosine_matrix(vec.reshape(1, -1), est_vecs)[0]
        best = int(np.argmax(sims))
        best_sim = float(sims[best])
        if best_sim >= snap_min_similarity:
            target = established[best]
            result["relabel_map"][label] = target
            bucket = f"{best_sim:.1f}"
            result["snap_similarity_histogram"][bucket] = (
                result["snap_similarity_histogram"].get(bucket, 0) + 1
            )
        else:
            residue.append(label)

    # Residue: cluster among themselves (union-find at the cluster
    # threshold). These need LLM naming — they match no established
    # ground, so either they form a new wide ground together or they
    # stay as-is.
    if residue:
        res_vecs = vectors[[index[label] for label in residue]]
        sim = cosine_matrix(res_vecs, res_vecs)
        parent = list(range(len(residue)))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for i in range(len(residue)):
            for j in range(i + 1, len(residue)):
                if sim[i, j] >= residue_cluster_min_similarity:
                    parent[find(i)] = find(j)

        groups: Dict[int, List[str]] = {}
        for i, label in enumerate(residue):
            groups.setdefault(find(i), []).append(label)
        for members in groups.values():
            if len(members) >= 2:
                result["residue_clusters"].append(
                    sorted(
                        members,
                        key=lambda label: (-label_counts[label], label),
                    )
                )
            else:
                result["residue_singletons"].append(members[0])
        result["residue_clusters"].sort(
            key=lambda c: (
                -sum(label_counts[label] for label in c),
                c[0],
            )
        )
        result["residue_singletons"].sort()

    return result


def validate_proposed_ground(
    ground: str,
    banned_words: Tuple[str, ...] = (
        "status",
        "update",
        "pending",
        "progress",
        "notes",
    ),
    max_words: int = 4,
) -> bool:
    """Mechanical guard for an LLM-proposed wide ground label.

    Rejects empty/too-long labels and state-flavored words ("pending
    tasks"-class labels are the pathology this bootstrap heals). The
    WIDE-ness of the proposal is LLM judgment; this only enforces form,
    the same split as the runtime topic contract (extraction LLM judges
    meaning, framework owns label identity).
    """
    if not isinstance(ground, str):
        return False
    ground = ground.strip()
    if not ground or len(ground) > 60:
        return False
    words = ground.split()
    if len(words) > max_words:
        return False
    lowered = ground.lower()
    return not any(w in lowered for w in banned_words)
