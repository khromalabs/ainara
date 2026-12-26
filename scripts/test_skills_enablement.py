#!/usr/bin/env python3
"""Offline gate for the framework skill-enablement mechanism.

Covers ainara/framework/capabilities/enablement.py:
  - effective-disablement computation (skills.disabled / skills.enabled /
    enabled_by_default defaults, computed on every pass),
  - the one-time migration of the retired skills.builder.enabled flag,
    against the REAL ConfigManager (verifies the persisted write-back:
    legacy key gone from the user's YAML, empty subsections pruned),
plus a declaration sanity check on the Skill base class and the one
default-off core skill (tools_skillbuilder).

Run: python scripts/test_skills_enablement.py
"""

import copy
import os
import sys
import tempfile
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ainara.framework.capabilities import enablement  # noqa: E402
from ainara.framework.config import ConfigManager  # noqa: E402


PASS = 0
FAIL = 0


def check(name, cond, detail=None):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok: {name}")
    else:
        FAIL += 1
        print(f"  FAIL: {name} — {detail!r}")


class FakeConfig:
    """Duck-typed stand-in for ConfigManager's read surface (in-memory)."""

    def __init__(self, data=None):
        self.data = data if data is not None else {}

    def _walk(self, key_path):
        parts = key_path.split(".")
        current = self.data
        for part in parts[:-1]:
            if not isinstance(current, dict) or part not in current:
                return None, parts[-1], None
            current = current[part]
        return current, parts[-1], current if isinstance(current, dict) else None

    def get_exact(self, key_path, default=None):
        container, leaf, _ = self._walk(key_path)
        if isinstance(container, dict) and leaf in container:
            return container[leaf]
        return default

    def set_exact(self, key_path, value):
        container, leaf, parent = self._walk(key_path)
        target = container if isinstance(container, dict) else parent
        if target is None:
            parts = key_path.split(".")
            current = self.data
            for part in parts[:-1]:
                current = current.setdefault(part, {})
            current[parts[-1]] = value
            return
        target[leaf] = value


def cap(default_off=False):
    return {"type": "skill", "enabled_by_default": False} if default_off else {
        "type": "skill"
    }


def test_apply_enablement():
    print("apply_enablement:")
    apply = enablement.apply_enablement

    # Defaults: nothing disabled without user lists
    caps = {"a": cap(), "b": cap(default_off=True)}
    cfg = FakeConfig()
    apply(caps, cfg)
    check("default-on enabled", caps["a"]["disabled"] is False)
    check("default-off disabled", caps["b"]["disabled"] is True)

    # skills.enabled rescues a default-off skill
    caps = {"b": cap(default_off=True)}
    apply(caps, FakeConfig({"skills": {"enabled": ["b"]}}))
    check("skills.enabled rescues default-off", caps["b"]["disabled"] is False)

    # skills.disabled disables anything, wins over skills.enabled
    caps = {"a": cap(), "b": cap(default_off=True)}
    apply(caps, FakeConfig({"skills": {"disabled": ["b"], "enabled": ["b"]}}))
    check("skills.disabled wins over skills.enabled",
          caps["b"]["disabled"] is True)
    caps = {"a": cap()}
    apply(caps, FakeConfig({"skills": {"disabled": ["a"]}}))
    check("skills.disabled disables default-on", caps["a"]["disabled"] is True)

    # Invalid list values are ignored (fail open to defaults)
    caps = {"a": cap(), "b": cap(default_off=True)}
    apply(caps, FakeConfig({"skills": {"disabled": "b", "enabled": [1, 2]}}))
    check("invalid disabled list ignored", caps["a"]["disabled"] is False)
    check("invalid enabled list ignored", caps["b"]["disabled"] is True)

    # Computation is stateless per pass (dynamic defaults, never seeded)
    caps = {"b": cap(default_off=True)}
    apply(caps, FakeConfig())
    check("pass 1: default-off", caps["b"]["disabled"] is True)
    apply(caps, FakeConfig({"skills": {"enabled": ["b"]}}))
    check("pass 2: rescued", caps["b"]["disabled"] is False)
    apply(caps, FakeConfig())
    check("pass 3: back to default-off", caps["b"]["disabled"] is True)


def real_config_with(initial: dict) -> ConfigManager:
    """Real ConfigManager backed by a temp YAML file (offline)."""
    cfg = ConfigManager()
    fd, path = tempfile.mkstemp(suffix=".yaml")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(initial, f)
    cfg.config_file_path = path
    cfg.config = copy.deepcopy(initial)
    cfg.last_modified_time = os.path.getmtime(path)
    return cfg


def persisted(path) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def test_migration():
    print("migrate_legacy_builder_flag (real ConfigManager, temp YAML):")
    migrate = enablement.migrate_legacy_builder_flag
    builder_id = enablement.DEFAULT_OFF_BUILDER_ID

    # No legacy key: nothing to do
    cfg = real_config_with({"skills": {"disabled": ["x"]}})
    check("no legacy key -> no-op", migrate(cfg) is False)
    check("no legacy key -> config untouched",
          cfg.get_exact("skills.enabled", None) is None)

    # Legacy false: key removed, nothing rescued
    cfg = real_config_with({"skills": {"builder": {"enabled": False}}})
    check("legacy false -> migrated", migrate(cfg) is True)
    check("legacy false -> key removed from memory",
          cfg.get_exact("skills.builder.enabled", None) is None)
    check("legacy false -> key removed from file",
          "builder" not in persisted(cfg.config_file_path).get("skills", {}))
    check("legacy false -> not rescued",
          builder_id not in cfg.get_exact("skills.enabled", []))

    # Legacy true: rescued into skills.enabled, key (and emptied builder
    # subsection) removed — in memory AND persisted to the YAML file
    cfg = real_config_with({"skills": {"builder": {"enabled": True}}})
    check("legacy true -> migrated", migrate(cfg) is True)
    check("legacy true -> rescued",
          cfg.get_exact("skills.enabled") == [builder_id])
    check("legacy true -> legacy key removed",
          cfg.get_exact("skills.builder.enabled", None) is None)
    check("legacy true -> empty builder subsection pruned",
          cfg.get_exact("skills.builder", None) is None)
    on_disk = persisted(cfg.config_file_path)
    check("legacy true -> write-back persisted",
          on_disk.get("skills", {}) == {"enabled": [builder_id]})

    # Idempotent: second run finds nothing
    check("second run -> no-op", migrate(cfg) is False)

    # Legacy true with skills.enabled already containing the id
    cfg = real_config_with({
        "skills": {"builder": {"enabled": True}, "enabled": [builder_id]}
    })
    migrate(cfg)
    check("already-rescued -> no duplicate",
          cfg.get_exact("skills.enabled") == [builder_id])
    check("already-rescued -> key removed",
          cfg.get_exact("skills.builder.enabled", None) is None)


def test_declarations():
    print("class declarations:")
    from ainara.framework.skill import Skill
    from ainara.orakle.skills.tools.skillbuilder import ToolsSkillbuilder

    check("Skill base default is enabled", Skill.enabled_by_default is True)
    check("Skill base advice is None", Skill.advice is None)
    check("skillbuilder declares default-off",
          ToolsSkillbuilder.enabled_by_default is False)
    check("skillbuilder carries advice",
          isinstance(ToolsSkillbuilder.advice, str)
          and len(ToolsSkillbuilder.advice) > 0)
    check("skillbuilder has no bespoke gate left",
          not hasattr(ToolsSkillbuilder, "_enabled")
          and not hasattr(sys.modules["ainara.orakle.skills.tools.skillbuilder"],
                          "ENABLED_KEY"))
    inst = ToolsSkillbuilder.__new__(ToolsSkillbuilder)
    check("skillbuilder no longer toggles hiddenCapability",
          getattr(inst, "hiddenCapability", False) is False)


def main():
    test_apply_enablement()
    test_migration()
    test_declarations()
    print(f"\n{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
