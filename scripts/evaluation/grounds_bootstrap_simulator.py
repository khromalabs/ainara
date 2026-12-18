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

"""Read-only dry-run simulator for the GREEN wide-ground bootstrap.

Plans the grounds bootstrap (docs/proposals/green-supersession-sweep.md
§5 v3 — label-space snap + residue clustering) against the REAL live
store without touching it: the SQLite database is COPIED to a temp dir
first (default), and the plan is computed from the copy. --apply
re-labels the COPY only (never the live store) so the post-bootstrap
vocabulary can be inspected.

The production bootstrap runs inside GREENMemories at startup
(_bootstrap_grounds); this script exists to validate parameters
(established bar, snap threshold, residue cluster threshold) against
real data BEFORE that, and to report where known-fragmented labels land.

Usage:
    python scripts/evaluation/grounds_bootstrap_simulator.py
    python scripts/evaluation/grounds_bootstrap_simulator.py --apply
    python scripts/evaluation/grounds_bootstrap_simulator.py \
        --snap-min-similarity 0.55 --established-min-count 3
"""

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from collections import Counter

import numpy as np

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
)

from ainara.framework.grounds_bootstrap import (  # noqa: E402
    plan_ground_bootstrap,
)
from ainara.framework.storage.lexical_boost import light_stem  # noqa: E402,F401  (kept for parity with runtime tokenization)

DEFAULT_DB = os.path.expanduser(
    "~/.local/state/ainara/chat_memory.db"
)

# Known fragmented labels from the 2026-12-18 token-migration case
# study (docs/proposals/green-supersession-sweep.md §1) — their fate
# under the plan is the acceptance check.
TOKEN_CLUSTER_LABELS = [
    "Token Migration Strategy",
    "Arbitrum token launch plan",
    "Domain Registration",
    "Token Naming",
    "Hyperliquid listing postponement",
    "Projects",
    "Ainara Project Vision",
    "$AINARA Token",
    "Kleros V2 Deployment",
]


def copy_store(src_path, dst_path):
    """Copy a live SQLite store COMPLETELY, via the backup API.

    shutil.copy2 of the main .db file is NOT safe on WAL-mode stores:
    recent committed writes live in the -wal sidecar and a bare file
    copy yields a stale snapshot. sqlite3's backup reads through the
    connection, so the copy always reflects the committed state.
    """
    import sqlite3 as _sqlite3
    src = _sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    try:
        dst = _sqlite3.connect(dst_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def load_labels(db_path):
    """{label: count} over current memories, read from a store copy."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT topic, COUNT(*) FROM user_memories"
            " WHERE status='current' AND topic IS NOT NULL"
            " AND TRIM(topic) != '' GROUP BY topic"
        ).fetchall()
        return {row[0]: row[1] for row in rows}
    finally:
        conn.close()


def apply_map(db_path, relabel_map):
    """Write the relabel map into the (copied) store; returns affected
    row count. Caller guarantees db_path is NOT the live store."""
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            affected = 0
            for src, dst in relabel_map.items():
                cur = conn.execute(
                    "UPDATE user_memories SET topic = ? WHERE topic = ?",
                    (dst, src),
                )
                affected += cur.rowcount
        return affected
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser(
        description="Dry-run the wide-ground bootstrap plan."
    )
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--apply", action="store_true",
                    help="apply the plan to the COPY (never the live"
                    " store) and print the post-bootstrap vocabulary")
    ap.add_argument("--embedding-model", default=None,
                    help="override the embedding model (default: the"
                    " configured user_profile.vector_storage model)")
    ap.add_argument("--established-min-count", type=int, default=5)
    ap.add_argument("--snap-min-similarity", type=float, default=0.6)
    ap.add_argument("--residue-cluster-min-similarity", type=float,
                    default=0.7)
    ap.add_argument("--sample", type=int, default=30,
                    help="how many relabel entries to print")
    ap.add_argument("--json", default=None,
                    help="write the full plan JSON to this path")
    args = ap.parse_args()

    if not os.path.isfile(args.db):
        raise SystemExit(f"store not found: {args.db}")

    # Embedding model: same source as the runtime topic matcher so the
    # dry run measures what production would measure.
    if args.embedding_model:
        model_name = args.embedding_model
    else:
        from ainara.framework.config import config
        model_name = config.get(
            "user_profile.vector_storage.embedding_model",
            config.get(
                "memory.vector_storage.embedding_model",
                "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
            ),
        )

    from fastembed import TextEmbedding

    # Work on a COMPLETE copy — the live store is never opened for
    # writing, and the backup API captures WAL-committed state.
    tmpdir = tempfile.mkdtemp(prefix="grounds_bootstrap_")
    db_copy = os.path.join(tmpdir, "chat_memory.db")
    copy_store(os.path.expanduser(args.db), db_copy)
    print(f"Store copy: {db_copy}")

    labels = load_labels(db_copy)
    total = sum(labels.values())
    order = sorted(labels, key=lambda label: (-labels[label], label))
    print(
        f"Vocabulary: {len(labels)} distinct labels over {total}"
        " current memories"
    )

    print(f"Embedding {len(order)} labels with {model_name} ...")
    model = TextEmbedding(model_name=model_name)
    vectors = np.array(list(model.embed(order)))

    plan = plan_ground_bootstrap(
        labels,
        vectors,
        order,
        established_min_count=args.established_min_count,
        snap_min_similarity=args.snap_min_similarity,
        residue_cluster_min_similarity=args.residue_cluster_min_similarity,
    )

    if args.json:
        with open(args.json, "w") as fh:
            json.dump(plan, fh, indent=1, ensure_ascii=False)
        print(f"Full plan JSON: {args.json}")

    established = plan["established"]
    print(
        f"\n=== Established wide grounds (>= {args.established_min_count}"
        f" memories): {len(established)} ==="
    )
    for label in established:
        print(f"  {labels[label]:4d}  {label}")

    relabel_map = plan["relabel_map"]
    print(
        f"\n=== Mechanical snaps: {len(relabel_map)} labels ->"
        f" established grounds ==="
    )
    hist = plan["snap_similarity_histogram"]
    for bucket in sorted(hist):
        print(f"  sim {bucket}x: {hist[bucket]} labels")
    targets = Counter(relabel_map.values())
    print("  top snap targets:")
    for label, count in targets.most_common(10):
        print(f"    {count:4d}  -> {label}")
    print(f"  sample of {min(args.sample, len(relabel_map))}:")
    for src in sorted(
        relabel_map, key=lambda label: (-labels[label], label)
    )[: args.sample]:
        print(f"    {labels[src]:3d} mem  '{src}' -> '{relabel_map[src]}'")

    clusters = plan["residue_clusters"]
    cluster_labels = sum(len(c) for c in clusters)
    print(
        f"\n=== Residue: {len(clusters)} clusters ({cluster_labels}"
        f" labels) + {len(plan['residue_singletons'])} singletons ==="
    )
    print("  (clusters need LLM naming; singletons keep their labels)")
    for members in clusters[:10]:
        mem_counts = ", ".join(
            f"'{label}' ({labels[label]})" for label in members[:6]
        )
        more = f" ... +{len(members) - 6}" if len(members) > 6 else ""
        print(f"    [{mem_counts}{more}]")

    projected = len(established) + len(clusters)
    print(
        f"\n=== Projected vocabulary: {len(labels)} ->"
        f" ~{projected} wide grounds (snaps + one ground per residue"
        " cluster; singletons persist) ==="
    )

    print("\n=== Fate of the known token-cluster labels ===")
    resolved = dict(relabel_map)
    for members in clusters:
        canonical = f"<cluster:{members[0]} (needs naming)>"
        for label in members:
            resolved[label] = canonical
    for label in TOKEN_CLUSTER_LABELS:
        if label in resolved:
            print(f"  '{label}' ({labels.get(label, 0)} mem) ->"
                  f" {resolved[label]}")
        elif label in established:
            print(f"  '{label}' ({labels.get(label, 0)} mem) ->"
                  " established (unchanged)")
        elif label in plan["residue_singletons"]:
            print(f"  '{label}' ({labels.get(label, 0)} mem) ->"
                  " residue singleton (unchanged)")
        else:
            print(f"  '{label}' not found in current vocabulary")

    if args.apply:
        affected = apply_map(db_copy, relabel_map)
        post = load_labels(db_copy)
        print(
            f"\n=== Applied {len(relabel_map)} snaps to the COPY:"
            f" {affected} memories re-labeled; vocabulary now"
            f" {len(post)} labels ==="
        )
        print("Top 15 post-bootstrap labels:")
        for label, count in sorted(
            post.items(), key=lambda kv: -kv[1]
        )[:15]:
            print(f"  {count:4d}  {label}")
        dist = Counter(post.values())
        singles = dist.get(1, 0)
        print(
            f"  labels with 1 memory after bootstrap: {singles}"
            f" (was {sum(1 for c in labels.values() if c == 1)})"
        )


if __name__ == "__main__":
    main()
