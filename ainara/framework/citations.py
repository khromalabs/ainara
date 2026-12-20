# Ainara AI Companion Framework Project
# Copyright (C) 2025 Rubén Gómez - khromalabs.org
#
# This file is dual-licensed under:
# 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
#    (See the included LICENSE_LGPL3.txt file or look into
#    <https://www.gnu.org/licenses/lgpl-3.0.html for details)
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

"""The citation contract shared by every engine that synthesizes a
cited report over retrieved evidence (Deep Recall's digest, Reflex
Recall's topic profile).

The contract is mechanical and has three parts:

1. Citation syntax: ``[K:id]`` / ``[K:id @ timestamp]`` brackets
   (``CITATION_RE``), where K is a one-letter evidence kind (M = memory,
   L = log line). Comma-separated lists inside one bracket are legal
   (``[M:4, M:5]``) — production incident 2026-11-30: gemini-3.8-flash
   writes citation lists; the old per-handle regex ([^\\]\\s@]+) parsed
   the trailing comma into the handle ("4,") and every valid digest was
   rejected as fabricated, burning the provider. ``iter_citation_handles``
   checks each listed handle individually.
2. The handle registry (``CitationRegistry``): tools register each
   evidence hit under a short sequential handle ([M:1], [L:2], ...) so
   the model cites trivially-copyable integers instead of transcribing
   long ids — citation fabrication becomes a copy error instead of a
   recall failure (the dominant production rejection). The registry
   expands handles back to real ids before the report leaves the
   engine, so the trail and the interpretation keep real citations.
   The optional '@ timestamp' part is tolerated on input and rewritten
   on expansion.
3. The anti-fabrication validator (``valid_citations``): every (kind,
   handle) pair a synthesis cites must have been registered from an
   actual tool/retrieval result. Engines own the retry/nudge policy on
   failure; the registry only judges.

This module holds ONLY the contract — no retrieval, no LLM loop, no
retry policy. Engine-specific machinery (evidence budgets, surrender
guards, nudges) lives with its engine.
"""

import re
from typing import Dict, Optional, Tuple

# Handles are the short per-attempt integers the tools advertise; the
# registry expands them to real ids before the digest leaves the
# engine. Kind is captured per bracket; the optional @ part is
# tolerated on input, rewritten on expansion.
CITATION_RE = re.compile(r"\[([ML]):([^\]]+)\]")


def iter_citation_handles(content: str):
    """Yield the individual handles inside one citation bracket,
    tolerating comma-separated lists ([M:4, L:5]) and an optional
    '@ timestamp' suffix per item."""
    for item in content.split(","):
        item = item.strip()
        if not item:
            continue
        # Tolerated '@ timestamp' suffix goes before any kind prefix
        # split ("7 @ 2026-09-17T09:01:00": the timestamp carries
        # colons).
        item = item.split("@", 1)[0].strip()
        # Subsequent list items repeat the kind prefix ("4, L:5").
        if ":" in item:
            item = item.split(":", 1)[1].strip()
        if item:
            yield item


class CitationRegistry:
    """The citation-handle registry: short-handle bookkeeping for one
    synthesis attempt, plus the mechanical anti-fabrication validator.

    One keyspace per attempt: handles are globally unique across kinds
    ([M:1] and [L:2] can coexist; the next registration takes handle 3
    regardless of kind)."""

    def __init__(self):
        self._by_handle: Dict[str, Tuple[str, object, Optional[str]]] = {}
        self._counter = 0

    def register(self, kind: str, real_id, ts=None) -> str:
        """Map a real evidence id to (or return its existing) short
        handle."""
        for handle, (k, rid, _) in self._by_handle.items():
            if k == kind and rid == real_id:
                return handle
        self._counter += 1
        handle = str(self._counter)
        self._by_handle[handle] = (kind, real_id, ts)
        return handle

    def _resolve(self, kind: str, handle: str):
        entry = self._by_handle.get(str(handle))
        return entry if entry and entry[0] == kind else None

    def valid_citations(self, found) -> bool:
        """True when every (kind, handle) pair the synthesis cites was
        actually registered from a retrieval result. `found` is the
        output of CITATION_RE.findall() over the synthesis text;
        comma-separated lists inside one bracket are expanded before
        checking."""
        return all(
            self._resolve(kind, handle)
            for kind, content in found
            for handle in iter_citation_handles(content)
        )

    def handle_list(self) -> str:
        """All registered handles as mechanical text (for repair
        nudges)."""
        def _sort_key(item):
            handle, (kind, _, _) = item
            try:
                return (kind, int(handle))
            except ValueError:
                return (kind, 0)
        return ", ".join(
            f"{kind}:{handle}"
            for handle, (kind, _, _) in sorted(
                self._by_handle.items(), key=_sort_key
            )
        )

    def expand(self, text: str) -> str:
        """Rewrite handle citations back to real ids (the report that
        leaves the engine always carries real citations). A list
        bracket expands into one full citation per item."""
        def _repl(match):
            kind = match.group(1)
            parts = []
            for handle in iter_citation_handles(match.group(2)):
                entry = self._resolve(kind, handle)
                if not entry:
                    parts.append(f"{kind}:{handle}")
                    continue
                _, real_id, ts = entry
                # Both kinds carry their date when one exists: the
                # report is the consumer's only view of the past, and
                # an undated fact reads as recent.
                if ts:
                    parts.append(f"[{kind}:{real_id} @ {ts}]")
                else:
                    parts.append(f"[{kind}:{real_id}]")
            return " ".join(parts) if parts else match.group(0)
        return CITATION_RE.sub(_repl, text)
