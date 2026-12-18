#!/usr/bin/env python3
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

"""Offline unit checks for the pure grounds-bootstrap planner
(ainara/framework/grounds_bootstrap.py). Synthetic vectors only —
no store, no models, no personal data.

Run: python scripts/evaluation/tests/test_grounds_bootstrap.py
"""

import os
import sys

import numpy as np

sys.path.insert(
    0,
    os.path.abspath(
        os.path.join(
            os.path.dirname(__file__), "..", "..", ".."
        )
    ),
)

from ainara.framework.grounds_bootstrap import (  # noqa: E402
    plan_ground_bootstrap,
    validate_proposed_ground,
)


def test_snap_to_established():
    """Labels near an established ground snap onto it; far labels
    stay in the residue. All vectors live in a shared 3-dim space:
    axis 0 = Employment, axis 1 = Family, axis 2 = unrelated."""
    vecs = {
        "Employment": np.array([1.0, 0.0, 0.0]),
        "Employment status": np.array([1.0, 0.0, 0.0]),
        "Family": np.array([0.0, 1.0, 0.0]),
        "Family matters": np.array([0.0, 1.0, 0.0]),
        # Near-duplicate of the Employment concept.
        "Job related": np.array([0.95, 0.0, 0.31]),
        # Far from both established grounds.
        "Underwater basket weaving": np.array([0.3, 0.3, 0.905]),
    }

    order = list(vecs.keys())
    counts = {
        "Employment": 10,
        "Employment status": 1,
        "Family": 8,
        "Family matters": 1,
        "Job related": 2,
        "Underwater basket weaving": 1,
    }
    plan = plan_ground_bootstrap(
        counts,
        np.array([vecs[label] for label in order]),
        order,
        established_min_count=5,
        snap_min_similarity=0.6,
        residue_cluster_min_similarity=0.7,
    )
    assert plan["relabel_map"].get("Employment status") == "Employment"
    assert plan["relabel_map"].get("Job related") == "Employment"
    assert plan["relabel_map"].get("Family matters") == "Family"
    assert "Underwater basket weaving" in plan["residue_singletons"]
    assert plan["established"] == ["Employment", "Family"]
    print("test_snap_to_established: OK")


def test_residue_clustering():
    """Unsnapped labels that are similar to each other form residue
    clusters for LLM naming; dissimilar ones stay singletons. Shared
    4-dim space: axis 0 = Employment, axes 1-3 = unrelated concepts."""
    vecs = {
        "Employment": np.array([1.0, 0.0, 0.0, 0.0]),
    }
    # Three token-migration-class fragment labels, mutually similar,
    # all far from the Employment axis.
    base = np.array([0.1, 0.9, 0.1, 0.0])
    for name, delta in [
        ("Token Migration Strategy", np.zeros(4)),
        ("Arbitrum token launch plan", np.array([0.0, 0.05, -0.05, 0.0])),
        ("Token Naming", np.array([0.0, 0.0, 0.1, 0.0])),
    ]:
        v = base + delta
        vecs[name] = v / np.linalg.norm(v)
    # A dissimilar stray.
    stray = np.array([0.2, 0.0, 0.0, 1.0])
    vecs["Underwater basket weaving"] = stray / np.linalg.norm(stray)

    order = list(vecs.keys())
    counts = {
        "Employment": 10,
        "Token Migration Strategy": 2,
        "Arbitrum token launch plan": 1,
        "Token Naming": 1,
        "Underwater basket weaving": 1,
    }
    plan = plan_ground_bootstrap(
        counts,
        np.array([vecs[label] for label in order]),
        order,
        established_min_count=5,
        snap_min_similarity=0.6,
        residue_cluster_min_similarity=0.7,
    )
    assert plan["relabel_map"] == {}  # nothing near Employment
    clusters = plan["residue_clusters"]
    assert len(clusters) == 1, clusters
    members = set(clusters[0])
    assert members == {
        "Token Migration Strategy",
        "Arbitrum token launch plan",
        "Token Naming",
    }, members
    assert plan["residue_singletons"] == ["Underwater basket weaving"]
    print("test_residue_clustering: OK")


def test_validation_guard():
    """Mechanical form guard for proposed ground labels."""
    assert validate_proposed_ground("User environment")
    assert validate_proposed_ground("Ainara Project")
    assert not validate_proposed_ground("")
    assert not validate_proposed_ground(None)
    assert not validate_proposed_ground("Pending tasks")  # state word
    assert not validate_proposed_ground("Update on things")
    assert not validate_proposed_ground(
        "A very long label with far too many words to be a wide ground"
    )
    print("test_validation_guard: OK")


def test_trivial_inputs():
    """Empty vocabulary and all-established stores produce empty plans."""
    plan = plan_ground_bootstrap({}, np.zeros((0, 3)), [])
    assert plan["relabel_map"] == {}
    assert plan["residue_clusters"] == []
    plan = plan_ground_bootstrap(
        {"Only": 6}, np.array([[1.0, 0.0, 0.0]]), ["Only"]
    )
    assert plan["relabel_map"] == {}
    assert plan["established"] == ["Only"]
    # Below the establishment bar with no established targets at all:
    plan = plan_ground_bootstrap(
        {"Only": 3}, np.array([[1.0, 0.0, 0.0]]), ["Only"]
    )
    assert plan["relabel_map"] == {}
    assert plan["residue_clusters"] == []
    assert plan["established"] == []
    print("test_trivial_inputs: OK")


if __name__ == "__main__":
    test_snap_to_established()
    test_residue_clustering()
    test_validation_guard()
    test_trivial_inputs()
    print("All grounds-bootstrap checks passed.")
