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

import logging
import re
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import yaml

from ainara.bureau.scratchpad import map_strings
from ainara.framework.template_manager import default_template_context

logger = logging.getLogger(__name__)

# Binding names must be simple identifiers (no dots) so that the first
# segment of a static reference unambiguously identifies the binding.
IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Static template references: {{$name}} or {{$name.path.to.key}}. The first
# segment is a binding name (variables / config_aliases) or a config root
# ('skills'); remaining segments are config keys (kept permissive).
STATIC_PLACEHOLDER_RE = re.compile(
    r"\{\{\s*\$([A-Za-z_][A-Za-z0-9_]*(?:\.[^\s.${}]+)*)\s*\}\}"
)

# Dynamic template references: {{step_name.field.path}} (no leading '$' —
# those are STATIC_PLACEHOLDER_RE's domain). Only the root is validated;
# deeper segments address runtime result data and can't be checked statically.
DYNAMIC_PLACEHOLDER_RE = re.compile(
    r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[^\s{}]+)*)\s*\}\}"
)

# Built-in static bindings injected by the Conductor at run start, derived
# from default_template_context() so new built-ins require no edit here.
# Referenced as {{$current_date}} / {{$current_time}} / {{$language}};
# overridable per-plan via 'variables'.
BUILTIN_STATIC_ROOTS = frozenset(default_template_context())


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys.

    PyYAML's default silently merges duplicates (last-wins): a rename to an
    existing step name would swallow a step with no error at all. Every plan
    parse goes through this loader so both the file load path and in-memory
    draft validation share the same strictness (single validator, every
    entry point).
    """

    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                hash(key)
            except TypeError:
                raise PlanValidationError(
                    f"Unhashable mapping key in plan YAML: {key_node.value!r}"
                )
            if key in mapping:
                raise PlanValidationError(
                    f"Duplicate mapping key '{key}' in plan YAML. The parser"
                    " refuses duplicates because last-wins merging would"
                    " silently swallow a step or binding (e.g. a step renamed"
                    " to an existing name)."
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _UniqueKeyLoader.construct_mapping,
)


class PlanValidationError(Exception):
    """Raised when a plan YAML is invalid."""


class StepNode:
    """Represents a single step (agent or skill) within a plan's DAG."""

    def __init__(
        self,
        name: str,
        definition: Dict[str, Any],
        plan_defaults: Dict[str, Any],
    ):
        self.name = name
        self.type: str = definition.get("type", "agent")
        self.depends_on: List[str] = definition.get("depends_on", [])
        self.execution_timeout = definition.get(
            "execution_timeout", plan_defaults.get("execution_timeout", 300)
        )

        # avoid_step_if: optional dot-path(s) into another step's result.
        # When present, if ANY resolved value is truthy, this step is skipped.
        # Format: "step_name.response.some.path" or a list of such strings.
        avoid_if_raw = definition.get("avoid_step_if")
        if isinstance(avoid_if_raw, str):
            self.avoid_step_if: List[str] = [avoid_if_raw]
        elif isinstance(avoid_if_raw, list):
            self.avoid_step_if: List[str] = avoid_if_raw
        else:
            self.avoid_step_if: List[str] = []

        if self.type == "agent":
            self.blueprint = definition.get("blueprint", {})
            self.goal_template = definition.get("goal", "")
            self.max_turns = definition.get(
                "max_turns", plan_defaults.get("max_turns", 20)
            )
            self.skill: Optional[str] = None
            self.params: Optional[Dict[str, Any]] = None
        elif self.type == "skill":
            self.skill = definition.get("skill")
            self.params = definition.get("params", {})
            self.blueprint = {}
            self.goal_template = ""
            self.max_turns = 0
        else:
            raise PlanValidationError(
                f"Step '{name}' has unknown type '{self.type}'. "
                "Supported types: 'agent', 'skill'."
            )


def iter_static_refs(steps: Dict[str, StepNode]) -> List[Tuple[str, str]]:
    """
    Collect ``(step_name, ref_body)`` pairs for every static ``{{$...}}``
    reference used in agent goals, agent blueprint system messages and
    skill params (scanned recursively through nested dicts/lists).
    *ref_body* excludes the leading ``$``.
    """
    found: List[Tuple[str, str]] = []
    for step in steps.values():
        texts: List[str] = []
        if step.type == "agent":
            texts.append(step.goal_template)
            system_message = step.blueprint.get("system_message")
            if isinstance(system_message, str):
                texts.append(system_message)
        elif step.type == "skill":
            # Nested params too: collect every string in the params tree
            # so load-time validation and the Conductor preflight cover
            # refs anywhere in the structure.
            map_strings(step.params or {}, texts.append)
        for text in texts:
            for match in STATIC_PLACEHOLDER_RE.finditer(text):
                found.append((step.name, match.group(1)))
    return found


def iter_dynamic_refs(steps: Dict[str, StepNode]) -> List[Tuple[str, str]]:
    """
    Collect ``(step_name, ref_body)`` pairs for every dynamic ``{{...}}``
    reference (no leading ``$``) used in agent goals, agent blueprint system
    messages and skill params (scanned recursively through nested
    dicts/lists). *ref_body* is the dotted path without braces.
    """
    found: List[Tuple[str, str]] = []
    for step in steps.values():
        texts: List[str] = []
        if step.type == "agent":
            texts.append(step.goal_template)
            system_message = step.blueprint.get("system_message")
            if isinstance(system_message, str):
                texts.append(system_message)
        elif step.type == "skill":
            map_strings(step.params or {}, texts.append)
        for text in texts:
            for match in DYNAMIC_PLACEHOLDER_RE.finditer(text):
                found.append((step.name, match.group(1)))
    return found


def resolve_app_include(target: str) -> Path:
    """Resolve ``'@vendor.bundle/relative/path'`` against Nexus app roots.

    Scans dev roots (``nexus.dev_apps``) and installed apps
    (``<data>/nexus/.apps/``) via ``get_nexus_base_paths()`` and matches
    each root's manifest identity (``provider.name``), never directory
    names. The returned path is the file inside that app's bundle
    payload; escaping the bundle root via ``..`` is rejected.
    """
    from ainara.framework.config import ConfigManager
    from ainara.framework.nexus_apps import resolve_app_payload

    app_id, _, rel = target.partition("/")
    if not app_id or not rel:
        raise PlanValidationError(
            f"Invalid app include '@{target}'; expected"
            " '@vendor.bundle/relative/path'"
        )

    seen_apps = []
    for root in ConfigManager().get_nexus_base_paths():
        resolved = resolve_app_payload(root)
        if not resolved:
            continue
        vendor, bundle, payload_dir = resolved
        seen_apps.append(f"{vendor}.{bundle}")
        if f"{vendor}.{bundle}" != app_id:
            continue
        candidate = (payload_dir / rel).resolve()
        try:
            candidate.relative_to(payload_dir.resolve())
        except ValueError:
            raise PlanValidationError(
                f"App include '@{target}' escapes app '{app_id}' bundle root"
            )
        return candidate
    raise PlanValidationError(
        f"App '{app_id}' not found for include '@{target}'."
        " Install the app (or register it under nexus.dev_apps)."
        f" Apps visible to this plan: {sorted(set(seen_apps)) or 'none'}"
    )


def _resolve_includes_text(text: str, name: str, include_base) -> str:
    """Replace !include directives with referenced file contents, in-memory
    only.

    Resolution is multi-pass (depth-capped): an included file may itself
    contain !include directives — e.g. a user-owned wrapper plan that
    splices in a bundle-shipped plan body whose own include pulls the
    user's personalization file.

    Relative paths ALWAYS resolve against *include_base* — the plan file's
    directory (the plan's personalization scope: a bundle-shipped body
    spliced into a wrapper picks up the user's own companion files, e.g. a
    personalization ``.inc``, from the wrapper's directory, never the
    bundle's own copies). For in-memory drafts *include_base* is the
    directory the draft would be saved to; ``None`` rejects relative
    includes (only '@vendor.bundle/...' targets work without a save
    target). ``@vendor.bundle/path`` targets resolve against installed app
    bundles instead (see resolve_app_include).
    """
    current = text
    for _ in range(Plan.MAX_INCLUDE_DEPTH):
        if not Plan.INCLUDE_RE.search(current):
            return current

        def replacer(match):
            target = match.group(1).strip()
            if target.startswith("@"):
                filepath = resolve_app_include(target[1:])
            else:
                if include_base is None:
                    raise PlanValidationError(
                        f"Plan '{name}': relative include '{target}' cannot"
                        " be resolved for an in-memory draft without a save"
                        " target directory. Validate with the target plans"
                        " directory, or remove the directive."
                    )
                filepath = include_base / target
            try:
                return filepath.read_text(encoding="utf-8")
            except FileNotFoundError:
                raise PlanValidationError(
                    f"Include file not found: {filepath}"
                )
            except IsADirectoryError:
                raise PlanValidationError(
                    f"Include path is a directory: {filepath}"
                )

        current = Plan.INCLUDE_RE.sub(replacer, current)
    raise PlanValidationError(
        f"Plan '{name}': include nesting exceeds"
        f" {Plan.MAX_INCLUDE_DEPTH} levels (include loop?)"
    )


def parse_plan_source(text: str, name: str = "<draft>", include_base=None):
    """Resolve !include directives and parse plan YAML with duplicate-key
    rejection. Raises PlanValidationError. Shared by the file load path and
    in-memory draft validation — one parser, every entry point.
    """
    resolved = _resolve_includes_text(text, name, include_base)
    try:
        raw = yaml.load(resolved, Loader=_UniqueKeyLoader) or {}
    except PlanValidationError:
        raise
    except Exception as e:
        raise PlanValidationError(f"Failed to parse plan '{name}': {e}")
    if not isinstance(raw, dict):
        raise PlanValidationError(
            f"Plan '{name}' must contain a YAML mapping"
        )
    return raw


class Plan:
    """
    A conductor plan loaded from a YAML file.

    Parses the YAML, validates the DAG structure, and provides helpers
    for resolving execution waves (groups of agents that can run in parallel).
    """

    # !include directives: relative paths resolve against the plan file's
    # directory (the plan's personalization scope — see _resolve_includes);
    # '@vendor.bundle/relative/path' splices in a file from an installed
    # (or dev-registered) Nexus app bundle.
    INCLUDE_RE = re.compile(r"^\s*!include\s+(.+?)\s*$", re.MULTILINE)
    MAX_INCLUDE_DEPTH = 10

    def __init__(self, filepath: Path):
        self.filepath = filepath
        self._include_base = filepath.parent
        self._init_fields(filepath.stem)

        self._load()
        self._validate()

    def _init_fields(self, name: str) -> None:
        """Initialize the per-plan field set (shared by the file load path
        and from_yaml_text)."""
        self.name = name
        self.raw: Dict[str, Any] = {}
        self.on_failure: str = "notify"
        self.max_parallel: int = 4
        self.scratchpad_max_chars: int = 10000
        self.defaults: Dict[str, Any] = {}
        self.steps: Dict[str, StepNode] = {}
        self.variables: Dict[str, Any] = {}
        self.config_aliases: Dict[str, str] = {}
        self.avoid_report_if = None

    @classmethod
    def from_yaml_text(cls, text: str, name: str = "<draft>", base_dir=None):
        """Validate a plan draft in memory through the exact load pipeline.

        ``name`` is the plan identity the draft would be saved under;
        ``base_dir`` is the directory it would be saved to — relative
        !include directives resolve against it exactly as they would at
        load time. Without a base_dir, relative includes are rejected
        (only '@vendor.bundle/...' targets resolve). Raises
        PlanValidationError; duplicate mapping keys are rejected, never
        merged.
        """
        plan = cls.__new__(cls)
        plan.filepath = None
        plan._include_base = Path(base_dir) if base_dir else None
        plan._init_fields(name)
        plan._process_text(text)
        plan._validate()
        return plan

    def _resolve_includes(self, text: str) -> str:
        """Delegate include resolution to the shared implementation (see
        _resolve_includes_text: multi-pass, relative paths resolve against
        the plan file's directory — the user's personalization scope)."""
        return _resolve_includes_text(text, self.name, self._include_base)

    def _load(self) -> None:
        """Load and parse the YAML file."""
        try:
            raw_text = self.filepath.read_text(encoding="utf-8")
        except PlanValidationError:
            raise
        except Exception as e:
            raise PlanValidationError(
                f"Failed to read plan file '{self.filepath}': {e}"
            )
        logger.debug(f"== CONDUCTOR PLAN {self.filepath} =========")
        logger.debug(raw_text)
        logger.debug("========================")
        self._process_text(raw_text)

    def _process_text(self, text: str) -> None:
        """Parse plan text (includes resolved, duplicate keys rejected) and
        process the top-level mapping. Shared by the file load path and
        from_yaml_text — one code path serves both, zero drift."""
        self.raw = parse_plan_source(text, self.name, self._include_base)

        # Optional top-level fields
        self.on_failure = self.raw.get("on_failure", "notify")
        self.max_parallel = self.raw.get("max_parallel", 4)
        self.scratchpad_max_chars = self.raw.get("scratchpad_max_chars", 10000)
        self.defaults = self.raw.get("defaults", {})
        # avoid_report_if (optional) – a single condition string
        self.avoid_report_if = self.raw.get("avoid_report_if")

        # Optional static bindings
        variables_raw = self.raw.get("variables") or {}
        aliases_raw = self.raw.get("config_aliases") or {}
        if not isinstance(variables_raw, dict):
            raise PlanValidationError(
                f"Plan '{self.name}': 'variables' must be a mapping of"
                " name -> scalar"
            )
        if not isinstance(aliases_raw, dict):
            raise PlanValidationError(
                f"Plan '{self.name}': 'config_aliases' must be a mapping of"
                " name -> config path"
            )
        self.variables = variables_raw
        self.config_aliases = aliases_raw

        # Steps (required)
        steps_raw = self.raw.get("steps")
        if not steps_raw or not isinstance(steps_raw, dict):
            raise PlanValidationError(
                f"Plan '{self.name}' must define a 'steps' mapping"
            )

        for step_name, step_def in steps_raw.items():
            if not isinstance(step_def, dict):
                raise PlanValidationError(
                    f"Step '{step_name}' in plan '{self.name}' must be a"
                    " mapping"
                )
            node = StepNode(step_name, step_def, self.defaults)
            if node.type == "skill" and not node.skill:
                raise PlanValidationError(
                    f"Skill step '{step_name}' in plan '{self.name}' "
                    "must define a 'skill' field"
                )
            if node.type == "agent" and not node.goal_template:
                raise PlanValidationError(
                    f"Agent step '{step_name}' in plan '{self.name}' "
                    "must define a 'goal' field"
                )
            self.steps[step_name] = node

    def _validate(self) -> None:
        """Validate DAG: check references and detect cycles."""
        step_names = set(self.steps.keys())

        for step in self.steps.values():
            for dep in step.depends_on:
                if dep not in step_names:
                    raise PlanValidationError(
                        f"Plan '{self.name}': step '{step.name}' depends on "
                        f"unknown step '{dep}'"
                    )

        # Cycle detection via topological sort (Kahn's algorithm)
        in_degree = {name: 0 for name in step_names}
        adjacency: Dict[str, List[str]] = {name: [] for name in step_names}

        for step in self.steps.values():
            for dep in step.depends_on:
                adjacency[dep].append(step.name)
                in_degree[step.name] += 1

        queue = deque(name for name, deg in in_degree.items() if deg == 0)
        visited = 0

        while queue:
            node = queue.popleft()
            visited += 1
            for child in adjacency[node]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    queue.append(child)

        if visited != len(step_names):
            raise PlanValidationError(
                f"Plan '{self.name}': dependency cycle detected in step DAG"
            )

        # Validate avoid_step_if references
        for step in self.steps.values():
            if not step.avoid_step_if:
                continue

            for avoid_path in step.avoid_step_if:
                # Strip leading negation prefix if present
                cleaned_path = avoid_path
                if avoid_path.startswith('not '):
                    cleaned_path = avoid_path[4:].strip()
                    if not cleaned_path:
                        raise PlanValidationError(
                            f"Plan '{self.name}': step '{step.name}' has "
                            "empty path after 'not' in avoid_step_if"
                        )

                # Parse the reference: "step_name.response.some.path"
                parts = cleaned_path.split(".")
                if len(parts) < 2:
                    raise PlanValidationError(
                        f"Plan '{self.name}': step '{step.name}' has invalid "
                        f"avoid_step_if='{avoid_path}'. "
                        "Expected format: 'step_name.response.path' "
                        "(or 'not step_name.response.path')"
                    )

                referenced_step = parts[0]

                # Check that the referenced step exists
                if referenced_step not in step_names:
                    raise PlanValidationError(
                        f"Plan '{self.name}': step '{step.name}' references "
                        f"unknown step '{referenced_step}' in avoid_step_if"
                    )

                # Check that the referenced step is in the dependency chain
                if not self._is_transitive_dependency(
                    step.name, referenced_step
                ):
                    raise PlanValidationError(
                        f"Plan '{self.name}': step '{step.name}' has"
                        f" avoid_step_if referencing '{referenced_step}', but"
                        " that step is not in its dependency chain. Add"
                        f" '{referenced_step}' to depends_on (directly or"
                        " transitively)."
                    )

        # --- Static bindings (variables / config_aliases) validation ---
        var_names = set(self.variables.keys())
        alias_names = set(self.config_aliases.keys())

        for name in var_names | alias_names:
            if not IDENTIFIER_RE.match(str(name)):
                raise PlanValidationError(
                    f"Plan '{self.name}': binding name '{name}' is invalid; "
                    "use simple identifiers (letters, digits, underscores; "
                    "no dots)"
                )

        duplicates = var_names & alias_names
        if duplicates:
            raise PlanValidationError(
                f"Plan '{self.name}': names defined in both 'variables' and "
                f"'config_aliases': {sorted(duplicates)}"
            )

        for name, value in self.variables.items():
            if value is None or isinstance(value, (dict, list)):
                raise PlanValidationError(
                    f"Plan '{self.name}': variable '{name}' must be a scalar"
                    f" (str/int/float/bool), got {type(value).__name__}"
                )
            if isinstance(value, str) and STATIC_PLACEHOLDER_RE.search(value):
                raise PlanValidationError(
                    f"Plan '{self.name}': variable '{name}' contains a"
                    " {{$...}} reference; chained definitions are not"
                    " supported"
                )

        for name, target in self.config_aliases.items():
            if not isinstance(target, str) or not target.strip():
                raise PlanValidationError(
                    f"Plan '{self.name}': config alias '{name}' must map to"
                    " a non-empty config path string"
                )
            if target.strip().startswith("$"):
                raise PlanValidationError(
                    f"Plan '{self.name}': config alias '{name}' target must"
                    " be a raw config path without the leading '$'"
                )

        # --- Static reference scan: catch unknown names at load time ---
        allowed_roots = (
            var_names | alias_names | BUILTIN_STATIC_ROOTS | {"skills"}
        )
        for step_name, body in iter_static_refs(self.steps):
            root = body.split(".")[0]
            if root not in allowed_roots:
                raise PlanValidationError(
                    f"Plan '{self.name}': step '{step_name}' uses unknown"
                    f" static reference '${body}'. It must start with a"
                    " 'variables' name, a 'config_aliases' name, or"
                    " 'skills' (full config path)"
                )

        # --- Dynamic reference scan: existence + dependency chain ---
        # Catches typos ({{screenr...}}) and out-of-order refs at load time
        # instead of failing (or silently no-op'ing) at spawn time.
        for step_name, body in iter_dynamic_refs(self.steps):
            parts = body.split(".")
            root = parts[0]
            if root not in step_names:
                raise PlanValidationError(
                    f"Plan '{self.name}': step '{step_name}' uses dynamic"
                    f" reference '{{{{{body}}}}}', but '{root}' is not a"
                    " step of this plan (built-in values such as the date"
                    " use the {{$name}} static syntax)"
                )
            if len(parts) < 2:
                raise PlanValidationError(
                    f"Plan '{self.name}': step '{step_name}' dynamic"
                    f" reference '{{{{{body}}}}}' needs at least one field"
                    f" after the step name (e.g. '{{{{{body}}}}}.response')"
                )
            if not self._is_transitive_dependency(step_name, root):
                raise PlanValidationError(
                    f"Plan '{self.name}': step '{step_name}' references"
                    f" '{root}' in a dynamic template, but that step is not"
                    f" in its dependency chain. Add '{root}' to depends_on"
                    " (directly or transitively)."
                )

    def _is_transitive_dependency(
        self, step_name: str, potential_dep: str
    ) -> bool:
        """
        Check if potential_dep is a transitive dependency of step_name.
        Uses BFS to traverse the dependency graph backwards.
        """
        if step_name == potential_dep:
            return False

        visited = set()
        queue = [step_name]

        while queue:
            current = queue.pop(0)
            if current in visited:
                continue
            visited.add(current)

            step = self.steps.get(current)
            if not step:
                continue

            for dep in step.depends_on:
                if dep == potential_dep:
                    return True
                if dep not in visited:
                    queue.append(dep)

        return False

    def get_root_steps(self) -> List[str]:
        """Return step names with no dependencies (DAG roots)."""
        return [
            name for name, step in self.steps.items() if not step.depends_on
        ]

    def get_ready_steps(self, completed: Set[str]) -> List[str]:
        """
        Return step names whose dependencies are all in *completed*
        and that haven't been completed themselves yet.
        """
        ready = []
        for name, step in self.steps.items():
            if name in completed:
                continue
            if all(dep in completed for dep in step.depends_on):
                ready.append(name)
        return ready
