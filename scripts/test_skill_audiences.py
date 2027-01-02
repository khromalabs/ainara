#!/usr/bin/env python3
"""Offline checks for the skill-audiences mechanism (Phase 1).

Covers:
1. ``_resolve_audiences`` derivation rules: reserved category
   directories win over explicit attributes; explicit declaration
   honored on neutral ground; default is both tiers.
2. ``CapabilitiesManager.get_capabilities`` audience filtering: tier
   requests exclude foreign skills, None serves everything, legacy
   payloads without the field stay visible.
"""

import sys

from ainara.framework.capabilities.skills import _resolve_audiences
from ainara.framework.capabilities.manager import CapabilitiesManager

PASS = 0
FAIL = 0


def check(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


class Fake:
    def __init__(self, audiences=None):
        if audiences is not None:
            self.audiences = audiences


def test_resolve_audiences():
    print("audience derivation (_resolve_audiences):")

    check(
        "default (neutral ground, no declaration) is both tiers",
        _resolve_audiences(Fake(), ("system", "clipboard"), False)
        == ("conversation", "agent"),
    )
    check(
        "agent/ directory derives agent-only",
        _resolve_audiences(Fake(), ("agent", "plans"), False) == ("agent",),
    )
    check(
        "assistant/ directory derives conversation-only",
        _resolve_audiences(Fake(), ("assistant", "conductor"), False)
        == ("conversation",),
    )
    check(
        "explicit attribute honored on neutral ground",
        _resolve_audiences(
            Fake(("agent",)), ("system", "conductor"), False
        )
        == ("agent",),
    )
    check(
        "directory derivation wins over contradicting attribute",
        _resolve_audiences(
            Fake(("conversation",)), ("agent", "plans"), False
        )
        == ("agent",),
    )
    check(
        "flat layout (user skills) never derives from the file stem",
        _resolve_audiences(Fake(("agent",)), ("agent",), True) == ("agent",),
    )
    check(
        "flat layout without declaration defaults to both",
        _resolve_audiences(Fake(), ("supermarket",), True)
        == ("conversation", "agent"),
    )


def _stub_manager(capabilities):
    manager = CapabilitiesManager.__new__(CapabilitiesManager)
    manager.capabilities = capabilities
    return manager


def _cap(name, audiences=None, hidden=False, enabled_by_default=True):
    data = {
        "type": "orakle_skill",
        "origin": "local",
        "description": f"{name} description",
        "matcher_info": "",
        "run_info": {"parameters": {}},
        "enabled": enabled_by_default,
    }
    if hidden:
        data["hidden"] = True
    if not enabled_by_default:
        # The capabilities manager computes "disabled" at discovery
        # time (enablement lists); get_capabilities only reads it.
        data["disabled"] = True
    if audiences is not None:
        data["audiences"] = audiences
    return data


def test_get_capabilities_filtering():
    print("serving filter (get_capabilities audience param):")
    manager = _stub_manager(
        {
            "agent_plans": _cap("agent_plans", ("agent",)),
            "assistant_plan_conductor": _cap(
                "assistant_plan_conductor", ("conversation",)
            ),
            "system_clipboard": _cap("system_clipboard"),
            "legacy_skill": _cap("legacy_skill", None),
            "hidden_one": _cap("hidden_one", ("conversation",), hidden=True),
            "disabled_one": _cap(
                "disabled_one", ("conversation",), enabled_by_default=False
            ),
        }
    )

    conv = manager.get_capabilities(audience="conversation")
    check(
        "conversation tier excludes agent-only skills",
        "agent_plans" not in conv,
        f"got {sorted(conv)}",
    )
    check(
        "conversation tier includes conversation-only skills",
        "assistant_plan_conductor" in conv,
    )
    check(
        "conversation tier includes both-tier skills",
        "system_clipboard" in conv,
    )

    agent = manager.get_capabilities(audience="agent")
    check(
        "agent tier excludes conversation-only skills",
        "assistant_plan_conductor" not in agent,
        f"got {sorted(agent)}",
    )
    check(
        "agent tier includes agent-only skills",
        "agent_plans" in agent,
    )

    everything = manager.get_capabilities()
    check(
        "no audience param serves all tiers (scheduler/internal compat)",
        {"agent_plans", "assistant_plan_conductor", "system_clipboard"}
        <= set(everything),
        f"got {sorted(everything)}",
    )

    check(
        "hidden skills excluded regardless of audience",
        "hidden_one" not in manager.get_capabilities(
            audience="conversation"
        ),
    )
    check(
        "disabled skills excluded from llm view regardless of audience",
        "disabled_one" not in manager.get_capabilities(
            audience="conversation"
        ),
    )

    check(
        "legacy payload without audiences field stays visible to a tier",
        "legacy_skill" in conv and "legacy_skill" in agent,
    )


def main():
    test_resolve_audiences()
    test_get_capabilities_filtering()
    print(f"\n{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
