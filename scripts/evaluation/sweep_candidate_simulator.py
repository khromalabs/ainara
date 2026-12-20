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

"""Read-only simulator for the GREEN supersession sweep, Phase 1.

Validates mechanical full-store candidate generation (the sweep's
original Phase-1 design; the shipped sweep traverses memory grounds —
docs/architecture/green-memories-consolidation.md) against the
REAL live store, without touching it:

- SQLite (chat_memory.db) is opened with ``mode=ro``.
- The Chroma directory is COPIED to a temp dir before opening (default;
  ``--no-copy`` reads in place), so the live store is never mutated.

Per seed (a supersession/cancellation memory) the simulator:

1. Computes full-store cosine similarity against every stored embedding
   (one matmul; embeddings are unit-normalized, see the score-space
   contract in framework/storage/vector_base.py).
2. Extracts the seed's content terms (lexical_boost machinery), measures
   each term's corpus document frequency, and keeps the RARE ones as
   literal anchors (df fraction <= --anchor-max-df).
3. Builds the candidate union: {cosine >= T} ∪ {rare-anchor match} ∪
   {same topic}, for each similarity threshold T.
4. Ranks the union three ways (dense sim / anchor-IDF / blend) and, when
   a golden classification file is given, reports how many known-stale
   memories land inside the shortlist cap under each ranking — the
   "nothing escapes consideration" guarantee, measured.

Output: human-readable tables on stdout + a full JSON report under
notes/ (gitignored).

The production Phase 1 will re-implement this logic inside the
framework; this script exists to validate parameters (threshold,
anchor rarity cap, ranking key) against real data BEFORE that.

Usage:
    python scripts/evaluation/sweep_candidate_simulator.py
    python scripts/evaluation/sweep_candidate_simulator.py \
        --seed 134dbb6b --seed 9c1b93ab \
        --golden <ainara-private-datasets>/sweep_simulator/golden.json
"""

import argparse
import math
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone

import numpy as np

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
)

# Reuses the shared lexical machinery from the lexical-boost storage
# wrapper (same normalization both sides). _TOKEN_SPLIT is imported
# deliberately (not duplicated) so the two never drift apart.
from ainara.framework.storage.lexical_boost import (  # noqa: E402
    _TOKEN_SPLIT,
    _terms_match,
    content_terms,
    light_stem,
)

DEFAULT_DB = os.path.expanduser(
    "~/.local/state/ainara/chat_memory.db"
)
DEFAULT_CHROMA = os.path.expanduser("~/.local/state/ainara/vector_db")
DEFAULT_COLLECTION = "user_profile_memories"
# The golden classification is derived from the owner's live store
# (personal information) and lives in the PRIVATE
# ainara-private-datasets repo, never in this one.
PRIVATE_DATASETS_ENV = "AINARA_PRIVATE_DATASETS_DIR"


def default_golden_path():
    """Golden classification JSON path, or None if unavailable.

    Search order: AINARA_PRIVATE_DATASETS_DIR env override, the sibling
    private-datasets checkout (../ainara-private-datasets relative to
    this repo), then the legacy in-repo path (for local untracked
    copies kept by third parties).
    """
    candidates = []
    env_dir = os.environ.get(PRIVATE_DATASETS_ENV)
    if env_dir:
        candidates.append(
            os.path.join(env_dir, "sweep_simulator", "golden.json")
        )
    here = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.dirname(os.path.dirname(here))
    candidates.append(
        os.path.join(
            os.path.dirname(repo_root),
            "ainara-private-datasets",
            "sweep_simulator",
            "golden.json",
        )
    )
    candidates.append(os.path.join(here, "sweep_simulator_golden.json"))
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


# Known cancellation/supersession memories from the 2026-12-18 live-store
# case studies.
DEFAULT_SEEDS = ["134dbb6b", "9c1b93ab"]

THRESHOLDS = [0.35, 0.45, 0.55]
SHORTLIST_CAP = 25
BLEND_W_SIM = 0.5


def resolve_ids(prefixes, memories):
    """Resolve id prefixes to full ids (exactly one match each)."""
    out = []
    for prefix in prefixes:
        matches = [mid for mid in memories if mid.startswith(prefix)]
        if len(matches) != 1:
            raise SystemExit(
                f"golden id '{prefix}': {len(matches)} matches"
                " (need exactly 1)"
            )
        out.append(matches[0])
    return out


def load_sqlite(db_path):
    """Load all memories read-only. Returns {id: row-dict}."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT id, memory_type, topic, memory, relevance, status,"
            " last_updated FROM user_memories"
        ).fetchall()
    finally:
        con.close()
    return {r["id"]: dict(r) for r in rows}


def load_embeddings(chroma_dir, collection_name, copy=True):
    """Return {id: np.array(384)} of stored embeddings, read-only via a
    temp copy of the Chroma dir unless --no-copy."""
    target = chroma_dir
    tmp = None
    if copy:
        tmp = tempfile.mkdtemp(prefix="sweep_sim_chroma_")
        target = os.path.join(tmp, "vector_db")
        shutil.copytree(chroma_dir, target)
    try:
        import chromadb

        client = chromadb.PersistentClient(path=target)
        col = client.get_collection(collection_name)
        got = col.get(include=["embeddings"])
        ids = got["ids"]
        embs = np.asarray(got["embeddings"], dtype=np.float32)
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
    norms = np.linalg.norm(embs, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return dict(zip(ids, embs / norms))


def doc_stem_set(text):
    return frozenset(
        light_stem(tok)
        for tok in _TOKEN_SPLIT.split(text)
        if len(tok) >= 3
    )


def term_doc_frequencies(terms, stem_sets):
    """Corpus document frequency for each seed term (prefix-tolerant
    matching, same machinery as retrieval-side coverage)."""
    dfs = []
    for term in terms:
        dfs.append(
            sum(1 for stems in stem_sets if any(_terms_match(term, d)
                                                for d in stems))
        )
    return dfs


def resolve_seed(prefix, memories):
    matches = [mid for mid in memories if mid.startswith(prefix)]
    if len(matches) != 1:
        raise SystemExit(
            f"seed '{prefix}': {len(matches)} matches in store"
            " (need exactly 1)"
        )
    return matches[0]


def analyze_seed(seed_id, seed_row, memories, stem_sets, matrix,
                 id_list, golden, args):
    """Run the Phase-1 candidate generation for one seed. Returns a
    report dict (also pretty-printed by the caller)."""
    n = len(id_list)
    seed_vec = matrix[id_list.index(seed_id)]
    sims = matrix @ seed_vec  # unit vectors: dot = cosine

    seed_text = seed_row["memory"]
    terms = content_terms(seed_text)
    dfs = term_doc_frequencies(terms, stem_sets)
    df_frac = [d / n for d in dfs]
    anchors = [
        t for t, f in zip(terms, df_frac)
        if f <= args.anchor_max_df
    ]
    anchor_set = set(anchors)

    # BM25-style IDF weight per seed term (same formula as
    # lexical_boost.idf_coverage) — used for weighted overlap ranking.
    idf_w = {
        t: math.log(1.0 + (n - d + 0.5) / (d + 0.5))
        for t, d in zip(terms, dfs)
    }

    # Per-doc signals
    anchor_hits = []      # rare-anchor literal match, per doc
    anchor_counts = []    # how many DISTINCT anchors each doc matches
    anchor_idf_sums = []  # IDF-weighted overlap
    for stems in stem_sets:
        matched = [a for a in anchor_set
                   if any(_terms_match(a, d) for d in stems)]
        anchor_hits.append(bool(matched))
        anchor_counts.append(len(matched))
        anchor_idf_sums.append(sum(idf_w[a] for a in matched))
    topic_hit = [
        memories[mid]["topic"] == seed_row["topic"] for mid in id_list
    ]

    max_idf_sum = max(anchor_idf_sums) or 1.0
    sim_norm = np.clip(sims, 0.0, 1.0)

    # --- candidate unions ---------------------------------------------
    # Membership: sim >= T  OR  >= min-anchors rare-anchor matches  OR
    # same topic. Union size is also reported at min-anchors = 2 to show
    # what a stricter literal policy would buy.
    results = {}
    for thresh in args.thresholds:
        for min_a in sorted({args.min_anchors, 2}):
            cand = set()
            for i in range(n):
                if id_list[i] == seed_id:
                    continue
                if (sims[i] >= thresh or anchor_counts[i] >= min_a
                        or topic_hit[i]):
                    cand.add(i)
            results[(thresh, min_a)] = cand
    main_key = (max(args.thresholds), args.min_anchors)
    union = results[main_key]

    # --- rankings over the union ---------------------------------------
    rank_keys = {
        "sim": lambda i: float(sim_norm[i]),
        "anchor_count": lambda i: float(anchor_counts[i]),
        "anchor_idf_sum": lambda i: float(anchor_idf_sums[i]),
        "blend": lambda i: (
            BLEND_W_SIM * float(sim_norm[i])
            + (1 - BLEND_W_SIM) * float(anchor_idf_sums[i])
            / max_idf_sum
        ),
    }

    golden_stale = set(golden.get("stale", [])) if golden else set()
    golden_unaff = set(golden.get("unaffected", [])) if golden else set()
    ranking_report = {}
    for key, keyfn in rank_keys.items():
        order = sorted(union, key=lambda i: -keyfn(i))
        for cap in sorted({args.cap, 50}):
            top = [id_list[i] for i in order[:cap]]
            caught = golden_stale & set(top)
            ranking_report[f"{key}@{cap}"] = {
                "caught": sorted(caught),
                "recall": (
                    len(caught) / len(golden_stale)
                    if golden_stale else None
                ),
                "missed": sorted(golden_stale - set(top)),
            }

    # --- optional second hop -------------------------------------------
    # One bounded mechanical expansion: adopt the rare content terms of
    # the top pass-1 candidates (by blend) as additional anchors and
    # re-scan. Deterministic, no LLM. hop2_top = 0 disables.
    hop2_info = None
    if args.hop2_top > 0 and golden:
        pass1_order = sorted(
            union, key=lambda i: -rank_keys["blend"](i)
        )
        sources = pass1_order[: args.hop2_top]
        expanded_terms = list(terms)
        for i in sources:
            for t in content_terms(memories[id_list[i]]["memory"]):
                if t not in expanded_terms:
                    expanded_terms.append(t)
        expanded_dfs = term_doc_frequencies(expanded_terms, stem_sets)
        hop_df_cap = (
            args.hop2_max_df
            if args.hop2_max_df is not None else args.anchor_max_df
        )
        new_anchors = [
            t for t, f in zip(expanded_terms,
                              [d / n for d in expanded_dfs])
            if f <= hop_df_cap and t not in anchor_set
        ]
        expanded_anchor_set = anchor_set | set(new_anchors)
        expanded_idf_w = {
            t: math.log(1.0 + (n - d + 0.5) / (d + 0.5))
            for t, d in zip(expanded_terms, expanded_dfs)
        }
        hop_anchor_hits, hop_anchor_counts, hop_anchor_idf_sums = (
            [], [], []
        )
        for stems in stem_sets:
            matched = [a for a in expanded_anchor_set
                       if any(_terms_match(a, d) for d in stems)]
            hop_anchor_hits.append(bool(matched))
            hop_anchor_counts.append(len(matched))
            hop_anchor_idf_sums.append(
                sum(expanded_idf_w[a] for a in matched)
            )
        hop_union = {
            i for i in range(n)
            if id_list[i] != seed_id
            and (sims[i] >= max(args.thresholds)
                 or hop_anchor_counts[i] >= args.min_anchors
                 or topic_hit[i])
        }
        hop_max_idf = max(hop_anchor_idf_sums) or 1.0
        hop_keys = {
            "hop2_sim": lambda i: float(sim_norm[i]),
            "hop2_anchor_count": lambda i: float(
                hop_anchor_counts[i]
            ),
            "hop2_blend": lambda i: (
                BLEND_W_SIM * float(sim_norm[i])
                + (1 - BLEND_W_SIM)
                * float(hop_anchor_idf_sums[i]) / hop_max_idf
            ),
        }
        hop2_info = {
            "new_anchors": sorted(new_anchors),
            "union_size": len(hop_union),
        }
        for key, keyfn in hop_keys.items():
            order = sorted(hop_union, key=lambda i: -keyfn(i))
            for cap in sorted({args.cap, 50}):
                top = [id_list[i] for i in order[:cap]]
                caught = golden_stale & set(top)
                ranking_report[f"{key}@{cap}"] = {
                    "caught": sorted(caught),
                    "recall": (
                        len(caught) / len(golden_stale)
                        if golden_stale else None
                    ),
                    "missed": sorted(golden_stale - set(top)),
                }
        # Uncapped hop-2 union coverage
        hop_union_ids = {id_list[i] for i in hop_union}
        hop2_info["uncovered_stale"] = sorted(
            golden_stale - hop_union_ids
        )

    # --- golden-id diagnostics (membership + signals, per id) ----------
    golden_diag = []
    if golden:
        sim_order = np.argsort(-sims)
        sim_rank = {
            id_list[i]: r + 1 for r, i in enumerate(sim_order)
        }
        for mid in sorted(golden_stale | golden_unaff):
            i = id_list.index(mid)
            golden_diag.append({
                "id": mid[:8],
                "role": (
                    "stale" if mid in golden_stale else "unaffected"
                ),
                "status": memories[mid]["status"],
                "relevance": memories[mid]["relevance"],
                "sim": round(float(sims[i]), 3),
                "sim_rank_global": sim_rank[mid],
                "anchor_count": anchor_counts[i],
                "anchor_idf_sum": round(
                    float(anchor_idf_sums[i]), 2
                ),
                "topic_hit": topic_hit[i],
                "in_union": i in union,
            })

    # --- per-candidate detail for the default ranking ------------------
    default_key = rank_keys["blend"]
    order = sorted(union, key=lambda i: -default_key(i))
    candidates = []
    for rank, i in enumerate(order, 1):
        mid = id_list[i]
        row = memories[mid]
        signals = []
        if sims[i] >= max(args.thresholds):
            signals.append(
                f"sim>={max(args.thresholds)}:{sims[i]:.2f}"
            )
        if anchor_counts[i]:
            signals.append(f"a{anchor_counts[i]}")
        if topic_hit[i]:
            signals.append("topic")
        candidates.append({
            "rank": rank,
            "id": mid,
            "status": row["status"],
            "relevance": row["relevance"],
            "topic": row["topic"],
            "sim": round(float(sims[i]), 3),
            "anchor_count": anchor_counts[i],
            "anchor_idf_sum": round(float(anchor_idf_sums[i]), 2),
            "signals": signals,
            "snippet": row["memory"][:100],
            "golden": (
                " [GOLDEN-stale]" if mid in golden_stale
                else " [GOLDEN-unaffected]" if mid in golden_unaff
                else ""
            ).strip(),
        })

    return {
        "seed_id": seed_id,
        "seed_topic": seed_row["topic"],
        "seed_snippet": seed_text[:100],
        "seed_status": seed_row["status"],
        "seed_relevance": seed_row["relevance"],
        "terms": [
            {"term": t, "df": d, "df_frac": round(f, 4),
             "anchor": t in anchor_set}
            for t, d, f in zip(terms, dfs, df_frac)
        ],
        "sim_stats": {
            "median": round(float(np.median(sims)), 3),
            "p90": round(float(np.percentile(sims, 90)), 3),
            "max_excl_seed": round(
                float(np.max(np.delete(sims, id_list.index(seed_id)))), 3
            ),
        },
        "union_size": len(union),
        "union_by_config": {
            f"T={t},minA={m}": len(c)
            for (t, m), c in sorted(results.items())
        },
        "rankings": ranking_report,
        "hop2": hop2_info,
        "golden_diagnostics": golden_diag,
        "candidates": candidates,
    }


def print_seed_report(rep, top_n):
    print(f"\n=== seed {rep['seed_id'][:8]}"
          f"  (topic: {rep['seed_topic']}, status: {rep['seed_status']},"
          f" relevance: {rep['seed_relevance']:.2f}) ===")
    print(f"  seed text: {rep['seed_snippet']}...")
    print(f"  sim stats over store: {rep['sim_stats']}")
    print("  seed terms (df over store):")
    for t in rep["terms"]:
        flag = "ANCHOR" if t["anchor"] else "skip"
        print(f"    {t['term']:<16} df={t['df']:>4}"
              f" ({t['df_frac']:.1%})  {flag}")
    print(f"  union size: {rep['union_size']}"
          f"  by config: {rep['union_by_config']}")
    for key, r in rep["rankings"].items():
        if "@" not in key:
            continue
        recall = (
            f"{r['recall']:.0%}" if r["recall"] is not None else "n/a"
        )
        print(f"  ranking {key}: recall {recall}"
              f"  missed: {[m[:8] for m in r['missed']] or 'none'}")
    if rep.get("hop2"):
        h = rep["hop2"]
        print(f"  hop2: +{len(h['new_anchors'])} anchors"
              f" {h['new_anchors'][:12]}..."
              f" union={h['union_size']}"
              f" uncovered_stale="
              f"{[m[:8] for m in h['uncovered_stale']] or 'none'}")
    if rep["golden_diagnostics"]:
        print("  golden diagnostics:")
        for g in rep["golden_diagnostics"]:
            if "error" in g:
                print(f"    {g['id']}: {g['error']}")
                continue
            print(f"    {g['id']} {g['role']:<10} {g['status']:<7}"
                  f" rel={g['relevance']:>5.2f}"
                  f" sim={g['sim']:.2f}"
                  f" simrank={g['sim_rank_global']:>4}"
                  f" a={g['anchor_count']}"
                  f" aidf={g['anchor_idf_sum']:.2f}"
                  f" topic={int(g['topic_hit'])}"
                  f" in_union={int(g['in_union'])}")
    print(f"  candidates (top {top_n} of {len(rep['candidates'])},"
          " blend ranking):")
    for c in rep["candidates"][:top_n]:
        print(f"    #{c['rank']:>2} {c['id'][:8]} {c['status']:<7}"
              f" rel={c['relevance']:>5.2f} sim={c['sim']:.2f}"
              f" a={c['anchor_count']}"
              f" aidf={c['anchor_idf_sum']:.2f}"
              f" [{'+'.join(c['signals']) or '-'}]"
              f"{c['golden']}")
        print(f"        {c['topic']} | {c['snippet']}...")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--chroma", default=DEFAULT_CHROMA)
    ap.add_argument("--collection", default=DEFAULT_COLLECTION)
    ap.add_argument("--no-copy", action="store_true",
                    help="open the live chroma dir in place (default:"
                         " copy to temp)")
    ap.add_argument("--seed", action="append", default=None,
                    help="seed memory id prefix (repeatable)")
    ap.add_argument("--golden", default=default_golden_path(),
                    help="golden classification JSON (empty string ="
                         " none)")
    ap.add_argument("--anchor-max-df", type=float, default=0.05,
                    help="max corpus df fraction for a term to count"
                         " as a rare literal anchor (default 0.05)")
    ap.add_argument("--min-anchors", type=int, default=1,
                    help="rare-anchor matches needed for union"
                         " membership via the anchor signal"
                         " (default 1)")
    ap.add_argument("--hop2-top", type=int, default=0,
                    help="second-hop expansion: adopt rare terms of"
                         " the top N pass-1 candidates as anchors and"
                         " re-scan (0 = disabled; try 10)")
    ap.add_argument("--hop2-max-df", type=float, default=None,
                    help="stricter df cap for hop-2 adopted anchors"
                         " (default: same as --anchor-max-df)")
    ap.add_argument("--thresholds", type=str,
                    default=",".join(str(t) for t in THRESHOLDS))
    ap.add_argument("--cap", type=int, default=SHORTLIST_CAP)
    ap.add_argument("--top", type=int, default=30,
                    help="candidates to print per seed")
    args = ap.parse_args()

    args.thresholds = [float(t) for t in args.thresholds.split(",")]
    seeds = args.seed if args.seed else DEFAULT_SEEDS

    print(f"loading memories from {args.db} (read-only)...")
    memories = load_sqlite(args.db)
    current_n = sum(
        1 for m in memories.values() if m["status"] == "current"
    )
    print(f"  {len(memories)} memories ({current_n} current)")

    golden = None
    if args.golden and os.path.exists(args.golden):
        with open(args.golden) as f:
            raw = json.load(f)
        # Resolve prefixes to full ids once, up front.
        golden = {
            "stale": resolve_ids(raw.get("stale", []), memories),
            "unaffected": resolve_ids(
                raw.get("unaffected", []), memories
            ),
        }
        print(f"golden: {args.golden}"
              f" (stale={len(golden.get('stale', []))},"
              f" unaffected={len(golden.get('unaffected', []))})")
    elif args.golden:
        print(f"golden: {args.golden} not found (recall metrics"
              " disabled)")
    else:
        print("golden: none (recall metrics disabled)")

    mode = "in-place" if args.no_copy else "temp copy"
    print(f"loading embeddings from {args.chroma}"
          f" ('{args.collection}', {mode})...")
    embs = load_embeddings(args.chroma, args.collection,
                           copy=not args.no_copy)
    print(f"  {len(embs)} vectors")

    missing = [mid for mid in memories if mid not in embs]
    orphan = [vid for vid in embs if vid not in memories]
    if missing:
        print(f"  WARNING: {len(missing)} memories have no vector"
              f" (first: {missing[:3]})")
    if orphan:
        print(f"  WARNING: {len(orphan)} vectors have no memory row")

    id_list = [mid for mid in memories if mid in embs]
    matrix = np.stack([embs[mid] for mid in id_list])
    stem_sets = [doc_stem_set(memories[mid]["memory"]) for mid in
                 id_list]

    reports = []
    for prefix in seeds:
        seed_id = resolve_seed(prefix, memories)
        rep = analyze_seed(seed_id, memories[seed_id], memories,
                           stem_sets, matrix, id_list, golden, args)
        print_seed_report(rep, args.top)
        reports.append(rep)

    # Aggregate golden recall across seeds (production sweeps one event
    # per seed, but cluster coverage is the union over seed events):
    # per ranking key, take the top-cap of EACH seed's union, merge, and
    # report how much of the golden-stale cluster is covered.
    if golden:
        stale = set(golden["stale"])
        print(f"\n=== aggregate (cluster-level, cap {args.cap}"
              " per seed) ===")
        keys = sorted({k.split("@")[0] for rep in reports
                       for k in rep["rankings"]})
        for key in keys:
            caught = set()
            for rep in reports:
                r = rep["rankings"].get(f"{key}@{args.cap}")
                if r:
                    caught |= set(r["caught"])
            print(f"  {key}: {len(caught)}/{len(stale)} golden-stale"
                  f" caught ({len(caught) / len(stale):.0%})"
                  f"  missed: "
                  f"{[m[:8] for m in sorted(stale - caught)] or 'none'}")
        # Union of ALL union members across seeds (no cap): the
        # theoretical coverage of the mechanical candidate guarantee.
        union_all = set()
        for rep in reports:
            for c in rep["candidates"]:
                union_all.add(c["id"])
        print(f"  uncapped union over seeds: {len(union_all)} docs;"
              f" golden-stale present:"
              f" {len(stale & union_all)}/{len(stale)}")
        for mid in sorted(stale - union_all):
            print(f"    UNREACHABLE: {mid[:8]}"
                  f" ({memories[mid]['topic']})")

    os.makedirs("notes", exist_ok=True)
    out = os.path.join(
        "notes",
        "sweep_sim_report_"
        + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        + ".json",
    )
    with open(out, "w") as f:
        json.dump({"args": vars(args), "seeds": reports}, f, indent=2,
                  default=str)
    print(f"\nfull report: {out}")


if __name__ == "__main__":
    main()
