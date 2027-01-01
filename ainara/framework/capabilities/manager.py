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

import sys
import atexit
import importlib
import logging
import copy
import time
from typing import Any, Dict, Optional
from pathlib import Path

from flask import jsonify, request
from jsonschema import Draft7Validator

# Import the new manager and related types
from ainara.framework.mcp.client_manager import MCPClientManager
from ainara.framework.connectors.manager import ConnectorManager
from ainara.framework.connectors.router import ConnectorRouter

# Import providers
from .mcp import MCPToolProvider
from .nexus import NexusSkillProvider
from .skills import NativeSkillProvider, UserSkillProvider
from .enablement import apply_enablement, migrate_legacy_builder_flag

logger = logging.getLogger(__name__)  # Use module-level logger

# Module-level handle to the live CapabilitiesManager in this process.
# Lets framework code executing inside the Orakle process (e.g. the skill
# scaffolder, right after writing a generated skill) trigger an in-process
# roster reload without skills holding their own references to the manager.
_active_manager: Optional["CapabilitiesManager"] = None


def get_active_capabilities_manager() -> Optional["CapabilitiesManager"]:
    """Return the CapabilitiesManager running in this process, or None."""
    return _active_manager


class CapabilitiesManager:
    def __init__(self, flask_app, config, internet_available: bool, startup_time: float = None):
        self.app = flask_app
        self.config = config
        self.internet_available = internet_available
        self.startup_time = startup_time
        # One-time migration of the retired per-skill enable flag
        # (skills.builder.enabled → skills.enabled; proposal D3 in
        # docs/proposals/skills-enablement-unification.md). Idempotent: after
        # the write-back the legacy key is gone.
        migrate_legacy_builder_flag(self.config)
        self.capabilities: Dict[str, Dict[str, Any]] = {}
        # Bumped on every successful roster build (load_capabilities);
        # exposed via GET /capabilities/generation as a cheap version probe.
        self.generation = 0
        self.mcp_client_manager = None
        # self.connector_manager = None
        self.nexus_provider = None
        self.user_provider = None
        self.providers = []
        self.provider_map: Dict[str, Any] = {}
        resource_base_dir = self._get_resource_base_dir()
        manager_init_s = time.monotonic()

        # Initialize Connector Router
        self.router = ConnectorRouter(resource_base_dir / "resources/contracts")
        logger.info("Initialized ConnectorRouter.")

        # Initialize Connector Manager
        try:
            self.connector_manager = ConnectorManager(self.config, self.router)
            logger.info("Initialized ConnectorManager.")
        except Exception as e:
            logger.error(f"Failed to initialize ConnectorManager: {e}", exc_info=True)

        # Initialize MCP Client Manager (if available and configured)
        if self.internet_available:
            mcp_clients_config = self.config.get("mcp_clients", None)
            if (
                mcp_clients_config
                and isinstance(mcp_clients_config, dict)
                and len(mcp_clients_config) > 0
            ):
                logger.info(
                    "MCP SDK available, internet connected, and 'mcp_clients'"
                    " (dictionary) configured. Found"
                    f" {len(mcp_clients_config)} client(s). Initializing MCP"
                    " Client Manager..."
                )
                try:
                    self.mcp_client_manager = MCPClientManager(
                        mcp_clients_config
                    )
                    atexit.register(self.shutdown_mcp)
                    logger.info("Registered MCP shutdown hook.")
                except Exception as e:
                    logger.error(
                        f"Failed to initialize MCPClientManager: {e}",
                        exc_info=True,
                    )
                    self.mcp_client_manager = None
            else:
                logger.info(
                    "MCP SDK available and internet connected, but"
                    " 'mcp_clients' section in config is missing, empty, or"
                    " not a dictionary. Skipping MCP initialization."
                )
        elif not self.internet_available:
            logger.warning(
                "MCP SDK is available, but no internet connection detected at"
                " startup. Skipping MCP Client Manager initialization."
            )
        else:
            logger.warning(
                "MCP SDK not found. Skipping MCP initialization. Install with"
                " 'pip install mcp-sdk'"
            )

        # Initialize providers
        self._initialize_providers()

        # Load all capabilities
        self.load_capabilities()
        logger.info(
            f"Capability providers initialized and capabilities loaded"
            f" in {time.monotonic() - manager_init_s:.2f}s total"
            f" ({len(self.capabilities)} capabilities)."
        )

        # Register API endpoints for capabilities
        self.register_capability_endpoints()

        # Publish this process's manager for framework-side reload triggers
        # (see get_active_capabilities_manager).
        global _active_manager
        _active_manager = self

    def _get_resource_base_dir(self) -> Path:
        """Determine the base directory for resources (project root or MEIPASS)."""
        if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
            # Running as a bundled app (PyInstaller)
            return Path(sys._MEIPASS)
        else:
            # Running from source
            # __file__ -> capabilities -> framework -> ainara -> repo_root
            return Path(__file__).parent.parent.parent.parent

    def _initialize_providers(self):
        """Instantiate and register all capability providers."""
        logger.info("Initializing capability providers...")
        # Native Skill Provider is always available
        skill_provider = NativeSkillProvider(
            self.config, self.mcp_client_manager, self.router
        )
        self.providers.append(skill_provider)
        self.provider_map["skill"] = skill_provider
        logger.info("Initialized NativeSkillProvider.")

        # Nexus Skill Provider for bundled applications
        nexus_path = self.config.get("nexus.path", "ainara/nexus")
        try:
            self.nexus_provider = NexusSkillProvider(
                nexus_path, self.config, self.mcp_client_manager
            )
            self.providers.append(self.nexus_provider)
            self.provider_map["nexus"] = self.nexus_provider
            logger.info(
                f"Initialized NexusSkillProvider with path: {nexus_path}"
            )
        except Exception as e:
            logger.error(
                f"Failed to initialize NexusSkillProvider: {e}", exc_info=True
            )
            self.nexus_provider = None

        # MCP Tool Provider is only available if the manager was created
        if self.mcp_client_manager:
            mcp_provider = MCPToolProvider(self.mcp_client_manager)
            self.providers.append(mcp_provider)
            self.provider_map["mcp"] = mcp_provider
            logger.info("Initialized MCPToolProvider.")

        # User Skill Provider
        if self.config.get("user_skills.directory", None):
            try:
                self.user_provider = UserSkillProvider(
                    self.config, self.mcp_client_manager, self.router, self.startup_time
                )
                self.providers.append(self.user_provider)
                self.provider_map["user_skill"] = self.user_provider
                logger.info("Initialized UserSkillProvider.")
            except Exception as e:
                logger.error(f"Failed to initialize UserSkillProvider: {e}", exc_info=True)
                self.user_provider = None

    def load_capabilities(self):
        """Load all capabilities by delegating to registered providers.

        Builds a fresh roster and swaps it in atomically at the end, so a
        concurrent reader (e.g. a request thread listing capabilities
        while a hot reload runs) never observes a partially built roster.
        """
        logger.info("Loading capabilities from all providers...")
        load_s = time.monotonic()
        new_capabilities: Dict[str, Dict[str, Any]] = {}
        new_load_errors: list = []

        for provider in self.providers:
            try:
                provider_s = time.monotonic()
                discovered_caps = provider.discover()
                new_capabilities.update(discovered_caps)
                logger.info(
                    f"Provider {type(provider).__name__} discovered"
                    f" {len(discovered_caps)} capabilities in"
                    f" {time.monotonic() - provider_s:.2f}s"
                )
                if hasattr(provider, 'load_errors'):
                    new_load_errors.extend(provider.load_errors)
            except Exception as e:
                logger.error(
                    "Failed to discover capabilities from provider"
                    f" {type(provider).__name__}: {e}",
                    exc_info=True,
                )
        logger.info(
            f"All providers discovered in {time.monotonic() - load_s:.2f}s"
        )

        # Effective enablement (proposal D1/D2 in
        # docs/proposals/skills-enablement-unification.md): the single
        # framework-level enable/disable mechanism. Disabled capabilities
        # remain loaded — re-enabling them is cheap — but are excluded from
        # the `llm` view (hence from routing, the matcher candidate pool and
        # the scheduler) and fail closed on direct execution
        # (execute_capability). No per-skill flags exist anymore.
        apply_enablement(new_capabilities, self.config)

        num_skills = len(
            [c for c in new_capabilities.values() if c["type"] == "skill"]
        )
        num_mcp = len(
            [c for c in new_capabilities.values() if c["type"] == "mcp"]
        )
        num_nexus = len(
            [c for c in new_capabilities.values() if c["type"] == "nexus"]
        )

        # Atomic swap: readers see either the old or the complete new roster.
        self.capabilities = new_capabilities
        self.load_errors = new_load_errors
        self.generation += 1

        logger.info(
            f"Loaded {len(self.capabilities)} capabilities in total."
            f" ({num_skills} native skills, {num_mcp} MCP tools,"
            f" {num_nexus} Nexus skills)"
        )

    def reload_capabilities(self):
        """Hot-reload all capabilities in-process (no service restart).

        Forces Python to re-execute skill files: importlib finder caches
        are invalidated and providers drop their cached modules, so
        edited or newly written skill files are picked up. Readers of
        the roster stay consistent (load_capabilities swaps the new dict
        in atomically) and the execution guard re-arms against the new
        roster timestamp, so no application restart is needed.
        """
        logger.info("Reloading all capabilities...")
        importlib.invalidate_caches()
        for provider in self.providers:
            evict = getattr(provider, "evict_cached_modules", None)
            if callable(evict):
                evict()
        self.load_capabilities()
        logger.info(
            f"Capabilities reload complete (generation {self.generation},"
            f" {len(self.capabilities)} capabilities,"
            f" {len(self.load_errors)} load errors)."
        )

    def get_capabilities(
        self, view_mode: str = "llm", audience: Optional[str] = None
    ) -> Dict[str, Dict[str, Any]]:
        """
        Get information about all available capabilities.

        Args:
            view_mode: "llm" (default) for lean output (no schemas, no hidden params),
                       "full" for complete details (schemas, hidden params, schedules).
                       "properties" just listing skills properties
            audience: optional tier filter (skill-audiences proposal):
                      "conversation" or "agent". LLM-facing consumers
                      request their tier; a capability whose declared
                      audiences exclude it is not served at all — the
                      advertised menu is the callable menu. None (the
                      default) serves every non-hidden capability:
                      internal consumers (scheduler discovery, manager
                      internals) are never audience-filtered.
        """
        if view_mode == "properties":
            return self.get_config_properties()

        output_capabilities = {}
        for name, cap_data in self.capabilities.items():
            if cap_data.get("hidden", False):
                continue

            # Audience axis: only filter when the caller asks for a
            # tier; a capability without the field (legacy payload)
            # stays visible to be safe.
            cap_audiences = cap_data.get("audiences")
            if audience and cap_audiences and audience not in cap_audiences:
                continue

            is_disabled = cap_data.get("disabled", False)
            # The `llm` view feeds routing (matcher candidates, scheduler);
            # disabled capabilities must not surface there.
            if is_disabled and view_mode == "llm":
                continue

            # Create a deep copy of run_info to safely modify parameters for the view
            run_info = copy.deepcopy(cap_data["run_info"])

            # Prepare output structure
            info = {
                "type": cap_data["type"],
                "origin": cap_data["origin"],
                "description": cap_data["description"],
                "run_info": run_info,
                "enabled": not is_disabled,
            }
            if cap_data.get("enabled_by_default") is False:
                info["enabled_by_default"] = False
            if cap_data.get("advice"):
                info["advice"] = cap_data["advice"]

            # Filter parameters based on view_mode
            params = run_info.get("parameters", {})
            params_to_remove = []

            for param_name, param_data in params.items():
                if view_mode == "llm":
                    # 1. Remove hidden parameters entirely
                    if param_data.get("hidden", False):
                        params_to_remove.append(param_name)
                        continue

                    # 2. Remove verbose schema
                    if "schema" in param_data:
                        del param_data["schema"]

                    # 3. Remove redundant 'hidden' flag (it's False if we are here)
                    if "hidden" in param_data:
                        del param_data["hidden"]

            # Apply removals
            for p in params_to_remove:
                del params[p]

            # Expose config_params only in full view
            if view_mode == "full" and "config_params" in cap_data:
                filtered_config_params = [
                    p for p in copy.deepcopy(cap_data["config_params"])
                    if not (p.get("full_key", "") or "").startswith("apis.")
                ]
                if filtered_config_params:
                    info["config_params"] = filtered_config_params

            # Add type-specific fields
            if cap_data["type"] in ("skill", "user_skill"):
                info["matcher_info"] = cap_data.get("matcher_info", "")
                if "ui" in cap_data:
                    info["ui"] = cap_data["ui"]
            elif cap_data["type"] == "mcp":
                info["server"] = cap_data.get("server", "unknown")
            elif cap_data["type"] == "nexus":
                info["vendor"] = cap_data.get("vendor")
                info["bundle"] = cap_data.get("bundle")
                if "ui" in cap_data:
                    info["ui"] = cap_data["ui"]

            # Declared opt-in attributes ride for every type: routing
            # tier claim (compound_scope) and conversational delivery
            # contract (interpretation_template). Absent by default.
            if cap_data.get("compound_scope"):
                info["compound_scope"] = True
            if cap_data.get("interpretation_template"):
                info["interpretation_template"] = cap_data[
                    "interpretation_template"
                ]

            # Expose wizard-facing state only in 'full' mode
            if view_mode == "full":
                instance = cap_data.get("instance")
                if instance and hasattr(instance, "default_schedule"):
                    info["default_schedule"] = instance.default_schedule
                # Skills can report disabled sub-components (e.g. search
                # engines missing API keys) via this attribute; it is
                # configuration feedback for the setup wizard, never part
                # of the LLM-facing description.
                if instance is not None:
                    disabled_components = getattr(
                        instance, "disabled_components", None
                    )
                    if disabled_components:
                        info["disabled_components"] = copy.deepcopy(
                            disabled_components
                        )

            output_capabilities[name] = info

        return output_capabilities

    @staticmethod
    def _clean_config_property(full_key, param_info):
        """Return a compact property descriptor with ``schema`` as canonical."""
        prop = copy.deepcopy(param_info)
        prop.pop("full_key", None)

        schema = prop.get("schema")
        if not isinstance(schema, dict):
            schema = {}

        # Normalize legacy top-level fields into schema, then remove them
        # from the top level so the endpoint does not duplicate schema data.
        legacy_fields = {
            "type": prop.pop("value_type", None),
            "default": prop.pop("default", None),
            "title": prop.pop("title", None),
            "description": prop.pop("description", None),
        }
        for field, value in legacy_fields.items():
            if value is not None and schema.get(field) is None:
                schema[field] = value

        # If a default is present, ensure it is valid for the schema.
        # Invalid defaults are omitted rather than presented to the Wizard.
        if "default" in schema:
            try:
                Draft7Validator(schema).validate(schema["default"])
            except Exception:
                logger.warning(
                    "Default for %s does not match its schema; omitting default.",
                    full_key,
                )
                schema.pop("default", None)

        if schema:
            prop["schema"] = schema
        else:
            prop.pop("schema", None)

        return prop

    def get_config_properties(self) -> Dict[str, Dict[str, Any]]:
        """Return a flat full_key -> property schema map for the Wizard."""
        properties = {}

        for cap_name, cap_data in self.capabilities.items():
            if cap_data.get("hidden", False):
                continue

            for param_info in cap_data.get("config_params", []) or []:
                full_key = param_info.get("full_key")
                if not full_key:
                    continue
                if full_key.startswith("apis."):
                    continue
                properties[full_key] = self._clean_config_property(
                    full_key, param_info
                )

        for provider in self.providers:
            extra = getattr(provider, "get_extra_config_properties", lambda: {})()
            for full_key, param_info in extra.items():
                if full_key.startswith("apis."):
                    continue
                properties[full_key] = self._clean_config_property(
                    full_key, param_info
                )

        return properties

    def get_capability(self, name: str) -> Optional[Any]:
        """Get the instance (skill object or MCPTool) of a capability by name."""
        capability_data = self.capabilities.get(name)
        if capability_data:
            return capability_data.get("instance")
        return None

    def execute_capability(self, name: str, arguments: Dict[str, Any]) -> Any:
        """Execute a capability by delegating to the appropriate provider."""
        capability_data = self.capabilities.get(name)

        if capability_data is None:
            raise ValueError(f"Capability '{name}' not found.")

        if capability_data.get("disabled", False):
            # Generic mechanical error, per the invisibility contract (D7):
            # no enable instructions, no special-cased copy.
            raise ValueError(f"Capability '{name}' is disabled.")

        cap_type = capability_data["type"]
        provider = self.provider_map.get(cap_type)

        if provider is None:
            raise TypeError(
                f"No provider found for capability type '{cap_type}'."
            )

        return provider.execute(name, arguments)

    def register_capability_endpoints(self):
        """Register Flask endpoints for listing and executing capabilities."""
        logger.info("Registering capability API endpoints...")
        self.register_list_capabilities_endpoint()
        self.register_reload_capabilities_endpoint()
        self.register_execute_capability_endpoint()
        self.register_nexus_component_endpoint()
        self.register_user_component_endpoint()

    def register_list_capabilities_endpoint(self):
        """Register the /capabilities endpoint to list all capabilities."""
        endpoint_name = "list_capabilities"
        route_path = "/capabilities"

        @self.app.route(route_path, methods=["GET"], endpoint=endpoint_name)
        def get_capabilities_list():
            try:
                # Get view mode from query param, default to 'llm'
                view_mode = request.args.get("view", "llm")
                # Audience tier filter (skill-audiences proposal)
                audience = request.args.get("audience")
                if audience is not None and audience not in (
                    "conversation",
                    "agent",
                ):
                    return (
                        jsonify(
                            {
                                "error": "Invalid audience value; expected"
                                " 'conversation' or 'agent'"
                            }
                        ),
                        400,
                    )
                return jsonify(
                    self.get_capabilities(
                        view_mode=view_mode, audience=audience
                    )
                )
            except Exception as e:
                logger.error(
                    "Error generating capabilities list for endpoint"
                    f" {route_path}: {e}",
                    exc_info=True,
                )
                return (
                    jsonify({"error": "Failed to retrieve capabilities list"}),
                    500,
                )

        logger.info(
            f"Registered capability list endpoint: GET {route_path} ->"
            f" {endpoint_name}"
        )

    def register_reload_capabilities_endpoint(self):
        """Register hot-reload endpoints for the capability roster.

        POST /capabilities/reload re-discovers skills in-process (used by
        the skill builder flow and available to tooling): no service
        restart, no session loss. GET /capabilities/generation is a cheap
        roster version probe for consumers that want to detect changes.
        """
        endpoint_name = "reload_capabilities"
        route_path = "/capabilities/reload"

        @self.app.route(route_path, methods=["POST"], endpoint=endpoint_name)
        def reload_capabilities_route():
            try:
                self.reload_capabilities()
                return jsonify(
                    {
                        "success": True,
                        "generation": self.generation,
                        "count": len(self.capabilities),
                        "errors": self.load_errors,
                    }
                )
            except Exception as e:
                logger.error(
                    f"Error reloading capabilities via {route_path}: {e}",
                    exc_info=True,
                )
                return jsonify({"success": False, "error": str(e)}), 500

        @self.app.route(
            "/capabilities/generation",
            methods=["GET"],
            endpoint="capabilities_generation",
        )
        def capabilities_generation():
            return jsonify({"generation": self.generation})

        logger.info(
            "Registered capability reload endpoints: POST"
            f" {route_path}, GET /capabilities/generation"
        )

    def register_nexus_component_endpoint(self):
        """Register the /nexus/<path:component_path> endpoint to serve component files."""
        if not self.nexus_provider:
            logger.debug(
                "Nexus provider not available, skipping component endpoint"
                " registration."
            )
            return

        route_path_base = "/nexus"

        @self.app.route(
            f"{route_path_base}/<path:component_path>", methods=["GET"]
        )
        def serve_nexus_component(component_path):
            """Serve a file from a Nexus component's UI directory."""
            try:
                # Delegate serving to the provider, which handles security and path resolution
                return self.nexus_provider.serve_component(component_path)
            except FileNotFoundError as e:
                logger.warning(
                    "Nexus component file not found for path"
                    f" '{component_path}': {e}"
                )
                return jsonify({"error": "Component file not found"}), 404
            except PermissionError as e:
                logger.error(
                    "Security violation: access denied for Nexus component"
                    f" path '{component_path}': {e}"
                )
                return jsonify({"error": "Access denied"}), 403
            except Exception as e:
                logger.error(
                    "Error serving nexus component for path"
                    f" '{component_path}': {e}",
                    exc_info=True,
                )
                return jsonify({"error": "Internal server error"}), 500

        logger.info(
            "Registered Nexus component endpoint: GET"
            f" {route_path_base}/<path:component_path>"
        )

    def register_user_component_endpoint(self):
        """Register the /user_skills/components/<path:component_path> endpoint."""
        if not self.user_provider:
            logger.debug("User provider not available, skipping component endpoint registration.")
            return

        route_path_base = "/user_skills/components"

        @self.app.route(f"{route_path_base}/<path:component_path>", methods=["GET"])
        def serve_user_component(component_path):
            try:
                return self.user_provider.serve_component(component_path)
            except FileNotFoundError as e:
                logger.warning(f"User component file not found for path '{component_path}': {e}")
                return jsonify({"error": "Component file not found"}), 404
            except PermissionError as e:
                logger.error(f"Security violation: access denied for user component path '{component_path}': {e}")
                return jsonify({"error": "Access denied"}), 403
            except Exception as e:
                logger.error(f"Error serving user component for path '{component_path}': {e}", exc_info=True)
                return jsonify({"error": "Internal server error"}), 500

        logger.info(f"Registered User component endpoint: GET {route_path_base}/<path:component_path>")

    def register_execute_capability_endpoint(self):
        """Register the /run/{capability_name} endpoint."""
        route_path_base = "/run"

        @self.app.route(
            f"{route_path_base}/<capability_name>", methods=["POST"]
        )
        def handle_execute_capability(capability_name):
            logger.debug(
                f"Received execution request for capability: {capability_name}"
            )

            if not request.is_json:
                if not request.data:
                    logger.warning(
                        f"Request for {capability_name} has no JSON data."
                        " Assuming empty args."
                    )
                    data = {}
                else:
                    logger.error(f"Request for {capability_name} is not JSON.")
                    return (
                        jsonify({"error": "Request must contain JSON data"}),
                        400,
                    )
            else:
                try:
                    data = request.get_json()
                    if not isinstance(data, dict):
                        logger.error(
                            f"Request data for {capability_name} is not a JSON"
                            " object."
                        )
                        return (
                            jsonify(
                                {"error": "Request data must be a JSON object"}
                            ),
                            400,
                        )
                except Exception as e:
                    logger.error(
                        f"Failed to parse JSON for {capability_name}: {e}"
                    )
                    return jsonify({"error": f"Invalid JSON data: {e}"}), 400

            try:
                result = self.execute_capability(capability_name, data)

                if (
                    isinstance(result, (dict, list, str, int, float, bool))
                    or result is None
                ):
                    return jsonify({"result": result})
                else:
                    logger.warning(
                        f"Result for {capability_name} is of non-standard type"
                        f" {type(result)}. Converting to string."
                    )
                    return jsonify({"result": str(result)})

            except ValueError as e:
                logger.error(
                    f"Execution error for '{capability_name}': {e}",
                    exc_info=False,
                )
                return jsonify({"error": str(e)}), 404
            except (
                TypeError,
                RuntimeError,
            ) as e:
                logger.error(
                    f"Execution error for '{capability_name}': {e}",
                    exc_info=True,
                )
                status_code = 400 if isinstance(e, TypeError) else 500
                return jsonify({"error": str(e)}), status_code
            except Exception as e:
                logger.error(
                    f"Unexpected error executing '{capability_name}': {e}",
                    exc_info=True,
                )
                return (
                    jsonify({"error": "An internal server error occurred"}),
                    500,
                )

        logger.info(
            "Registered capability execution endpoint: POST"
            f" {route_path_base}/<capability_name>"
        )

    def shutdown_mcp(self):
        """Shutdown the MCP client manager if it exists."""
        if self.mcp_client_manager:
            logger.info(
                "Shutting down MCP Client Manager via CapabilitiesManager."
            )
            self.mcp_client_manager.shutdown()
        else:
            logger.debug(
                "MCP Client Manager was not initialized, nothing to shut down."
            )
