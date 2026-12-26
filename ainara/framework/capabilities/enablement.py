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

"""Skill enablement: the single framework-level enable/disable mechanism.

Effective state is computed on every discovery pass (never seeded once) from
two user lists and the per-class factory default
(``Skill.enabled_by_default``):

    disabled = (id in skills.disabled)
               or (not skill.enabled_by_default and id not in skills.enabled)

``skills.disabled`` is the user's explicit off (wins over everything);
``skills.enabled`` rescues a default-off skill. Computing dynamically means a
newly default-off skill in an update lands off for existing installs too,
while both lists keep respecting every past user choice. Disabled
capabilities remain loaded (re-enabling is restart-free) but are excluded
from the ``llm`` view — routing, the matcher candidate pool, the scheduler —
and fail closed on direct execution. A disabled skill is simply *invisible*:
no crafted refusal copy exists anywhere.

Design record: docs/proposals/skills-enablement-unification.md.
"""

import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

# Retired per-skill enable flag (skillbuilder's interim static gate): migrated
# to skills.enabled and removed from the user's config on startup.
LEGACY_BUILDER_FLAG = "skills.builder.enabled"

# The only current default-off core skill; the legacy flag rescues it.
DEFAULT_OFF_BUILDER_ID = "tools_skillbuilder"


def validate_id_list(value: Any, key_path: str) -> List[str]:
    """Return ``value`` as a list of capability IDs, or [] when invalid.

    Invalid config values (wrong type, non-string entries) are ignored with a
    warning — fail open to the defaults, never crash discovery.
    """
    if value is None:
        return []
    if not isinstance(value, list) or not all(
        isinstance(cid, str) for cid in value
    ):
        logger.warning(
            "Ignoring invalid '%s' config value (expected a list of"
            " strings): %r",
            key_path,
            value,
        )
        return []
    return value


def apply_enablement(capabilities: Dict[str, Dict[str, Any]], config) -> None:
    """Compute ``disabled`` for every discovered capability, in place.

    ``config`` is anything exposing ``get_exact`` (the ConfigManager in
    production, a stub in tests).
    """
    disabled_set = set(
        validate_id_list(config.get_exact("skills.disabled", []), "skills.disabled")
    )
    enabled_set = set(
        validate_id_list(config.get_exact("skills.enabled", []), "skills.enabled")
    )

    num_user_disabled = 0
    num_default_off = 0
    for name, cap_data in capabilities.items():
        user_disabled = name in disabled_set
        default_off = cap_data.get("enabled_by_default", True) is False
        cap_data["disabled"] = user_disabled or (
            default_off and name not in enabled_set
        )
        if user_disabled:
            num_user_disabled += 1
        elif cap_data["disabled"]:
            num_default_off += 1

    if num_user_disabled:
        logger.info(
            "%d capabilities disabled by config (skills.disabled).",
            num_user_disabled,
        )
    if num_default_off:
        logger.info(
            "%d default-off capabilities disabled until enabled"
            " (skills.enabled).",
            num_default_off,
        )


def migrate_legacy_builder_flag(config) -> bool:
    """One-time migration of the retired ``skills.builder.enabled`` flag.

    An explicit ``true`` rescues ``tools_skillbuilder`` into
    ``skills.enabled`` (persisted); the legacy key is removed from the
    user's config in every case, so the migration is idempotent by
    construction and leaves no dead key behind (proposal D3).

    Returns True when a legacy key was found and migrated.
    """
    legacy = config.get_exact(LEGACY_BUILDER_FLAG, None)
    if legacy is None:
        return False

    if legacy is True:
        enabled = validate_id_list(
            config.get_exact("skills.enabled", []), "skills.enabled"
        )
        if DEFAULT_OFF_BUILDER_ID not in enabled:
            enabled.append(DEFAULT_OFF_BUILDER_ID)
            config.set_exact("skills.enabled", enabled)
            logger.info(
                "Migrated legacy flag '%s': '%s' rescued into"
                " skills.enabled.",
                LEGACY_BUILDER_FLAG,
                DEFAULT_OFF_BUILDER_ID,
            )
        else:
            logger.info(
                "Legacy flag '%s' was true but '%s' is already in"
                " skills.enabled.",
                LEGACY_BUILDER_FLAG,
                DEFAULT_OFF_BUILDER_ID,
            )
    else:
        logger.info(
            "Legacy flag '%s' was not true; nothing rescued.",
            LEGACY_BUILDER_FLAG,
        )

    config.remove_exact(LEGACY_BUILDER_FLAG)
    logger.info("Removed legacy config key '%s'.", LEGACY_BUILDER_FLAG)
    return True
