# Ainara  AI Companion Framework Project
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

# Implementation of the "Generatively Reinforced Evolving Embeddings Network"
# (GREEN) Memories Algorithm

import json
import logging
import os
import math
import numpy as np
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from fastembed import TextEmbedding

    FASTEMBED_AVAILABLE = True
except ImportError:
    FASTEMBED_AVAILABLE = False

from spacy.lang.en.stop_words import STOP_WORDS as SPACY_STOP_WORDS

from ainara.framework.chat_memory import ChatMemory
from ainara.framework.config import config
from ainara.framework.grounds_bootstrap import (
    plan_ground_bootstrap,
    validate_proposed_ground,
)
from ainara.framework.llm.base import LLMBackend
from ainara.framework.llm import create_llm_backend
from ainara.framework.llm.provider_fallback import (
    ALL_PROVIDERS_FAILED,
    run_with_provider_fallback,
)
from ainara.framework.storage import get_vector_backend
from ainara.framework.storage.lexical_boost import (
    _terms_match,
    content_terms,
    light_stem,
)
from ainara.framework.storage.time_bounds import (
    resolve_date_bound,
    resolve_epoch_bound,
    timestamp_to_epoch,
)
from ainara.framework import vector_recipe
from ainara.framework.template_manager import TemplateManager
from ainara.framework.utils import format_relative_time_terse, load_spacy_model

logger = logging.getLogger(__name__)


class _GreenTagFilter(logging.Filter):
    r"""Prefixes every record from this module with a grep-able tag.

    One short filter word (`[GREEN]`) covering the whole memory-lifecycle
    surface — assimilation decisions, raw extraction LLM responses, status
    transitions, topic/temporal sibling expansions and the CONTEXTUAL
    INJECTION trace — so memory evolution can be inspected with a single
    grep across the service logs:

        grep '\[GREEN\]' ~/.local/share/ainara/logs/pybridge.log
        tail -f ~/.local/share/ainara/logs/pybridge.log \
            | grep --line-buffered '\[GREEN\]'

    LiteLLM transport lines and other modules stay untagged by design:
    the tag marks exactly the decision/effect surface, nothing else.
    """

    TAG = "[GREEN]"

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and not record.msg.startswith(
            self.TAG
        ):
            record.msg = f"{self.TAG} {record.msg}"
        return True


logger.addFilter(_GreenTagFilter())

# The minimum relevance score a memory must have to be retrieved for live conversation.
# This acts as a low-pass filter to prune irrelevant memories from active recall.
MIN_RELEVANCE_THRESHOLD = 0.2

MEMORY_MAX_WORDS = 80
MEMORY_SOFT_MAX_WORDS = 60

# Legacy zero-config fallback effort for GREEN memory-generation LLM calls
# (profile summary, recent memories summary), applied only when the resolved
# provider entry has no `reasoning_effort` configured (see
# _memory_reasoning_effort). Reasoning models (e.g. gpt-oss on Groq) default
# to 'medium', whose analysis channel alone can exhaust the provider's
# default completion budget on large memory payloads -> empty `content`
# responses. 'low' collapses reasoning tokens by ~10x while the compression
# prompts are simple enough not to need more. Canonical per-model control:
# `reasoning_effort` on the llm.providers entry.
MEMORY_REASONING_EFFORT = "low"

# Mechanical digest trail markers (unified: offload digestion,
# skill-side analysis digests and agent dossiers alike) whose
# content must never feed memory extraction. A trail record is a
# derived, cited view of data the framework already processed —
# often of this very memory store; re-assimilating it would make
# GREEN extract memories from its own output (self-referential
# drift). The whole turn is skipped, user side included: an
# analysis turn asks about or summarizes other data rather than
# reporting new experiences, and turn pairing must stay intact.
# New mechanical trail markers must be added here.
_DERIVED_TRAIL_MARKERS = (
    "_orakle_offload_digest_",
    "_orakle_agent_dossier_",
)
# Legacy single-marker name (pre-dossier skip set).
_ANALYSIS_TRAIL_MARKER = _DERIVED_TRAIL_MARKERS[0]


def group_extraction_turns(new_messages):
    """Group raw persisted messages into (user_msg, assistant_msg)
    extraction turns.

    Turns whose assistant message carries a derived trail record
    are excluded entirely — the record is derived content that must
    never be re-assimilated (see _DERIVED_TRAIL_MARKERS). Returns
    (turns, skipped_trail_count).
    """
    conversation_turns = []
    skipped_trail_turns = 0
    for i, message in enumerate(new_messages):
        if message.get("role") == "assistant" and i > 0:
            prev_message = new_messages[i - 1]
            if prev_message.get("role") == "user":
                content = message.get("content") or ""
                if any(m in content for m in _DERIVED_TRAIL_MARKERS):
                    skipped_trail_turns += 1
                    continue
                conversation_turns.append((prev_message, message))
    return conversation_turns, skipped_trail_turns


# --- Two-phase consolidation (holistic extraction, per-candidate
# assimilation) -------------------------------------------------------
#
# Extraction no longer judges the conversation through a per-turn
# keyhole (thread fragmentation — see
# docs/architecture/green-memories-consolidation.md). Phase A
# renders the whole new-message batch as ONE pruned conversation view
# and extracts candidate memories holistically in a single LLM call
# (intra-batch supersession resolves at extraction time); Phase B
# pushes each candidate through the existing store-safe decision path
# (_extract_and_assimilate_memory). All store-safety logic stays in
# Phase B, deliberately.
#
# Durability doctrine (deliberate design decision): the processed
# timestamp is the ONLY durability anchor and it advances AHEAD of
# processing, per chunk — the legacy guarantee against the pipeline
# ever getting stuck (a poison candidate once stalled production).
# There is no staging journal: any failure (provider outage, malformed
# output, crash/kill) can only SKIP work forward, never block or
# re-loop. Skipped work is not silent: every skip is recorded in the
# processing-health ledger (see _record_processing_loss), so a host UI
# can report lost consolidation work to the user and, later, offer
# manual recovery. Worst case per interruption: one chunk of
# conversation goes unconsolidated; committed memories are never
# corrupted (all writes are single SQLite transactions) and SQLite↔
# vector divergence is repaired by the startup drift-repair machinery.

# Processing-health ledger (storage metadata keys). Loss events are
# cumulative; hosts surface them via get_processing_health(). Manual
# recovery flows can build on the same keys later.
_HEALTH_LOSS_EVENTS_KEY = "green_processing_health.loss_events"
_HEALTH_LAST_LOSS_AT_KEY = "green_processing_health.last_loss_at"
_HEALTH_LAST_LOSS_REASON_KEY = "green_processing_health.last_loss_reason"
_HEALTH_RUN_IN_PROGRESS_KEY = "green_processing_health.run_in_progress"
_HEALTH_RUN_STARTED_AT_KEY = "green_processing_health.run_started_at"

# Supersession sweep queue (storage metadata key; design:
# docs/architecture/green-memories-consolidation.md, "The supersession
# sweep"). Events are recorded on
# status transitions only and processed in bounded batches by the
# scheduled consolidation run's prefix — fail-forward, attempts cap,
# given_up counter. Sweep-attributed changes never spawn new events
# (the only recorder call sites live in the Phase B assimilation flow).
_SWEEP_EVENTS_KEY = "green_sweep.events"
_SWEEP_ATTEMPTS_CAP = 2

# Budget derivation: the extraction view is plain prose; ~3.5 chars
# per token is a safe estimate, and half the context window leaves
# room for the template scaffold and the candidate-list output.
_EXTRACTION_CHARS_PER_TOKEN = 3.5
_EXTRACTION_WINDOW_SHARE = 0.5
# Floor so a tiny configured cap can never produce a chunk that cannot
# even hold a few turns.
_EXTRACTION_MIN_BUDGET_CHARS = 2000
# Over-extraction safety valve (holistic view makes everything look
# story-worthy): max candidates accepted per chunk. The salience bar
# in the Phase A template and Phase B's `ignore` gate are the primary
# defenses; this is the mechanical backstop.
_EXTRACTION_MAX_CANDIDATES_PER_CHUNK = 30
# Forward-carried prior candidates shown to the next chunk's Phase A
# call for cross-chunk dedup.
_EXTRACTION_MAX_PRIOR_CANDIDATES = 40
# Progress anchoring: extraction reserves this share of its chunk's
# progress; the rest advances with the chunk's assimilated candidates.
_PROGRESS_EXTRACTION_SHARE = 0.05


def _prune_extraction_text(
    text: str,
    code_block_min_lines: int = 6,
    max_line_chars: int = 400,
) -> str:
    """Presentation-only pruning of non-memorable bulk from a chat
    message for the Phase A extraction view.

    Fenced code blocks above ``code_block_min_lines`` become a compact
    descriptor (the fact that code was discussed and about what is
    memorable; the code itself is not), and single lines longer than
    ``max_line_chars`` (pasted JSON dumps, logs, tables, file
    contents) collapse to a descriptor line. The store and every other
    consumer keep full content — this only shrinks what the extraction
    LLM reads, so even moderately-sized context windows can run the
    holistic path.
    """
    if not text:
        return text

    # Fenced code blocks (```lang\n...```), closed or run to the end of
    # the message. Non-greedy first, then an unterminated-tail match.
    fenced = re.compile(
        r"```([\w+.-]*)\n(.*?)```", re.DOTALL
    )
    tail = re.compile(r"```([\w+.-]*)\n(.*)\Z", re.DOTALL)

    def _descriptor(lang: str, body: str) -> str:
        n_lines = body.rstrip("\n").count("\n") + 1
        tag = f", {lang}" if lang else ""
        return f"[code block: ~{n_lines} lines{tag}]"

    text = fenced.sub(
        lambda m: (
            _descriptor(m.group(1), m.group(2))
            if m.group(2).rstrip("\n").count("\n") + 1
            >= code_block_min_lines
            else m.group(0)
        ),
        text,
    )
    text = tail.sub(
        lambda m: (
            _descriptor(m.group(1), m.group(2))
            if m.group(2).rstrip("\n").count("\n") + 1
            >= code_block_min_lines
            else m.group(0)
        ),
        text,
    )

    # Long single lines: raw data pasted without a fence (JSON dumps,
    # logs, tables, file contents). Prose rarely exceeds the threshold.
    pruned_lines = []
    for line in text.split("\n"):
        if len(line) > max_line_chars:
            pruned_lines.append(f"[long line truncated: ~{len(line)} chars]")
        else:
            pruned_lines.append(line)
    return "\n".join(pruned_lines)


def _parse_extraction_candidates(raw_response: str, allowed_ref_ids: set):
    """Mechanically parse + validate the Phase A candidate list.

    Strict per-item validation (risk: JSON list fragility): malformed
    entries are rejected individually with a logged count, never
    tolerated half-parsed. Refs are fail-closed: a ref is kept only if
    it names a message actually shown in the view — source attribution
    can only ever point at lines the LLM read (same anti-fabrication
    stance as the digest citation contract).

    Returns (candidates, rejected_count).

    Raises ValueError if no JSON array can be recovered at all (the
    provider-fallback runner treats that as a provider failure).
    """
    if not raw_response or not raw_response.strip():
        raise ValueError("empty Phase A response")

    raw = raw_response.strip()
    # Tolerate a fenced / prose-wrapped payload: recover the outermost
    # JSON array by bracket scan.
    start, end = raw.find("["), raw.rfind("]")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("no JSON array in Phase A response")
    try:
        items = json.loads(raw[start:end + 1])
    except json.JSONDecodeError as e:
        raise ValueError(f"invalid JSON array in Phase A response: {e}")
    if not isinstance(items, list):
        raise ValueError("Phase A payload is not a JSON array")

    candidates = []
    rejected = 0
    seen_texts = set()
    for item in items:
        if not isinstance(item, dict):
            rejected += 1
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            rejected += 1
            continue
        text = text.strip()[:600]
        norm = text.lower()
        if norm in seen_texts:
            # Duplicate candidate (within-chunk) — drop silently as
            # malformed, it carries no additional information.
            rejected += 1
            continue
        seen_texts.add(norm)
        raw_refs = item.get("refs")
        refs = []
        if isinstance(raw_refs, list):
            refs = [r for r in raw_refs if r in allowed_ref_ids]
        is_correction = bool(item.get("is_correction", False))
        topic_hint = item.get("topic_hint")
        if not isinstance(topic_hint, str):
            topic_hint = ""
        candidates.append(
            {
                "text": text,
                "topic_hint": topic_hint.strip(),
                "refs": refs,
                "is_correction": is_correction,
            }
        )
    if len(candidates) > _EXTRACTION_MAX_CANDIDATES_PER_CHUNK:
        logger.warning(
            "Phase A returned %d candidates for one chunk; keeping the"
            " first %d (over-extraction backstop).",
            len(candidates),
            _EXTRACTION_MAX_CANDIDATES_PER_CHUNK,
        )
        candidates = candidates[:_EXTRACTION_MAX_CANDIDATES_PER_CHUNK]
    if rejected:
        logger.warning(
            "Phase A: %d malformed candidate(s) rejected mechanically.",
            rejected,
        )
    return candidates, rejected


# Define a set of stopwords for normalization.
# We use spaCy's list and can extend it if needed.
STOPWORDS = set(SPACY_STOP_WORDS)


class _SemanticFloorBreaker:
    """Circuit breaker for the semantic injection floor (GREEN 2.0
    §7.1).

    The floor is a weak gate by doctrine — but a gate can also break.
    Production incident 2026-11: the similarity formula was invalid
    for the index's score space, every candidate scored below the
    floor, and retrieval returned zero memories for days with nothing
    louder than INFO lines. A sustained 100% prune is not a weak gate
    doing its job; it is a defect, and it is mechanically detectable.

    Policy: N consecutive retrievals that prune EVERY candidate (over
    non-empty candidate sets) trip the breaker; the floor then fails
    OPEN (is skipped) until any retrieval keeps at least one candidate,
    which restores it. Candidate sets of zero prove nothing about the
    floor and are ignored. """

    def __init__(self, streak_limit: int = 5):
        self._streak_limit = streak_limit
        self._streak = 0
        self._fail_open = False

    @property
    def active(self) -> bool:
        """Whether the floor gate should be applied on this retrieval."""
        return not self._fail_open

    @property
    def fail_open(self) -> bool:
        return self._fail_open

    def record(self, pruned: int, total: int) -> Optional[str]:
        """Feed one retrieval's outcome (candidate count and how many
        the floor pruned). Returns 'fail_open' on the transition to
        fail-open, 'restored' on the transition back to active, else
        None — the caller logs those transitions."""
        if total <= 0:
            return None
        if pruned < total:
            # The floor kept something: the score space is behaving.
            transition = (
                "restored" if self._fail_open else None
            )
            self._streak = 0
            self._fail_open = False
            return transition
        self._streak += 1
        if self._streak >= self._streak_limit and not self._fail_open:
            self._fail_open = True
            return "fail_open"
        return None


class GREENMemories:
    """Manages the user's semantic memories (beliefs, preferences, facts)."""

    def __init__(
        self,
        llm: LLMBackend,
        chat_memory: ChatMemory,
        sync_progress_callback: Optional["Callable[[int, int], None]"] = None,
    ):
        """
        Args:
            sync_progress_callback: optional ``done, total`` callback
                invoked while the vector mirror of the memory store is
                rebuilt (recipe gate or drift repair at startup). When
                provided, the host reports the rebuild to the UI and
                boot gates on it; the sync is batched so progress is
                granular.
        """
        self.llm = llm
        self.chat_memory = chat_memory
        self.sync_progress_callback = sync_progress_callback
        self.llm = llm
        self.chat_memory = chat_memory
        self._memory_llm_cache = {}
        self.storage = chat_memory.storage
        # Summary caches (in-memory + persisted in storage metadata; see
        # the "Standing profile summaries" block near the getters). Must
        # exist before any init-time mutation runs, so those mutations can
        # raise the dirty markers.
        self._cached_user_profile_summary: Optional[str] = None
        self._cached_recent_memories_summary: Optional[str] = None
        self._user_profile_summary_cache_dirty: bool = False
        self._recent_memories_summary_cache_dirty: bool = False
        self.template_manager = TemplateManager()
        self.context_window = llm.get_context_window() or 4096  # default 4k
        self.scoring_config = {
            # A multiplier to boost the importance of key_memories during ranking.
            "key_memory_boost": 1.5,
            # The weight given to a memory's intrinsic relevance score versus its
            # semantic similarity to the query. 0.3 means 30% relevance, 70% semantic.
            "relevance_weight": 0.3,
            # The penalty applied to memories marked as 'past' to de-prioritize them.
            "past_memory_penalty": 0.2,
            # The penalty applied to memories marked as 'wrong' (retracted).
            # Much harsher than 'past' — effectively suppresses them from results
            # while keeping them in the vector store for duplicate detection.
            "wrong_memory_penalty": 0.02,
            # The maximum boost applied to a memory that was just updated.
            "max_recency_boost": 1.5,
            # Controls how quickly the recency boost fades over time (in hours).
            # A smaller value means the boost lasts longer.
            "recency_decay_rate": 0.01,
            # The initial relevance boost for a memory's first update within a session.
            "session_relevance_increment": 1.0,
            # The factor by which the boost is multiplied for each subsequent update
            # in the same session.
            "session_relevance_decay_rate": 0.5,
            # GREEN 2.0 §7.1 — semantic-only injection floor for contextual
            # retrieval: candidates whose SEMANTIC COMPONENT falls below this
            # cosine-similarity floor are pruned regardless of importance,
            # recency or boosts. Deliberately gated on the semantic component
            # only — never gate on the combined score (which conflates
            # importance/recency; a floor there removes unimportant memories,
            # not unrelated ones, and the high-value recalls are semantically
            # distant by nature). 0 disables the floor (1.0 legacy behaviour).
            # Tuned 0.15 → 0.30 (2026-12-23 log review): at 0.15 the floor
            # was inert (typical pruning 1-2/45) while the injected block
            # sat at mean sem 0.397 with ~3.6 sub-0.35 near-noise entries
            # per block — the trace surface (memory.injection.trace) is
            # the instrument to keep this honest; see
            # docs/architecture/memory-tuning-runbook.md.
            "semantic_floor": config.get(
                "memory.injection.semantic_floor", 0.30
            ),
            # Lexical-coverage exemption for the floor: a candidate the
            # fusion layer anchored on the query's rare content terms
            # (IDF-weighted coverage >= this value, via the transient
            # `_lexical_cov` key) is related by construction — the
            # floor's purpose is blocking UNRELATED noise — so it is
            # kept even when its semantic component sits below the
            # floor. 0 disables the exemption. 2026-12-26 'angel
            # investor' case: topical memories at sem 0.294/0.298 died
            # at floor 0.30 while carrying the query's rare term.
            "floor_lexical_exemption": config.get(
                "memory.injection.floor_lexical_exemption", 0.5
            ),
            # Per-retrieval injection trace (CONTEXTUAL INJECTION INFO
            # line): the observability surface for tuning the floor.
            "trace": config.get("memory.injection.trace", True),
            # Session-topic boost weights (multiplicative blend). The
            # semantic similarity between the query and the memory text is
            # the base ranking signal; topic hits act as multipliers on top
            # of the memory's relevance. The assistant-evaluated session
            # topic (declared in the background from the settled exchange)
            # is the most authoritative source; query-matched topics react
            # instantly to the latest turn but are noisier. When both
            # sources hit the same topic the weights sum — that sum is the
            # designed ceiling, not accidental double-counting.
            "topic_boost_assistant_weight": config.get(
                "memory.injection.topic_boost.assistant_weight", 0.4
            ),
            "topic_boost_query_weight": config.get(
                "memory.injection.topic_boost.query_weight", 0.3
            ),
            # Rank-based cap on matched topics. A fixed absolute threshold
            # is not scale-invariant with vocabulary size: taking max over
            # thousands of candidate labels, pure-noise text still crosses
            # any useful threshold (measured: noise tops ~0.50, real
            # matches start ~0.53), so the boost set would fire on a
            # near-constant fraction of the store. Bounding by RANK makes
            # the boost magnitude predictable; the low floor only rejects
            # obviously-unrelated text.
            "topic_boost_max_topics": config.get(
                "memory.injection.topic_boost.max_topics", 5
            ),
            "topic_boost_max_session_topics": config.get(
                "memory.injection.topic_boost.max_session_topics", 10
            ),
            "topic_boost_min_similarity": config.get(
                "memory.injection.topic_boost.min_similarity", 0.2
            ),
        }
        self.nlp = load_spacy_model()
        self._db_lock = threading.Lock()
        if config.get(
            "user_profile.green_memories.extraction_context_turns"
        ) is not None:
            logger.warning(
                "Config key user_profile.green_memories."
                "extraction_context_turns is retired: extraction is now"
                " holistic over the whole batch, budgeted from the memory"
                " LLM's context window (chunked fallback when it does not"
                " fit). Set user_profile.green_memories."
                "max_extraction_chars for an optional hard cap. The legacy"
                " value is ignored."
            )
        if not self.nlp:
            # spaCy is a critical dependency for substantive query analysis.
            raise RuntimeError(
                "Failed to load spaCy model, which is essential for"
                " GREENMemories."
            )

        # This path is only needed for the one-time migration
        self.profile_path = os.path.join(
            config.get("data.directory"), "user_profile.json"
        )

        # Setup database / load key memories
        self._create_memories_table()
        self._update_schema()
        self._truncate_long_memories()
        self._check_fastembed_migration()
        self.all_key_memories = self.get_key_memories()
        # Cache all topics on initialization to avoid repeated DB queries
        self.all_topics = self.get_all_topics()
        logger.info(f"Cached {len(self.all_topics)} unique memory topics.")
        # Topic-label embedding cache: (topics, vectors), index-aligned.
        # Embedding the whole vocabulary is expensive (seconds for dozens
        # of labels) while retrievals happen per turn, so it is rebuilt
        # lazily after any vocabulary change (see _refresh_topic_list).
        self._topic_cache: Optional[Tuple[List[str], np.ndarray]] = None
        self._topic_cache_lock = threading.Lock()

        # Injection-floor circuit breaker (see _SemanticFloorBreaker):
        # sustained 100% prunes fail open instead of silently blinding
        # contextual retrieval.
        self._floor_breaker = _SemanticFloorBreaker()

        # Check if we need to force a full rescan of chat history
        self._check_and_force_rescan()

        # # Run a one-time migration from the old JSON file if it exists
        # self._run_migration()

        # Initialize vector storage for memories
        vector_type = config.get(
            "user_profile.vector_storage.type",
            config.get("memory.vector_storage.type", "chroma"),
        )
        vector_path = config.get(
            "user_profile.vector_storage.path",
            config.get(
                "memory.vector_db_path",
                os.path.join(config.get("data.directory"), "vector_db"),
            ),
        )
        embedding_model = config.get(
            "user_profile.vector_storage.embedding_model",
            config.get(
                "memory.vector_storage.embedding_model",
                "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
            ),
        )

        # Topic matching model for memory boosting
        self.topic_matcher_model = None
        if FASTEMBED_AVAILABLE:
            try:
                self.topic_matcher_model = TextEmbedding(
                    model_name=embedding_model,
                    cache_dir=config.get("cache.directory"),
                )
                logger.info(f"Loaded topic matcher model: {embedding_model}")
            except Exception as e:
                logger.error(f"Failed to load topic matcher model: {e}")
        elif not FASTEMBED_AVAILABLE:
            logger.warning(
                "fastembed library not found. Topic-based memory "
                "boosting will be disabled. Please run 'pip install "
                "fastembed'."
            )

        # Ensure path is expanded
        vector_path = os.path.expanduser(vector_path)
        try:
            self.vector_storage = get_vector_backend(
                vector_type,
                vector_db_path=vector_path,
                embedding_model=embedding_model,
                collection_name="user_profile_memories",
            )
            logger.info(
                f"Using {vector_type} vector backend for user profile memories"
            )

            self._deduplicate_existing_memories()

            # One-time mechanical topic vocabulary migrations (near-duplicate
            # labels snap onto canonical ones; then the wide-ground bootstrap
            # collapses facet fragments onto established grounds). Runs in a
            # background thread: on large stores the migrations embed
            # thousands of labels and can take minutes, and it must never
            # gate service startup — blocking here once pushed boot past
            # the splash health timeout. Flag-guarded and idempotent, so
            # a shutdown mid-run simply resumes on the next boot.
            consolidation_thread = threading.Thread(
                target=self._run_topic_migrations,
                name="topic-vocabulary-consolidation",
                daemon=True,
            )
            consolidation_thread.start()

            # Sync profile to vector store on startup if needed.
            # First, check the explicit flag.
            needs_reset = self.storage.get_metadata("vector_db_needs_reset")

            # Second, check for count mismatch to detect manual deletion or corruption.
            # This assumes a `count()` method is added to the vector storage backend.
            with self.storage.conn:
                sqlite_count = self.storage.conn.execute(
                    "SELECT COUNT(id) FROM user_memories"
                ).fetchone()[0]
            vector_count = self.vector_storage.count()

            # Third, the recipe gate: a mirror built with a different
            # derivation recipe (metadata schema version or embedding
            # model) is stale by definition even when counts agree.
            recipe_stale_reason = vector_recipe.stale_reason(
                vector_path, "profile", embedding_model
            )

            if (
                needs_reset == "true"
                or sqlite_count != vector_count
                or recipe_stale_reason is not None
            ):
                if needs_reset == "true":
                    logger.info(
                        "Vector DB needs reset due to explicit flag. Starting"
                        " full sync..."
                    )
                elif recipe_stale_reason is not None:
                    logger.info(
                        "Vector recipe changed (%s); rebuilding user"
                        " profile memories vector index...",
                        recipe_stale_reason,
                    )
                else:
                    logger.warning(
                        "Mismatch detected between SQLite"
                        f" ({sqlite_count} memories) and Vector DB"
                        f" ({vector_count} memories). This can happen after a"
                        " manual deletion. Triggering re-sync."
                    )
                self._sync_profile_to_vector_store(
                    progress_callback=self.sync_progress_callback
                )
                vector_recipe.mark_current(
                    vector_path, "profile", embedding_model
                )
            else:
                logger.info(
                    "Vector DB is consistent with SQLite"
                    f" ({sqlite_count} memories). Skipping startup sync."
                )
        except ImportError as e:
            import traceback

            logger.warning(
                f"Vector storage backend '{vector_type}' dependencies not"
                " found. User profile search will fall back to keyword"
                " matching."
            )
            logger.error(f"ImportError details: {e}")
            logger.error(traceback.format_exc())
            self.vector_storage = None
        except Exception as e:
            logger.error(
                f"Failed to initialize vector storage for profile: {e}"
            )
            self.vector_storage = None

        # Seed the summary caches from disk. Runs last so every init-time
        # mutation (truncation, dedup, migrations, rescan) has already had
        # the chance to raise the dirty markers.
        self._load_summary_caches()

    def update_llm(self, llm):
        self.llm = llm
        self.context_window = llm.get_context_window() or 4096  # default 4k

    def get_memory_llm_chain(self):
        """Public accessor for memory-tier LLM work outside GREEN
        itself (e.g. the Deep Recall engine): the failover chain of
        (llm, reasoning_effort) pairs in _run_with_memory_llm order —
        configured memories processors first, then the default LLM.
        Each pair carries the reasoning effort _memory_reasoning_effort
        prescribes, so reasoning models with an analysis channel (e.g.
        gpt-oss on Groq) keep their completion budget for visible
        content instead of returning it all spent."""
        providers = config.get("llm.memories_processors", []) or []
        chain = []
        for provider_name in [*providers, None]:
            llm = self._get_memory_llm(provider_name)
            chain.append((llm, self._memory_reasoning_effort(llm)))
        return chain

    _ALL_MEMORY_PROVIDERS_FAILED = ALL_PROVIDERS_FAILED

    def _get_memory_llm(self, provider_name: Optional[str]):
        """Return a cached memory-processing LLM for the named provider."""
        if provider_name is None:
            return self.llm

        if provider_name not in self._memory_llm_cache:
            self._memory_llm_cache[provider_name] = create_llm_backend(
                config.get("llm", {}),
                selected_provider=provider_name,
            )

        return self._memory_llm_cache[provider_name]

    def _memory_reasoning_effort(self, llm) -> Optional[str]:
        """Reasoning effort for a memory-generation call.

        If the resolved provider entry declares `reasoning_effort`, the
        per-model configuration wins and the backend applies it: return
        None so this legacy fallback does not shadow it. Otherwise fall
        back to MEMORY_REASONING_EFFORT so a zero-config setup keeps the
        fail-safe behavior that predates the per-model parameter.
        """
        provider = getattr(llm, "provider", None) or {}
        if provider.get("reasoning_effort"):
            return None
        return MEMORY_REASONING_EFFORT

    def _run_with_memory_llm(
        self,
        task,
        blacklist: Optional[set] = None,
    ) -> tuple[Any, Optional[str]]:
        """Run ``task(llm)`` using the first available memories processor.

        Delegates to the shared runner in
        ``framework.llm.provider_fallback`` (extracted from this very
        method): ``llm.memories_processors`` first, the default LLM as
        final fallback, failures blacklisted for the lifetime of the
        supplied set. Backend resolution goes through
        ``self._get_memory_llm`` so the cached per-provider backends
        (shared with the Deep Recall chain) are reused.
        """
        return run_with_provider_fallback(
            task,
            self.llm,
            blacklist=blacklist,
            get_llm=lambda name, primary: self._get_memory_llm(name)
            if name is not None
            else primary,
        )

    def _create_memories_table(self):
        """Creates the user_memories table in the database if it doesn't exist."""
        try:
            with self.storage.conn:
                self.storage.conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_memories (
                        id TEXT PRIMARY KEY,
                        memory_type TEXT NOT NULL,
                        topic TEXT NOT NULL,
                        memory TEXT NOT NULL,
                        relevance REAL NOT NULL DEFAULT 1.0,
                        last_updated TEXT NOT NULL,
                        source_message_ids TEXT,
                        metadata TEXT,
                        status TEXT NOT NULL DEFAULT 'current'
                    )
                    """
                )
                self.storage.conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_memories_topic ON"
                    " user_memories(topic);"
                )
                self.storage.conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_memories_type ON"
                    " user_memories(memory_type);"
                )
            logger.debug("user_memories table checked/created successfully.")
        except Exception as e:
            logger.error(f"Failed to create user_memories table: {e}")
            raise

    # def _run_migration(self):
    #     """Migrates data from user_profile.json to the database if needed."""
    #     if not os.path.exists(self.profile_path):
    #         return  # No old file to migrate
    #
    #     try:
    #         # Check if the memories table is empty
    #         cursor = self.storage.conn.cursor()
    #         cursor.execute("SELECT COUNT(id) FROM user_memories")
    #         if cursor.fetchone()[0] > 0:
    #             logger.info(
    #                 "memories table is not empty. Skipping migration from"
    #                 " JSON."
    #             )
    #             return
    #
    #         logger.info(
    #             "Found user_profile.json and empty memories table. Starting"
    #             " migration..."
    #         )
    #         with open(self.profile_path, "r", encoding="utf-8") as f:
    #             old_profile = json.load(f)
    #
    #         memories_to_add = []
    #         for memory_type in ["key_memories", "extended_memories"]:
    #             for topic, topic_memories in old_profile.get(
    #                 memory_type, {}
    #             ).items():
    #                 for memory in topic_memories:
    #                     memories_to_add.append(
    #                         (
    #                             memory.get("id", str(uuid.uuid4())),
    #                             memory_type,
    #                             memory.get("topic", topic),
    #                             memory.get("memory"),
    #                             memory.get("relevance", 1.0),
    #                             memory.get(
    #                                 "last_updated",
    #                                 datetime.now(timezone.utc).isoformat(),
    #                             ),
    #                             json.dumps(memory.get("source_message_ids")),
    #                             json.dumps(memory.get("metadata")),
    #                         )
    #                     )
    #
    #         if memories_to_add:
    #             with self.storage.conn:
    #                 self.storage.conn.executemany(
    #                     """
    #                     INSERT INTO user_memories (id, memory_type, topic, memory, relevance, last_updated, source_message_ids, metadata)
    #                     VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    #                     """,
    #                     memories_to_add,
    #                 )
    #             logger.info(
    #                 f"Successfully migrated {len(memories_to_add)} memories"
    #                 " from JSON to SQLite."
    #             )
    #
    #         # Rename the old file to prevent re-migration
    #         os.rename(self.profile_path, f"{self.profile_path}.migrated")
    #         logger.info(f"Renamed {self.profile_path} to avoid re-migration.")
    #         self.storage.set_metadata("vector_db_needs_reset", "true")
    #         logger.info(
    #             "Flagged vector DB for reset on next startup due to migration."
    #         )
    #
    #     except Exception as e:
    #         logger.error(f"Error during profile migration from JSON: {e}")

    def _check_and_force_rescan(self):
        """
        Checks if the memories table is empty but a processing timestamp
        exists. This indicates a manual reset, so we clear the timestamp
        to force a full rescan of chat history.
        """
        try:
            # The table is guaranteed to exist at this point because
            # _create_memories_table() has been called.
            is_empty = self.is_empty()
            last_timestamp = self.storage.get_metadata(
                "profile_last_processed_timestamp"
            )

            if is_empty and last_timestamp:
                logger.warning(
                    "The 'user_memories' table is empty, but a last processed"
                    " timestamp was found. This indicates a manual reset."
                    " Forcing a full rescan of chat history."
                )
                # Instead of setting to None which violates the NOT NULL constraint,
                # we delete the metadata key directly.
                with self.storage.conn:
                    self.storage.conn.execute(
                        "DELETE FROM db_metadata WHERE key = ?",
                        ("profile_last_processed_timestamp",),
                    )
                # Also flag the vector DB for a reset since it will be out of sync.
                self.storage.set_metadata("vector_db_needs_reset", "true")
        except Exception as e:
            # If this check fails, it's safer to do nothing and log the error.
            logger.error(f"Failed to check for forced rescan condition: {e}")

    def _update_schema(self):
        """Adds new columns to the user_memories table if they don't exist."""
        try:
            with self.storage.conn:
                # # !!!! Force reset !!!
                # self.storage.set_metadata("vector_db_needs_reset", "true")
                # logger.info(
                #     "Flagged vector DB for reset on next startup due to schema"
                #     " change."
                # )
                # # !!!!!!!!!!!!!!!!!!!
                cursor = self.storage.conn.cursor()
                cursor.execute("PRAGMA table_info(user_memories)")
                columns = [row[1] for row in cursor.fetchall()]

                if "status" not in columns:
                    logger.info(
                        "Adding 'status' column to user_memories table."
                    )
                    cursor.execute(
                        "ALTER TABLE user_memories ADD COLUMN status TEXT NOT"
                        " NULL DEFAULT 'current'"
                    )
                    self.storage.set_metadata("vector_db_needs_reset", "true")
                    logger.info(
                        "Flagged vector DB for reset on next startup due to"
                        " schema change."
                    )
                    logger.info("Schema update complete.")

                if "created_at" not in columns:
                    logger.info(
                        "Adding 'created_at' column to user_memories table."
                    )
                    # Add the column, allowing NULLs for now
                    cursor.execute(
                        "ALTER TABLE user_memories ADD COLUMN created_at TEXT"
                    )
                    # Populate with last_updated for existing records
                    cursor.execute(
                        "UPDATE user_memories SET created_at = last_updated"
                        " WHERE created_at IS NULL"
                    )
                    logger.info(
                        "Populated 'created_at' for existing memories."
                    )
                    # While we could add a NOT NULL constraint, it's complex in SQLite.
                    # The application logic will ensure it's always populated for new rows.
                    self.storage.set_metadata("vector_db_needs_reset", "true")
                    logger.info(
                        "Flagged vector DB for reset on next startup due to"
                        " schema change."
                    )
                    logger.info("Schema update complete.")

                # This is now safe to run in all cases, as the column is guaranteed to exist.
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_memories_status ON"
                    " user_memories(status);"
                )
        except Exception as e:
            logger.error(f"Failed to update user_memories schema: {e}")

    def _truncate_long_memories(self):
        """
        One-time process to find and truncate memories exceeding the word limit.
        """
        migration_flag = "long_memories_truncated_v1"
        # !!! FORCE
        self.storage.delete_metadata([migration_flag])
        if self.storage.get_metadata(migration_flag) == "true":
            return

        logger.info("Running one-time check for long memories to truncate...")
        try:
            with self.storage.conn:
                cursor = self.storage.conn.cursor()
                cursor.execute("SELECT id, memory FROM user_memories")
                all_memories = cursor.fetchall()

                memories_to_update = []
                for mem_id, mem_text in all_memories:
                    if mem_text and len(mem_text.split()) > MEMORY_MAX_WORDS:
                        truncated_text = self._truncate_memory_text(mem_text)
                        memories_to_update.append((truncated_text, mem_id))

                if memories_to_update:
                    logger.info(
                        f"Found {len(memories_to_update)} memories to truncate."
                    )
                    cursor.executemany(
                        "UPDATE user_memories SET memory = ? WHERE id = ?",
                        memories_to_update,
                    )
                    self.storage.set_metadata("vector_db_needs_reset", "true")
                    logger.info(
                        "Flagged vector DB for reset due to memory truncation."
                    )
                    self._invalidate_summary_caches()
                else:
                    logger.info("No long memories found that need truncation.")

                self.storage.set_metadata(migration_flag, "true")
        except Exception as e:
            logger.error(f"Failed during one-time memory truncation: {e}")

    def _check_fastembed_migration(self):
        """
        One-time migration to force a vector DB reset when switching to fastembed.
        """
        migration_flag = "migration_fastembed_v1"
        if self.storage.get_metadata(migration_flag) == "true":
            return

        logger.info("Running one-time migration for FastEmbed switch...")
        try:
            # Force a reset of the vector DB to regenerate embeddings with the new model
            self.storage.set_metadata("vector_db_needs_reset", "true")
            self.storage.set_metadata(migration_flag, "true")
            logger.info(
                "Flagged vector DB for reset to ensure compatibility with FastEmbed."
            )
        except Exception as e:
            logger.error(f"Failed during FastEmbed migration check: {e}")

    def _truncate_memory_text(self, text: str) -> str:
        """
        Truncates memory text if it exceeds word limits, trying to preserve
        full sentences.
        """
        words = text.split()
        word_count = len(words)

        # If text is within the hard limit, no action needed.
        if word_count <= MEMORY_MAX_WORDS:
            return text

        # If text is over the soft limit, try to find the next sentence end.
        # We search from the word just before the soft limit up to the hard limit.
        for i in range(
            MEMORY_SOFT_MAX_WORDS - 1, min(word_count, MEMORY_MAX_WORDS)
        ):
            if words[i].endswith("."):
                # Found a sentence boundary within the acceptable range.
                truncated_text = " ".join(words[: i + 1])
                logger.warning(
                    f"Memory text is long ({word_count} words). Truncating to"
                    f" {len(truncated_text.split())} words at sentence end."
                )
                return truncated_text

        # If no suitable sentence end was found, or if the text exceeds the hard limit,
        # apply the hard truncation.
        if word_count > MEMORY_MAX_WORDS:
            logger.warning(
                f"Memory text is too long ({word_count} words) and no suitable"
                " sentence end found. Hard truncating to"
                f" {MEMORY_MAX_WORDS} words."
            )
            return " ".join(words[:MEMORY_MAX_WORDS]) + "..."

        # If text is between the soft and hard limits but no sentence end was found,
        # return the original text.
        return text

    def _expand_with_temporal_siblings(
        self, existing_memories: List[Dict], context_window: int = 0
    ) -> List[Dict]:
        """Expands retrieval context with time-neighbors of the top hits.

        Fragments of one thread are typically created minutes apart by
        per-turn extraction, so the memories surrounding a retrieved hit
        in creation time are likely its sibling shards. Adding them to
        the extraction context lets the LLM consolidate previously split
        memories into a single micro-story (organic healing of a store
        built by earlier, more fragmented extraction).

        Anchors are the top retrieved hits; neighbors are current-status
        memories created within +/- the configured window of an anchor.
        Conservative by design: bounded additions, no LLM involvement.
        The addition cap is scaled to the context window (mirroring the
        search_limit tiers) so small-context models are not crowded.
        """
        if not existing_memories:
            return existing_memories

        window_minutes = config.get(
            "user_profile.green_memories"
            ".temporal_siblings_window_minutes",
            90,
        )
        configured_max = config.get(
            "user_profile.green_memories.temporal_siblings_max", 15
        )
        # Scale the cap to the budget so small-context models stay
        # proportionate to their already-small search_limit.
        if context_window and context_window <= 8192:
            tier_cap = 5
        elif context_window and context_window <= 32768:
            tier_cap = 10
        else:
            tier_cap = 15
        max_additions = min(configured_max, tier_cap)
        if window_minutes <= 0 or max_additions <= 0:
            return existing_memories

        anchor_ids = [
            mem.get("id")
            for mem in existing_memories[:5]
            if mem.get("id")
        ]
        if not anchor_ids:
            return existing_memories

        try:
            placeholders = ",".join("?" * len(anchor_ids))
            anchor_rows = self.storage.conn.execute(
                "SELECT id, created_at FROM user_memories "
                f"WHERE id IN ({placeholders}) AND status = 'current'",
                anchor_ids,
            ).fetchall()
        except Exception:
            logger.warning(
                "Temporal sibling anchor lookup failed.", exc_info=True
            )
            return existing_memories

        known_ids = {mem.get("id") for mem in existing_memories}
        additions: Dict[str, Dict] = {}

        for anchor_id, created_at in anchor_rows:
            if len(additions) >= max_additions:
                break
            if not created_at:
                continue
            try:
                anchor_dt = datetime.fromisoformat(created_at)
            except ValueError:
                continue
            start = (
                anchor_dt - timedelta(minutes=window_minutes)
            ).isoformat(timespec="microseconds")
            end = (
                anchor_dt + timedelta(minutes=window_minutes)
            ).isoformat(timespec="microseconds")
            try:
                rows = self.storage.conn.execute(
                    "SELECT * FROM user_memories "
                    "WHERE status = 'current' "
                    "AND created_at BETWEEN ? AND ?",
                    (start, end),
                ).fetchall()
            except Exception:
                logger.warning(
                    "Temporal sibling window query failed.", exc_info=True
                )
                continue
            for row in rows:
                mem = self._dict_from_row(row)
                if mem.get("id") in known_ids or mem.get("id") in additions:
                    continue
                additions[mem["id"]] = mem
                if len(additions) >= max_additions:
                    break

        if additions:
            logger.info(
                f"Added {len(additions)} temporal sibling memories"
                f" (window +/-{window_minutes}m) for consolidation context."
            )
            return existing_memories + list(additions.values())
        return existing_memories

    def _expand_with_topic_siblings(
        self, existing_memories: List[Dict], context_window: int = 0
    ) -> List[Dict]:
        """Expands retrieval context with same-topic siblings of the hits.

        A subject's shards live under one topic label, and semantic
        search rarely surfaces all of them. Status lifecycle decisions
        (closing or canceling a subject) need cluster-wide visibility:
        the LLM can only judge memories it can see, so same-topic
        siblings — past and wrong included, deliberately — join the
        consolidation context. This expansion widens visibility only;
        every individual status change still goes through the LLM's
        reading of the actual text, plus the fail-closed validator.

        Conservative by design: bounded additions, no LLM involvement.
        The cap is scaled to the context window (mirroring the
        search_limit tiers) so small-context models are not crowded.
        """
        if not existing_memories:
            return existing_memories

        configured_max = config.get(
            "user_profile.green_memories.topic_siblings_max", 15
        )
        if context_window and context_window <= 8192:
            tier_cap = 5
        elif context_window and context_window <= 32768:
            tier_cap = 10
        else:
            tier_cap = 15
        max_additions = min(configured_max, tier_cap)
        if max_additions <= 0:
            return existing_memories

        # Topics from the hits, most relevant first (hits arrive ranked).
        topics: List[str] = []
        for mem in existing_memories:
            topic = mem.get("topic")
            if topic and topic not in topics:
                topics.append(topic)
        topics = topics[:6]
        if not topics:
            return existing_memories

        known_ids = {mem.get("id") for mem in existing_memories}
        additions: Dict[str, Dict] = {}
        try:
            placeholders = ",".join("?" * len(topics))
            rows = self.storage.conn.execute(
                "SELECT * FROM user_memories "
                f"WHERE topic IN ({placeholders}) "
                "ORDER BY relevance DESC",
                topics,
            ).fetchall()
        except Exception:
            logger.warning(
                "Topic sibling lookup failed.", exc_info=True
            )
            return existing_memories

        for row in rows:
            if len(additions) >= max_additions:
                break
            mem = self._dict_from_row(row)
            if mem.get("id") in known_ids or mem.get("id") in additions:
                continue
            additions[mem["id"]] = mem

        if additions:
            logger.info(
                f"Added {len(additions)} topic sibling memories"
                f" (topics: {topics[:3]}...) for consolidation context."
            )
            return existing_memories + list(additions.values())
        return existing_memories

    def _snap_topic(self, topic: str) -> str:
        """Snaps a proposed topic label onto the canonical vocabulary.

        Enforcement of the topic naming rules: the extraction LLM judges
        meaning, but label IDENTITY is framework-owned. When a proposed
        label is near-identical to an existing topic (embedding
        similarity >= topic_snap_min_similarity), the memory is stored
        under the existing exact string — keeping clusters whole for
        topic-sibling expansion and topic boosting, which match on exact
        label equality. Genuinely new subjects are admitted below the
        threshold.
        """
        if not topic or not self.topic_matcher_model:
            return topic
        try:
            all_topics, topic_vecs = self._get_topic_embeddings()
            if not all_topics or topic_vecs is None:
                return topic
            if topic in all_topics:
                return topic  # already canonical
            threshold = config.get(
                "user_profile.green_memories.topic_snap_min_similarity",
                0.8,
            )
            vec = next(self.topic_matcher_model.embed([topic]))
            sims = self._cosine_similarities(
                np.asarray(vec), topic_vecs
            )
            best_idx = int(np.argmax(sims))
            if sims[best_idx] >= threshold:
                canonical = all_topics[best_idx]
                logger.info(
                    "[GREEN] Topic '%s' snapped to canonical '%s'"
                    " (sim=%.2f)",
                    topic,
                    canonical,
                    sims[best_idx],
                )
                return canonical
        except Exception:
            logger.warning(
                "Topic snap lookup failed; keeping proposed label.",
                exc_info=True,
            )
        return topic

    def _consolidate_topic_vocabulary(self):
        """One-time mechanical consolidation of the topic vocabulary.

        Years of per-event extraction minted near-duplicate labels
        ("Interests"/"Interest", "Family Situation"/"Family"),
        fragmenting the exact-label clusters that topic-sibling expansion
        and topic boosting match on. This migration snaps every label
        onto the highest-count near-identical label (embedding similarity
        >= topic_snap_min_similarity) in SQLite and the vector store.
        Label identity only — memory text, status and relevance are never
        touched. Idempotent via a metadata flag; the runtime _snap_topic()
        keeps the vocabulary converged going forward, and the residual
        one-off tail ages out via relevance decay.
        """
        migration_flag = "topic_vocabulary_consolidated_v1"
        if self.storage.get_metadata(migration_flag) == "true":
            return
        if not self.topic_matcher_model:
            logger.info(
                "Topic vocabulary consolidation skipped: no topic matcher"
                " model available."
            )
            return

        try:
            rows = self.storage.conn.execute(
                "SELECT topic, COUNT(*) AS c FROM user_memories"
                " GROUP BY topic ORDER BY c DESC"
            ).fetchall()
        except Exception:
            logger.warning(
                "Topic vocabulary consolidation: label fetch failed.",
                exc_info=True,
            )
            return

        topics = [row[0] for row in rows]
        counts = {row[0]: row[1] for row in rows}
        if len(topics) < 2:
            self.storage.set_metadata(migration_flag, "true")
            return

        logger.info(
            f"Consolidating topic vocabulary: {len(topics)} distinct"
            " labels."
        )
        try:
            vectors = np.array(
                list(self.topic_matcher_model.embed(topics))
            )
            norms = np.linalg.norm(vectors, axis=1, keepdims=True)
            vectors = vectors / (norms + 1e-9)
            sim = vectors @ vectors.T

            threshold = config.get(
                "user_profile.green_memories.topic_snap_min_similarity",
                0.8,
            )
            # Greedy union-find: labels processed in a deterministic
            # canonical-preference order (more memories first, then
            # alphabetical); each snaps onto the most-similar label
            # EARLIER in that order above the threshold. Higher-count
            # labels win the role of canonical representative; equal
            # counts are broken alphabetically so the result is
            # reproducible across runs.
            order = sorted(
                range(len(topics)),
                key=lambda i: (-counts[topics[i]], topics[i]),
            )
            position = {idx: pos for pos, idx in enumerate(order)}
            parent = list(range(len(topics)))

            def find(i: int) -> int:
                while parent[i] != i:
                    parent[i] = parent[parent[i]]
                    i = parent[i]
                return i

            for i in order:
                best, best_sim = None, threshold
                for j in order:
                    if j == i or position[j] >= position[i]:
                        continue
                    s = float(sim[i, j])
                    if s >= best_sim:
                        best, best_sim = j, s
                if best is not None:
                    parent[find(i)] = find(best)

            # Label -> canonical root label (chains compressed).
            remap = {
                topics[i]: topics[find(i)]
                for i in range(len(topics))
                if find(i) != i
            }
            if not remap:
                logger.info(
                    "Topic vocabulary consolidation: no near-duplicate"
                    " labels found."
                )
                self.storage.set_metadata(migration_flag, "true")
                return

            affected_ids = self._apply_topic_relabel(remap)
            logger.info(
                "[GREEN] Topic vocabulary consolidated: %d labels snapped"
                " onto %d canonical ones; %d memories remapped. Examples:",
                len(remap),
                len(set(remap.values())),
                len(affected_ids),
            )
            for src, dst in list(remap.items())[:5]:
                logger.info(f"[GREEN]   '{src}' -> '{dst}'")

            self.storage.set_metadata(migration_flag, "true")

            # Invalidate the topic cache and reload the vocabulary.
            with self._topic_cache_lock:
                self._topic_cache = None
            self._refresh_topic_list()
        except Exception:
            logger.warning(
                "Topic vocabulary consolidation failed; will retry on next"
                " startup.",
                exc_info=True,
            )

    def _run_topic_migrations(self):
        """Background-thread body for the one-time topic vocabulary
        migrations, in dependency order: the near-duplicate label snap
        first, then the wide-ground bootstrap (which plans over the
        post-snap vocabulary). Each stage is flag-guarded and
        idempotent; a shutdown mid-run resumes on the next boot."""
        self._consolidate_topic_vocabulary()
        self._bootstrap_grounds()

    def _apply_topic_relabel(self, relabel_map: Dict[str, str]) -> List[str]:
        """Shared write path for topic re-labeling: one SQLite
        transaction for the topic column, then the affected memories are
        re-indexed in the vector store so the Chroma topic mirror stays
        in sync. Framework-owned writes only — never raw store surgery
        from callers. Returns the affected memory ids."""
        source_labels = list(relabel_map.keys())
        placeholders = ",".join("?" * len(source_labels))
        with self.storage.conn:
            affected = self.storage.conn.execute(
                "SELECT id, topic FROM user_memories"
                f" WHERE topic IN ({placeholders})",
                source_labels,
            ).fetchall()
            for src, dst in relabel_map.items():
                self.storage.conn.execute(
                    "UPDATE user_memories SET topic = ? WHERE topic = ?",
                    (dst, src),
                )
        affected_ids = [row[0] for row in affected]

        # Mirror the new labels into the vector store.
        if self.vector_storage and affected_ids:
            id_placeholders = ",".join("?" * len(affected_ids))
            with self.storage.conn:
                mem_rows = self.storage.conn.execute(
                    "SELECT * FROM user_memories"
                    f" WHERE id IN ({id_placeholders})",
                    affected_ids,
                ).fetchall()
            documents = [
                {
                    "page_content": self._normalize_memory_text(
                        mem["memory"]
                    ),
                    "metadata": self._with_ts_mirrors(
                        dict(self._dict_from_row(mem))
                    ),
                }
                for mem in mem_rows
            ]
            # Batch to keep chroma upserts bounded.
            batch = 200
            for start in range(0, len(documents), batch):
                self.vector_storage.add_documents(
                    documents[start:start + batch]
                )
            logger.info(
                f"[GREEN] Re-indexed {len(documents)} memories in the"
                " vector store with updated topics."
            )
        return affected_ids

    def _bootstrap_grounds(self):
        """One-time heal of the topic vocabulary's fragmentation into
        WIDE grounds (docs/architecture/green-memories-consolidation.md,
        "Wide grounds"). Years of per-event facet minting left ~1 topic per 2-3
        memories; the live store validated the shape (1,415 labels over
        2,961 memories, 78% minted exactly once).

        Two stages over the DISTINCT LABEL space (memory texts are
        never re-classified here — cross-ground strays stay reachable
        via the sweep's entity-anchor backstop):

        1. Mechanical wide-snap: labels backed by >=
           established_min_count memories are ESTABLISHED wide grounds;
           every other label snaps onto its nearest established ground
           at or above snap_min_similarity (pure module:
           framework.grounds_bootstrap). The snap direction always
           points at an established label, so the procedure is
           proliferation-proof by construction.
        2. LLM naming of the residue: unsnapped labels cluster among
           themselves; each cluster of >= 2 labels is named by the
           memory LLM (reuse an established ground / propose a new wide
           one / reject). Labels matching nothing keep their label.

        Writes go through _apply_topic_relabel (SQLite + vector mirror,
        logged, reversible — nothing is deleted). Idempotent via a
        metadata flag; a failed naming pass leaves the flag unset so
        the next startup retries (the already-applied snaps converge,
        never double-apply).
        """
        migration_flag = "grounds_bootstrap_v1"
        if self.storage.get_metadata(migration_flag) == "true":
            return
        if not self.topic_matcher_model:
            logger.info(
                "Grounds bootstrap skipped: no topic matcher model"
                " available."
            )
            return

        try:
            with self.storage.conn:
                rows = self.storage.conn.execute(
                    "SELECT topic, COUNT(*) AS c FROM user_memories"
                    " WHERE status = 'current' AND topic IS NOT NULL"
                    " AND TRIM(topic) != '' GROUP BY topic ORDER BY c DESC"
                ).fetchall()
            labels = {row[0]: row[1] for row in rows}
            if len(labels) < 2:
                self.storage.set_metadata(migration_flag, "true")
                return

            established_min_count = config.get(
                "user_profile.green_memories.grounds_bootstrap"
                ".established_min_count",
                5,
            )
            snap_min_similarity = config.get(
                "user_profile.green_memories.grounds_bootstrap"
                ".snap_min_similarity",
                0.6,
            )
            residue_cluster_min_similarity = config.get(
                "user_profile.green_memories.grounds_bootstrap"
                ".residue_cluster_min_similarity",
                0.7,
            )
            if not any(
                c >= established_min_count for c in labels.values()
            ):
                # Fresh/small store: nothing established to snap onto.
                # Mark done so it does not retry every boot; the runtime
                # snap + wide-ground minting contract keep the vocabulary
                # converged going forward.
                self.storage.set_metadata(migration_flag, "true")
                return

            order = sorted(labels, key=lambda label: (-labels[label], label))
            logger.info(
                "[GREEN] Grounds bootstrap: planning over %d distinct"
                " labels...",
                len(order),
            )
            vectors = np.array(
                list(self.topic_matcher_model.embed(order))
            )
            plan = plan_ground_bootstrap(
                labels,
                vectors,
                order,
                established_min_count=established_min_count,
                snap_min_similarity=snap_min_similarity,
                residue_cluster_min_similarity=residue_cluster_min_similarity,
            )

            relabel_map = plan["relabel_map"]
            if relabel_map:
                affected_ids = self._apply_topic_relabel(relabel_map)
                logger.info(
                    "[GREEN] Grounds bootstrap: %d facet labels snapped"
                    " onto %d established wide grounds; %d memories"
                    " re-labeled.",
                    len(relabel_map),
                    len(set(relabel_map.values())),
                    len(affected_ids),
                )
                with self._topic_cache_lock:
                    self._topic_cache = None
                self._refresh_topic_list()
            clusters = plan["residue_clusters"]
            logger.info(
                "[GREEN] Grounds bootstrap: %d residue cluster(s) for"
                " LLM naming (%d singleton labels keep their label).",
                len(clusters),
                len(plan["residue_singletons"]),
            )

            naming_map = self._name_ground_clusters(
                clusters, labels, plan["established"]
            )
            if naming_map is None:
                # Every naming batch failed — retry the whole pass on
                # the next startup (applied snaps converge, never
                # double-apply).
                logger.warning(
                    "[GREEN] Grounds bootstrap: residue naming failed"
                    " with all memory LLMs; will retry next startup."
                )
                return
            if naming_map:
                affected_ids = self._apply_topic_relabel(naming_map)
                logger.info(
                    "[GREEN] Grounds bootstrap: %d residue labels"
                    " re-homed onto named wide grounds; %d memories"
                    " re-labeled.",
                    len(naming_map),
                    len(affected_ids),
                )

            self.storage.set_metadata(migration_flag, "true")
            with self._topic_cache_lock:
                self._topic_cache = None
            self._refresh_topic_list()
        except Exception:
            logger.warning(
                "Grounds bootstrap failed; will retry on next startup.",
                exc_info=True,
            )

    def _name_ground_clusters(
        self,
        clusters: List[List[str]],
        label_counts: Dict[str, int],
        established: List[str],
    ) -> Optional[Dict[str, str]]:
        """LLM naming pass for residue label clusters. Returns
        {member label: wide ground}, or None when every batch failed
        (caller retries the whole bootstrap next startup). Partial
        failure applies the successful batches (fail-forward) and
        records a loss event for the failed ones.
        """
        if not clusters:
            return {}
        batch_size = config.get(
            "user_profile.green_memories.grounds_bootstrap"
            ".clusters_per_naming_call",
            15,
        )
        members_per_cluster = config.get(
            "user_profile.green_memories.grounds_bootstrap"
            ".members_per_cluster_in_prompt",
            15,
        )
        established_view = [
            {"label": label, "count": label_counts.get(label, 0)}
            for label in established
        ]
        naming_map: Dict[str, str] = {}
        failed_batches = 0
        for start in range(0, len(clusters), batch_size):
            batch = clusters[start:start + batch_size]
            batch_view = []
            for offset, members in enumerate(batch):
                shown = members[:members_per_cluster]
                batch_view.append(
                    {
                        "index": start + offset,
                        "members": [
                            {"label": label, "count": label_counts[label]}
                            for label in shown
                        ],
                    }
                )
            prompt = self.template_manager.render(
                "framework.green_memories.grounds_bootstrap_naming",
                {
                    "established_grounds": established_view,
                    "clusters": batch_view,
                },
            )

            def _task(llm, _prompt=prompt):
                return llm.chat(
                    chat_history=[{"role": "user", "content": _prompt}],
                    stream=False,
                )

            result, _provider_used = self._run_with_memory_llm(_task)
            if result is self._ALL_MEMORY_PROVIDERS_FAILED:
                failed_batches += 1
                self._record_processing_loss(
                    "grounds bootstrap: residue cluster naming batch"
                    f" {start // batch_size} failed with all memory"
                    " LLMs"
                )
                continue

            try:
                decisions = self._parse_ground_naming(result, batch)
            except ValueError:
                failed_batches += 1
                self._record_processing_loss(
                    "grounds bootstrap: residue cluster naming batch"
                    f" {start // batch_size} returned malformed output"
                )
                continue
            for cluster_index, ground in decisions.items():
                members = clusters[cluster_index]
                for label in members:
                    naming_map[label] = ground

        if failed_batches == 0:
            return naming_map
        if naming_map:
            logger.warning(
                "[GREEN] Grounds bootstrap: %d naming batch(es) failed;"
                " applying the successful ones (fail-forward).",
                failed_batches,
            )
            return naming_map
        return None

    @staticmethod
    def _parse_ground_naming(
        result: str, batch: List[List[str]]
    ) -> Dict[int, str]:
        """Mechanical validation of a naming batch's output. Raises
        ValueError on malformed JSON; individual decisions that fail the
        form guard (or name an unknown cluster) are rejected
        individually (logged), same fail-closed-per-item shape as the
        extraction validator."""
        text = result.strip() if isinstance(result, str) else ""
        if text.startswith("```"):
            text = text.strip("`")
            if text.startswith("json"):
                text = text[4:]
            text = text.strip()
        try:
            entries = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"naming output is not valid JSON: {exc}")
        if not isinstance(entries, list):
            raise ValueError("naming output is not a JSON array")

        decisions: Dict[int, str] = {}
        rejected = 0
        for entry in entries:
            if not isinstance(entry, dict):
                rejected += 1
                continue
            index = entry.get("cluster")
            ground = entry.get("ground")
            if entry.get("reject") is True or ground is None:
                continue  # explicit rejection: cluster keeps its labels
            if not isinstance(index, int) or not (
                0 <= index < len(batch)
            ):
                rejected += 1
                continue
            if not validate_proposed_ground(ground):
                rejected += 1
                continue
            decisions[index] = ground.strip()
        if rejected:
            logger.info(
                "[GREEN] Grounds bootstrap naming: %d malformed"
                " decision(s) rejected mechanically.",
                rejected,
            )
        return decisions

    def _deduplicate_existing_memories(self):
        """
        One-time process to find and consolidate duplicate memories.
        """
        migration_flag = "existing_memories_deduplicated_v1"
        if self.storage.get_metadata(migration_flag) == "true":
            return

        logger.info("Running one-time check for duplicate memories...")
        try:
            with self.storage.conn:
                cursor = self.storage.conn.cursor()
                cursor.execute("SELECT * FROM user_memories")
                all_memories_rows = cursor.fetchall()
                all_memories = [
                    self._dict_from_row(row) for row in all_memories_rows
                ]

            normalized_map = {}
            for mem in all_memories:
                normalized_text = self._normalize_memory_text(mem["memory"])
                if normalized_text not in normalized_map:
                    normalized_map[normalized_text] = []
                normalized_map[normalized_text].append(mem)

            memories_to_delete_ids = []
            memories_to_update = []
            total_duplicates_found = 0

            for _, duplicates in normalized_map.items():
                if len(duplicates) > 1:
                    total_duplicates_found += len(duplicates) - 1
                    # Sort by relevance to find the one to keep
                    duplicates.sort(
                        key=lambda m: m.get("relevance", 0), reverse=True
                    )
                    memory_to_keep = duplicates[0]
                    memories_to_remove = duplicates[1:]

                    # Consolidate relevance and source IDs
                    total_relevance_from_dupes = sum(
                        m.get("relevance", 0) for m in memories_to_remove
                    )

                    kept_source_ids = set(
                        memory_to_keep.get("source_message_ids") or []
                    )
                    for mem in memories_to_remove:
                        for msg_id in mem.get("source_message_ids") or []:
                            kept_source_ids.add(msg_id)

                    updated_relevance = (
                        memory_to_keep.get("relevance", 0)
                        + total_relevance_from_dupes
                    )
                    updated_source_ids_json = json.dumps(
                        list(kept_source_ids)
                    )

                    memories_to_update.append(
                        (
                            updated_relevance,
                            updated_source_ids_json,
                            memory_to_keep["id"],
                        )
                    )
                    memories_to_delete_ids.extend(
                        [m["id"] for m in memories_to_remove]
                    )

            if memories_to_delete_ids:
                logger.info(
                    f"Found {total_duplicates_found} duplicate memories to"
                    " consolidate."
                )
                with self.storage.conn:
                    cursor = self.storage.conn.cursor()
                    # Update the kept memories
                    cursor.executemany(
                        "UPDATE user_memories SET relevance = ?,"
                        " source_message_ids = ? WHERE id = ?",
                        memories_to_update,
                    )
                    # Delete the duplicates
                    placeholders = ",".join(
                        "?" for _ in memories_to_delete_ids
                    )
                    cursor.execute(
                        "DELETE FROM user_memories WHERE id IN"
                        f" ({placeholders})",
                        memories_to_delete_ids,
                    )

                if self.vector_storage:
                    self.vector_storage.delete(memories_to_delete_ids)
                    logger.info(
                        f"Deleted {len(memories_to_delete_ids)} duplicates"
                        " from vector store."
                    )

                self.storage.set_metadata("vector_db_needs_reset", "true")
                logger.info(
                    "Flagged vector DB for reset due to de-duplication."
                )
                self._invalidate_summary_caches()
            else:
                logger.info("No duplicate memories found.")

            self.storage.set_metadata(migration_flag, "true")
        except Exception as e:
            logger.error(
                f"Failed during one-time memory de-duplication: {e}"
            )

    def _dict_from_row(self, row: Any) -> Dict:
        """Converts a sqlite3.Row to a dictionary and parses JSON fields."""
        if not row:
            return {}
        memory = dict(row)
        for key in ["source_message_ids", "metadata"]:
            if memory.get(key) and isinstance(memory[key], str):
                try:
                    memory[key] = json.loads(memory[key])
                except json.JSONDecodeError:
                    logger.warning(
                        f"Could not decode JSON for key '{key}' in memory ID"
                        f" {memory.get('id')}"
                    )
                    memory[key] = None
        return memory

    @staticmethod
    def _with_ts_mirrors(metadata: Dict) -> Dict:
        """Attach the numeric epoch mirrors date-scoped retrieval
        filters on (Chroma range operators only work on numeric
        metadata; created_at anchors a memory to the conversation that
        produced it, which is the period it belongs to). Every vector
        write — full sync AND incremental upserts — must go through
        here, or the memory silently disappears from windowed
        retrieval (2026-12-05 Deep Recall incident: memories created
        after the last full sync carried no created_ts and were
        invisible to date-scoped search)."""
        for src, dst in (
            ("created_at", "created_ts"),
            ("last_updated", "updated_ts"),
        ):
            epoch = timestamp_to_epoch(metadata.get(src))
            if epoch is not None:
                metadata[dst] = epoch
        return metadata

    def _sync_profile_to_vector_store(
        self, progress_callback: Optional[Callable[[int, int], None]] = None
    ):
        import time

        """Clears and rebuilds the memory vector index from the profile.
        Embedding is batched so a host-side progress callback can
        follow along (3000 memories in one call would report nothing
        for minutes)."""
        if not self.vector_storage:
            logger.debug(
                "Vector storage not available, skipping profile sync."
            )
            return

        start_time = time.time()
        logger.info("Syncing user profile memories to vector store...")
        self.vector_storage.reset()  # Clear the collection

        cursor = self.storage.conn.cursor()
        cursor.execute("SELECT * FROM user_memories")
        all_memories = [self._dict_from_row(row) for row in cursor.fetchall()]

        if not all_memories:
            logger.info("No memories found in profile to index.")
            return

        documents_to_add = []
        for memory in all_memories:
            content = memory.get("memory", "")
            if not content:
                continue
            metadata = self._with_ts_mirrors(memory.copy())
            normalized_content = self._normalize_memory_text(content)
            documents_to_add.append(
                {"page_content": normalized_content, "metadata": metadata}
            )

        if documents_to_add:
            batch_size = 250
            for offset in range(0, len(documents_to_add), batch_size):
                batch = documents_to_add[offset:offset + batch_size]
                self.vector_storage.add_documents(batch)
                if progress_callback:
                    done = min(offset + batch_size, len(documents_to_add))
                    try:
                        progress_callback(done, len(documents_to_add))
                    except Exception:
                        logger.exception(
                            "Profile sync progress callback failed"
                        )
                logger.info(
                    f"Indexed {min(offset + batch_size, len(documents_to_add))}"
                    f" / {len(documents_to_add)} memories."
                )
            duration = time.time() - start_time
            logger.info(
                f"Successfully indexed {len(documents_to_add)}"
                " memories in vector store. Operation took"
                f" {duration:.2f} seconds."
            )

        # After a successful sync, clear the flag
        self.storage.set_metadata("vector_db_needs_reset", "false")
        logger.info("Vector DB sync complete. Cleared reset flag.")

    def _is_query_substantive(self, query: str) -> bool:
        """
        Uses spaCy to determine if a query is substantive enough for semantic search.
        A query is substantive if it contains at least one token that is a noun,
        proper noun, verb, or adjective. This helps filter out simple greetings
        or conversational filler.
        """
        # The query can be a multi-line context string. We only care about the last line.
        last_line = query.strip().split("\n")[-1]
        # Strip any "role: " prefix (e.g., "user: ") from the last line.
        actual_query = last_line.split(":", 1)[-1].strip()

        doc = self.nlp(actual_query)
        logger.info(
            f"Substantive check on query: '{actual_query}' (from last line:"
            f" '{last_line}')"
        )

        # Define parts of speech that we consider substantive for a query.
        substantive_pos = {"NOUN", "PROPN", "VERB", "ADJ"}
        for token in doc:
            logger.debug(f"  - Token: '{token.text}', POS: {token.pos_}")
            if token.pos_ in substantive_pos:
                logger.info(
                    f"Found substantive token '{token.text}' ({token.pos_})."
                    " Returning True."
                )
                return True
        # If no such token was found, the query is not substantive.
        logger.info("No substantive tokens found. Returning False.")
        return False

    # ------------------------------------------------------------
    # Standing profile summaries: cache + persistence.
    #
    # The narrative user profile (key memories) and the recent
    # memories timeline are pure derivations of the store, so they are
    # cached in memory AND persisted in storage metadata. Entries are
    # invalidated by the mutation helpers (never by batch accounting,
    # which misses bare reinforcements) and regenerated lazily on the
    # next getter call — each store state is summarized at most once.
    # The extraction pass (process_new_messages_for_update) reads the
    # PRE-batch profiles; the post-batch regeneration happens in the
    # callers' own getter calls (pybridge / ChatManager).
    # ------------------------------------------------------------
    _USER_PROFILE_SUMMARY_META_KEY = "green_user_profile_summary"
    _RECENT_MEMORIES_SUMMARY_META_KEY = "green_recent_memories_summary"
    _USER_PROFILE_SUMMARY_DIRTY_META_KEY = "green_user_profile_summary_dirty"
    _RECENT_MEMORIES_SUMMARY_DIRTY_META_KEY = (
        "green_recent_memories_summary_dirty"
    )
    _RECENT_MEMORIES_SUMMARY_TS_META_KEY = "green_recent_memories_summary_ts"

    def _load_summary_caches(self):
        """Seeds the summary caches from persisted metadata.

        Called at the end of __init__, after every init-time mutation
        (truncation, dedup, migrations, rescan) so dirty markers raised
        by any of them are honored. The persisted dirty markers also
        cover a crash between a mutation and the next regeneration.
        """
        try:
            self._cached_user_profile_summary = self.storage.get_metadata(
                self._USER_PROFILE_SUMMARY_META_KEY
            )
            self._cached_recent_memories_summary = self.storage.get_metadata(
                self._RECENT_MEMORIES_SUMMARY_META_KEY
            )
            self._user_profile_summary_cache_dirty = (
                self.storage.get_metadata(
                    self._USER_PROFILE_SUMMARY_DIRTY_META_KEY
                )
                == "1"
            )
            self._recent_memories_summary_cache_dirty = (
                self.storage.get_metadata(
                    self._RECENT_MEMORIES_SUMMARY_DIRTY_META_KEY
                )
                == "1"
            )
            if self._user_profile_summary_cache_dirty:
                logger.info(
                    "Persisted user profile summary is dirty; it will be"
                    " regenerated on next use."
                )
            if self._recent_memories_summary_cache_dirty:
                logger.info(
                    "Persisted recent memories summary is dirty; it will be"
                    " regenerated on next use."
                )
        except Exception:
            logger.warning(
                "Failed to load persisted profile summaries; they will be"
                " regenerated on demand.",
                exc_info=True,
            )

    def _invalidate_summary_caches(
        self, key_tier: bool = True, recent: bool = True
    ) -> None:
        """Marks the standing summaries dirty (in memory + persisted).

        Args:
            key_tier: a change affecting key-tier memories (creates,
                relevance changes, retracts, deletes) invalidates the
                narrative user profile summary, which ranks key memories
                by relevance.
            recent: a change affecting recency or content (creates, text
                updates, last_updated bumps, retracts, deletes)
                invalidates the recent memories timeline.
        """
        try:
            if key_tier:
                self._user_profile_summary_cache_dirty = True
                self.storage.set_metadata(
                    self._USER_PROFILE_SUMMARY_DIRTY_META_KEY, "1"
                )
            if recent:
                self._recent_memories_summary_cache_dirty = True
                self.storage.set_metadata(
                    self._RECENT_MEMORIES_SUMMARY_DIRTY_META_KEY, "1"
                )
        except Exception:
            logger.warning(
                "Failed to persist summary cache dirty markers.",
                exc_info=True,
            )

    def _memory_is_key(self, memory_id: str) -> bool:
        """Returns True if the memory belongs to the key tier.

        Conservative on lookup failure: returns True so the user profile
        cache is invalidated anyway.
        """
        try:
            cursor = self.storage.conn.execute(
                "SELECT memory_type FROM user_memories WHERE id = ?",
                (memory_id,),
            )
            row = cursor.fetchone()
            return bool(row) and row[0] == "key_memories"
        except Exception:
            return True

    def _recent_summary_is_stale(self) -> bool:
        """True if the persisted timeline is older than the max age.

        The timeline embeds RELATIVE timestamps ([2 days ago], ...), so
        a restored summary drifts out of accuracy with wall-clock time
        even when no memory changed. Bounding the age bounds the drift;
        only restarts beyond the max age pay one regeneration.
        """
        max_age_hours = config.get(
            "user_profile.green_memories"
            ".persisted_recent_summary_max_age_hours",
            12,
        )
        ts = self.storage.get_metadata(
            self._RECENT_MEMORIES_SUMMARY_TS_META_KEY
        )
        if not ts:
            return True
        try:
            generated_at = datetime.fromisoformat(ts)
        except ValueError:
            return True
        age = datetime.now(timezone.utc) - generated_at
        return age > timedelta(hours=max_age_hours)

    def generate_user_profile_summary(
        self, top_k: Optional[int] = None
    ) -> Optional[str]:
        """
        Generates a narrative summary of the user's profile using the LLM.

        This method fetches the most relevant key memories and asks the LLM to
        synthesize them into a coherent paragraph, prioritizing information
        based on relevance scores to resolve conflicts.

        Args:
            top_k: The number of top key memories to use for the summary.

        Returns:
            A string containing the narrative user profile, or None if no
            memories exist.
        """
        # TODO: Boot-time memory prep is split between pybridge.create_app()
        # (`generate_user_profile_summary`) and ChatManager.__init__()
        # (`generate_recent_memories_summary`). Consider centralising later.
        if (
            not self._user_profile_summary_cache_dirty
            and self._cached_user_profile_summary is not None
        ):
            logger.debug("Serving cached user profile summary.")
            return self._cached_user_profile_summary

        logger.info("Generating narrative user profile...")

        def _task(llm) -> Optional[str]:
            context_window = llm.get_context_window() or 4096

            if top_k is None:
                if context_window <= 8000:
                    actual_top_k = 30
                elif context_window <= 32768:
                    actual_top_k = 40
                else:
                    actual_top_k = 60

                logger.info(
                    "Selected memory LLM context window is %d, setting"
                    " top_k for profile summary to %d",
                    context_window,
                    actual_top_k,
                )
            else:
                actual_top_k = top_k

            key_memories = self.get_key_memories(limit=actual_top_k)

            if not key_memories:
                logger.info(
                    "No key memories found to generate a profile summary."
                )
                return None

            formatted_memories = [
                f"- {mem['memory']} (Relevance: {mem['relevance']:.2f})"
                for mem in key_memories
            ]
            memories_text = "\n".join(formatted_memories)

            user_prompt = self.template_manager.render(
                "framework.green_memories.generate_user_profile",
                {"memories_text": memories_text},
            )

            return llm.chat(
                chat_history=[{"role": "user", "content": user_prompt}],
                stream=False,
                reasoning_effort=self._memory_reasoning_effort(llm),
            )

        result, provider_used = self._run_with_memory_llm(_task)

        if result is self._ALL_MEMORY_PROVIDERS_FAILED:
            logger.error(
                "User profile summary could not be generated with any"
                " configured memory LLM."
            )
            # Leave the dirty flag set so the next call retries.
            return "User profile couldn't be generated"

        if result is not None:
            logger.info(
                "Generated user profile summary via %s: %s...",
                provider_used,
                result[:150],
            )
            self._cached_user_profile_summary = result
            self._user_profile_summary_cache_dirty = False
            try:
                self.storage.set_metadata(
                    self._USER_PROFILE_SUMMARY_META_KEY, result
                )
                self.storage.set_metadata(
                    self._USER_PROFILE_SUMMARY_DIRTY_META_KEY, "0"
                )
            except Exception:
                logger.warning(
                    "Failed to persist user profile summary.",
                    exc_info=True,
                )
        else:
            # Empty key store: a valid state, nothing to regenerate until
            # a mutation marks the cache dirty again.
            self._user_profile_summary_cache_dirty = False

        return result

    def generate_recent_memories_summary(
        self, top_k: Optional[int] = None
    ) -> Optional[str]:
        """
        Generates a recent timeline of events and open threads from the most
        recently updated memories.

        This method fetches the most recently updated memories and asks the LLM
        to select and compress them into a chronological event chain (newest
        first) plus a list of pending/open items, so the assistant can resume
        previous conversations with accurate state.

        Args:
            top_k: The number of top recent memories to consider.

        Returns:
            A string containing the timeline, or None if no memories exist.
        """
        if (
            not self._recent_memories_summary_cache_dirty
            and self._cached_recent_memories_summary is not None
            and not self._recent_summary_is_stale()
        ):
            logger.debug("Serving cached recent memories summary.")
            return self._cached_recent_memories_summary

        logger.info("Generating recent memories summary...")

        def _task(llm) -> Optional[str]:
            context_window = llm.get_context_window() or 4096

            if top_k is None:
                if context_window <= 8000:
                    actual_top_k = 30
                elif context_window <= 32768:
                    actual_top_k = 40
                else:
                    actual_top_k = 60

                logger.info(
                    "Selected memory LLM context window is %d, setting"
                    " top_k for recent memories summary to %d",
                    context_window,
                    actual_top_k,
                )
            else:
                actual_top_k = top_k

            query = (
                "SELECT * FROM user_memories WHERE status = 'current'"
                " ORDER BY created_at DESC"
            )
            params: tuple = ()

            if actual_top_k is not None:
                query += " LIMIT ?"
                params += (actual_top_k,)

            cursor = self.storage.conn.cursor()
            cursor.execute(query, params)
            recent_memories = [
                self._dict_from_row(row) for row in cursor.fetchall()
            ]

            if not recent_memories:
                logger.info(
                    "No recent memories found to generate a summary."
                )
                return None

            formatted_memories = []
            for mem in recent_memories:
                memory_text = mem['memory']
                # Single [last-mentioned] stamp: the timeline only needs
                # recency markers, not first-seen (the old dual stamp fed
                # the retired recurring() aggregation).
                last_updated_terse = format_relative_time_terse(
                    mem.get('last_updated')
                )
                if last_updated_terse:
                    formatted_memories.append(
                        f"- [{last_updated_terse}] {memory_text}"
                    )
                else:
                    formatted_memories.append(f"- {memory_text}")

            memories_text = "\n".join(formatted_memories)

            user_prompt = self.template_manager.render(
                "framework.green_memories.generate_recent_memories",
                {"memories_text": memories_text},
            )

            return llm.chat(
                chat_history=[{"role": "user", "content": user_prompt}],
                stream=False,
                reasoning_effort=self._memory_reasoning_effort(llm),
            )

        result, provider_used = self._run_with_memory_llm(_task)

        if result is self._ALL_MEMORY_PROVIDERS_FAILED:
            logger.error(
                "Recent memories summary could not be generated with any"
                " configured memory LLM."
            )
            # Leave the dirty flag set so the next call retries.
            return "Recent memories summary couldn't be generated"

        if result is not None:
            logger.info(
                "Generated recent memories summary via %s: %s...",
                provider_used,
                result[:150],
            )
            self._cached_recent_memories_summary = result
            self._recent_memories_summary_cache_dirty = False
            try:
                self.storage.set_metadata(
                    self._RECENT_MEMORIES_SUMMARY_META_KEY, result
                )
                self.storage.set_metadata(
                    self._RECENT_MEMORIES_SUMMARY_DIRTY_META_KEY, "0"
                )
                self.storage.set_metadata(
                    self._RECENT_MEMORIES_SUMMARY_TS_META_KEY,
                    datetime.now(timezone.utc).isoformat(),
                )
            except Exception:
                logger.warning(
                    "Failed to persist recent memories summary.",
                    exc_info=True,
                )
        else:
            # Empty store: a valid state, nothing to regenerate until a
            # mutation marks the cache dirty again.
            self._recent_memories_summary_cache_dirty = False

        return result

    def get_key_memories(
        self,
        limit: Optional[int] = None,
        low_pass_filter: Optional[bool] = True,
    ) -> List[Dict]:
        """
        Returns a flat list of key memories from the database, optionally limited.
        Key memories are sorted by relevance in descending order.
        """
        query = (
            "SELECT * FROM user_memories WHERE memory_type = 'key_memories'"
            " AND status = 'current' AND relevance >= ? ORDER BY relevance"
            " DESC"
        )
        if low_pass_filter:
            params = (MIN_RELEVANCE_THRESHOLD,)
        else:
            params = ()

        if limit is not None:
            query += " LIMIT ?"
            params += (limit,)

        cursor = self.storage.conn.cursor()
        cursor.execute(query, params)
        return [self._dict_from_row(row) for row in cursor.fetchall()]

    def is_empty(self) -> bool:
        """Checks if the user profile contains any memories."""
        try:
            cursor = self.storage.conn.cursor()
            # We just need to know if at least one row exists.
            cursor.execute("SELECT 1 FROM user_memories LIMIT 1")
            return cursor.fetchone() is None
        except Exception as e:
            logger.error(f"Failed to check if profile is empty: {e}")
            return False  # Safer to assume not empty on error

    def get_all_topics(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> List[str]:
        """Retrieves a unique list of topics from the user_memories
        table, optionally scoped to the period the memories were
        created in. Bare dates cover the whole day; bounds filter on
        the numeric created_ts mirror (Chroma metadata written by
        _with_ts_mirrors); SQLite filters on the ISO created_at string.
        """
        start_dt = resolve_epoch_bound(start_date, is_end=False)
        end_dt = resolve_epoch_bound(end_date, is_end=True)
        sql = "SELECT DISTINCT topic FROM user_memories WHERE status = 'current'"
        params: List[Any] = []
        if start_dt is not None:
            sql += " AND date(created_at) >= date(?)"
            params.append(start_date)
        if end_dt is not None:
            sql += " AND date(created_at) <= date(?)"
            params.append(end_date)
        try:
            with self.storage.conn:
                cursor = self.storage.conn.cursor()
                cursor.execute(sql, params)
                topics = [row[0] for row in cursor.fetchall()]
                return topics
        except Exception as e:
            logger.error(f"Failed to retrieve memory topics: {e}")
            return []

    def _refresh_topic_list(self) -> None:
        """Re-reads the topic vocabulary from the DB and invalidates the
        topic-embedding cache (rebuilt lazily on the next retrieval).
        Single mutation point for the topic vocabulary."""
        self.all_topics = self.get_all_topics()
        self._topic_cache = None

    def _get_topic_embeddings(
        self,
    ) -> Tuple[List[str], Optional[np.ndarray]]:
        """Returns the topic vocabulary with lazily-computed cached
        embeddings, index-aligned."""
        with self._topic_cache_lock:
            if self._topic_cache is not None:
                return self._topic_cache
        if not self.topic_matcher_model or not self.all_topics:
            return self.all_topics, None
        try:
            vectors = np.array(
                list(self.topic_matcher_model.embed(self.all_topics))
            )
        except Exception as e:
            logger.error(f"Failed to embed topic labels: {e}")
            return self.all_topics, None
        with self._topic_cache_lock:
            if self._topic_cache is None:
                self._topic_cache = (list(self.all_topics), vectors)
        return self._topic_cache

    @staticmethod
    def _cosine_similarities(
        vector: np.ndarray, matrix: np.ndarray
    ) -> np.ndarray:
        """Cosine similarity of one vector against each row of a matrix."""
        norm_vector = np.linalg.norm(vector)
        norms = np.linalg.norm(matrix, axis=1)
        return (matrix @ vector) / (norms * norm_vector + 1e-9)

    def get_relevant_topics_for_context(
        self,
        context: str,
        max_topics: int = 5,
        min_similarity: float = 0.2,
    ) -> List[str]:
        """
        Identifies relevant memory topics for a given conversation context
        using semantic similarity, bounded by rank: the top `max_topics`
        most similar labels above `min_similarity` (see scoring_config for
        why rank, not a fixed threshold).
        """
        if not self.topic_matcher_model:
            return []

        all_topics, topic_vecs = self._get_topic_embeddings()
        if not all_topics or topic_vecs is None:
            return []

        logger.info("Checking relevant topics...")

        try:
            # Generate embedding (returns a generator)
            context_vec = next(self.topic_matcher_model.embed([context]))

            # Calculate Cosine Similarity: (A . B) / (||A|| * ||B||)
            similarities = self._cosine_similarities(context_vec, topic_vecs)

            order = np.argsort(similarities)[::-1][:max_topics]
            relevant_topics = [
                all_topics[i]
                for i in order
                if similarities[i] > min_similarity
            ]

            return relevant_topics
        except Exception as e:
            logger.error(
                f"Failed to determine relevant topics via embeddings: {e}"
            )
            return []

    def get_topics_similar_to_label(
        self,
        label: str,
        max_topics: int = 10,
        min_similarity: float = 0.2,
    ) -> List[str]:
        """Maps a free-form, generated session-topic label onto stored
        memory topic labels via embedding similarity (top `max_topics`
        above `min_similarity`), so phrasing drift ("cooking pasta" vs
        "cooking") still hits. The session topic itself is generated by
        the chat manager's background classifier — this is only the
        retrieval-time mapping, never the source of the state (selection
        from the vocabulary cannot abstain)."""
        if not label:
            return []
        if not self.topic_matcher_model:
            return [label] if label in self.all_topics else []
        all_topics, topic_vecs = self._get_topic_embeddings()
        if not all_topics or topic_vecs is None:
            return [label] if label in self.all_topics else []
        try:
            label_vec = next(self.topic_matcher_model.embed([label]))
            similarities = self._cosine_similarities(label_vec, topic_vecs)
            order = np.argsort(similarities)[::-1][:max_topics]
            return [
                all_topics[i]
                for i in order
                if similarities[i] > min_similarity
            ]
        except Exception as e:
            logger.error(f"Failed to match session topic label: {e}")
            return []

    def _normalize_memory_text(self, text: str) -> str:
        """Cleans and normalizes memory text using spaCy for better duplicate detection."""
        text = text.lower()  # Lowercase first
        doc = self.nlp(text)
        normalized_tokens = []
        for token in doc:
            if (
                not token.is_stop
                and not token.is_punct
                and token.text.lower() not in STOPWORDS
            ):
                normalized_tokens.append(token.lemma_)  # Use lemma (base form)
        normalized_text = " ".join(normalized_tokens).strip()
        return (
            normalized_text if normalized_text else text
        )  # Fallback to original if empty

    def count_memories_in_window(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> int:
        """Number of current memories created within the window. The
        mechanical density fact that drives adaptive top_k for
        date-scoped memory retrieval."""
        start_dt = resolve_date_bound(start_date, is_end=False)
        end_dt = resolve_date_bound(end_date, is_end=True)
        # SQLite has no numeric created_ts column: that mirror lives in
        # vector-store metadata only. The relational route filters on
        # the ISO created_at string (day-level precision, same as
        # get_all_topics).
        sql = "SELECT COUNT(*) FROM user_memories WHERE status = 'current'"
        params: List[Any] = []
        if start_dt is not None:
            sql += " AND date(created_at) >= date(?)"
            params.append(start_date)
        if end_dt is not None:
            sql += " AND date(created_at) <= date(?)"
            params.append(end_date)
        try:
            with self.storage.conn:
                cursor = self.storage.conn.cursor()
                cursor.execute(sql, params)
                return cursor.fetchone()[0]
        except Exception as e:
            logger.error(f"Failed to count memories in window: {e}")
            return 0

    def get_relevant_memories(
        self,
        query: str,
        top_k: Optional[int] = None,
        exclude_ids: Optional[List[str]] = None,
        topic_boost: bool = True,
        session_topic: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> List[Dict]:
        """
        Finds memories relevant to the user's query using a hybrid approach.
        It combines the most important 'key memories' (reflex) with memories
        found via semantic search (contextual).

        Args:
            session_topic: optional assistant-evaluated topic for the current
                conversation (decaying session state maintained by the chat
                manager). Boosts memories whose topic matches it, on top of
                the instant query-side topic matching.
            start_date/end_date: optional period bounds ("YYYY-MM-DD" or
                full ISO) on the memory's creation date — candidates are
                ranked WITHIN the period, not globally. This is the
                instrument for period-recall queries ('what happened in
                September'): a month's salient events are a few dozen
                memories, not thousands of messages.
        """
        relevant_topics = []
        if topic_boost:
            relevant_topics = self.get_relevant_topics_for_context(
                query,
                max_topics=self.scoring_config["topic_boost_max_topics"],
                min_similarity=self.scoring_config[
                    "topic_boost_min_similarity"
                ],
            )
            if relevant_topics:
                logger.info(
                    "Identified relevant topics via semantic search:"
                    f" {relevant_topics}"
                )

        session_topic_hits: List[str] = []
        if topic_boost and session_topic:
            session_topic_hits = self.get_topics_similar_to_label(
                session_topic,
                max_topics=self.scoring_config[
                    "topic_boost_max_session_topics"
                ],
                min_similarity=self.scoring_config[
                    "topic_boost_min_similarity"
                ],
            )
            if session_topic_hits:
                logger.info(
                    f"Session topic '{session_topic}' maps to stored"
                    f" topics: {session_topic_hits}"
                )
        if not self.vector_storage:
            raise RuntimeError(
                "Vector storage is required for memory retrieval."
            )

        if not self._is_query_substantive(query):
            logger.info(
                "Query is not substantive, skipping contextual memory"
                " retrieval."
            )
            return []

        if top_k is None:
            # Dynamically determine top_k for memories based on context window
            if self.context_window <= 4096:
                top_k = 6
            elif self.context_window <= 8000:
                top_k = 10
            elif self.context_window <= 32768:
                top_k = 15
            else:
                top_k = 20  # More for very large contexts
            logger.info(
                f"Context window is {self.context_window}, dynamically setting"
                f" top_k for memories to {top_k}"
            )

        try:
            # Fetch more results initially to allow for re-ranking
            initial_results_count = top_k * 3
            logger.info(
                f"Performing semantic search to find the best {top_k}"
                f" contextual memories (fetching {initial_results_count}"
                f" candidates) with query: '{query}'"
            )

            # Build the filter dynamically to support multiple conditions.
            filter_conditions = []

            # Period bounds: numeric epoch mirror only — Chroma range
            # operators cannot work on the ISO-string created_at. The
            # creation date anchors a memory to the conversation that
            # produced it.
            start_ts = resolve_epoch_bound(start_date, is_end=False)
            end_ts = resolve_epoch_bound(end_date, is_end=True)
            if start_ts is not None:
                filter_conditions.append({"created_ts": {"$gte": start_ts}})
            if end_ts is not None:
                filter_conditions.append({"created_ts": {"$lte": end_ts}})

            # Exclude IDs from reflex memories and any initially passed IDs.
            if exclude_ids is not None and exclude_ids:
                filter_conditions.append({"id": {"$nin": exclude_ids}})

            # ChromaDB requires a logical operator ($and, $or) for multiple filters.
            if len(filter_conditions) > 1:
                filter_dict = {"$and": filter_conditions}
            elif filter_conditions:
                filter_dict = filter_conditions[0]
            else:
                filter_dict = None

            results_with_distances = self.vector_storage.search_with_scores(
                query,
                limit=initial_results_count,
                filter_dict=filter_dict,
                start_ts=start_ts,
                end_ts=end_ts,
                ts_key="created_ts",
            )

            if not results_with_distances:
                return []

            ranked_memories = []
            pruned_count = 0
            exempt_count = 0
            for doc, score in results_with_distances:
                memory = doc.get("metadata", {})
                memory_type = memory.get("memory_type")
                memory_status = memory.get("status", "current")
                relevance = memory.get("relevance", 1.0)
                memory_topic = memory.get("topic")
                last_updated_str = memory.get("last_updated")

                if memory_type == "key_memories":
                    relevance *= self.scoring_config["key_memory_boost"]

                # Topic boosts (multiplicative, weights in scoring_config):
                # the assistant-evaluated session topic is the stable
                # anchor; query-matched topics react instantly to the
                # latest turn.
                topic_boost_mult = 1.0
                if (
                    session_topic_hits
                    and memory_topic in session_topic_hits
                ):
                    topic_boost_mult += self.scoring_config[
                        "topic_boost_assistant_weight"
                    ]
                if relevant_topics and memory_topic in relevant_topics:
                    topic_boost_mult += self.scoring_config[
                        "topic_boost_query_weight"
                    ]
                if topic_boost_mult > 1.0:
                    relevance *= topic_boost_mult
                    logger.debug(
                        f"Boosting memory {memory.get('id')} (topic:"
                        f" {memory_topic}, x{topic_boost_mult:.2f})"
                    )

                # Score-space contract (vector_base): the collection
                # stores unit-normalized vectors under squared L2, so
                # this recovers the true cosine similarity in [-1, 1].
                semantic_score = self.vector_storage.similarity_from_distance(
                    score
                )

                # GREEN 2.0 §7.1 — semantic-only injection floor (weak gate,
                # strong ordering): applied BEFORE boosts and the combined
                # score, so importance/recency can no longer carry unrelated
                # memories into the injection block. Gated by the circuit
                # breaker: a sustained 100% prune is a score-space defect,
                # not a weak gate doing its job — fail open instead.
                # Lexical-coverage exemption: a candidate the fusion layer
                # anchored on the query's rare content terms is related by
                # construction, not noise — the floor does not apply to it.
                if self._floor_breaker.active:
                    lex_cov = float(memory.get("_lexical_cov") or 0.0)
                    if semantic_score < self.scoring_config["semantic_floor"]:
                        if (
                            lex_cov
                            < self.scoring_config[
                                "floor_lexical_exemption"
                            ]
                        ):
                            pruned_count += 1
                            continue
                        exempt_count += 1

                base_score = (
                    semantic_score * (1 - self.scoring_config["relevance_weight"])
                ) + (relevance * self.scoring_config["relevance_weight"])

                # Calculate and apply recency boost
                recency_boost = 1.0
                if last_updated_str:
                    try:
                        last_updated_dt = datetime.fromisoformat(
                            last_updated_str
                        )
                        time_delta = datetime.now(
                            timezone.utc
                        ) - last_updated_dt
                        hours_since_update = time_delta.total_seconds() / 3600
                        recency_boost = 1 + (
                            self.scoring_config["max_recency_boost"] - 1
                        ) * math.exp(
                            -self.scoring_config["recency_decay_rate"]
                            * hours_since_update
                        )
                    except (ValueError, TypeError):
                        logger.warning(
                            f"Could not parse last_updated timestamp: {last_updated_str}"
                        )

                combined_score = base_score * recency_boost

                # Demote past memories in ranking so current ones are preferred.
                if memory_status == "past":
                    combined_score *= self.scoring_config[
                        "past_memory_penalty"
                    ]  # Apply a penalty

                # Severely demote retracted/wrong memories — they stay in the
                # vector store for duplicate detection but should almost never
                # surface in conversation context.
                elif memory_status == "wrong":
                    combined_score *= self.scoring_config[
                        "wrong_memory_penalty"
                    ]

                ranked_memories.append(
                    (memory, combined_score, semantic_score)
                )

            transition = self._floor_breaker.record(
                pruned_count, len(results_with_distances)
            )
            if transition == "fail_open":
                logger.critical(
                    "SEMANTIC FLOOR DISABLED (fail-open): %d consecutive"
                    " retrievals pruned 100%% of their candidates. The"
                    " score space is almost certainly broken (formula"
                    " vs metric/normalization mismatch — see the"
                    " score-space contract in"
                    " framework/storage/vector_base.py). The floor is"
                    " skipped until a retrieval keeps at least one"
                    " candidate.",
                    self._floor_breaker._streak_limit,
                )
            elif transition == "restored":
                logger.info(
                    "Semantic floor restored: a retrieval kept"
                    " candidates again."
                )
            if pruned_count:
                exempt_note = (
                    f" ({exempt_count} lex-exempt kept)"
                    if exempt_count else ""
                )
                logger.info(
                    f"Semantic floor {self.scoring_config['semantic_floor']}"
                    f" pruned {pruned_count}/{len(results_with_distances)}"
                    f" contextual candidates{exempt_note}"
                )

            ranked_memories.sort(key=lambda x: x[1], reverse=True)

            selected = ranked_memories[:top_k]
            semantic_memories = [
                memory for memory, _combined, _semantic in selected
            ]

            # Injection trace (memory.injection.trace): one compact INFO
            # line per retrieval listing what made the block with its
            # semantic (floor-side) and combined (order-side) scores.
            # The observability surface for tuning the floor: sustained
            # tail entries with sem just above the floor, or top entries
            # with sem far below it, are the floor's tuning signals.
            if self.scoring_config.get("trace"):
                parts = [
                    f"{str(m.get('topic'))[:28]}"
                    f"[{str(m.get('status'))[:7]}]"
                    f" sem={sem:.2f} cmb={cmb:.2f}"
                    for m, cmb, sem in selected
                ]
                logger.info(
                    "CONTEXTUAL INJECTION (floor=%.2f, kept %d/%d): %s",
                    self.scoring_config["semantic_floor"],
                    len(selected),
                    len(results_with_distances),
                    ", ".join(parts) if parts else "(none)",
                )

            # Prefix past memories that make it into the top results for clarity.
            for memory in semantic_memories:
                if memory.get("status") == "past":
                    memory["memory"] = (
                        "PAST EVENT:"
                        f" \"{memory['memory']}\""
                    )
                elif memory.get("status") == "wrong":
                    memory["memory"] = (
                        "RETRACTED MEMORY (hallucinated or misinterpreted):"
                        f" \"{memory['memory']}\""
                    )

                # Format dates for display
                for key in ["created_at", "last_updated"]:
                    if memory.get(key):
                        try:
                            dt_obj = datetime.fromisoformat(memory[key])
                            memory[f"{key}_formatted"] = dt_obj.strftime(
                                "%Y-%m-%d %H:%M"
                            )
                        except (ValueError, TypeError):
                            logger.warning(
                                "Could not parse date string for"
                                f" {key}: {memory[key]}"
                            )
                            memory[f"{key}_formatted"] = None

            return semantic_memories

        except Exception as e:
            logger.error(
                f"Vector search for memories failed: {e}. Returning empty"
                " list."
            )
            return []

    def get_turn_counter(self) -> int:
        """Retrieves the persisted turn counter for memory decay."""
        with self._db_lock:
            value = self.storage.get_metadata("profile_decay_turn_counter")
        if value:
            logger.info(f"Loaded persisted turn counter: {value}")
            return int(value)
        return 0

    def save_turn_counter(self, count: int):
        """Saves the turn counter for memory decay."""
        with self._db_lock:
            self.storage.set_metadata("profile_decay_turn_counter", str(count))

    def reset_turn_counter(self):
        """Resets the persisted turn counter to 0."""
        with self._db_lock:
            self.storage.set_metadata("profile_decay_turn_counter", "0")

    def process_new_messages_for_update(
            self, progress_callback=None, max_progress=100):
        """
        Fetches all new messages since the last update and consolidates
        them into persistent memories via two-phase processing:

        Phase A — holistic candidate extraction: the whole batch is
        rendered as one pruned conversation view and extracted in a
        single LLM call (budget-bound chunked fallback when the batch
        exceeds the memory LLM's context budget). Intra-batch
        supersession resolves at extraction time.

        Phase B — per-candidate assimilation: every candidate goes
        through the store-safe decision path
        (_extract_and_assimilate_memory).

        Progress: when ``progress_callback`` is given it is called as
        ``progress_callback(progress, report)`` where ``progress`` is
        scaled 0..max_progress (monotonic, anchored on chunks — the
        only stable denominator) and ``report`` describes the current
        unit of work:

        - ``phase``: ``"extraction"`` (Phase A of a chunk),
          ``"assimilation"`` (Phase B, per candidate) or
          ``"chunk_done"`` (a chunk with no candidates — closes its
          progress span).
        - ``chunk`` / ``chunks``: 1-based chunk index and chunk total.
        - ``candidate`` / ``candidates``: 1-based candidate index and
          the chunk's candidate count (assimilation only).

        Durability: the processed timestamp advances AHEAD of
        processing, per chunk. Any failure can only skip work forward
        (a skipped chunk or candidate is recorded in the
        processing-health ledger) — the pipeline can never get stuck,
        never re-processes, never blocks on a poison candidate. Worst
        case per interruption: one chunk of conversation goes
        unconsolidated.
        """
        # Interruption accounting FIRST: a previous run that never
        # completed (crash/kill) left the in-progress flag set; convert
        # it into a ledger loss event, then mark this run open.
        self._open_processing_run()

        # Supersession sweep prefix: drain queued sweep events in
        # bounded batches BEFORE the new-messages pipeline (the sweep is
        # fail-forward and never blocks it). Runs even when there are no
        # new messages — a recorded reversal must be swept regardless.
        # The same queue is processed AGAIN at the run's end (suffix),
        # so events recorded by this run's Phase B decisions are swept
        # in the same run instead of waiting for the next boot.
        def _sweep_reporter(at_progress):
            """Mechanical progress hook: the sweep's judgment calls are
            LLM work; without a report the startup bar would sit frozen
            for tens of seconds on local models. Optional ``judged``/
            ``pool`` carry candidate-level progress (the real unit of
            work; it persists across boots via the event queue so the
            label can show a drain advancing rather than repeating);
            ``resumed`` marks the first report of an event that already
            had persisted progress."""
            def _report(event_idx, events_total, judged=None, pool=None,
                        resumed=False):
                if progress_callback:
                    payload = {
                        "phase": "sweep",
                        "event": event_idx + 1,
                        "events": events_total,
                    }
                    if judged is not None:
                        payload["judged"] = judged
                    if pool is not None:
                        payload["pool"] = pool
                    if resumed:
                        payload["resumed"] = True
                    progress_callback(at_progress, payload)
            return _report

        try:
            self._process_sweep_events(report_event=_sweep_reporter(0))
        except Exception:
            logger.warning(
                "[GREEN] Sweep processing failed; continuing with the"
                " consolidation pipeline.",
                exc_info=True,
            )

        last_timestamp = self.storage.get_metadata(
            "profile_last_processed_timestamp"
        )
        logger.info(
            "Starting profile update. Checking for messages since:"
            f" {last_timestamp}"
        )

        # Fetch all messages since the last processed timestamp
        new_messages = self.chat_memory.storage.get_messages_since(
            last_timestamp
        )

        if not new_messages:
            logger.info("No new messages to process for profile update.")
            self._close_processing_run()
            return

        logger.info(f"Found {len(new_messages)} new messages to process.")

        # Group messages into user/assistant turns. Turns whose
        # assistant message carries a digest trail record are
        # excluded (see group_extraction_turns): the digest is derived
        # from this very memory store, and re-assimilating it would let
        # GREEN extract memories from its own output.
        conversation_turns, skipped_trail_turns = group_extraction_turns(
            new_messages
        )
        if skipped_trail_turns:
            logger.info(
                "Skipped %d turn(s) carrying derived trail records"
                " (derived content — never re-assimilated).",
                skipped_trail_turns,
            )

        if not conversation_turns:
            logger.info(
                "No complete user/assistant turns found in new messages."
            )
            # Update timestamp anyway to avoid reprocessing these single messages
            self.storage.set_metadata(
                "profile_last_processed_timestamp",
                new_messages[-1].get("timestamp"),
            )
            self._close_processing_run()
            return

        logger.info(
            f"Processing {len(conversation_turns)} new conversation turns."
        )

        # Standing context about the user for the extraction LLM. The
        # profile is synthesized from the store as it stands BEFORE this
        # batch (it is regenerated by the callers after processing), so
        # there is no within-batch self-feedback. It lets the extraction
        # LLM interpret the conversation (pronouns, roles, ongoing
        # projects) instead of judging each snippet cold.
        user_profile_summary = self._safe_generate_profile(
            self.generate_user_profile_summary,
            "user profile summary",
        )

        session_update_counts = {}  # Track updates per memory_id in this session
        blacklisted_providers = set()  # Track failed providers to skip them
        # Aggregated loss accounting for this run (recorded once at the
        # end — a crash mid-run is accounted by the interrupted-run
        # event of the next _open_processing_run instead).
        run_loss = {"chunks": 0, "chunk_turns": 0, "candidates": 0}

        def _report_progress(phase, chunk_idx, cand_done=0, cand_total=0):
            """Chunk-anchored monotonic progress.

            Extraction of chunk N reserves a fixed share of the chunk's
            span; assimilating its candidates advances through the rest.
            The denominator is the chunk count, which is stable upfront —
            candidate totals are per-chunk (known only after Phase A) and
            never inflate the global estimate.
            """
            if not progress_callback:
                return
            chunk_completed = chunk_idx - 1
            if phase == "chunk_done":
                fraction = chunk_completed + 1.0
            elif phase == "extraction":
                fraction = chunk_completed + _PROGRESS_EXTRACTION_SHARE
            elif cand_total:
                fraction = (
                    chunk_completed
                    + _PROGRESS_EXTRACTION_SHARE
                    + (1 - _PROGRESS_EXTRACTION_SHARE)
                    * (cand_done / cand_total)
                )
            else:
                fraction = chunk_completed + 1.0
            progress = int(
                min(fraction / max(chunks_total, 1), 1.0) * max_progress
            )
            report = {
                "phase": phase,
                "chunk": chunk_idx,
                "chunks": chunks_total,
            }
            if phase == "assimilation":
                report["candidate"] = cand_done
                report["candidates"] = cand_total
            progress_callback(progress, report)
        # Budget-bound chunking: the ONLY seam is the context budget —
        # the batch is extracted as one holistic view whenever it fits.
        # Budget derived from the primary memories provider; a fallback
        # provider with a smaller window may still receive an oversized
        # chunk (Phase A failure then skips the chunk — recorded in the
        # loss ledger, never a stall).
        first_provider = (config.get("llm.memories_processors") or [None])[0]
        budget = self._extraction_budget_chars(
            self._get_memory_llm(first_provider)
        )
        chunks = self._chunk_extraction_turns(conversation_turns, budget)
        logger.info(
            "Two-phase consolidation: %d chunk(s) for %d turns"
            " (extraction budget: %d chars).",
            len(chunks),
            len(conversation_turns),
            budget,
        )
        chunks_total = len(chunks)

        prior_candidates: List[str] = []
        run_start = time.monotonic()
        chunks_ok = 0
        candidates_extracted = 0
        memories_touched = 0
        for chunk_idx, chunk in enumerate(chunks):
            # The timestamp advances AHEAD of everything: from here on,
            # any failure can only skip this chunk forward, never block
            # or re-loop (the legacy poison-pill guarantee, restored at
            # chunk granularity).
            if chunk["end_timestamp"]:
                self.storage.set_metadata(
                    "profile_last_processed_timestamp",
                    chunk["end_timestamp"],
                )
            raw_chars = chunk["raw_chars"]
            pruned_pct = (
                100.0 * (1 - len(chunk["view"]) / raw_chars)
                if raw_chars
                else 0.0
            )
            logger.info(
                "Chunk %d/%d: %d turns, view %d chars (raw %d, %.0f%%"
                " pruned); timestamp advanced to %s.",
                chunk_idx + 1,
                len(chunks),
                len(chunk["turns"]),
                len(chunk["view"]),
                raw_chars,
                pruned_pct,
                chunk["end_timestamp"],
            )

            # Phase A: holistic extraction over the chunk view. Report
            # BEFORE the call so the UI shows the analyzing phase during
            # the (potentially long) extraction itself.
            _report_progress("extraction", chunk_idx + 1)
            candidates, _provider_used = self._run_with_memory_llm(
                lambda llm, ch=chunk, prior=list(prior_candidates): (
                    self._extract_candidates_holistically(
                        llm,
                        ch,
                        prior,
                        user_profile_summary,
                    )
                ),
                blacklist=blacklisted_providers,
            )
            if candidates is self._ALL_MEMORY_PROVIDERS_FAILED:
                run_loss["chunks"] += 1
                run_loss["chunk_turns"] += len(chunk["turns"])
                logger.error(
                    "All providers failed Phase A for chunk %d/%d"
                    " (%d turns skipped forward; recorded in the"
                    " processing-health ledger).",
                    chunk_idx + 1,
                    len(chunks),
                    len(chunk["turns"]),
                )
                continue
            candidates = candidates or []
            candidates_extracted += len(candidates)
            for ci, cand in enumerate(candidates):
                logger.info(
                    "Candidate %d/%d of chunk %d: \"%s\" (refs=%d,"
                    " correction=%s, topic_hint='%s')",
                    ci + 1,
                    len(candidates),
                    chunk_idx + 1,
                    cand["text"][:120],
                    len(cand["refs"]),
                    cand["is_correction"],
                    cand["topic_hint"][:40],
                )

            # Phase B: per-candidate assimilation. Remaining (not yet
            # assimilated) candidates of this chunk join the decision
            # context so candidate-vs-candidate conflicts resolve
            # regardless of processing order.
            for k, cand in enumerate(candidates):
                remaining = [c2["text"] for c2 in candidates[k + 1:]]
                logger.info(
                    "Assimilating candidate %d/%d of chunk %d: \"%s\"",
                    k + 1,
                    len(candidates),
                    chunk_idx + 1,
                    cand["text"][:120],
                )
                result, _provider_used = self._run_with_memory_llm(
                    lambda llm, c=cand, rem=remaining: (
                        self._extract_and_assimilate_memory(
                            c,
                            session_update_counts=session_update_counts,
                            llm=llm,
                            user_profile_summary=user_profile_summary,
                            remaining_candidates=rem,
                        )
                    ),
                    blacklist=blacklisted_providers,
                )
                _report_progress(
                    "assimilation",
                    chunk_idx + 1,
                    cand_done=k + 1,
                    cand_total=len(candidates),
                )
                if result is self._ALL_MEMORY_PROVIDERS_FAILED:
                    run_loss["candidates"] += 1
                    logger.error(
                        "All providers failed Phase B for candidate"
                        " '%s'. Skipped forward; recorded in the"
                        " processing-health ledger.",
                        cand.get("text", "")[:60],
                    )
                elif result is not None:
                    memories_touched += 1

            # Cross-chunk dedup context for the next Phase A call.
            prior_candidates = (
                prior_candidates + [c["text"] for c in candidates]
            )[-_EXTRACTION_MAX_PRIOR_CANDIDATES:]
            if not candidates:
                # Empty assimilation loop: still close the chunk's
                # progress span so the UI always advances.
                _report_progress("chunk_done", chunk_idx + 1)
            chunks_ok += 1

        # Supersession sweep suffix: events recorded by THIS run's
        # Phase B decisions are processed NOW, in the same run. This
        # closes the loop before the user ever chats with the new store
        # state — residual stale memories that stayed retrievable would
        # surface mid-conversation and could find their way back into
        # the next consolidation's memories (the observed
        # stale-plan-resurfacing loop). The recursion guard is
        # structural: sweep writes never spawn events.
        try:
            self._process_sweep_events(
                report_event=_sweep_reporter(max_progress)
            )
        except Exception:
            logger.warning(
                "[GREEN] Sweep suffix processing failed; the queue"
                " continues next run.",
                exc_info=True,
            )

        self._close_processing_run()
        if run_loss["chunks"] or run_loss["candidates"]:
            parts = []
            if run_loss["chunks"]:
                parts.append(
                    f"{run_loss['chunks']} chunk(s)"
                    f" ({run_loss['chunk_turns']} turns) failed"
                    " extraction"
                )
            if run_loss["candidates"]:
                parts.append(
                    f"{run_loss['candidates']} candidate(s) failed"
                    " assimilation"
                )
            self._record_processing_loss(
                "this run skipped forward: " + "; ".join(parts)
            )
        logger.info(
            "Two-phase consolidation complete in %.1fs: %d/%d chunk(s)"
            " extracted, %d candidate(s) extracted, %d assimilated into"
            " memories (timestamp advanced ahead of processing).",
            time.monotonic() - run_start,
            chunks_ok,
            len(chunks),
            candidates_extracted,
            memories_touched,
        )

    def _safe_generate_profile(self, generator, label: str) -> Optional[str]:
        """Runs a profile summary generator, failing open to None."""
        try:
            return generator()
        except Exception:
            logger.warning(
                "Failed to generate %s for extraction context; continuing"
                " without it.",
                label,
                exc_info=True,
            )
            return None

    def decay_all_memories(self, decay_factor: float = 0.998):
        """Applies a decay factor to the relevance of all memories."""
        # This is a public wrapper for the decay functionality.
        with self._db_lock:
            self._decay_memory_relevance(decay_factor)

    def _find_and_handle_duplicate(
        self,
        memory_text: str,
        source_ids: List[str] = None,
    ) -> Optional[Dict]:
        """
        Checks for a duplicate memory before creation and reinforces it if found.

        Returns:
            The updated memory object if a duplicate was found and handled,
            otherwise None.
        """
        if not self.vector_storage:
            return None  # Cannot perform check without vector storage

        normalized_new_text = self._normalize_memory_text(memory_text)
        if not normalized_new_text:
            return None  # Cannot check empty memories

        # Phase 1: High-similarity vector search for candidates
        # We use a very low distance (high similarity) threshold.
        # A score of 0.1 is very similar.
        candidates_with_scores = self.vector_storage.search_with_scores(
            normalized_new_text, limit=5
        )

        # Filter for very high similarity
        candidates = [
            doc.get("metadata", {})
            for doc, score in candidates_with_scores
            if score < 0.1
        ]

        if not candidates:
            return None

        # Phase 2: Verify with exact normalized match
        for candidate in candidates:
            # Skip retracted/wrong memories — don't reinforce a hallucination.
            # Let the new memory be created as a legitimate fresh entry.
            if candidate.get("status") == "wrong":
                logger.info(
                    f"Skipping wrong/retracted candidate (ID:"
                    f" {candidate.get('id')}) during duplicate check."
                )
                continue
            normalized_candidate_text = self._normalize_memory_text(
                candidate.get("memory", "")
            )
            if normalized_new_text == normalized_candidate_text:
                logger.info(
                    f"Found duplicate memory (ID: {candidate['id']})."
                    " Reinforcing existing instead of creating new."
                )
                # Use _update_memory to handle reinforcement and source ID merging.
                return self._update_memory(
                    candidate["id"],
                    candidate["memory"],  # use existing text
                    source_ids=source_ids,
                    increment=1.0,
                )

        return None

    def _decay_memory_relevance(self, decay_factor: float = 0.998):
        """Applies a decay factor to the relevance of all memories."""
        logger.info(f"Applying relevance decay (factor: {decay_factor})...")
        try:
            with self.storage.conn:
                cursor = self.storage.conn.cursor()
                cursor.execute(
                    "UPDATE user_memories SET relevance = relevance * ? WHERE"
                    " status = 'current'",
                    (decay_factor,),
                )
                current_updated_count = cursor.rowcount
                cursor.execute(
                    "UPDATE user_memories SET relevance = relevance * ? WHERE"
                    " status = 'past'",
                    (decay_factor**4,),
                )
                past_updated_count = cursor.rowcount
                total_updated = current_updated_count + past_updated_count
            if total_updated > 0:
                logger.info(
                    f"Decayed relevance for {total_updated} memories"
                    f" ({current_updated_count} current,"
                    f" {past_updated_count} past)."
                )
                # Decay shifts the relevance ranking (and can drop key
                # memories below the threshold). The timeline is recency-
                # and content-based, so it is unaffected.
                self._invalidate_summary_caches(key_tier=True, recent=False)
        except Exception as e:
            logger.error(f"Failed to decay memory relevance: {e}")

    def _reinforce_memory(
        self, memory_id: str, increment: float = 1
    ) -> bool:
        """Finds a memory by ID and increases its relevance."""
        try:
            with self.storage.conn:
                cursor = self.storage.conn.execute(
                    # Relevance limited up to 200
                    "UPDATE user_memories SET relevance = relevance + ?,"
                    " last_updated = ? WHERE id = ? AND relevance < 200",
                    (
                        increment,
                        datetime.now(timezone.utc).isoformat(),
                        memory_id,
                    ),
                )
            if cursor.rowcount > 0:
                # A relevance boost re-ranks the key profile and the
                # last_updated bump shifts the timeline's recency stamps.
                self._invalidate_summary_caches(
                    key_tier=self._memory_is_key(memory_id), recent=True
                )
            return cursor.rowcount > 0
        except Exception as e:
            logger.error(f"Failed to reinforce memory {memory_id}: {e}")
            return False

    def _update_memory(
        self,
        memory_id: str,
        new_text: str,
        source_ids: List[str] = None,
        increment: float = 1.0,
    ) -> Optional[Dict]:
        """Updates an existing memory's text and boosts its relevance."""
        try:
            # Check if this update would create a duplicate of another memory
            normalized_new_text = self._normalize_memory_text(new_text)
            if self.vector_storage and normalized_new_text:
                # Find candidates
                candidates_with_scores = self.vector_storage.search_with_scores(
                    normalized_new_text, limit=5
                )
                candidates = [
                    doc.get("metadata", {})
                    for doc, score in candidates_with_scores
                    if score < 0.1
                    and doc.get("metadata", {}).get("id") != memory_id
                ]

                for candidate in candidates:
                    normalized_candidate_text = self._normalize_memory_text(
                        candidate.get("memory", "")
                    )
                    if normalized_new_text == normalized_candidate_text:
                        logger.warning(
                            f"Update to memory {memory_id} would create a"
                            f" duplicate of {candidate['id']}. Consolidating"
                            " instead."
                        )
                        # Consolidate memory_id into candidate['id']
                        # First, get the relevance of the memory we are about to delete
                        cursor = self.storage.conn.cursor()
                        cursor.execute(
                            "SELECT relevance FROM user_memories WHERE id = ?",
                            (memory_id,),
                        )
                        row = cursor.fetchone()
                        relevance_to_transfer = row[0] if row else 0

                        # Delete the old memory
                        self._delete_memories([memory_id])

                        # Update the existing duplicate, transferring relevance
                        return self._update_memory(
                            candidate["id"],
                            candidate["memory"],  # use its own text
                            source_ids=source_ids,
                            increment=increment + relevance_to_transfer,
                        )

            # First, get the existing memory to preserve other metadata
            cursor = self.storage.conn.cursor()
            cursor.execute(
                "SELECT * FROM user_memories WHERE id = ?", (memory_id,)
            )
            row = cursor.fetchone()
            if not row:
                logger.error(
                    f"Attempted to update non-existent memory: {memory_id}"
                )
                return None

            existing_memory = self._dict_from_row(row)
            new_last_updated = datetime.now(timezone.utc).isoformat()

            # Handle source_message_ids: merge the candidate's refs
            # into the memory's existing attribution.
            existing_source_ids = (
                existing_memory.get("source_message_ids") or []
            )
            new_ids = [uid for uid in (source_ids or []) if uid]
            # Avoid duplicates
            for new_id in new_ids:
                if new_id not in existing_source_ids:
                    existing_source_ids.append(new_id)
            updated_source_ids_json = json.dumps(existing_source_ids)

            new_text = self._truncate_memory_text(new_text)

            # Update in SQLite, boosting relevance
            with self.storage.conn:
                cursor = self.storage.conn.execute(
                    """
                    UPDATE user_memories
                    SET memory = ?, relevance = relevance + ?, last_updated = ?, source_message_ids = ?
                    WHERE id = ?
                    """,
                    (
                        new_text,
                        increment,
                        new_last_updated,
                        updated_source_ids_json,
                        memory_id,
                    ),
                )

            if cursor.rowcount == 0:
                return None  # Should not happen if row was found

            logger.info(f"Updated memory {memory_id} in SQLite.")
            self._invalidate_summary_caches(
                key_tier=(
                    existing_memory.get("memory_type") == "key_memories"
                ),
                recent=True,
            )

            # Update in vector store
            if self.vector_storage:
                updated_memory_obj = existing_memory.copy()
                updated_memory_obj["memory"] = new_text
                updated_memory_obj["last_updated"] = new_last_updated
                updated_memory_obj["source_message_ids"] = (
                    existing_source_ids
                )
                # Preserve the stored status — a reinforce must never
                # silently resurrect a past/wrong memory in the vector
                # store (the SQLite UPDATE above doesn't touch status;
                # vector metadata must mirror it).
                updated_memory_obj["status"] = existing_memory.get(
                    "status", "current"
                )
                cursor.execute(
                    "SELECT relevance FROM user_memories WHERE id = ?",
                    (memory_id,),
                )
                updated_memory_obj["relevance"] = cursor.fetchone()[0]

                normalized_text_for_vector = self._normalize_memory_text(
                    new_text
                )
                document_to_update = {
                    "page_content": normalized_text_for_vector,
                    "metadata": self._with_ts_mirrors(updated_memory_obj),
                }
                self.vector_storage.add_documents([document_to_update])
                logger.info(f"Updated memory {memory_id} in vector store.")

            return updated_memory_obj
        except Exception as e:
            logger.error(f"Failed to update memory {memory_id}: {e}")
            return None

    def _create_new_memory(
        self, memory_data: Dict, source_ids: List[str] = None
    ) -> Optional[Dict]:
        """Adds a new memory to the profile and vector store."""
        target_section = memory_data.get("target", "extended_memories")
        new_memory = memory_data.get("memory_data", {})
        topic = self._snap_topic(new_memory.get("topic", "general"))
        # Use the raw, unnormalized memory text for storage and display.
        memory_text = new_memory.get("memory", "").strip()

        if not memory_text:
            logger.warning(
                "Attempted to create a memory with no text. Skipping."
            )
            return None

        # Check for duplicates before proceeding
        existing_duplicate = self._find_and_handle_duplicate(
            memory_text, source_ids=source_ids
        )
        if existing_duplicate:
            return existing_duplicate

        memory_text = self._truncate_memory_text(memory_text)

        if target_section not in ["key_memories", "extended_memories"]:
            logger.warning(
                f"LLM returned invalid target section: '{target_section}'."
                " Defaulting to extended_memories."
            )
            target_section = "extended_memories"

        memory_id = str(uuid.uuid4())
        now_timestamp = datetime.now(timezone.utc).isoformat()
        source_ids_json = json.dumps(
            [uid for uid in (source_ids or []) if uid]
        )

        try:
            with self.storage.conn:
                self.storage.conn.execute(
                    """
                    INSERT INTO user_memories (id, memory_type, topic, memory, relevance, created_at, last_updated, source_message_ids)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        memory_id,
                        target_section,
                        topic,
                        memory_text,
                        1.0,
                        now_timestamp,
                        now_timestamp,
                        source_ids_json,
                    ),
                )
            logger.info(
                f"Added new memory to '{target_section}' under topic: {topic}"
            )
            self._invalidate_summary_caches(
                key_tier=(target_section == "key_memories"), recent=True
            )

            full_memory_obj = None
            # Add to vector store regardless of type for de-duplication
            if self.vector_storage:
                # We need the full memory object for metadata
                full_memory_obj = {
                    "id": memory_id,
                    "memory_type": target_section,
                    "topic": topic,
                    "memory": memory_text,
                    "relevance": 1.0,
                    "created_at": now_timestamp,
                    "last_updated": now_timestamp,
                    "source_message_ids": json.loads(source_ids_json),
                    "status": "current",
                }
                # Normalize the text ONLY for the vector embedding
                normalized_text_for_vector = self._normalize_memory_text(
                    memory_text
                )
                document_to_add = {
                    "page_content": normalized_text_for_vector,
                    "metadata": self._with_ts_mirrors(full_memory_obj),
                }
                self.vector_storage.add_documents([document_to_add])
                logger.info(
                    f"Indexed new memory (ID: {memory_id}) in vector store."
                )
            # A new memory may have introduced a new topic label.
            self._refresh_topic_list()
            return full_memory_obj
        except Exception as e:
            logger.error(f"Failed to create new memory in database: {e}")
            return None

    def _filter_transition_ids(
        self,
        raw_ids: Any,
        context_memory_ids: set,
        required_status: Optional[str] = None,
    ) -> List[str]:
        """Validates LLM-proposed status-transition memory IDs (fail-closed).

        Same anti-fabrication contract as agent digest citations: a
        proposal is only honored for memories the LLM actually saw in the
        consolidation context. When `required_status` is set, the stored
        status must match too (marking past requires 'current'; re-opening
        requires 'past').

        Returns the validated ID list; dropped proposals are logged.
        """
        if not raw_ids or not isinstance(raw_ids, list):
            return []
        proposed = [
            mid for mid in raw_ids if isinstance(mid, str) and mid.strip()
        ]
        if not proposed:
            return []

        unknown = [mid for mid in proposed if mid not in context_memory_ids]
        if unknown:
            logger.warning(
                "Dropped %d status-transition proposal(s) for memories NOT"
                " present in the consolidation context: %s",
                len(unknown),
                unknown[:5],
            )
        candidates = [mid for mid in proposed if mid in context_memory_ids]
        if not candidates:
            return []
        if required_status is None:
            return candidates

        placeholders = ",".join("?" * len(candidates))
        try:
            rows = self.storage.conn.execute(
                "SELECT id, status FROM user_memories"
                f" WHERE id IN ({placeholders})",
                candidates,
            ).fetchall()
        except Exception:
            logger.warning(
                "Status check for transition proposals failed; dropping"
                " all proposals.",
                exc_info=True,
            )
            return []
        status_map = {row[0]: row[1] for row in rows}
        validated = [
            mid
            for mid in candidates
            if status_map.get(mid) == required_status
        ]
        dropped = [mid for mid in candidates if mid not in validated]
        if dropped:
            logger.warning(
                "Dropped %d status-transition proposal(s): stored status"
                " is not '%s': %s",
                len(dropped),
                required_status,
                dropped[:5],
            )
        return validated

    def _set_memories_status(self, memory_ids: List[str], status: str):
        """Sets the status of memories in SQLite and the vector store.

        Shared machinery for the status lifecycle: 'past' (outdated or a
        closed subject) and 'current' (re-opened). Status transitions are
        always framework-executed from validated LLM proposals — the LLM
        names memory IDs it actually saw in the consolidation context and
        the framework applies the flip consistently to both stores.
        """
        if not memory_ids:
            return

        logger.info(f"Marking {len(memory_ids)} memories as '{status}'.")
        try:
            placeholders = ",".join("?" for _ in memory_ids)
            # Step 1: Update status in SQLite
            with self.storage.conn:
                cursor = self.storage.conn.execute(
                    "UPDATE user_memories SET status = ? WHERE id IN"
                    f" ({placeholders})",
                    [status] + memory_ids,
                )
                logger.info(
                    f"Marked {cursor.rowcount} memories as '{status}' in"
                    " SQLite."
                )
                if cursor.rowcount > 0:
                    self._invalidate_summary_caches()

            # Step 2: Update in vector store by re-adding (upserting) with new status
            if self.vector_storage:
                # Fetch the updated memories from SQLite to get all fields
                with self.storage.conn:
                    cursor = self.storage.conn.execute(
                        "SELECT * FROM user_memories WHERE id IN"
                        f" ({placeholders})",
                        memory_ids,
                    )
                    updated_memories = [
                        self._dict_from_row(row) for row in cursor.fetchall()
                    ]

                if updated_memories:
                    documents_to_update = [
                        {
                            "page_content": self._normalize_memory_text(
                                mem["memory"]
                            ),
                            "metadata": self._with_ts_mirrors(dict(mem)),
                        }
                        for mem in updated_memories
                    ]
                    self.vector_storage.add_documents(documents_to_update)
                    logger.info(
                        f"Updated {len(updated_memories)} memories in vector"
                        f" store to '{status}' status."
                    )
        except Exception as e:
            logger.error(f"Failed to set memories status to '{status}': {e}")

    def _retract_memory(
        self, memory_ids: List[str], reason: Optional[str] = None
    ):
        """Marks memories as 'wrong' (retracted) in SQLite and the vector store.

        Retracted memories are not deleted — they remain for auditability and
        to prevent the same hallucination from being re-created via duplicate
        detection. Their relevance score is not changed; instead, the
        'wrong_memory_penalty' in get_relevant_memories() ensures they are
        effectively suppressed from conversation context.

        Args:
            memory_ids: List of memory UUIDs to retract.
            reason: Optional human-readable reason for the retraction (stored
                    in the memory's metadata JSON field for audit purposes).
        """
        if not memory_ids:
            return

        logger.info(
            f"Retracting {len(memory_ids)} memories as wrong/hallucinated."
            + (f" Reason: {reason}" if reason else "")
        )
        try:
            placeholders = ",".join("?" for _ in memory_ids)
            now_timestamp = datetime.now(timezone.utc).isoformat()

            # Step 1: Update status in SQLite and store retraction reason
            with self.storage.conn:
                cursor = self.storage.conn.cursor()
                # First update status
                cursor.execute(
                    "UPDATE user_memories SET status = 'wrong',"
                    " last_updated = ? WHERE id IN"
                    f" ({placeholders})",
                    [now_timestamp] + memory_ids,
                )
                retracted_count = cursor.rowcount
                logger.info(
                    f"Marked {retracted_count} memories as 'wrong' in SQLite."
                )
                if retracted_count > 0:
                    self._invalidate_summary_caches()

                # Store retraction reason in metadata if provided
                if reason:
                    for mem_id in memory_ids:
                        cursor.execute(
                            "SELECT metadata FROM user_memories WHERE id = ?",
                            (mem_id,),
                        )
                        row = cursor.fetchone()
                        if row:
                            existing_metadata = {}
                            if row[0]:
                                try:
                                    existing_metadata = json.loads(row[0])
                                except json.JSONDecodeError:
                                    pass
                            existing_metadata["retraction_reason"] = reason
                            existing_metadata[
                                "retracted_at"
                            ] = now_timestamp
                            cursor.execute(
                                "UPDATE user_memories SET metadata = ?"
                                " WHERE id = ?",
                                (json.dumps(existing_metadata), mem_id),
                            )

            # Step 2: Update in vector store by re-adding (upserting) with
            # new status so duplicate detection still works
            if self.vector_storage:
                with self.storage.conn:
                    cursor = self.storage.conn.execute(
                        "SELECT * FROM user_memories WHERE id IN"
                        f" ({placeholders})",
                        memory_ids,
                    )
                    updated_memories = [
                        self._dict_from_row(row)
                        for row in cursor.fetchall()
                    ]

                if updated_memories:
                    documents_to_update = [
                        {
                            "page_content": self._normalize_memory_text(
                                mem["memory"]
                            ),
                            "metadata": self._with_ts_mirrors(dict(mem)),
                        }
                        for mem in updated_memories
                    ]
                    self.vector_storage.add_documents(documents_to_update)
                    logger.info(
                        f"Updated {len(updated_memories)} memories in"
                        " vector store to 'wrong' status."
                    )

            # Step 3: Refresh cached key memories if any retracted memory
            # was a key memory
            self.all_key_memories = self.get_key_memories()
            self._refresh_topic_list()

        except Exception as e:
            logger.error(f"Failed to retract memories: {e}")

    def _delete_memories(
        self, memory_ids: List[str], consolidate_into_id: Optional[str] = None
    ):
        """
        Deletes memories from SQLite and the vector store.
        Optionally consolidates their relevance into another memory before deletion.
        """
        if not memory_ids:
            return

        logger.info(f"Deleting {len(memory_ids)} duplicate memories.")
        try:
            placeholders = ",".join("?" for _ in memory_ids)
            with self.storage.conn:
                if consolidate_into_id:
                    cursor = self.storage.conn.cursor()
                    # Sum relevance from duplicates
                    cursor.execute(
                        "SELECT SUM(relevance) FROM user_memories WHERE id IN"
                        f" ({placeholders})",
                        memory_ids,
                    )
                    total_relevance_from_duplicates = cursor.fetchone()[0]

                    if total_relevance_from_duplicates:
                        # Add to the kept memory
                        cursor.execute(
                            "UPDATE user_memories SET relevance = relevance +"
                            " ? WHERE id = ?",
                            (
                                total_relevance_from_duplicates,
                                consolidate_into_id,
                            ),
                        )
                        logger.info(
                            f"Transferred {total_relevance_from_duplicates:.2f}"
                            " relevance from"
                            f" {len(memory_ids)} duplicates to memory"
                            f" {consolidate_into_id}."
                        )

                cursor = self.storage.conn.execute(
                    f"DELETE FROM user_memories WHERE id IN ({placeholders})",
                    memory_ids,
                )
                deleted_count = cursor.rowcount
                logger.info(
                    f"Deleted {deleted_count} memories from SQLite."
                )
                if deleted_count > 0:
                    self._invalidate_summary_caches()

            if deleted_count > 0:
                if self.vector_storage:
                    self.vector_storage.delete(memory_ids)
                    logger.info(
                        f"Deleted {len(memory_ids)} memories from vector"
                        " store."
                    )
                # The vocabulary may have lost its last topic member.
                self._refresh_topic_list()
        except Exception as e:
            logger.error(f"Failed to delete memories: {e}")

    # --- Two-phase consolidation machinery ------------------------

    def _extraction_budget_chars(self, llm) -> int:
        """Character budget for one Phase A extraction view.

        Holistic-first, chunked-fallback: the budget is derived from
        the memory LLM's OWN context window, so low-context local
        setups (8K–32K) automatically get a proportionally small
        budget (the chunked fallback then splits the batch) while a
        128K+ model takes the whole batch in one call. No
        configuration needed; ``max_extraction_chars`` is an optional
        hard cap for users who want to bound even a capable model.
        """
        window = llm.get_context_window() or 4096
        derived = int(
            window
            * _EXTRACTION_CHARS_PER_TOKEN
            * _EXTRACTION_WINDOW_SHARE
        )
        cap = config.get(
            "user_profile.green_memories.max_extraction_chars", 0
        )
        budget = min(cap, derived) if cap else derived
        return max(budget, _EXTRACTION_MIN_BUDGET_CHARS)

    def _render_extraction_message(self, role: str, message: Dict) -> str:
        """One chat message as a Phase A view line with its mechanical
        reference. The ref (message id) is what candidates cite in
        ``refs`` for source attribution — the framework validates and
        merges them, the LLM never sees store IDs."""
        content = _prune_extraction_text(
            message.get("content") or "",
            code_block_min_lines=config.get(
                "user_profile.green_memories.extraction_pruning."
                "code_block_min_lines",
                6,
            ),
            max_line_chars=config.get(
                "user_profile.green_memories.extraction_pruning."
                "max_line_chars",
                400,
            ),
        )
        return (
            f"[{role} {message.get('id')} |"
            f" {message.get('timestamp', '')}] {content}"
        )

    def _chunk_extraction_turns(self, conversation_turns, budget_chars):
        """Greedy budget-bound chunking of the batch (the ONLY seam —
        never an artificial time-gap split). Each chunk carries its
        pruned view text and the message ids it contains. Returns a
        list of dicts: {turns, view, ref_ids, raw_chars,
        end_timestamp}."""
        chunks = []
        current_turns, current_parts, current_ids, current_size = (
            [],
            [],
            [],
            0,
        )
        current_raw = 0

        def _flush():
            nonlocal current_turns, current_parts, current_ids
            nonlocal current_size, current_raw
            if not current_turns:
                return
            view = "\n".join(current_parts)
            if current_size > budget_chars and len(current_turns) == 1:
                # A single turn bigger than the whole budget: hard-
                # truncate its view rather than lose the turn.
                view = (
                    view[:budget_chars]
                    + "\n[... excerpt truncated ...]"
                )
            chunks.append(
                {
                    "turns": current_turns,
                    "view": view,
                    "ref_ids": set(current_ids),
                    "raw_chars": current_raw,
                    "end_timestamp": current_turns[-1][1].get("timestamp"),
                }
            )
            (
                current_turns,
                current_parts,
                current_ids,
                current_size,
                current_raw,
            ) = ([], [], [], 0, 0)

        for user_msg, assistant_msg in conversation_turns:
            u_part = self._render_extraction_message("user", user_msg)
            a_part = self._render_extraction_message("assistant", assistant_msg)
            turn_size = len(u_part) + len(a_part) + 1
            if current_turns and current_size + turn_size > budget_chars:
                _flush()
            current_turns.append((user_msg, assistant_msg))
            current_parts.extend([u_part, a_part])
            current_ids.extend(
                [
                    user_msg.get("id"),
                    assistant_msg.get("id"),
                ]
            )
            current_size += turn_size
            current_raw += len(user_msg.get("content") or "") + len(
                assistant_msg.get("content") or ""
            )
        _flush()
        return chunks

    def _record_processing_loss(self, reason: str):
        """Record one loss event in the processing-health ledger.

        Losses are consolidation work skipped forward by design (Phase
        A chunk failure, Phase B candidate failure, interrupted run).
        They are never silent: every event lands in storage metadata so
        a host UI can report it to the user and, later, offer manual
        recovery. Cumulative count + last event (config-hygiene: keys
        mean what they say; values stored as strings, parsed
        defensively).
        """
        try:
            events = int(
                self.storage.get_metadata(_HEALTH_LOSS_EVENTS_KEY) or 0
            )
        except (TypeError, ValueError):
            events = 0
        self.storage.set_metadata(
            _HEALTH_LOSS_EVENTS_KEY, str(events + 1)
        )
        self.storage.set_metadata(
            _HEALTH_LAST_LOSS_AT_KEY,
            datetime.now(timezone.utc).isoformat(),
        )
        self.storage.set_metadata(_HEALTH_LAST_LOSS_REASON_KEY, reason)
        logger.warning("memory-processing loss recorded: %s", reason)

    def get_processing_health(self) -> Dict:
        """Processing-health surface for host UIs (PyBridge/Polaris).

        Reports the loss ledger and the run state. ``run_in_progress``
        is set for the whole duration of a run; a host distinguishes a
        live run from an interrupted one via ``run_started_at``
        staleness. The ledger event for an interrupted run is written
        by the NEXT run's start (_open_processing_run), so an uncleared
        flag plus a recent loss event named "interrupted" means the
        interruption was already accounted for.
        """

        def _int(key):
            try:
                return int(self.storage.get_metadata(key) or 0)
            except (TypeError, ValueError):
                return 0

        sweep_events = self._load_sweep_events()
        sweep_queued = sum(
            1 for e in sweep_events if e.get("status") != "given_up"
        )
        sweep_given_up = len(sweep_events) - sweep_queued

        return {
            "loss_events": _int(_HEALTH_LOSS_EVENTS_KEY),
            "last_loss_at": self.storage.get_metadata(
                _HEALTH_LAST_LOSS_AT_KEY
            ),
            "last_loss_reason": self.storage.get_metadata(
                _HEALTH_LAST_LOSS_REASON_KEY
            ),
            "run_in_progress": (
                self.storage.get_metadata(_HEALTH_RUN_IN_PROGRESS_KEY)
                == "true"
            ),
            "run_started_at": self.storage.get_metadata(
                _HEALTH_RUN_STARTED_AT_KEY
            ),
            "sweep_queued": sweep_queued,
            "sweep_given_up": sweep_given_up,
        }

    def _open_processing_run(self):
        """Mark a run open, converting a leftover flag from an
        interrupted previous run into a ledger loss event first — the
        crash itself cannot do the accounting."""
        if (
            self.storage.get_metadata(_HEALTH_RUN_IN_PROGRESS_KEY)
            == "true"
        ):
            self._record_processing_loss(
                "previous processing run was interrupted (crash or"
                " kill); conversation after the last consolidated chunk"
                " may have been skipped"
            )
        now = datetime.now(timezone.utc).isoformat()
        self.storage.set_metadata(_HEALTH_RUN_IN_PROGRESS_KEY, "true")
        self.storage.set_metadata(_HEALTH_RUN_STARTED_AT_KEY, now)

    def _close_processing_run(self):
        self.storage.set_metadata(_HEALTH_RUN_IN_PROGRESS_KEY, "false")

    # ------------------------------------------------------------------
    # Supersession sweep (docs/architecture/green-memories-consolidation.md,
    # "The supersession sweep")
    #
    # A consolidation decision that CHANGES stored state (non-empty
    # past_memory_ids, a retract) records a sweep event. The scheduled
    # consolidation run's prefix processes the queue in bounded batches:
    # Phase 1 mechanically traverses the seed's ground (complete by
    # construction) plus the entity-anchor backstop for cross-ground
    # strays; Phase 2 renders one batched judgment verdict per candidate
    # (supersede / rewrite / unaffected — over-supersession is the
    # primary risk); Phase 3 applies verdicts through the framework
    # write paths with the relevance-inheritance rule. Nothing here
    # deletes; every change is [GREEN]-logged with the seed id.
    # ------------------------------------------------------------------

    def _load_sweep_events(self) -> List[Dict]:
        raw = self.storage.get_metadata(_SWEEP_EVENTS_KEY)
        if not raw:
            return []
        try:
            events = json.loads(raw)
            return events if isinstance(events, list) else []
        except (json.JSONDecodeError, TypeError):
            logger.warning(
                "[GREEN] Sweep queue unreadable; dropping it.",
                exc_info=True,
            )
            return []

    def _save_sweep_events(self, events: List[Dict]):
        self.storage.set_metadata(
            _SWEEP_EVENTS_KEY, json.dumps(events, ensure_ascii=False)
        )

    def _record_sweep_event(self, seed_id: str, reason: str = ""):
        """Queue a sweep event for a recorded supersession transition.

        Called ONLY from the Phase B assimilation flow (the trigger is a
        consolidation decision that changed stored state), so
        sweep-attributed changes made by the sweep itself can never
        recurse. Identical seeds deduplicate.
        """
        if not seed_id:
            return
        try:
            events = self._load_sweep_events()
            if any(
                e.get("seed_id") == seed_id and e.get("status") != "given_up"
                for e in events
            ):
                logger.info(
                    "[GREEN] Sweep event for seed %s already queued;"
                    " deduplicated.",
                    seed_id[:8],
                )
                return
            events.append(
                {
                    "id": str(uuid.uuid4()),
                    "seed_id": seed_id,
                    "reason": (reason or "")[:500],
                    "attempts": 0,
                    "first_seen_at": datetime.now(
                        timezone.utc
                    ).isoformat(),
                    "processed_candidate_ids": [],
                }
            )
            self._save_sweep_events(events)
            logger.info(
                "[GREEN] Sweep event queued (seed=%s, queue=%d).",
                seed_id[:8],
                len(events),
            )
        except Exception:
            # Fail-forward: a failed recording never blocks the
            # consolidation decision that triggered it.
            logger.warning(
                "[GREEN] Failed to record sweep event for seed %s.",
                seed_id[:8],
                exc_info=True,
            )

    def _sweep_corpus_index(self, current_memories: List[Dict]) -> List:
        """Stem sets of all current memory texts, for anchor
        document-frequency computation (prefix-tolerant matching, same
        machinery as retrieval-side lexical coverage)."""
        index = []
        for mem in current_memories:
            index.append(
                frozenset(
                    light_stem(tok)
                    for tok in re.findall(r"[\w']+", mem.get("memory", ""))
                    if len(tok) >= 3
                )
            )
        return index

    def _sweep_seed_anchors(
        self, seed_text: str, corpus_index: List, max_df: float
    ) -> List[str]:
        """Rare content terms of the seed text (df fraction <= max_df
        over the current corpus)."""
        terms = content_terms(seed_text)
        if not terms:
            return []
        n = len(corpus_index)
        anchors = []
        for term in terms:
            df = sum(
                1
                for stems in corpus_index
                if any(_terms_match(term, d) for d in stems)
            )
            if n and df / n <= max_df:
                anchors.append(term)
        return anchors

    def _process_sweep_events(self, report_event=None):
        """Prefix of the scheduled consolidation run: drain the sweep
        queue in bounded batches (oldest first, per-run budget), under
        the self-healing doctrine — per-run budget, attempts cap with a
        given_up counter, fail-forward, [GREEN] trail. Never blocks the
        new-messages pipeline that follows.

        ``report_event(event_idx, events_total, judged=None, pool=None,
        resumed=False)`` — optional mechanical progress hook for host
        UIs; the sweep's judgment calls are LLM work and can take tens
        of seconds on local models, so the startup bar must show them
        rather than appear hung. ``judged``/``pool`` report candidate-
        level progress (the pool denominator comes from the traversal
        and is also persisted on the event as ``pool_size`` so the next
        boot can show real progress immediately).
        """
        events = self._load_sweep_events()
        active = [e for e in events if e.get("status") != "given_up"]
        if not active:
            return
        budget = config.get(
            "user_profile.green_memories.sweep.events_per_run", 2
        )
        logger.info(
            "[GREEN] Sweep: %d queued event(s), processing up to %d.",
            len(active),
            budget,
        )
        # Corpus index is computed once per run and reused across
        # events; mid-run text rewrites only make it mildly stale,
        # which is acceptable for anchor ranking.
        with self.storage.conn:
            current_rows = self.storage.conn.execute(
                "SELECT id, topic, memory, relevance FROM user_memories"
                " WHERE status = 'current'"
            ).fetchall()
        current_memories = [self._dict_from_row(r) for r in current_rows]
        corpus_index = self._sweep_corpus_index(current_memories)

        processed_any = False
        events_total = len(active[:budget])
        for event_idx, event in enumerate(active[:budget]):
            if report_event:
                try:
                    judged = len(event.get("processed_candidate_ids", []))
                    report_event(
                        event_idx,
                        events_total,
                        judged=judged,
                        pool=event.get("pool_size"),
                        resumed=judged > 0,
                    )
                except Exception:
                    pass  # progress reporting never breaks the sweep
            try:
                completed = self._process_sweep_event(
                    event, current_memories, corpus_index,
                    report_event=report_event,
                )
                processed_any = True
                event["attempts"] = 0
                if completed:
                    events.remove(event)
                    logger.info(
                        "[GREEN] Sweep event %s (seed=%s) completed and"
                        " drained.",
                        event["id"][:8],
                        event["seed_id"][:8],
                    )
            except Exception as exc:
                event["attempts"] = event.get("attempts", 0) + 1
                if event["attempts"] >= _SWEEP_ATTEMPTS_CAP:
                    event["status"] = "given_up"
                    logger.warning(
                        "[GREEN] Sweep event %s (seed=%s) given up after"
                        " %d failed attempts: %s",
                        event["id"][:8],
                        event["seed_id"][:8],
                        event["attempts"],
                        exc,
                        exc_info=True,
                    )
                else:
                    logger.warning(
                        "[GREEN] Sweep event %s (seed=%s) attempt %d"
                        " failed; will retry: %s",
                        event["id"][:8],
                        event["seed_id"][:8],
                        event["attempts"],
                        exc,
                    )
        if processed_any or any(
            e.get("status") == "given_up" for e in events
        ):
            self._save_sweep_events(events)

    def _process_sweep_event(
        self,
        event: Dict,
        current_memories: List[Dict],
        corpus_index: List,
        report_event=None,
    ) -> bool:
        """Run one sweep event through traversal -> judgment ->
        application. Returns True when the event is fully drained
        (no unjudged candidates remain). Raises on failure — the caller
        owns the attempts/given_up accounting.
        """
        seed_id = event["seed_id"]
        processed: List[str] = event.get("processed_candidate_ids", [])
        processed_set = set(processed)

        with self.storage.conn:
            seed_row = self.storage.conn.execute(
                "SELECT topic, memory FROM user_memories WHERE id = ?",
                (seed_id,),
            ).fetchone()
        if seed_row is None:
            logger.warning(
                "[GREEN] Sweep seed %s no longer exists; event drained.",
                seed_id[:8],
            )
            return True
        seed_ground, seed_text = seed_row[0] or "", seed_row[1] or ""

        # Phase 1 — mechanical traversal: the seed's whole ground
        # (complete by construction) + the entity-anchor backstop for
        # cross-ground strays sharing the seed's rare anchors.
        anchor_max_df = config.get(
            "user_profile.green_memories.sweep.anchor_max_df", 0.05
        )
        # 2, not 1: at 1 the backstop swept in 477 cross-ground
        # candidates on the live store (broad crypto vocabulary);
        # at 2 it is 74 and still reaches the story-ground members
        # (validated against the token-cluster case).
        min_anchors = config.get(
            "user_profile.green_memories.sweep.min_anchors", 2
        )
        shortlist_cap = config.get(
            "user_profile.green_memories.sweep.shortlist_cap", 25
        )
        anchors = self._sweep_seed_anchors(
            seed_text, corpus_index, anchor_max_df
        )
        anchor_set = set(anchors)

        candidates = []
        for mem in current_memories:
            mid = mem.get("id")
            if mid == seed_id or mid in processed_set:
                continue
            in_ground = (mem.get("topic") or "") == seed_ground
            if in_ground:
                candidates.append(mem)
                continue
            if anchor_set:
                stems = frozenset(
                    light_stem(tok)
                    for tok in re.findall(
                        r"[\w']+", mem.get("memory", "")
                    )
                    if len(tok) >= 3
                )
                hits = sum(
                    1
                    for a in anchor_set
                    if any(_terms_match(a, d) for d in stems)
                )
                if hits >= min_anchors:
                    candidates.append(mem)

        if not candidates:
            logger.info(
                "[GREEN] Sweep event (seed=%s): no unjudged candidates;"
                " done.",
                seed_id[:8],
            )
            return True

        # Ranked shortlist: rare-anchor overlap first (best ranking per
        # the increment-1 findings), then accumulated relevance (stale
        # facts accumulate relevance while alive). The cap is a per-run
        # bound, not a completeness bound — the remainder stays queued.
        # Stem sets come from the corpus index (index-aligned with
        # current_memories) — no re-tokenization here.
        stems_by_id = {
            mem["id"]: corpus_index[i]
            for i, mem in enumerate(current_memories)
        }

        def _anchor_hits(mem: Dict) -> int:
            stems = stems_by_id.get(mem["id"], frozenset())
            return sum(
                1
                for a in anchor_set
                if light_stem(a) in stems
                or any(_terms_match(a, d) for d in stems)
            )

        candidates.sort(
            key=lambda m: (
                -_anchor_hits(m),
                -(m.get("relevance") or 0),
            )
        )
        shortlist = candidates[:shortlist_cap]
        partial = len(candidates) > len(shortlist)

        # Pool snapshot: the honest denominator for the startup label
        # (checked X of Y). Persisted on the event so the NEXT boot's
        # first label can show real progress before this run's own
        # traversal; the pool is live (grounds can grow between runs),
        # never a promise of remaining work.
        pool = len(candidates) + len(processed_set)
        event["pool_size"] = pool
        if report_event:
            try:
                report_event(0, 1, judged=len(processed_set), pool=pool)
            except Exception:
                pass  # progress reporting never breaks the sweep

        # Phase 2 — batched judgment over the visible shortlist.
        verdicts, rewrites, judgment_complete = self._judge_sweep_candidates(
            seed_id, seed_ground, seed_text, event.get("reason", ""),
            shortlist,
        )

        # Phase 3 — mechanical application, framework write paths only.
        superseded_ids, rewrite_count, unaffected_count = [], 0, 0
        shortlist_ids = {m["id"] for m in shortlist}
        for mem in shortlist:
            verdict = verdicts.get(mem["id"], "unaffected")
            if verdict == "supersede":
                superseded_ids.append(mem["id"])
            elif verdict == "rewrite":
                new_text = rewrites.get(mem["id"])
                if new_text:
                    self._update_memory(
                        mem["id"],
                        self._truncate_memory_text(new_text),
                        increment=0,
                    )
                    rewrite_count += 1
                else:
                    # A rewrite verdict without usable text is treated
                    # as unaffected (fail-safe: leave untouched).
                    unaffected_count += 1
            else:
                unaffected_count += 1

        if superseded_ids:
            relevance_sum = sum(
                (m.get("relevance") or 0)
                for m in shortlist
                if m["id"] in superseded_ids
            )
            self._set_memories_status(superseded_ids, "past")
            transfer_cap = config.get(
                "user_profile.green_memories.sweep"
                ".relevance_transfer_cap",
                5.0,
            )
            # The cap is per EVENT, not per run: a multi-run event
            # (remainder stays queued) must not absorb the cap anew on
            # every partial run.
            already = event.get("relevance_transferred", 0.0)
            transfer = min(
                relevance_sum, max(0.0, transfer_cap - already)
            )
            if transfer > 0:
                # Relevance inheritance: the correcting memory absorbs
                # the accumulated relevance of what it superseded
                # (bounded, capped) so truth never stays out-ranked by
                # what it replaced.
                self._reinforce_memory(seed_id, increment=transfer)
                event["relevance_transferred"] = already + transfer

        # Only JUDGED candidates leave the queue: a complete response
        # judges the whole shortlist (silence = unaffected); a salvaged
        # truncated response judges only the entries that made it out —
        # the unmentioned tail stays unprocessed and is re-judged next
        # run. Marking unjudged candidates processed would silently
        # skip them forever (the completeness hole this guard exists
        # for).
        judged_ids = list(verdicts.keys()) if not judgment_complete else None
        event["processed_candidate_ids"] = processed + list(
            judged_ids if judged_ids is not None else shortlist_ids
        )
        if report_event:
            try:
                report_event(
                    0, 1,
                    judged=len(event["processed_candidate_ids"]),
                    pool=pool,
                )
            except Exception:
                pass  # progress reporting never breaks the sweep
        logger.info(
            "[GREEN] Sweep seed=%s: %d superseded, %d rewritten,"
            " %d unaffected (shortlist %d/%d%s).",
            seed_id[:8],
            len(superseded_ids),
            rewrite_count,
            unaffected_count,
            len(shortlist),
            len(candidates) + len(processed_set),
            ", partial — remainder stays queued" if partial else "",
        )
        return not partial and judgment_complete

    def _judge_sweep_candidates(
        self,
        seed_id: str,
        seed_ground: str,
        seed_text: str,
        reason: str,
        candidates: List[Dict],
    ) -> Tuple[Dict[str, str], Dict[str, str], bool]:
        """One batched LLM judgment over the visible shortlist.
        Returns ({memory_id: verdict}, {memory_id: rewritten_text},
        complete) where ``complete`` is False when the response was
        salvaged from a truncated array (only the explicitly judged
        entries are trustworthy then). Anti-fabrication: verdict
        indexes are validated against the shortlist actually shown;
        unknown/malformed entries are dropped (logged); candidates the
        LLM stayed silent about default to unaffected when the response
        was complete (fail-safe: untouched) and stay UNJUDGED when it
        was truncated (they remain queued for a retry)."""
        prompt = self.template_manager.render(
            "framework.green_memories.sweep_judgment",
            {
                "seed_ground": seed_ground,
                "seed_text": seed_text,
                "reason": reason,
                "candidates": [
                    {
                        "id": m["id"],
                        "topic": m.get("topic") or "",
                        "text": m.get("memory") or "",
                    }
                    for m in candidates
                ],
            },
        )

        def _task(llm):
            return llm.chat(
                chat_history=[{"role": "user", "content": prompt}],
                stream=False,
            )

        result, _provider_used = self._run_with_memory_llm(_task)
        if result is self._ALL_MEMORY_PROVIDERS_FAILED:
            raise RuntimeError(
                "sweep judgment failed with all memory LLMs"
            )

        text = result.strip() if isinstance(result, str) else ""
        if text.startswith("```"):
            text = text.strip("`")
            if text.startswith("json"):
                text = text[4:]
            text = text.strip()
        entries, complete = self._parse_judgment_array(text)

        verdicts: Dict[str, str] = {}
        rewrites: Dict[str, str] = {}
        dropped = 0
        for entry in entries:
            if not isinstance(entry, dict):
                dropped += 1
                continue
            idx = entry.get("i")
            verdict = entry.get("v")
            if (
                not isinstance(idx, int)
                or isinstance(idx, bool)
                or not (0 <= idx < len(candidates))
            ):
                dropped += 1
                continue
            if verdict not in ("supersede", "rewrite", "unaffected"):
                dropped += 1
                continue
            mid = candidates[idx]["id"]
            if verdict == "rewrite":
                rewritten = entry.get("t")
                if (
                    not isinstance(rewritten, str)
                    or not rewritten.strip()
                    or rewritten.strip()
                    == (candidates[idx].get("memory") or "").strip()
                ):
                    # Rewrite without usable/distinct text degrades to
                    # unaffected (fail-safe).
                    verdicts[mid] = "unaffected"
                    continue
                rewrites[mid] = rewritten.strip()
            verdicts[mid] = verdict
        if dropped:
            logger.info(
                "[GREEN] Sweep judgment: %d malformed entry/entries"
                " dropped mechanically.",
                dropped,
            )
        return verdicts, rewrites, complete

    def _parse_judgment_array(
        self, text: str
    ) -> Tuple[List, bool]:
        """Parse the judgment response, salvaging a truncated array.

        A complete parse returns (entries, True). A response cut off by
        an output-token cap (observed with fallback providers on
        compact-model setups) still contains valid verdicts for the
        entries that made it out: bracket-depth scanning extracts the
        complete top-level objects and the response is flagged as
        truncated (False) so the caller treats unmentioned candidates
        as UNJUDGED (they stay queued) instead of silently unaffected.
        A response with no usable objects at all raises ValueError.
        """
        try:
            entries = json.loads(text)
            if isinstance(entries, list):
                return entries, True
        except json.JSONDecodeError:
            pass

        # Salvage: scan for complete top-level objects (string-aware,
        # escape-aware) so a truncated array yields its valid prefix.
        objects: List[str] = []
        depth = 0
        start: Optional[int] = None
        in_str = False
        escaped = False
        for pos, ch in enumerate(text):
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                if depth == 0:
                    start = pos
                depth += 1
            elif ch == "}":
                if depth > 0:
                    depth -= 1
                if depth == 0 and start is not None:
                    objects.append(text[start:pos + 1])
                    start = None

        salvaged: List = []
        for obj_text in objects:
            try:
                obj = json.loads(obj_text)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                salvaged.append(obj)
        if salvaged:
            logger.warning(
                "[GREEN] Sweep judgment response was TRUNCATED; salvaged"
                " %d complete entry/entries, remainder stays unjudged."
                " Raw output head: %r",
                len(salvaged),
                text[:200],
            )
            return salvaged, False
        logger.warning(
            "[GREEN] Sweep judgment output unusable. Raw output head: %r",
            text[:300],
        )
        raise ValueError(
            "sweep judgment output is not a valid JSON array"
        )

    def _extract_candidates_holistically(
        self,
        llm,
        chunk: Dict,
        prior_candidates: List[str],
        user_profile_summary: Optional[str],
    ) -> List[Dict]:
        """Phase A: one extractive call over a whole chunk view. No
        store access, no store vocabulary — the output is a candidate
        list only; everything store-related happens in Phase B."""
        candidate_topics = self.get_relevant_topics_for_context(
            chunk["view"],
            max_topics=config.get(
                "user_profile.green_memories.extraction_topic_candidates",
                15,
            ),
            min_similarity=0.0,
        )
        prompt = self.template_manager.render(
            "framework.green_memories.holistic_candidate_extraction",
            {
                "conversation_view": chunk["view"],
                "user_profile": user_profile_summary,
                "candidate_topics": candidate_topics,
                "prior_candidates": prior_candidates,
            },
        )
        system_prompt = self.template_manager.render(
            "framework.green_memories.holistic_candidate_extraction_system"
        )
        response = llm.chat(
            chat_history=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt},
            ],
            stream=False,
        )
        candidates, rejected = _parse_extraction_candidates(
            response, chunk["ref_ids"]
        )
        logger.info(
            "Phase A extracted %d candidate(s) from a %d-char view"
            " (%d rejected mechanically).",
            len(candidates),
            len(chunk["view"]),
            rejected,
        )
        return candidates

    def _extract_and_assimilate_memory(
        self,
        candidate: Dict,
        session_update_counts: Dict[str, int] = None,
        llm: Optional[LLMBackend] = None,
        user_profile_summary: Optional[str] = None,
        remaining_candidates: List[str] = None,
    ) -> Optional[Dict]:
        """Phase B of two-phase consolidation: pushes ONE candidate
        (synthesized holistically in Phase A) through the
        store-safe decision path — semantic search against the store,
        then ignore / create / reinforce / retract + validated status
        transitions + topic snapping. All store-safety logic lives
        here, deliberately; Phase A never touches the store.

        Args:
            candidate: candidate dict (text, topic_hint, refs,
                is_correction). ``refs`` are message ids validated at
                extraction time; the framework merges them into the
                memory's source attribution mechanically.
            remaining_candidates: texts of the remaining not-yet-
                assimilated candidates of the same chunk, shown to the
                LLM so candidate-vs-candidate conflicts resolve.
            user_profile_summary: Narrative profile from key memories, used
                as standing context so the extraction LLM can interpret the
                candidate with prior knowledge of the user.

        Returns:
            Optional[Dict]: The created or updated memory object, or None if no
                            change was made or a non-fatal error occurred.
        """
        candidate_text = (candidate.get("text") or "").strip()
        if not candidate_text:
            return None

        # Source attribution: message ids the candidate derives from,
        # validated mechanically at extraction time (refs ⊆ ids shown
        # in the view). Merged into the memory in one write, exactly
        # as the reinforcement path does today.
        source_ids = [
            r for r in (candidate.get("refs") or []) if isinstance(r, str)
        ]
        llm_response_str = ""

        active_llm = llm or self.llm
        memory_context_window = active_llm.get_context_window() or 4096

        try:
            # Step 1: the candidate text IS the snippet — written once
            # with the full conversation arc in view.
            conversation_snippet = candidate_text

            # Step 2: Find potentially related memories via semantic search
            # against the candidate text itself.
            query_text = candidate_text
            # # !!! DEBUG
            # logger.info(f"Memory assimilation query: '{query_text}'")
            existing_memories = []
            is_substantive = self._is_query_substantive(query_text)
            # # !!! DEBUG
            # logger.info(f"Is query substantive? {is_substantive}")
            if self.vector_storage and is_substantive:
                # Fetch a few relevant memories to provide context to the LLM
                if memory_context_window <= 8192:
                    search_limit = 20
                elif memory_context_window <= 32768:
                    search_limit = 35
                else:
                    search_limit = 60
                logger.info(
                    f"Context window is {memory_context_window},"
                    " dynamically setting memory search limit for LLM"
                    f" context to {search_limit}"
                )

                search_results = self.vector_storage.search_with_scores(
                    query_text,
                    limit=search_limit,
                )
                # # !!! DEBUG
                # logger.info(
                #     f"Vector search raw results: {search_results}"
                # )
                if search_results:
                    existing_memories = [
                        doc.get("metadata", {})
                        for doc, score in search_results
                    ]
                    logger.info(
                        f"Found {len(existing_memories)} related memories for"
                        " context."
                    )

                    # Temporal sibling expansion: fragments of one thread
                    # are typically created minutes apart (per-turn
                    # extraction), so retrieved hits act as anchors whose
                    # time-neighbors are likely the remaining shards.
                    # Surfacing them lets the LLM consolidate split
                    # memories into a single micro-story.
                    existing_memories = self._expand_with_temporal_siblings(
                        existing_memories, memory_context_window
                    )

                    # Topic-cluster expansion: a subject's shards live
                    # under one topic label and semantic search rarely
                    # surfaces all of them. Status lifecycle decisions
                    # (close/cancel a subject) need cluster-wide
                    # visibility, so same-topic siblings — past included
                    # — join the context. Visibility only: the LLM still
                    # judges each memory individually.
                    existing_memories = self._expand_with_topic_siblings(
                        existing_memories, memory_context_window
                    )

            # Remaining candidates of this chunk (no IDs — not
            # stored yet). Visibility only: they let the LLM tell a
            # candidate-vs-candidate conflict from a store conflict,
            # so two candidates covering one subject do not both
            # `create`.
            if remaining_candidates:
                logger.info(
                    "Showing %d remaining candidate(s) alongside"
                    " the decision context.",
                    len(remaining_candidates),
                )

            # IDs actually shown to the LLM for this decision. The
            # fail-closed validator allows status transitions only
            # against this set — same anti-fabrication contract as
            # agent digest citations.
            context_memory_ids = {
                mem.get("id") for mem in existing_memories if mem.get("id")
            }

            # Candidate topics for reuse: the nearest existing topic labels
            # to this exchange, via the cached topic embeddings. Without
            # this the extraction LLM invents a fresh descriptive label per
            # memory and the vocabulary degenerates into one-off titles
            # (~1 topic per memory), which dilutes topic-based boosting.
            # Cost is one small embedding (~ms) on top of an LLM call.
            candidate_topics = self.get_relevant_topics_for_context(
                conversation_snippet,
                max_topics=config.get(
                    "user_profile.green_memories.extraction_topic_candidates",
                    15,
                ),
                min_similarity=0.0,
            )

            # Old vector entries may predate the status column; render a
            # sane default instead of an empty Status field.
            for mem in existing_memories:
                if not mem.get("status"):
                    mem["status"] = "current"

            # Step 3: Use the LLM to decide on the action
            processing_prompt = self.template_manager.render(
                "framework.green_memories.consolidated_memory_processing",
                {
                    "candidate_text": conversation_snippet,
                    "existing_memories": existing_memories,
                    "candidate_topics": candidate_topics,
                    "user_profile": user_profile_summary,
                    "remaining_candidates": remaining_candidates or [],
                    "is_correction": bool(
                        candidate.get("is_correction")
                    ),
                },
            )
            system_prompt = self.template_manager.render(
                "framework.green_memories.extract_memory_candidate_system"
            )
            processing_history = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": processing_prompt},
            ]
            # # !!! DEBUG
            # logger.info(
            #     "Sending memory processing request to LLM with user prompt:\n---"
            #     f"-----\n{processing_prompt}\n--------"
            # )
            llm_response_str = active_llm.chat(
                chat_history=processing_history, stream=False
            )
            # !!! DEBUG
            logger.info(f"LLM raw response for memory processing:\n--------------\n{llm_response_str}\n-----------")
            decision = json.loads(llm_response_str)
            action = decision.get("action")

            # Status transitions proposed by the LLM. Skipped on
            # "ignore": deciding not to store anything must not mutate
            # the store's status either. Every proposal is validated
            # fail-closed against the context actually shown; the
            # framework executes the flips mechanically.
            pending_sweep_past_ids: List[str] = []
            if action != "ignore":
                # Mark as past: the conversation closed, canceled or
                # contradicted a followed subject. The template teaches
                # this on both create and reinforce. Requires stored
                # status 'current' (already-past/wrong proposals are
                # dropped harmlessly).
                validated_past_ids = self._filter_transition_ids(
                    decision.get("past_memory_ids"),
                    context_memory_ids,
                    required_status="current",
                )

                # Re-open: the user explicitly resumed a subject whose
                # memories were marked past. Requires stored status
                # 'past' so a hallucinated re-open can't do anything.
                validated_reopen_ids = self._filter_transition_ids(
                    decision.get("reopened_memory_ids"),
                    context_memory_ids,
                    required_status="past",
                )

                # Never mark past a memory this same decision re-opened.
                validated_past_ids = [
                    mid
                    for mid in validated_past_ids
                    if mid not in validated_reopen_ids
                ]

                if validated_reopen_ids:
                    logger.info(
                        "Re-opening %d memories to current: %s",
                        len(validated_reopen_ids),
                        validated_reopen_ids[:5],
                    )
                    self._set_memories_status(
                        validated_reopen_ids, "current"
                    )
                if validated_past_ids:
                    logger.info(
                        "Marking %d memories as past: %s",
                        len(validated_past_ids),
                        validated_past_ids[:5],
                    )
                    self._set_memories_status(validated_past_ids, "past")
                    # Sweep trigger: a transition that changed stored
                    # state. The seed (the decision's own memory) is
                    # recorded by the action branches below, once it
                    # exists (create) or is known (reinforce).
                    pending_sweep_past_ids = validated_past_ids

            # Step 4: Execute the decided action
            if action == "ignore":
                logger.info(
                    "LLM decided to ignore the conversation for memory."
                )
                return None

            elif action == "reinforce":
                memory_id = decision.get("memory_id")
                new_text = decision.get("new_memory_text")
                duplicates_to_delete = decision.get("duplicates", [])

                if not memory_id:
                    logger.warning(
                        "LLM chose 'reinforce' but provided no memory_id."
                    )
                    return None

                memory_id_to_keep = memory_id

                # Programmatically handle consolidation of duplicates
                if duplicates_to_delete:
                    all_candidate_ids = list(
                        set(duplicates_to_delete + [memory_id])
                    )

                    # Fetch all candidate memories from DB
                    placeholders = ",".join("?" for _ in all_candidate_ids)
                    cursor = self.storage.conn.cursor()
                    cursor.execute(
                        "SELECT * FROM user_memories WHERE id IN"
                        f" ({placeholders})",
                        all_candidate_ids,
                    )
                    candidate_memories = [
                        self._dict_from_row(row) for row in cursor.fetchall()
                    ]

                    if candidate_memories:
                        # Find the one with the highest relevance score
                        candidate_memories.sort(
                            key=lambda m: m.get("relevance", 0), reverse=True
                        )
                        memory_to_keep = candidate_memories[0]
                        memory_id_to_keep = memory_to_keep["id"]

                        # The rest are to be deleted
                        duplicates_to_delete = [
                            m["id"]
                            for m in candidate_memories
                            if m["id"] != memory_id_to_keep
                        ]

                        logger.info(
                            "Consolidating duplicates. Keeping memory"
                            f" {memory_id_to_keep} (relevance:"
                            f" {memory_to_keep['relevance']:.2f}) and"
                            f" deleting {len(duplicates_to_delete)} others."
                        )
                    else:
                        logger.warning(
                            "LLM suggested duplicates for consolidation, but"
                            " none were found in the database."
                        )
                        duplicates_to_delete = []  # Reset to avoid errors

                # Status guard: a PAST memory must never be silently
                # resurrected by a reinforce. If the decision explicitly
                # re-opened it (reopened_memory_ids, applied above), its
                # status is already 'current' again and this passes.
                cursor = self.storage.conn.cursor()
                cursor.execute(
                    "SELECT status FROM user_memories WHERE id = ?",
                    (memory_id_to_keep,),
                )
                status_row = cursor.fetchone()
                if status_row and status_row[0] == "past":
                    logger.warning(
                        "Blocked reinforce of past memory"
                        f" {memory_id_to_keep} (subject not re-opened)."
                    )
                    return None

                # Calculate decayed relevance increment for this session
                if session_update_counts is None:
                    session_update_counts = {}
                update_count = session_update_counts.get(memory_id_to_keep, 0)
                increment = self.scoring_config[
                    "session_relevance_increment"
                ] * (
                    self.scoring_config["session_relevance_decay_rate"]
                    ** update_count
                )
                session_update_counts[memory_id_to_keep] = update_count + 1

                processed_memory = None
                if new_text:
                    new_text = self._truncate_memory_text(new_text)

                    # This is a reinforcement that also updates the memory text.
                    logger.info(
                        f"LLM decided to update memory: {memory_id_to_keep}"
                    )
                    # The return from _update_memory is the updated memory object
                    # which needs to be passed back to the main loop.
                    processed_memory = self._update_memory(
                        memory_id_to_keep,
                        new_text,
                        source_ids=source_ids,
                        increment=increment,
                    )
                else:
                    # This is a simple reinforcement, just boosting the score.
                    logger.info(
                        f"LLM decided to reinforce memory: {memory_id_to_keep}"
                    )
                    self._reinforce_memory(
                        memory_id_to_keep, increment=increment
                    )

                # Sweep trigger: this decision marked memories past and
                # this memory is the correction that did it.
                if pending_sweep_past_ids:
                    self._record_sweep_event(
                        memory_id_to_keep,
                        reason=new_text
                        or (
                            processed_memory.get("memory", "")
                            if processed_memory
                            else ""
                        ),
                    )

                # Handle duplicates for deletion
                if duplicates_to_delete:
                    self._delete_memories(
                        duplicates_to_delete,
                        consolidate_into_id=memory_id_to_keep,
                    )

                return processed_memory

            elif action == "create":
                logger.info("LLM decided to create a new memory.")
                created = self._create_new_memory(
                    decision, source_ids=source_ids
                )
                if pending_sweep_past_ids and created:
                    self._record_sweep_event(
                        created.get("id", ""),
                        reason=created.get("memory", ""),
                    )
                return created

            elif action == "retract":
                # Accept both "memory_ids" (list) and "memory_id" (singular)
                # for robustness against LLM output variation.
                retract_ids = decision.get("memory_ids", [])
                singular_id = decision.get("memory_id")
                if singular_id and singular_id not in retract_ids:
                    retract_ids.append(singular_id)

                if not retract_ids:
                    logger.warning(
                        "LLM chose 'retract' but provided no memory_ids."
                    )
                    return None

                reason = decision.get("reason")

                # Same fail-closed contract as the status transitions:
                # only memories the LLM actually saw in the consolidation
                # context can be retracted. A fabricated ID here would
                # otherwise mark a real, unseen memory as wrong.
                retract_ids = self._filter_transition_ids(
                    retract_ids, context_memory_ids
                )
                if not retract_ids:
                    logger.warning(
                        "Retract proposal dropped: no listed memory is in the"
                        " consolidation context."
                    )
                    return None

                logger.info(
                    f"LLM decided to retract {len(retract_ids)}"
                    f" memories as wrong/hallucinated."
                    + (f" Reason: {reason}" if reason else "")
                )
                self._retract_memory(retract_ids, reason=reason)
                # Sweep trigger: a retraction changed stored state; the
                # retracted memory's ground is the traversal seed.
                self._record_sweep_event(
                    retract_ids[0], reason=reason or ""
                )
                return None

            else:
                logger.warning(f"LLM returned an unknown action: '{action}'")

            return None
        except json.JSONDecodeError:
            logger.warning(
                "LLM returned invalid JSON for memory processing:"
                f" {llm_response_str}"
            )
            raise ValueError("Invalid JSON returned by LLM")
        except Exception as e:
            logger.error(f"Failed to assimilate memory from conversation: {e}")
            # Re-raise to be caught by the main loop for poison-pill handling
            raise
