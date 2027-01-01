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

import asyncio
import inspect
import json
import logging
import os
import re
import subprocess
import sys
import time
import venv
from pathlib import Path
from typing import (Annotated, Any, Dict, Literal, Optional, Union, get_args,
                    get_origin, get_type_hints, is_typeddict)
from flask import send_from_directory

# from ainara.framework.connectors.manager import ConnectorManager
from ainara.framework.connectors.router import ConnectorRouter
from ainara.framework.mcp.client_manager import MCPClientManager

from .base import CapabilityProvider, resolve_ui_mode

logger = logging.getLogger(__name__)

_PRETTY_TYPE_NAMES = {
    str: "string",
    bool: "boolean",
    int: "integer",
    float: "number",
    bytes: "bytes",
    list: "list",
    dict: "object",
    set: "set",
    tuple: "tuple",
}

_PLURALIZED = {
    "string": "strings",
    "integer": "integers",
    "number": "numbers",
    "boolean": "booleans",
}


def _pretty_type(hint: Any) -> str:
    """Render a type hint as plain language for LLM-facing payloads.

    Raw Python reprs (``typing.Union[str, typing.List[str], NoneType]``,
    ``<class 'str'>``) waste tokens and read poorly in selection prompts
    and Bureau capability menus; this maps them to compact text like
    "string or list of strings". Unknown shapes fall back to a stripped
    repr rather than raising.
    """
    if hint is type(None) or hint is None:
        return "null"

    origin = get_origin(hint)
    args = get_args(hint)

    if origin is Annotated:
        if args:
            return _pretty_type(args[0])
        return "any"

    if origin is Literal:
        return "one of: " + ", ".join(repr(v) for v in args)

    if origin is Union:
        parts = []
        for arg in args:
            part = _pretty_type(arg)
            if part != "null" and part not in parts:
                parts.append(part)
        # Optional[...] is Union[..., None]: optionality is already
        # advertised by the parameter's "required" flag.
        return " or ".join(parts) if parts else "null"

    if origin in (list, set, frozenset):
        base = {list: "list", set: "set", frozenset: "set"}[origin]
        if args:
            inner = _pretty_type(args[0])
            return f"{base} of {_PLURALIZED.get(inner, inner)}"
        return base

    if origin is dict:
        if args and len(args) == 2:
            return f"object mapping {_pretty_type(args[0])} to {_pretty_type(args[1])}"
        return "object"

    if origin is tuple:
        if args:
            return "tuple of " + ", ".join(_pretty_type(a) for a in args)
        return "tuple"

    if hint is Any:
        return "any"

    if isinstance(hint, type):
        if hint in _PRETTY_TYPE_NAMES:
            return _PRETTY_TYPE_NAMES[hint]
        name = getattr(hint, "__name__", None)
        if name:
            return name

    return str(hint).replace("typing.", "")


def _to_pascal(s: str) -> str:
    return "".join(w.capitalize() for w in s.split("_") if w)


def _resolve_audiences(
    instance: Any, parts: tuple, flat: bool
) -> tuple:
    """Tier visibility resolution (skill-audiences proposal).

    Reserved category directories (skills/agent/, skills/assistant/)
    derive the audience — derivation, not parallel truth: the tree
    announces it, so a directory declaration wins and a contradicting
    explicit attribute is ignored with a warning. An explicit
    ``audiences`` attribute on the skill class is honored only on
    neutral ground; the default is both tiers.
    """
    declared = getattr(instance, "audiences", None)
    category = (
        parts[0] if (not flat and len(parts) == 2) else None
    )
    if category == "agent":
        derived = ("agent",)
    elif category == "assistant":
        derived = ("conversation",)
    elif declared:
        return tuple(declared)
    else:
        return ("conversation", "agent")
    if declared and tuple(declared) != derived:
        logger.warning(
            "Skill in reserved category '%s/' declares audiences=%s;"
            " the directory derivation wins (%s).",
            category,
            tuple(declared),
            derived,
        )
    return derived


def _generate_json_schema(type_hint: Any) -> Dict[str, Any]:
    """Generate a JSON Schema from a Python type hint."""
    origin = get_origin(type_hint)
    args = get_args(type_hint)

    # Handle TypedDict
    if is_typeddict(type_hint):
        properties = {}
        required_keys = getattr(type_hint, "__required_keys__", frozenset())

        # If __required_keys__ is empty but total=True (default), all keys are required
        if not required_keys and getattr(type_hint, "__total__", True):
            required_keys = type_hint.__annotations__.keys()

        for name, t_val in type_hint.__annotations__.items():
            properties[name] = _generate_json_schema(t_val)

        return {
            "type": "object",
            "properties": properties,
            "required": list(required_keys),
            "title": type_hint.__name__,
        }

    # Handle List
    if (
        origin is list or origin is list
    ):  # Handle both typing.List and built-in list
        return {
            "type": "array",
            "items": _generate_json_schema(args[0]) if args else {},
        }

    # Handle Dict
    if origin is dict or origin is dict:
        # Dict[Key, Value] -> JSON object with additionalProperties
        return {
            "type": "object",
            "additionalProperties": (
                _generate_json_schema(args[1])
                if len(args) > 1
                else {}
            ),
        }

    # Handle Optional / Union
    if origin is Union:
        # Filter out NoneType to find the actual type
        non_none_types = [t for t in args if t is not type(None)]
        if len(non_none_types) == 1:
            return _generate_json_schema(non_none_types[0])
        # Complex unions could be handled with "anyOf", but keeping it simple for now
        return {}

    # Handle Primitives
    if type_hint is int:
        return {"type": "integer"}
    if type_hint is float:
        return {"type": "number"}
    if type_hint is bool:
        return {"type": "boolean"}
    if type_hint is str:
        return {"type": "string"}

    return {}


def _get_method_details(
    target: Any, method_name: str, capability_name: str
) -> Dict[str, Any]:
    """Inspect a method (like 'run') and return its details.

    ``target`` may be a class or an instance.
    """
    method = getattr(target, method_name, None)
    details = {
        "description": f"Executes the '{capability_name}' capability.",
        "parameters": {},
        "return_type": "unknown",
        "error": None,
    }

    if not (method and callable(method)):
        details["error"] = f"No callable '{method_name}' method found."
        return details

    details["description"] = method.__doc__ or details["description"]

    try:
        sig = inspect.signature(method)
        type_hints = get_type_hints(method, include_extras=True)

        if "return" in type_hints:
            details["return_type"] = _pretty_type(type_hints["return"])

        for param_name, param in sig.parameters.items():
            if param_name == "self":
                continue
            if param.kind in (
                inspect.Parameter.VAR_KEYWORD,
                inspect.Parameter.VAR_POSITIONAL,
            ):
                # Call plumbing, not a user-facing parameter:
                # advertising it makes the selection LLM invent
                # arguments it was never told about.
                continue

            param_type_hint = type_hints.get(param_name, Any)
            param_desc = f"Parameter '{param_name}'"
            origin = get_origin(param_type_hint)
            args = get_args(param_type_hint)
            actual_type = param_type_hint
            is_hidden = False
            is_verbatim = False

            if origin is Annotated and len(args) >= 2:
                actual_type = args[0]
                if isinstance(args[1], str):
                    param_desc = args[1]
                else:
                    logger.warning(
                        f"Annotated metadata for '{param_name}' in"
                        f" capability '{capability_name}' is not a string."
                    )

                # Check for "hidden" flag in Annotated args
                if "hidden" in args[1:]:
                    is_hidden = True

                # Check for "verbatim" flag in Annotated args: the
                # parameter carries large mechanical payloads (e.g. a
                # full plan YAML draft) that must cross from the caller's
                # tag content to execution WITHOUT the selection LLM
                # re-typing them. The middleware extracts such values
                # mechanically from a fenced block (see
                # OrakleMiddleware._apply_verbatim_params).
                if "verbatim" in args[1:]:
                    is_verbatim = True

            # Generate JSON Schema for the type
            json_schema = _generate_json_schema(actual_type)

            if param.default is param.empty:
                default_value = None
            elif isinstance(
                param.default, (str, int, float, bool, list, dict, type(None))
            ):
                # JSON-native: keep the real value; format_skill_block
                # prints "Default: None" for null either way.
                default_value = param.default
            else:
                # Exotic defaults (Path, enum, ...) stay JSON-safe
                default_value = repr(param.default)

            details["parameters"][param_name] = {
                "type": _pretty_type(actual_type),
                "default": default_value,
                "required": param.default is param.empty,
                "description": param_desc,
                "hidden": is_hidden,
                "verbatim": is_verbatim,
                "schema": json_schema,
            }
    except Exception as e:
        logger.error(
            f"Error inspecting '{method_name}' method for capability"
            f" '{capability_name}': {e}",
            exc_info=True,
        )
        details["error"] = f"Failed to inspect method: {e}"

    return details


def introspect_run(target: Any, capability_name: str) -> Dict[str, Any]:
    """Inspect a skill's ``run`` signature for LLM-facing advertisement.

    Single source of truth for how a ``run()`` contract is derived from
    its annotations: parameter names, pretty-printed types, defaults and
    per-parameter descriptions. ``target`` may be a class or an
    instance. Used by SkillsManager for live capability payloads and
    available to external tooling (e.g. Nexus bundle registry
    generators) so pre-computed metadata can never drift from what the
    platform advertises at runtime.
    """
    return _get_method_details(target, "run", capability_name)


def camel_to_snake(name: str) -> str:
    """Convert a CamelCase class name to its snake_case capability id."""
    # Improved camel_to_snake to handle sequences of capitals (like LLM)
    name = re.sub("(.)([A-Z][a-z]+)", r"\1_\2", name)
    name = re.sub("([a-z0-9])([A-Z])", r"\1_\2", name)
    return name.lower()


class BasePythonSkillProvider(CapabilityProvider):
    """Abstract base provider for discovering Python-based skills from the filesystem."""

    def __init__(
        self,
        config,
        mcp_client_manager: Optional[MCPClientManager],
        # connector_manager: Optional[ConnectorManager] = None,
        connector_router: Optional[ConnectorRouter] = None,
        startup_time: Optional[float] = None,
    ):
        self.config = config
        self.mcp_client_manager = mcp_client_manager
        # self.connector_manager = connector_manager
        self.connector_router = connector_router
        self.startup_time = startup_time
        self.capabilities: Dict[str, Dict[str, Any]] = {}
        self.load_errors: list = []
        # Wall-clock timestamp of the last roster build; None until the
        # first discover() runs. Used by the execution guard.
        self.last_discovery_time: Optional[float] = None
        # Namespace roots (module prefixes) served by this provider;
        # populated by discover() and consumed by evict_cached_modules().
        self._module_prefixes: set = set()

    def evict_cached_modules(self) -> int:
        """Drop cached skill modules from sys.modules so the next
        discovery re-executes the files from disk.

        Dev mode imports via importlib.import_module(), which returns
        cached modules without re-running edited files; frozen mode
        loads from the file path unconditionally (see discover()), so
        eviction is a no-op there. Only modules under the namespace
        roots this provider actually served are dropped — unrelated
        packages are left alone.
        """
        if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
            return 0
        if not self._module_prefixes:
            return 0
        stale = [
            name
            for name in sys.modules
            if any(
                name == p or name.startswith(p + ".")
                for p in self._module_prefixes
            )
        ]
        for name in stale:
            del sys.modules[name]
        if stale:
            logger.info(
                f"Evicted {len(stale)} cached skill modules for"
                " re-import."
            )
        return len(stale)

    def execute(self, name: str, arguments: Dict[str, Any]) -> Any:
        """Execute a skill."""

        # logger.info(f"PRESENT CAPABILITIES:\n{self.capabilities}")
        capability_data = self.capabilities.get(name)
        if not capability_data:
            raise ValueError(f"Skill '{name}' not found by provider.")

        # Mid-session modification guard: block execution when the file on
        # disk changed AFTER the roster was last built — the in-memory
        # instance would not reflect the file's current content. Compared
        # against the last capability load (not process startup) so a hot
        # reload re-arms the guard with fresh coverage instead of
        # requiring a full application restart.
        roster_time = self.last_discovery_time or self.startup_time
        file_path = capability_data.get("file_path")
        if file_path and roster_time:
            try:
                file_mtime = os.path.getmtime(file_path)
                if file_mtime > roster_time:
                    raise RuntimeError(
                        f"Skill '{name}' was modified after the last"
                        " capability load. Reload capabilities to use it."
                    )
            except OSError:
                pass  # File might not exist anymore, let normal execution fail

        instance = capability_data["instance"]
        run_method = getattr(instance, "run", None)
        if not (run_method and callable(run_method)):
            raise TypeError(f"Skill '{name}' has no callable 'run' method.")

        logger.info(f"Executing skill: {name} with args: {arguments}")
        try:
            if inspect.iscoroutinefunction(run_method):
                loop = None
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:  # No running loop
                    pass

                if loop and loop.is_running():
                    if (
                        self.mcp_client_manager
                        and self.mcp_client_manager._loop
                    ):
                        logger.info(
                            f"Executing async skill '{name}' using MCP event"
                            " loop."
                        )
                        future = asyncio.run_coroutine_threadsafe(
                            run_method(**arguments),
                            self.mcp_client_manager._loop,
                        )
                        return future.result(
                            timeout=self.config.get(
                                "framework.async_skill_timeout", 120
                            )
                        )
                    else:
                        logger.warning(
                            f"Executing async skill '{name}' in a temporary"
                            " event loop."
                        )
                        return asyncio.run(run_method(**arguments))
                else:
                    logger.warning(
                        f"Executing async skill '{name}' in a new event loop."
                    )
                    return asyncio.run(run_method(**arguments))
            else:
                return run_method(**arguments)
        except Exception as e:
            logger.error(f"Error executing skill '{name}': {e}", exc_info=True)
            raise RuntimeError(f"Failed to execute skill '{name}': {e}") from e

    def format_for_llm(self, capability_data: Dict[str, Any]) -> str:
        """Format a skill's description for an LLM prompt."""
        name = next(
            (k for k, v in self.capabilities.items() if v == capability_data),
            None,
        )
        if not name:
            return ""

        run_info = capability_data.get("run_info", {})
        params = run_info.get("parameters", {})
        desc = f"Skill: {name}\n"
        desc += f"Description: {capability_data['description']}\n"
        if params:
            desc += "Arguments:\n"
            for p_name, p_info in params.items():
                # Skip parameters marked as hidden (e.g. for UI/Scheduler only)
                if p_info.get("hidden", False):
                    continue

                desc += f"- {p_name} (type: {p_info['type']})"
                if p_info["required"]:
                    desc += " (required)"
                desc += f": {p_info['description']}\n"
        return desc + "---\n"

    def _generate_json_schema(self, type_hint: Any) -> Dict[str, Any]:
        """Generate a JSON Schema from a Python type hint."""
        return _generate_json_schema(type_hint)

    def _get_method_details(
        self, instance: Any, method_name: str, capability_name: str
    ) -> Dict[str, Any]:
        """Inspect a method (like 'run') and return its details."""
        return _get_method_details(instance, method_name, capability_name)

    def camel_to_snake(self, name):
        """Convert a CamelCase class name to snake_case."""
        return camel_to_snake(name)

    def _load_metadata_registry(self, skills_dir: Path) -> Dict[str, Any]:
        """Load pre-computed skill metadata from JSON if it exists."""
        metadata_file = skills_dir / "skills_metadata.json"
        if metadata_file.exists():
            try:
                with open(metadata_file, "r") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning(
                    "Failed to load skills_metadata.json from"
                    f" {metadata_file}: {e}"
                )
        return {}

    def get_extra_config_properties(self) -> Dict[str, Dict[str, Any]]:
        """Return config properties that are not tied to a single capability."""
        return {}

    def discover(
        self,
        skills_dir: Path,
        prefix_module: str,
        class_name_prefix: str = "",
        capability_type: str = "skill",
        flat: bool = False,
    ) -> Dict[str, Dict[str, Any]]:
        """Load native skills and add them to the capabilities dictionary."""
        import importlib

        self.capabilities = {}
        # Wall-clock timestamp of the last roster build: the execution
        # guard compares skill file mtimes against it, so a hot reload
        # re-arms the guard with fresh coverage.
        self.last_discovery_time = time.time()
        # Remember the namespace roots served by this provider so
        # evict_cached_modules() can drop exactly those modules.
        prefixes = getattr(self, "_module_prefixes", set())
        prefixes.add(prefix_module)
        self._module_prefixes = prefixes
        metadata = self._load_metadata_registry(skills_dir)
        is_frozen = getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")

        # In flat mode (user skills) scan top-level *.py; otherwise use subdirectories
        if flat:
            glob_patterns = ["*.pyc", "*.py"] if is_frozen else ["*.py"]
        else:
            glob_patterns = ["*/*.pyc", "*/*.py"] if is_frozen else ["*/*.py"]

        skill_files = set()
        for pattern in glob_patterns:
            skill_files.update(skills_dir.glob(pattern))

        logger.info(
            f"Scanning for skills in: {skills_dir} (pattern: {glob_patterns})"
        )

        for skill_file in skill_files:
            if skill_file.stem.startswith("__") or skill_file.stem == "base":
                continue

            try:
                rel_path = skill_file.relative_to(skills_dir)
                module_path = ".".join(rel_path.with_suffix("").parts)
                parts = rel_path.with_suffix("").parts

                if flat:
                    # Flat structure: e.g., "hello.py" → parts = ("hello",)
                    if len(parts) == 1:
                        file_name = parts[0]
                        class_name = class_name_prefix + _to_pascal(file_name)
                    else:
                        logger.warning(
                            f"Skipping nested file in flat mode: {skill_file}"
                        )
                        continue
                else:
                    # Subdirectory structure: e.g., "dir/sub.py" → parts = ("dir", "sub")
                    if len(parts) == 2:
                        dir_name, file_name = parts
                        # _to_pascal, not str.capitalize: a multi-word file stem
                        # like "habit_tracker.py" must resolve to HabitTracker
                        # (class ToolsHabitTracker), and capitalize() would
                        # lowercase everything after the first letter.
                        class_name = (
                            class_name_prefix
                            + _to_pascal(dir_name)
                            + _to_pascal(file_name)
                        )
                    else:
                        logger.warning(
                            "Skipping skill file with unexpected path structure:"
                            f" {skill_file}"
                        )
                        continue

                full_module_path = f"{prefix_module}.{module_path}"
                logger.info(f"Importing module: {full_module_path}")
                module_import_s = time.monotonic()

                # In frozen mode, load from file path directly
                if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
                    # Try .pyc first, then .py
                    pyc_path = skill_file.with_suffix(".pyc")
                    load_path = pyc_path if pyc_path.exists() else skill_file

                    spec = importlib.util.spec_from_file_location(
                        full_module_path, load_path
                    )
                    if spec and spec.loader:
                        module = importlib.util.module_from_spec(spec)
                        sys.modules[full_module_path] = module
                        spec.loader.exec_module(module)
                    else:
                        raise ImportError(
                            f"Could not load spec for {load_path}"
                        )
                else:
                    # Development mode - use standard import
                    # TODO(long-term): unify this branch and the frozen-mode
                    # branch above on the spec_from_file_location pattern
                    # (always re-execute from the file path, overwriting
                    # sys.modules). Frozen mode already re-executes on every
                    # discovery; dev mode returns cached modules and only
                    # picks up edited or newly written files thanks to
                    # evict_cached_modules() + importlib.invalidate_caches()
                    # (both driven by CapabilitiesManager
                    # .reload_capabilities). Unifying the load paths would
                    # make eviction unnecessary and give dev and frozen
                    # modes identical reload semantics — but it touches the
                    # core loader, so it is an isolated follow-up, not to be
                    # mixed with feature work.
                    module = importlib.import_module(full_module_path)
                module_import_s = time.monotonic() - module_import_s
                if module_import_s > 2.0:
                    logger.warning(
                        f"Slow skill import: {full_module_path} took"
                        f" {module_import_s:.2f}s"
                    )
                if hasattr(module, class_name):
                    skill_class = getattr(module, class_name)

                    if inspect.isclass(skill_class):
                        try:
                            instance = skill_class()

                            # # Added: Inject ConnectorManager if available
                            # if self.connector_manager:
                            #     instance.connector_manager = self.connector_manager

                            if self.connector_router:
                                instance.router = self.connector_router

                            snake_name = self.camel_to_snake(class_name)

                            # Use pre-computed metadata if available, otherwise fallback to runtime inspection
                            meta = metadata.get(snake_name, {})
                            capability_info = {
                                "instance": instance,
                                "type": capability_type,
                                "origin": "local",
                                "file_path": str(skill_file),
                                "description": meta.get(
                                    "description",
                                    getattr(instance.__class__, "__doc__", "")
                                    or "",
                                ),
                                "matcher_info": meta.get(
                                    "matcher_info",
                                    getattr(instance, "matcher_info", ""),
                                ),
                                "hidden": meta.get(
                                    "hidden",
                                    getattr(
                                        instance, "hiddenCapability", False
                                    ),
                                ),
                                "audiences": _resolve_audiences(
                                    instance, parts, flat
                                ),
                                "run_info": meta.get(
                                    "run_info",
                                    self._get_method_details(
                                        instance, "run", snake_name
                                    ),
                                ),
                            }
                            # Declared tier/surface attributes (opt-in,
                            # absent by default): compound_scope claims
                            # multi-part absorption on the routing tier;
                            # interpretation_template names a skill-
                            # specific interpretation contract replacing
                            # the generic one in conversational delivery.
                            compound_scope = getattr(
                                instance, "compound_scope", False
                            )
                            if compound_scope:
                                capability_info["compound_scope"] = bool(
                                    compound_scope
                                )
                            interpretation_template = getattr(
                                instance, "interpretation_template", None
                            )
                            if interpretation_template:
                                capability_info["interpretation_template"] = (
                                    str(interpretation_template)
                                )
                            if getattr(
                                instance, "enabled_by_default", True
                            ) is False:
                                # Default-off declaration (opt-in, absent by
                                # default): the capabilities manager turns
                                # it into effective disablement unless
                                # skills.enabled rescues it.
                                capability_info["enabled_by_default"] = False
                            advice = getattr(instance, "advice", None)
                            if advice:
                                # Author-written guidance for the enabling
                                # decision (opt-in, absent by default):
                                # mechanical facts for the wizard's
                                # highlighted note next to the skill.
                                capability_info["advice"] = str(advice)
                            if capability_type == "nexus":
                                config_params = []
                                try:
                                    config_params = instance.get_config_properties()
                                except Exception as prop_e:
                                    self.load_errors.append(
                                        {
                                            "skill_id": snake_name,
                                            "error": (
                                                "config property resolution failed: "
                                                f"{prop_e}"
                                            ),
                                        }
                                    )
                                if config_params:
                                    for p in config_params:
                                        p.setdefault("scope", "skill")
                                        p.setdefault("skill", snake_name)
                                    capability_info["config_params"] = config_params

                            self.capabilities[snake_name] = capability_info
                            logger.info(
                                f"Loaded skill: {class_name} as"
                                f" {snake_name}"
                                f" (import {module_import_s:.2f}s)"
                            )
                        except Exception as inst_e:
                            logger.error(
                                "Failed to instantiate skill"
                                f" {class_name} from {skill_file}: {inst_e}",
                                exc_info=True,
                            )
                    else:
                        logger.warning(
                            f"Found {class_name} in {full_module_path}, but"
                            " it's not a class."
                        )
                else:
                    logger.warning(
                        f"Class {class_name} not found in module"
                        f" {full_module_path}"
                    )

            except (ImportError, AttributeError, TypeError) as e:
                logger.error(
                    f"Failed to load skill from {skill_file}: {str(e)}",
                    exc_info=True,
                )
                snake_name = self.camel_to_snake(class_name) if 'class_name' in locals() else skill_file.stem
                self.load_errors.append({
                    "skill_id": snake_name,
                    "error": f"{type(e).__name__}: {str(e)}"
                })
            except Exception as e:
                logger.error(
                    f"Unexpected error loading skill from {skill_file}:"
                    f" {str(e)}",
                    exc_info=True,
                )
                snake_name = self.camel_to_snake(class_name) if 'class_name' in locals() else skill_file.stem
                self.load_errors.append({
                    "skill_id": snake_name,
                    "error": f"{type(e).__name__}: {str(e)}"
                })
        return self.capabilities


class NativeSkillProvider(BasePythonSkillProvider):
    """Provider for discovering and executing native Python skills."""

    def discover(self) -> Dict[str, Dict[str, Any]]:
        skills_dir = Path(__file__).parent.parent.parent / "orakle" / "skills"
        prefix_module = "ainara.orakle.skills"
        capabilities = super().discover(skills_dir, prefix_module)
        logger.info(f"Loaded {len(capabilities)} native skills.")
        return capabilities


class UserSkillProvider(BasePythonSkillProvider):
    """Provider for discovering and executing user-defined Python skills."""

    def __init__(self, config, mcp_client_manager, connector_router=None, startup_time=None):
        super().__init__(config, mcp_client_manager, connector_router, startup_time)

        dir_path = config.get("user_skills.directory")
        if dir_path:
            self.user_skills_dir = Path(dir_path).expanduser()
            self.user_venv_dir = self.user_skills_dir / ".venv"
            self._setup_user_venv()
        else:
            self.user_skills_dir = None
            self.user_venv_dir = None
            logger.warning(
                "User skills are enabled, but no 'directory' is configured. "
                "Skipping user skill venv setup."
            )

    def _setup_user_venv(self):
        """Set up the user virtual environment and prepend to sys.path."""
        req_file = self.user_skills_dir / "requirements.txt"
        if not req_file.exists():
            return

        if not self.user_venv_dir.exists():
            logger.info(f"Creating user venv at {self.user_venv_dir}")
            venv.create(self.user_venv_dir, with_pip=True)

        # Install/update dependencies
        pip_executable = str(self.user_venv_dir / ("Scripts" if os.name == "nt" else "bin") / "pip")
        logger.info(f"Installing user skill dependencies from {req_file}")
        try:
            subprocess.run(
                [pip_executable, "install", "-r", str(req_file)],
                check=True,
                capture_output=True,
                text=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired:
            logger.error(f"Venv setup timed out after 120 seconds for {req_file}")
        except subprocess.CalledProcessError as e:
            logger.error(f"Failed to install user skill dependencies: {e.stderr}")

        # Prepend venv site-packages to sys.path
        if os.name == "nt":
            site_packages = self.user_venv_dir / "Lib" / "site-packages"
        else:
            py_version = f"python{sys.version_info.major}.{sys.version_info.minor}"
            site_packages = self.user_venv_dir / "lib" / py_version / "site-packages"

        if site_packages.exists():
            sys.path.insert(0, str(site_packages))

    def discover(self) -> Dict[str, Dict[str, Any]]:
        """Discover user skills, prefixing with 'user_' and scanning for UI components."""
        self.capabilities = {}
        discovered = {}

        if not self.user_skills_dir:
            logger.warning(
                "User skills are enabled, but no 'directory' is configured. "
                "Skipping user skill discovery."
            )
            return {}

        if not self.user_skills_dir.is_dir():
            logger.info(f"User skills directory not found: {self.user_skills_dir}")
            return {}

        # Add user skills dir to sys.path so importlib can find namespaces
        sys.path.insert(0, str(self.user_skills_dir))

        for namespace_dir in self.user_skills_dir.iterdir():
            if not namespace_dir.is_dir() or namespace_dir.name.startswith(("_", ".")):
                continue

            # prefix_module is just the namespace directory name
            caps = super().discover(
                namespace_dir,
                namespace_dir.name,
                flat=True,
                class_name_prefix=namespace_dir.name.capitalize(),
                capability_type="user_skill",
            )

            for cap_id, cap_data in list(caps.items()):
                new_cap_id = f"user_{cap_id}"
                cap_data["origin"] = "user"

                # Check for UI components in the top-level _components directory
                ui_components_path = self.user_skills_dir / "_components"
                if ui_components_path.is_dir():
                    component_name = "".join(w.capitalize() for w in cap_id.split("_"))
                    component_dir = (ui_components_path / component_name).resolve()

                    if component_dir.is_dir():
                        mode, ui_mode_error = resolve_ui_mode(cap_data)
                        if ui_mode_error:
                            # Fail-closed (#29): never guess a surface mode
                            self.load_errors.append(
                                {
                                    "skill_id": new_cap_id,
                                    "error": f"UI association dropped: {ui_mode_error}",
                                }
                            )
                            logger.error(
                                f"Skill '{new_cap_id}': {ui_mode_error}."
                                " The skill loads headless (no UI component)."
                            )
                        else:
                            cap_data["ui"] = {
                                "component": component_name,
                                "mode": mode,
                            }
                            # ui_path is for internal use by serve_component
                            cap_data["ui_path"] = str(ui_components_path)
                            logger.info(f"Associated user skill '{new_cap_id}' with component '{component_name}' (mode: {mode})")

                discovered[new_cap_id] = cap_data

        self.capabilities = discovered

        logger.info(f"Loaded {len(discovered)} user skills.")
        return self.capabilities

    def serve_component(self, component_path: str) -> Any:
        """Serve a UI component file from the top-level user skills _components directory."""
        path_parts = Path(component_path).parts
        if len(path_parts) < 2:
            raise FileNotFoundError("Invalid component path format.")

        component_name, *rest = path_parts

        ui_dir = (self.user_skills_dir / "_components" / component_name).resolve()
        if not ui_dir.is_dir():
            raise FileNotFoundError(f"No UI components found for component '{component_name}'.")

        file_path = Path(*rest).as_posix()
        full_path = (ui_dir / file_path).resolve()

        if not str(full_path).startswith(str(ui_dir)):
            raise PermissionError("Access denied: path traversal attempt.")

        logger.info(f"Serving user component: {file_path} from {ui_dir}")
        return send_from_directory(ui_dir, file_path)
