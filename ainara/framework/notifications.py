# Ainara AI Companion Framework Project
# Copyright (C) 2025 Rubén Gómez - khromalabs.org
#
# This file is dual-licensed under:
# 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
#    (See the included LICENSE_LGPL3.txt file or look into
#    <https://www.gnu.org/licenses/lgpl-3.0.html for details.)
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

"""Background notification pipeline.

Mechanical chain: Orakle scheduler pushes skill results → process_payload
validates, rate-caps and stores events (deduplicated) → a real-time wake
(``on_events_stored``) triggers consolidation in the chat layer's single
worker → ``consolidate_events`` groups pending events per source and
summarizes each group into one user-facing notification → the chat layer
injects it into the next conversation turn.

Resilience properties (all mechanical, all config-keyed):

- **Provider fallback**: summarize calls run through the shared
  ``run_with_provider_fallback`` chain (``llm.memories_processors``
  first, main provider last) — automated tasks have no user hot-swapping
  a dead provider from the UI, so their alternatives are declared.
- **Scoped deadline**: the consolidation call overrides the interactive
  first-token deadline (600s exists because a user watches chat; here
  nobody watches) so a stuck connection cannot pin the single
  consolidation worker.
- **Rate cap**: a buggy skill flooding distinct events is capped per
  source per minute at storage; one synthetic marker per episode tells
  the user the source is misbehaving.
- **Backoff as pacing**: a failing source defers its events (never
  discards — data death is on the freshness axis, not the failure axis).
- **Age expiry**: events older than ``notifications.events.max_age_hours``
  die mechanically; news that is no longer news is noise.
- **Mechanical facts**: receipt events (reserved ``facts`` field) are
  self-delivering — composed mechanically, stored immediately, never
  touching the summarize LLM. Their relevance is structural (they
  declare artifacts), so the relevance bar never sees them; a mixed
  batch composes both surfaces independently, and the model evaluating
  prose events gains no uncertainty from receipts. Mechanical
  artifacts (a forensic report path) cannot be swallowed, truncated or
  paraphrased — the assistant words the receipt live at the turn, the
  framework owns the artifacts.
"""

import hashlib
import json
import logging
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from ainara.framework.config import config
from ainara.framework.llm.provider_fallback import (
    ALL_PROVIDERS_FAILED,
    run_with_provider_fallback,
)
from ainara.framework.storage.sqlite import SQLiteStorage
from ainara.framework.template_manager import TemplateManager

logger = logging.getLogger(__name__)

# Backoff pacing (consecutive-failure driven, per source): base delay,
# doubling per additional failure, capped. Pacing only — never data death.
BACKOFF_BASE_SECONDS = 60.0
BACKOFF_MAX_SECONDS = 600.0

# One flood marker per source per hour at most: the first tripping event
# of an episode lets a synthetic marker through so the user learns the
# source is misbehaving; the rest of the window is silently capped.
RATE_MARKER_COOLDOWN_SECONDS = 3600.0


class NotificationManager:
    def __init__(self, llm_backend, storage: SQLiteStorage):
        self.llm = llm_backend
        self.storage = storage
        self.template_manager = TemplateManager()

        # Real-time wake seam: the chat layer wires this to its guarded
        # consolidation task, so a freshly stored event consolidates
        # immediately instead of waiting for the next conversation turn.
        self.on_events_stored: Optional[Callable[[], None]] = None

        self._rate_lock = threading.Lock()
        self._rate_windows: Dict[str, List[float]] = {}
        self._rate_marker_sent: Dict[str, float] = {}
        self._rate_cap = int(
            config.get("notifications.max_events_per_source_per_minute", 20)
        )

        self._backoff_lock = threading.Lock()
        self._source_failures: Dict[str, int] = {}
        self._source_backoff_until: Dict[str, float] = {}

    def _get_content_hash(self, content: Any) -> str:
        """Generate a unique hash for the content."""
        raw = str(content).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _is_payload_empty(self, data: Any) -> bool:
        """Heuristic to detect empty or irrelevant skill outputs."""
        if not data:
            return True

        if isinstance(data, dict):
            # 1. Check for specific "empty" patterns in common keys
            for key in ["output", "result", "results", "content"]:
                if key in data:
                    val = data[key]
                    # Check if value is empty string, empty list, or None
                    if val is None or val == "" or val == []:
                        return True

            # 2. "Success-only" responses (e.g. {"success": true}) with no other data
            # If 'success' is the only key, or if keys are only 'success' and 'status'
            keys = set(data.keys())
            if keys == {"success"} or keys == {"success", "status"}:
                return True

        return False

    # ------------------------------------------------------------------
    # Flood control (per source, rolling one-minute window)
    # ------------------------------------------------------------------
    def _rate_allows(self, source: str) -> bool:
        """True while ``source`` is under its per-minute storage cap."""
        now = time.monotonic()
        with self._rate_lock:
            window = [
                t for t in self._rate_windows.get(source, [])
                if now - t < 60.0
            ]
            if len(window) >= self._rate_cap:
                self._rate_windows[source] = window
                return False
            window.append(now)
            self._rate_windows[source] = window
            return True

    def _rate_marker_due(self, source: str) -> bool:
        """True once per episode: the first tripping event lets one
        synthetic marker through so the misbehavior surfaces once."""
        now = time.monotonic()
        with self._rate_lock:
            last = self._rate_marker_sent.get(source, 0.0)
            if now - last >= RATE_MARKER_COOLDOWN_SECONDS:
                self._rate_marker_sent[source] = now
                return True
            return False

    def process_payload(self, payload: dict):
        """
        Entry point for Orakle scheduler.
        1. Validates payload (discards empty ones).
        2. Stores raw event in DB (Deduplication + per-source rate cap).
        3. Real-time wake of consolidation (on_events_stored hook).
        """
        source = payload.get("source", "unknown")
        result = payload.get("result")

        # Step 1: Pre-Validation
        if self._is_payload_empty(result):
            return

        # Step 2: Storage & Deduplication
        try:
            # Atomize / Normalize
            if isinstance(result, str):
                try:
                    decoded = json.loads(result)
                    if isinstance(decoded, (list, dict)):
                        result = decoded
                except (json.JSONDecodeError, TypeError):
                    pass

            events = []
            if isinstance(result, list):
                events = result
            elif isinstance(result, dict):
                events = [result]
            else:
                # For unstructured text, we store it as one event for now
                events = [{"content": str(result)}]

            new_events_count = 0
            for event in events:
                external_id = (
                    event.get("id")
                    or event.get("uid")
                    or event.get("message_id")
                )
                content_hash = None

                if not external_id:
                    content_hash = self._get_content_hash(event)

                # --- Debug Logging Start ---
                logger.info(
                    f"Notification Debug - Source: {source} | "
                    f"ExtID: {external_id} | Hash: {content_hash}"
                )
                if not external_id:
                    # Log the exact content being hashed to detect changing timestamps/metadata
                    str_event = str(event)
                    logger.info(f"Notification Debug - Content hashed first 100 characters: {str_event[:100]}")
                    logger.info(f"Notification Debug - Content hashed last 100 characters: {str_event[-100:]}")
                # --- Debug Logging End ---

                # Check DB
                if self.storage.is_event_processed(
                    source, external_id, content_hash
                ):
                    continue

                # Flood control: distinct garbage from a buggy skill must
                # not accumulate or keep waking the consolidator.
                if not self._rate_allows(source):
                    if self._rate_marker_due(source):
                        marker_id = f"rate_cap:{source}:{int(time.time())}"
                        marker = {
                            "id": marker_id,
                            "content": (
                                f"Source '{source}' exceeded its notification"
                                f" rate limit ({self._rate_cap} events/min);"
                                " further events dropped."
                            ),
                        }
                        self.storage.add_event(
                            source, marker, marker_id, None
                        )
                        new_events_count += 1
                        logger.warning(
                            f"NotificationManager: source '{source}' hit its"
                            f" rate cap; flood marker stored"
                        )
                    continue

                self.storage.add_event(
                    source, event, external_id, content_hash
                )
                new_events_count += 1

            if new_events_count > 0:
                logger.info(
                    f"NotificationManager: Stored {new_events_count} new"
                    f" events from {source}"
                )
                # Step 3: Real-time wake — push end-to-end. The chat
                # layer's guarded consolidator runs now (idle time the
                # user is not waiting on); without this the stored event
                # would sleep until the next conversation turn.
                if self.on_events_stored:
                    try:
                        self.on_events_stored()
                    except Exception as e:
                        logger.error(
                            f"on_events_stored wake failed: {e}"
                        )

        except Exception as e:
            logger.error(f"Error processing payload: {e}")

    # ------------------------------------------------------------------
    # Consolidation
    # ------------------------------------------------------------------
    def consolidate_events(self):
        """
        Background task (single worker, chat layer executor):
        1. Fetch unprocessed events from DB, expiring stale ones.
        2. Per source (skipping sources in failure backoff): summarize.
        3. Mark processed ONLY what was handled or expired — deferred
           and failed sources keep their events for the next pass.
        """
        try:
            raw_events = self.storage.get_unprocessed_events()
            if not raw_events:
                return

            max_age_hours = float(
                config.get("notifications.events.max_age_hours", 24)
            )
            now = datetime.now()
            rows_by_source: Dict[str, List[Dict[str, Any]]] = {}
            handled_ids: List[str] = []
            expired = 0
            for row in raw_events:
                # Age expiry: data death is on the freshness axis, never
                # the failure axis. A recovered provider delivers the
                # still-fresh backlog; stale news is noise, not news.
                ts = self._parse_event_timestamp(row.get("timestamp"))
                if ts is not None and (
                    (now - ts).total_seconds() > max_age_hours * 3600
                ):
                    handled_ids.append(row["id"])
                    expired += 1
                    continue
                rows_by_source.setdefault(row["source"], []).append(row)
            if expired:
                logger.info(
                    f"NotificationManager: expired {expired} stale events"
                    f" (age > {max_age_hours:g}h)"
                )

            for source, rows in rows_by_source.items():
                if self._in_backoff(source):
                    logger.info(
                        f"NotificationManager: source '{source}' in failure"
                        f" backoff — deferring {len(rows)} events"
                    )
                    continue
                pairs = []  # (row, event): row-level handled tracking
                for row in rows:
                    if not row["data"]:
                        continue
                    try:
                        pairs.append((row, json.loads(row["data"])))
                    except Exception as e:
                        logger.error(f"Error processing JSON data back: {e}")
                if not pairs:
                    # Unparseable payloads are dead data — prune them.
                    handled_ids.extend(r["id"] for r in rows)
                    continue
                handled_pairs = self._generate_notification(source, pairs)
                handled_ids.extend(r["id"] for r, _ in handled_pairs)
                if len(handled_pairs) == len(pairs):
                    self._reset_backoff(source)
                else:
                    # Unhandled pairs here are ALWAYS provider failures:
                    # deliberate pruning is marked handled above, so what
                    # survives is deferred prose (receipts, if any, were
                    # already delivered and pruned). Pace the retry.
                    self._register_failure(source)

            if handled_ids:
                self.storage.mark_events_processed(handled_ids)

        except Exception as e:
            logger.error(f"Error in consolidation task: {e}")

    @staticmethod
    def _parse_event_timestamp(value: Any) -> Optional[datetime]:
        if not value or not isinstance(value, str):
            return None
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None

    # ------------------------------------------------------------------
    # Failure pacing (per source). Pacing only: a failing source defers
    # its events; nothing is discarded because its provider had a bad
    # patch (with a single shared provider that patch is transient by
    # definition).
    # ------------------------------------------------------------------
    def _in_backoff(self, source: str) -> bool:
        with self._backoff_lock:
            return time.monotonic() < self._source_backoff_until.get(
                source, 0.0
            )

    def _register_failure(self, source: str) -> None:
        with self._backoff_lock:
            failures = self._source_failures.get(source, 0) + 1
            self._source_failures[source] = failures
            delay = min(
                BACKOFF_BASE_SECONDS * (2 ** (failures - 1)),
                BACKOFF_MAX_SECONDS,
            )
            self._source_backoff_until[source] = time.monotonic() + delay
            logger.warning(
                f"NotificationManager: source '{source}' consolidation"
                f" failed ({failures} consecutive); backing off"
                f" {delay:.0f}s"
            )

    def _reset_backoff(self, source: str) -> None:
        with self._backoff_lock:
            self._source_failures.pop(source, None)
            self._source_backoff_until.pop(source, None)

    def _extract_facts(self, new_events: List[Dict]) -> List[str]:
        """Mechanical fact lines from the reserved ``facts`` event field.

        Receipt events are composed entirely by the framework — their
        facts never pass through the summarize LLM, so a mechanical
        artifact (a forensic report path) cannot be dropped or mangled.
        Reserved field: skills must not use ``facts`` for
        conversational data.
        """
        lines: List[str] = []
        seen = set()
        for ev in new_events:
            if not isinstance(ev, dict):
                continue
            facts = ev.get("facts")
            if not isinstance(facts, (list, tuple)):
                continue
            for fact in facts:
                if not isinstance(fact, str):
                    continue
                fact = fact.strip()
                if fact and fact not in seen:
                    seen.add(fact)
                    lines.append(fact)
        return lines

    def _generate_notification(
        self, source: str, pairs: List[Any]
    ) -> List[Any]:
        """Compose notifications for one source batch.

        The batch splits per event: **receipt events** (reserved
        ``facts`` field) are self-delivering — composed mechanically,
        stored immediately, never touch the LLM; their relevance is
        structural (they declare artifacts), so the relevance bar never
        sees them. **Prose events** go through the summarize call and
        its bar. A mixed batch composes both surfaces independently —
        receipts ride even when the model prunes the prose part, and
        no uncertainty is added to the model's evaluation (it only
        ever sees prose events).

        Returns the handled (row, event) pairs: receipt pairs always;
        prose pairs only when their path succeeded (or was
        deliberately pruned as IRRELEVANT). Unhandled prose pairs
        survive for the next pass — the caller paces retries with
        backoff, so receipts are never re-delivered as duplicates.
        """
        handled: List[Any] = []

        def _is_receipt(pair):
            _, ev = pair
            return isinstance(ev, dict) and bool(ev.get("facts"))

        receipt_pairs = [p for p in pairs if _is_receipt(p)]
        prose_pairs = [p for p in pairs if not _is_receipt(p)]

        # Receipts: mechanical, immediate, LLM-free.
        if receipt_pairs:
            fact_lines = self._extract_facts(
                [ev for _, ev in receipt_pairs]
            )
            content = "\n".join(f"  - {line}" for line in fact_lines)
            logger.info(
                f"NotificationManager: receipt notification for {source}"
            )
            self.storage.add_notification(source, content)
            handled.extend(receipt_pairs)

        # Prose: model-worded summary, relevance bar applies.
        if prose_pairs:
            prose_events = [ev for _, ev in prose_pairs]
            try:
                # If we have too many events, just send a summary count
                # to save tokens
                if len(prose_events) > 10:
                    summary = f"{len(prose_events)} new items received."
                else:
                    prompt = self.template_manager.render(
                        "framework.notifications.summarize",
                        {
                            "source": source,
                            "events": json.dumps(prose_events, indent=2),
                        },
                    )
                    summary = self._summarize_llm(prompt)
                    if summary is None:
                        # Every provider in the chain failed; defer the
                        # prose part (receipts already delivered).
                        return handled

                if not summary or "IRRELEVANT" in summary.upper():
                    # Deliberately irrelevant prose: handled, prune it.
                    handled.extend(prose_pairs)
                    return handled

                logger.info(
                    f"NotificationManager: Generated notification for"
                    f" {source}"
                )
                self.storage.add_notification(source, summary.strip())
                handled.extend(prose_pairs)
            except Exception as e:
                logger.error(f"Error generating notification summary: {e}")

        return handled

    def _summarize_llm(self, prompt: str):
        """One summarize call over the auxiliary provider chain.

        ``run_with_provider_fallback`` tries the configured auxiliary
        providers first (``llm.memories_processors`` — the same declared
        alternatives GREEN memories, Deep Recall and the digest compiler
        use) and the main provider last; failures blacklist per call.
        Returns None when every provider failed (caller defers).

        The call overrides the interactive first-token deadline: the
        600s default exists because a user watches chat and can cancel;
        consolidation has no watcher, so a stuck connection must not pin
        the single consolidation worker anywhere near that long.
        """
        deadline = float(
            config.get("notifications.consolidation.timeout_seconds", 60)
        )

        def task(llm):
            provider = getattr(llm, "provider", None)
            if isinstance(provider, dict) and provider:
                scoped = dict(provider)
                scoped["first_chunk_deadline"] = deadline
                return llm.chat(
                    chat_history=[{"role": "user", "content": prompt}],
                    stream=False,
                    provider=scoped,
                )
            return llm.chat(
                chat_history=[{"role": "user", "content": prompt}],
                stream=False,
            )

        result, provider_used = run_with_provider_fallback(task, self.llm)
        if result is ALL_PROVIDERS_FAILED:
            return None
        logger.debug(
            f"NotificationManager: summarize via provider"
            f" {provider_used or 'main'}"
        )
        return result

    def get_and_clear_notifications(self, do_clear: bool = True) -> List[dict]:
        """
        Retrieve pending notifications from DB.
        Args:
            do_clear: If True, marks them as injected so they don't show up again.
        """
        items = self.storage.get_pending_notifications()

        if items and do_clear:
            ids = [item["id"] for item in items]
            self.storage.mark_notifications_injected(ids)

        # Format for the ChatManager
        return [
            {
                "source": item["source"],
                "summary": item["content"],
                "timestamp": item["timestamp"],
            }
            for item in items
        ]

    def pending_notifications(self) -> int:
        """Check if there are pending notifications in DB."""
        # Lightweight check
        items = self.storage.get_pending_notifications()
        return len(items)
