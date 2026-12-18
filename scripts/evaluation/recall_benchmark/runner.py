#!/usr/bin/env python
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

"""Recall benchmark: dense retrieval vs lexical-coverage boost.

Golden-set harness for the recall-retrieval-lexical-gap proposal
(docs/proposals/recall-retrieval-lexical-gap.md). Each case builds a
self-contained temp Chroma collection from its golden documents, then
runs every query through two arms:

  baseline     — the raw ChromaVectorStorage (dense only)
  lexical_boost — LexicalBoostStorage wrapper (dense + IDF-weighted
                  lexical-coverage score, blended via --scale)

Metrics per arm: hit@1/3/5, MRR, mean query latency (ms). The runner
exits non-zero if any query that baseline HIT ranks WORSE with the
boost unless --no-strict (the "no regression" success criterion); a
baseline MISS improved by the boost is the feature under test.

Run inside the project venv:

    python scripts/evaluation/recall_benchmark/runner.py
    python scripts/evaluation/recall_benchmark/runner.py --scale 0.5
    python scripts/evaluation/recall_benchmark/runner.py --selftest
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ainara.framework.storage.chroma import ChromaVectorStorage  # noqa: E402
from ainara.framework.storage.lexical_boost import (  # noqa: E402
    DEFAULT_SCALE,
    LexicalBoostStorage,
    _terms_match,
    content_terms,
    coverage,
    idf_coverage,
    light_stem,
)

# The golden dataset contains personal information (live-session case
# studies) and lives in the PRIVATE ainara-private-datasets repo, never
# in this one.
PRIVATE_DATASETS_ENV = "AINARA_PRIVATE_DATASETS_DIR"
LEGACY_DATASET_PATH = Path(__file__).parent / "datasets" / "golden.jsonl"


def resolve_dataset_path() -> Path:
    """Locate the golden dataset JSONL.

    Search order: AINARA_PRIVATE_DATASETS_DIR env override, the sibling
    private-datasets checkout (../ainara-private-datasets relative to
    this repo), then the legacy in-repo path (for local untracked
    copies kept by third parties).
    """
    candidates = []
    env_dir = os.environ.get(PRIVATE_DATASETS_ENV)
    if env_dir:
        candidates.append(
            Path(env_dir) / "recall_benchmark" / "golden.jsonl"
        )
    repo_root = Path(__file__).resolve().parents[3]
    candidates.append(
        repo_root.parent
        / "ainara-private-datasets"
        / "recall_benchmark"
        / "golden.jsonl"
    )
    candidates.append(LEGACY_DATASET_PATH)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise SystemExit(
        "golden dataset not found: it holds personal data and lives in"
        " the private ainara-private-datasets repo (expected as a"
        f" sibling of this checkout). Set {PRIVATE_DATASETS_ENV} or"
        " pass --dataset."
    )


EVAL_KS = (1, 3, 5)


def load_dataset(path: Path) -> List[Dict[str, Any]]:
    cases = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                cases.append(json.loads(line))
    return cases


def run_selftest() -> int:
    """Offline (no model) checks on the mechanical term machinery."""
    failures = []

    def check(name, cond):
        if not cond:
            failures.append(name)
        print(f"  [{'ok' if cond else 'FAIL'}] {name}")

    print("light_stem:")
    check("corriendo -> corr", light_stem("corriendo") == "corr")
    check("correr -> corr", light_stem("correr") == "corr")
    check("peluquerias -> peluquer", light_stem("peluquerías") == "peluquer")

    print("content_terms:")
    terms = content_terms("peluquero joven agentes IA contenido viral")
    check("no stopwords", "para" not in terms and "de" not in terms)
    check("keeps peluquero stem", any(t.startswith("peluque") for t in terms))

    print("prefix tolerance:")
    check(
        "peluquero bridges peluqueria",
        _terms_match(light_stem("peluquero"), light_stem("peluquería")),
    )
    check(
        "agencia does NOT match agentes (false cognate)",
        not _terms_match(light_stem("agentes"), light_stem("agencia")),
    )

    print("coverage (prefix bridge):")
    q = content_terms("peluquero joven agentes IA contenido viral")
    cov = coverage(q, "charla en la peluquería con el chico que me cortó el pelo")
    check("peluqueria bridges peluquero (cov>0)", cov > 0.0)
    check("full match = 1.0", coverage(q, "peluquero joven agentes ia contenido viral") == 1.0)
    check("zero match = 0.0", coverage(q, "receta de lasaña de verduras") == 0.0)

    print("idf_coverage (rare-term weighting):")
    full = frozenset(q)
    partial = frozenset(content_terms("contenido viral agentes"))
    none = frozenset(content_terms("receta lasaña verduras"))
    scores = idf_coverage(q, [full, partial, none])
    check("full-match doc = 1.0", abs(scores[0] - 1.0) < 1e-9)
    check("zero-match doc = 0.0", scores[2] == 0.0)
    check("partial doc in between", 0.0 < scores[1] < 1.0)

    if failures:
        print(f"\nselftest FAILED: {failures}")
        return 1
    print("\nselftest passed.")
    return 0


def rank_of_first_expected(results: List[Dict], expect: List[str]) -> int:
    """1-based rank of the first expected id; 0 = not in results."""
    for i, doc in enumerate(results, start=1):
        if doc.get("id") in expect:
            return i
    return 0


def evaluate_case(case, backend, arms, repeat):
    case_rows = []
    # Case-prefixed ids: cases share the collection and several use
    # generic ids ("target"), which would upsert-collide across cases.
    prefix = case["id"] + ":"
    corpus = [
        {
            "page_content": doc["text"],
            "metadata": {"id": prefix + doc["id"]},
        }
        for doc in case["documents"]
    ]
    backend.add_documents(corpus)

    # Warm the shared embedding model once (same inner backend for all
    # arms, so model load cost is not attributed to any arm).
    backend.embedding_model.embed(["warmup"])

    for q in case["queries"]:
        expect = [prefix + e for e in q["expect"]]
        for arm_name, arm in arms.items():
            # Warmup the arm itself, then time `repeat` runs.
            arm.search(q["query"], limit=5)
            best_rank, total_ms = 0, 0.0
            for _ in range(repeat):
                t0 = time.perf_counter()
                results = arm.search(q["query"], limit=max(EVAL_KS))
                total_ms += (time.perf_counter() - t0) * 1000.0
                best_rank = rank_of_first_expected(results, expect)
            case_rows.append({
                "case": case["id"],
                "query": q["query"],
                "note": q.get("note", ""),
                "arm": arm_name,
                "rank": best_rank,
                "latency_ms": total_ms / repeat,
            })
    return case_rows


def summarize(rows):
    summary = {}
    for arm in sorted({r["arm"] for r in rows}):
        arm_rows = [r for r in rows if r["arm"] == arm]
        n = len(arm_rows)
        summary[arm] = {
            **{
                f"hit@{k}": sum(
                    1 for r in arm_rows if 0 < r["rank"] <= k
                ) / n
                for k in EVAL_KS
            },
            "mrr": sum(
                (1.0 / r["rank"]) if r["rank"] else 0.0 for r in arm_rows
            ) / n,
            "mean_latency_ms": sum(r["latency_ms"] for r in arm_rows) / n,
        }
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset", type=Path, default=None,
        help="Golden-set JSONL (default: resolved from the private"
             " ainara-private-datasets repo; set"
             f" {PRIVATE_DATASETS_ENV} to override its location)",
    )
    parser.add_argument(
        "--scale", type=float, default=DEFAULT_SCALE,
        help=f"Coverage blend weight (default: {DEFAULT_SCALE})",
    )
    parser.add_argument(
        "--repeat", type=int, default=3,
        help="Timed runs per query for latency (default: 3)",
    )
    parser.add_argument(
        "--selftest", action="store_true",
        help="Run the offline (no-model) machinery checks and exit",
    )
    parser.add_argument(
        "--no-strict", action="store_true",
        help="Do not exit non-zero on boosted-vs-baseline regressions",
    )
    args = parser.parse_args()

    if args.selftest:
        return run_selftest()

    cases = load_dataset(args.dataset or resolve_dataset_path())
    tmpdir = tempfile.mkdtemp(prefix="recall_bench_")
    regressions = []
    try:
        backend = ChromaVectorStorage(
            vector_db_path=str(tmpdir),
            collection_name="recall_benchmark",
        )
        arms = {
            "baseline": backend,
            f"lexical_boost(scale={args.scale})": LexicalBoostStorage(
                backend, scale=args.scale
            ),
        }

        rows = []
        for case in cases:
            print(f"case {case['id']}: {case['description']}")
            rows.extend(evaluate_case(case, backend, arms, args.repeat))

        print("\nper-query results (rank of first expected id, 0=miss):")
        for r in rows:
            hit = "HIT " if r["rank"] else "MISS"
            print(
                f"  {r['case']:<18} {r['arm']:<28} {hit} "
                f"rank={r['rank']} {r['latency_ms']:7.1f}ms  "
                f"{r['query'][:48]}"
            )

        print("\nsummary:")
        for arm, s in summarize(rows).items():
            print(f"  {arm:<28} " + "  ".join(
                f"{k}={v:.2f}" if k != "mean_latency_ms"
                else f"{k}={v:.1f}"
                for k, v in s.items()
            ))

        # Regression gate: a query that baseline HIT must never rank
        # WORSE with the boost. A baseline MISS (0) improved by the
        # boost is the feature under test, not a regression.
        by_query = {}
        for r in rows:
            by_query.setdefault((r["case"], r["query"]), {})[
                "baseline" if r["arm"] == "baseline" else "boost"
            ] = r["rank"]
        for (case_id, query), ranks in by_query.items():
            base, boost = ranks.get("baseline", 0), ranks.get("boost", 0)
            if base > 0 and boost > base:
                regressions.append((case_id, query, base, boost))
        if regressions:
            print("\nREGRESSIONS (boosted rank worse than baseline):")
            for case_id, query, base, boost in regressions:
                print(f"  {case_id}: rank {base} -> {boost}  {query}")
            if not args.no_strict:
                return 1
        else:
            print("\nno regressions vs baseline.")
        return 0
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
