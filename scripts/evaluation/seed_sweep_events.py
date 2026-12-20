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

"""Seed the GREEN supersession-sweep queue from existing supersession
memories (design: docs/architecture/green-memories-consolidation.md,
"The supersession sweep").

The sweep's write-time triggers only fire on NEW consolidation
decisions; the store's PRE-EXISTING corrections (e.g. the token-migration
cancellations from the 2026-12-18 case study) never queued events. This
script queues them so the normal sweep prefix cleans the live clusters.

By default this operates on a COPY of the live store (validated by the
--apply flow used for the bootstrap); pass --live to write to the real
store deliberately. The queue is a storage metadata key written through
the framework storage layer; the sweep processor picks the events up on
the next consolidation run.

Usage:
    python scripts/evaluation/seed_sweep_events.py --seed 134dbb6b --seed 9c1b93ab
    python scripts/evaluation/seed_sweep_events.py --seed 134dbb6b --live --reason "migration cancelled"
"""

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
)

from ainara.framework.storage.sqlite import SQLiteStorage  # noqa: E402

DEFAULT_DB = os.path.expanduser(
    "~/.local/state/ainara/chat_memory.db"
)
SWEEP_EVENTS_KEY = "green_sweep.events"


def copy_store(src_path, dst_path):
    """Complete copy of a live WAL-mode SQLite store (see
    grounds_bootstrap_simulator.copy_store — a bare file copy of the
    main .db misses -wal sidecar content and yields a stale
    snapshot)."""
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(dst_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def main():
    ap = argparse.ArgumentParser(
        description="Seed the supersession-sweep queue from existing"
        " correction memories."
    )
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--seed", action="append", required=True,
                    help="seed memory id prefix (the correcting/"
                    "cancellation memory; resolved to exactly one id)")
    ap.add_argument("--reason", default="",
                    help="optional reversal context stored with the"
                    " event (the seed's own text is always shown to"
                    " the judgment LLM)")
    ap.add_argument("--live", action="store_true",
                    help="write to the live store deliberately"
                    " (default: operate on a copy)")
    args = ap.parse_args()

    if args.live:
        db_path = os.path.expanduser(args.db)
        print(f"Target: LIVE store {db_path}")
    else:
        tmpdir = tempfile.mkdtemp(prefix="seed_sweep_")
        db_path = os.path.join(tmpdir, "chat_memory.db")
        copy_store(os.path.expanduser(args.db), db_path)
        print(f"Target: COPY of {args.db} at {db_path}")

    storage = SQLiteStorage(db_path)
    try:
        events = []
        raw = storage.get_metadata(SWEEP_EVENTS_KEY)
        if raw:
            events = json.loads(raw)

        seeds = []
        for prefix in args.seed:
            rows = storage.conn.execute(
                "SELECT id, topic, memory FROM user_memories"
                " WHERE id LIKE ?",
                (prefix + "%",),
            ).fetchall()
            matches = [r for r in rows if r[0].startswith(prefix)]
            if len(matches) != 1:
                raise SystemExit(
                    f"seed '{prefix}': {len(matches)} matches (need"
                    " exactly 1)"
                )
            seeds.append(matches[0])

        already = {e.get("seed_id") for e in events}
        added = 0
        for seed_id, topic, text in seeds:
            if seed_id in already:
                print(f"  {seed_id[:8]} ({topic!r}): already queued")
                continue
            events.append(
                {
                    "id": os.urandom(16).hex(),
                    "seed_id": seed_id,
                    "reason": args.reason[:500],
                    "attempts": 0,
                    "first_seen_at": datetime.now(
                        timezone.utc
                    ).isoformat(),
                    "processed_candidate_ids": [],
                }
            )
            added += 1
            print(
                f"  queued {seed_id[:8]} ({topic!r}):"
                f" {text[:60]}..."
            )

        if added:
            storage.set_metadata(
                SWEEP_EVENTS_KEY, json.dumps(events, ensure_ascii=False)
            )
            print(f"Queue now holds {len(events)} event(s); wrote {added}.")
        else:
            print("Nothing to add.")
        if not args.live:
            print(
                "Copy-only run: inspect the result, then re-run with"
                " --live."
            )
    finally:
        storage.close() if hasattr(storage, "close") else None


if __name__ == "__main__":
    main()
