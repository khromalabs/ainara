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

from abc import ABC, abstractmethod
from typing import Optional

from ainara.framework.config import nexus_prefix_from_module_name
from ainara.framework.skill_properties import ConfigurablePropertiesMixin


class Skill(ConfigurablePropertiesMixin, ABC):
    """Base class for all Orakle skills.

    Subclasses should normally only need to define:

      - ``run``
      - ``matcher_info``

    Everything else has a safe default.

    Configuration that should be exposed to the wizard/assistant is declared
    through the class-level ``_PROPERTIES`` mapping.

    Reserved result fields (extracted by the framework, never delivered to
    components or history as skill data):

      - ``close_panel`` — ask the framework to close the skill's panel
        (panel-mode UI skills; issue #30).
      - ``analysis`` — skill-side digest payload (issue #26, ladder tier
        1): the skill's own distilled findings. Travels only on the model
        channel: stripped from the result before render/history, persisted
        as a mechanical trail record and fed to the interpretation pass
        in place of the raw data.
    """

    # Declared compound scope (tier contract, see
    # docs/architecture/orakle-routing.md): True when the skill's own
    # documented contract covers multi-part requests — internal steps
    # absorbing the whole request and returning ONE unified result.
    # Passed through the capabilities payload (opt-in, absent by
    # default) and rendered mechanically in the skill's selection block
    # so the selection LLM can take a compound request directly instead
    # of always delegating it to an agentic process. The claim must be
    # explicit on the card; inferred scope is never trusted.
    compound_scope = False

    # Declared conversational delivery contract (opt-in, absent by
    # default): names a template that replaces the generic
    # command-interpretation one when the skill's result is worded
    # into speech. The template receives the same variable set as the
    # generic one, plus ``analysis`` (the skill-side digest, when one
    # was extracted).
    interpretation_template: Optional[str] = None

    # ------------------------------------------------------------------
    # Optional metadata defaults
    # ------------------------------------------------------------------
    hiddenCapability = False

    # Declared tier visibility (skill-audiences proposal): which LLM
    # consumers may see and call this skill — "conversation" (the
    # assistant) and/or "agent" (Bureau agents). Default: both. The
    # reserved category directories (skills/agent/, skills/assistant/)
    # DERIVE the audience and override this attribute; explicit
    # declaration only matters on neutral ground. Enforcement is
    # mechanical: the audience axis filters each tier's capability
    # payload, and an id absent from a tier's payload is simply
    # uncallable there.
    audiences: tuple = ("conversation", "agent")

    default_schedule = None

    # Factory default only — never read as runtime state. The effective
    # enablement is computed by the capabilities manager on every discovery
    # pass from this default plus the user's `skills.disabled` /
    # `skills.enabled` lists (docs/proposals/skills-enablement-unification.md):
    # a default-off skill (False) stays disabled until the user rescues it
    # via `skills.enabled`. While disabled, a capability is simply invisible
    # to routing — there is no refusal path of its own.
    enabled_by_default: bool = True

    # Author-written guidance for the enabling decision: concrete, mechanical
    # facts (what the skill actually does), never generic danger language.
    # Carried in the capabilities payload (when set) and rendered by the
    # wizard's finish step as a highlighted note next to the skill (D6).
    advice: Optional[str] = None

    def __init__(self):
        super().__init__()

        self.name = self.__class__.__name__
        self.connector_manager = None
        self.required_data = {}

        # Backward-compatible instance default; the class attribute above is
        # still used for discovery before instantiation.
        self.default_schedule = None

        # Used later by discovery to warn when a subclass skipped
        # ``super().__init__()``.
        self._ainara_initialized = True

        # Eagerly resolve and validate all declared `_PROPERTIES`.
        #
        # This populates `self.properties` and raises
        # ``SkillConfigurationError`` immediately when configuration is
        # invalid.
        _ = self.properties

    @classmethod
    def _get_config_prefix(cls) -> str:
        """Return the full config prefix for this skill class.

        Nexus skills will resolve:

            module: acme.tools.crypto.tradingorders
            prefix: skills.nexus.acme.tools.crypto.tradingorders

        Native/non-Nexus skills currently resolve to an empty prefix.
        """
        return nexus_prefix_from_module_name(cls.__module__)

    @property
    def description(self) -> str:
        """Return the skill description from the class docstring."""
        return self.__class__.__doc__ or ""

    @property
    @abstractmethod
    def matcher_info(self) -> str:
        """Return the matcher text used by Orakle for skill discovery."""
        raise NotImplementedError

    @abstractmethod
    def run(self):
        """Execute the skill."""
        raise NotImplementedError
