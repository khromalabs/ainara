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
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Lesser General Public License for more details.

"""Generic provider-fallback runner for internal-tier LLM tasks.

Internal tasks that must not depend on the main conversation provider
alone (memory consolidation, digest compilation, ...) run against the
``llm.memories_processors`` chain first — those providers are configured
for redundancy precisely for this kind of work — and fall back to the
primary LLM last. Failures (exceptions AND empty responses) blacklist
the provider for the lifetime of the supplied set so a dead provider is
tried once per call, not once per item.

Extracted from GREENMemories' ``_run_with_memory_llm`` (which carried a
TODO asking for exactly this); the digest compiler consumes it too.
"""

import logging
from typing import Any, Callable, Optional, Set, Tuple

from ainara.framework.config import config as config_manager

from . import create_llm_backend

logger = logging.getLogger(__name__)

# Sentinel: every provider in the chain failed. Distinct from None,
# which is a legitimate task result meaning "nothing to generate".
ALL_PROVIDERS_FAILED = object()

# Backends for named providers are built once and reused across call
# sites (memories, digest, ...) so a config entry maps to one backend.
_backend_cache: dict = {}


def get_provider_llm(
    provider_name: Optional[str], primary_llm
):
    """Return the backend for a named fallback provider.

    ``None`` resolves to the primary LLM. Named providers are built from
    the ``llm`` config block and cached module-wide.
    """
    if provider_name is None:
        return primary_llm

    if provider_name not in _backend_cache:
        _backend_cache[provider_name] = create_llm_backend(
            config_manager.get("llm", {}),
            selected_provider=provider_name,
        )

    return _backend_cache[provider_name]


def run_with_provider_fallback(
    task: Callable[[Any], Any],
    primary_llm: Any,
    blacklist: Optional[Set[str]] = None,
    providers: Optional[list] = None,
    get_llm: Optional[Callable] = None,
) -> Tuple[Any, Optional[str]]:
    """Run ``task(llm)`` against the first provider that succeeds.

    Providers from ``llm.memories_processors`` are attempted in order
    (or the explicit ``providers`` list); the primary LLM is always the
    final fallback. A provider is blacklisted in the supplied set when
    it raises OR returns an empty string — both count as failures. The
    primary provider (``None``) is never blacklisted: it is the last
    resort and there is nothing to fall back to.

    Returns ``(result, provider_name)`` on success, or
    ``(ALL_PROVIDERS_FAILED, None)`` when every provider failed.
    """
    if blacklist is None:
        blacklist = set()

    if providers is None:
        providers = config_manager.get("llm.memories_processors", []) or []

    if get_llm is None:
        get_llm = get_provider_llm

    for provider_name in [*providers, None]:
        if provider_name in blacklist:
            continue

        try:
            llm = get_llm(provider_name, primary_llm)
            result = task(llm)
        except Exception as exc:
            logger.warning(
                "LLM provider %r failed: %s",
                provider_name,
                exc,
            )
            if provider_name is not None:
                blacklist.add(provider_name)
            continue

        # Some providers (reasoning models with a capped completion
        # budget) return HTTP-success with an EMPTY `content` when the
        # analysis channel consumes all tokens. An empty string is a
        # failure, not a result: fall through to the next provider.
        # (None is a legitimate result meaning "nothing to generate".)
        if isinstance(result, str) and not result.strip():
            logger.warning(
                "LLM provider %r returned an empty response;"
                " trying next provider",
                provider_name,
            )
            if provider_name is not None:
                blacklist.add(provider_name)
            continue

        return result, provider_name

    return ALL_PROVIDERS_FAILED, None
