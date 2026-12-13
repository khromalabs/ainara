"""Component tests for the capability digest (framework/capability_digest.py).

Uses a stub LLM and the live Orakle payload if the server is reachable,
otherwise a synthetic payload; validation-gate tests always run on the
synthetic payload so results are server-independent. Run:

    python scripts/test_capability_digest.py
"""

import json
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ainara.framework.capability_digest import (  # noqa: E402
    build_capability_digest,
    payload_hash,
    _HEADER,
    _parse_entries,
    _salvage_entries,
    _validate_entries,
)

ORAKLE_URL = "http://localhost:8100/capabilities?type=llm"

SYNTHETIC_PAYLOAD = {
    "search_web": {
        "description": "Search the internet for information about any topic,"
        " product, news, current events, or factual questions using multiple"
        " search providers.",
        "run_info": {
            "parameters": {
                "query": {"type": "string", "required": True,
                          "description": "Search web query string"},
                "search_type": {
                    "type": "one of: 'comprehensive', 'academic', 'recent',"
                    " 'exploratory', 'news', 'crypto', 'jobs'",
                    "required": False,
                    "description": "Type of search to perform",
                },
                "recency": {
                    "type": "string or list of strings",
                    "required": False,
                    "description": "Filter results by recency (e.g. '24h',"
                    " '7d', '1w').",
                },
            }
        },
    },
    "memory_deep_recall": {
        "description": "Deliberate recall of the user's own past: their"
        " memories and conversation records.",
        "run_info": {"parameters": {}},
    },
    "tools_calculator": {
        "description": "Evaluation of non-trivial mathematical expressions",
        "run_info": {"parameters": {}},
    },
}


def load_capabilities():
    """Processed capability list from the live server or the synthetic one."""
    try:
        with urllib.request.urlopen(ORAKLE_URL, timeout=5) as resp:
            raw = json.load(resp)
        print("[load] live Orakle payload")
    except Exception as exc:
        print(f"[load] live server unreachable ({exc}); synthetic payload")
        raw = SYNTHETIC_PAYLOAD
    return process_payload(raw)


def process_payload(raw):
    capabilities = []
    for name, info in raw.items():
        params = []
        for pname, pinfo in (
            (info.get("run_info") or {}).get("parameters") or {}
        ).items():
            params.append(
                {
                    "name": pname,
                    "type": pinfo.get("type", ""),
                    "description": pinfo.get("description", ""),
                    # Mirror the flat payload shape: required/default are
                    # hashed and rendered by the digest.
                    "required": pinfo.get("required", False),
                    "default": pinfo.get("default"),
                }
            )
        capabilities.append(
            {"name": name, "description": info.get("description", ""),
             "parameters": params}
        )
    return capabilities


class StubLLM:
    """Minimal LLM stand-in returning canned compiler responses."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def chat(self, chat_history=None, stream=False, reasoning_effort=None):
        self.calls += 1
        return self.responses.pop(0) if self.responses else ""


def json_response(entries):
    return "```json\n" + json.dumps(entries) + "\n```"


def covering_response(capabilities):
    """Valid compiler response covering every capability of the payload.

    Entry text carries the fixed option lists verbatim where present, so
    the closed-list rendering can be asserted on any payload.
    """
    entries = []
    for i, cap in enumerate(capabilities):
        fixed = [
            f"{p['name']}: "
            + "|".join(
                v
                for v in [
                    s.strip("'\" ")
                    for s in str(p.get("type", "")).split("of:")[-1].split(",")
                ]
                if v
            )
            for p in cap["parameters"]
            if "one of:" in str(p.get("type", "")).lower()
        ]
        text = f"perform ability {i} via the matching backend"
        if fixed:
            text += " — fixed options: " + "; ".join(fixed)
        entries.append({"text": text, "covers": [cap["name"]]})
    return entries


def main():
    failures = []
    capabilities = load_capabilities()

    # --- 1. payload hash: stable, and sensitive to wording changes ---
    h1 = payload_hash(capabilities)
    h2 = payload_hash(capabilities)
    if h1 != h2:
        failures.append("payload_hash is not stable")
    tweaked = [dict(c) for c in capabilities]
    tweaked[0] = dict(tweaked[0], description=tweaked[0]["description"] + " x")
    if payload_hash(tweaked) == h1:
        failures.append("payload_hash ignores description changes")
    # required/default flips are rendered in entries ("requires: ...") —
    # a flip without a name/type/description change must still recompile.
    req_tweaked = [dict(c) for c in capabilities]
    req_params = [dict(p) for p in req_tweaked[0]["parameters"]]
    if req_params:
        req_params[0] = dict(req_params[0],
                             required=not req_params[0].get("required"))
        req_tweaked[0] = dict(req_tweaked[0], parameters=req_params)
        if payload_hash(req_tweaked) == h1:
            failures.append("payload_hash ignores required-flag changes")
    def_tweaked = [dict(c) for c in capabilities]
    def_params = [dict(p) for p in def_tweaked[0]["parameters"]]
    if def_params:
        def_params[0] = dict(def_params[0], default="other")
        def_tweaked[0] = dict(def_tweaked[0], parameters=def_params)
        if payload_hash(def_tweaked) == h1:
            failures.append("payload_hash ignores default changes")
    print(f"[ok] payload hash stable: {h1[:12]}")

    # --- 2. mechanical fallback: closed lists, cached ---
    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp) / "capability_digest.json"
        digest = build_capability_digest(capabilities, None, cache_path=cache)
        if "..." in digest or "…" in digest:
            failures.append("mechanical menu contains an ellipsis")
        if not cache.exists():
            failures.append("mechanical menu did not persist cache")
        print(f"[ok] mechanical fallback rendered "
              f"{len(digest.splitlines()) - 1} entries")

    # --- 3. LLM compilation happy path (any payload size) ---
    # Isolate from the real config: no memories providers configured →
    # the compile chain is just the passed primary LLM.
    import ainara.framework.llm.provider_fallback as pf

    class FakeConfig:
        def __init__(self, providers):
            self._providers = providers

        def get(self, key, default=None):
            if key == "llm.memories_processors":
                return self._providers
            return default

    syn_caps = process_payload(SYNTHETIC_PAYLOAD)
    orig_config = pf.config_manager
    pf.config_manager = FakeConfig([])
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "capability_digest.json"
            stub = StubLLM([json_response(covering_response(syn_caps))])
            digest = build_capability_digest(
                syn_caps, stub, cache_path=cache
            )
            if any(c["name"] in digest for c in syn_caps):
                failures.append("compiled digest leaks capability ids")
            if ("comprehensive|academic|recent|exploratory|news|crypto|jobs"
                    not in digest):
                failures.append("fixed option list not rendered complete")
            if "..." in digest or "…" in digest:
                failures.append("compiled digest contains an ellipsis")
            if stub.calls != 1:
                failures.append(f"expected 1 LLM call, got {stub.calls}")
            # --- 4. cache hit: same payload, no further LLM calls ---
            stub2 = StubLLM([])
            digest2 = build_capability_digest(
                syn_caps, stub2, cache_path=cache
            )
            if digest2 != digest:
                failures.append("cached digest differs from generated one")
            if stub2.calls != 0:
                failures.append("cache hit still invoked the LLM")
            print("[ok] LLM compilation, validation and hash-gated cache")

            # --- 4b. multi-entry cache: a different subset compiles into the
            # SAME file without evicting the first entry; both then hit. ---
            subset = [syn_caps[0]]
            stub3 = StubLLM([json_response(covering_response(subset))])
            sub_digest = build_capability_digest(
                subset, stub3, cache_path=cache
            )
            if stub3.calls != 1:
                failures.append(
                    f"subset compile expected 1 LLM call, got {stub3.calls}"
                )
            if sub_digest == digest:
                failures.append("subset digest collided with full digest")
            stub4 = StubLLM([])
            if build_capability_digest(syn_caps, stub4, cache_path=cache) != digest:
                failures.append("full-payload entry evicted by subset compile")
            if build_capability_digest(subset, stub4, cache_path=cache) != sub_digest:
                failures.append("subset entry not cached")
            if stub4.calls != 0:
                failures.append("multi-entry cache hits still invoked the LLM")
            print("[ok] multi-entry cache serves distinct subsets independently")
    finally:
        pf.config_manager = orig_config

    # --- 5. validation gates reject breaches (synthetic payload) ---
    all_covered = [
        {"text": f"ability {i}", "covers": [c["name"]]}
        for i, c in enumerate(syn_caps)
    ]
    bad_cases = {
        "ellipsis": [{"text": "search the web (types: news|crypto|...)",
                      "covers": ["search_web"]}],
        "id leak": all_covered[:1] + [
            {"text": "use search_web for internet queries",
             "covers": ["search_web"]}],
        "mechanism talk": all_covered[:1] + [
            {"text": "call the search_web tool",
             "covers": ["search_web"]}],
        "incomplete coverage": [{"text": "search the web",
                                 "covers": ["search_web"]}],
    }
    for label, entries in bad_cases.items():
        if _validate_entries(entries, syn_caps) is not None:
            failures.append(f"validation gate accepted a '{label}' breach")
    if _parse_entries("garbage without json") is not None:
        failures.append("parser accepted non-JSON response")
    print("[ok] validation gates reject ellipsis/id-leak/mechanism/coverage")

    # --- 5b. per-entry salvage: one breach degrades only its own
    # capability; too little clean coverage still fails the compile ---
    one_breach = [dict(e) for e in all_covered]
    one_breach[1] = {"text": "query the calculator API",
                     "covers": [one_breach[1]["covers"][0]]}
    breached_id = one_breach[1]["covers"][0]
    lines, rejections = _salvage_entries(one_breach, syn_caps)
    if lines is None:
        failures.append("salvage discarded a compile with one bad entry")
    else:
        if "- ability 0" not in lines or "- ability 2" not in lines:
            failures.append("salvage dropped clean entries")
        if any("API" in line for line in lines):
            failures.append("salvage kept the breaching entry text")
        if len(lines) != len(syn_caps):
            failures.append(
                f"salvage rendered {len(lines)} lines for"
                f" {len(syn_caps)} capabilities"
            )
        if not any(breached_id in r and "mechanism" in r for r in rejections):
            failures.append("salvage did not report the breach reason")
    mostly_bad = [{"text": "use the API", "covers": [c["name"]]}
                  for c in syn_caps]
    if _salvage_entries(mostly_bad, syn_caps)[0] is not None:
        failures.append("salvage accepted a compile with no clean entries")
    dup = all_covered + [{"text": "again", "covers": [syn_caps[0]["name"]]}]
    dup_lines, dup_rej = _salvage_entries(dup, syn_caps)
    if dup_lines is None or "- again" in dup_lines:
        failures.append("salvage mishandled a duplicate cover")
    print("[ok] per-entry salvage keeps clean entries, mechanical for breaches")

    # --- 6. provider fallback: a failing memories provider is skipped
    # and the next provider in the chain compiles; the primary LLM is
    # the LAST fallback; total failure → mechanical, no crash ---
    orig_config6 = pf.config_manager
    orig_get_llm = pf.get_provider_llm
    try:
        pf.config_manager = FakeConfig(["fake/memories-provider"])

        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "capability_digest.json"
            primary = StubLLM(["not json at all"])
            secondary = StubLLM(
                [json_response(covering_response(capabilities))])
            pf.get_provider_llm = (
                lambda name, primary_llm:
                secondary if name is not None else primary_llm
            )
            digest = build_capability_digest(
                capabilities, primary, cache_path=cache
            )
            if secondary.calls != 1:
                failures.append(
                    f"expected fallback provider to compile, got"
                    f" {secondary.calls} calls"
                )
            if primary.calls != 0:
                failures.append(
                    "primary LLM was reached despite a healthy fallback"
                    " provider (it must be the LAST resort)"
                )
            expected = _HEADER + "\n" + "\n".join(
                _validate_entries(
                    _parse_entries(json_response(covering_response(
                        capabilities))),
                    capabilities,
                )
            )
            if digest != expected:
                failures.append(
                    "digest is not the fallback provider's compiled menu"
                )
            print("[ok] failing provider skipped, next provider compiles")

        # One breaching entry: the first provider's compile is salvaged,
        # the next provider is never asked.
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "capability_digest.json"
            primary = StubLLM([])
            bad_entries = covering_response(capabilities)
            bad_entries[0] = dict(bad_entries[0],
                                  text="look things up with the search tool")
            first = StubLLM([json_response(bad_entries)])
            pf.get_provider_llm = (
                lambda name, primary_llm:
                first if name is not None else primary_llm
            )
            digest = build_capability_digest(
                capabilities, primary, cache_path=cache
            )
            if first.calls != 1 or primary.calls != 0:
                failures.append(
                    "salvageable compile still walked the provider chain"
                )
            if "search tool" in digest:
                failures.append("salvaged digest kept the breaching text")
            if len(digest.splitlines()) - 1 != len(capabilities):
                failures.append("salvaged digest lost capabilities")
            print("[ok] one bad entry is salvaged on the first provider")

        # No memories providers at all: primary is the single attempt,
        # mechanical menu saves the boot.
        pf.config_manager = FakeConfig([])
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "capability_digest.json"
            stub = StubLLM(["not json at all"])
            digest = build_capability_digest(
                capabilities, stub, cache_path=cache
            )
            if stub.calls != 1:
                failures.append(
                    f"expected 1 LLM attempt per provider, got {stub.calls}"
                )
            if "Through ORAKLE" not in digest:
                failures.append("fallback digest missing header")
            print("[ok] compiler failure falls back to mechanical projection")
    finally:
        pf.config_manager = orig_config6
        pf.get_provider_llm = orig_get_llm

    print()
    if failures:
        print("FAILED:")
        for failure in failures:
            print(f"  - {failure}")
        sys.exit(1)
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
