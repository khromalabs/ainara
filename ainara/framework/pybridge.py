#!/usr/bin/env python3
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

# <https://www.gnu.org/licenses/>.

import argparse
import atexit
import copy
import json
import logging
import os
import shutil
import signal
import sys
import threading
import time
import uuid
import wave
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import numpy as np
import requests
from flask import Flask, Response, jsonify, request, send_from_directory
from flask_cors import CORS
from flask_sock import Sock
from jsonschema import Draft7Validator

from ainara.framework import __version__
from ainara.framework.backup import BackupManager
from ainara.framework.chat_manager import ChatManager
from ainara.framework.chat_memory import ChatMemory
from ainara.framework.config import config
from ainara.framework.dependency_checker import DependencyChecker
from ainara.framework.filebrowse import browse_directory
from ainara.framework.network_guard import register_network_guard
from ainara.framework.green_memories import GREENMemories
from ainara.framework.health_monitor import HealthMonitor
from ainara.framework.llm import create_llm_backend
from ainara.framework.llm.litellm import LiteLLM
from ainara.framework.logging_setup import logging_manager
from ainara.framework.nexus_apps import read_manifest, resolve_app_payload
from ainara.framework.nexus_installer import (
    InstallerError,
    install_source,
    resolve_source,
    uninstall_app,
)
from ainara.framework.nexus_licensing import (
    SubscriptionManager,
    verify_manifest_identity,
)
from ainara.framework.notifications import NotificationManager
from ainara.framework.orakle_middleware import OrakleCapabilityFetcher
from ainara.framework.vault import (
    SENSITIVE_KEY_MARKERS,
    VAULT_PREFIXES,
    SecretVaultUnavailable,
    get_vault,
)
from ainara.framework.vault.keystore import KeystoreProvider
from ainara.framework.vault.wallet import WalletKeyDerivation
from ainara.framework.stt.correction import (
    build_correction_messages,
    correction_diverges,
)
from ainara.framework.stt.faster_whisper import FasterWhisperSTT
from ainara.framework.stt.silero_stream import PhraseSegmenter, SileroStreamVAD
from ainara.framework.stt.whisper import WhisperSTT
from ainara.framework.tts import create_tts_backend
from ainara.framework.utils import check_embedding_model, setup_embedding_model
from ainara.framework.wakeword import create_wakeword_backend

config.load_config()


def cleanup_audio_directory(static_folder: str) -> None:
    """Clean up all audio files from the static directory on server start"""
    audio_dir = os.path.join(static_folder, "audio")
    try:
        if os.path.exists(audio_dir):
            shutil.rmtree(audio_dir)
        os.makedirs(audio_dir)
        logger.info("Audio directory cleaned on server start")
    except Exception as e:
        logger.error(f"Error cleaning audio directory on startup: {e}")


logger = logging.getLogger(__name__)


def shutdown_server():
    """Gracefully shut down the server."""
    logger.info("Shutdown signal received. Shutting down server.")
    # Use os.kill to send SIGINT to the current process
    # This is more reliable for stopping Flask's development server
    os.kill(os.getpid(), signal.SIGINT)


def get_directory_size(directory):
    """Calculate total size of files in directory in bytes"""
    total_size = 0
    for dirpath, _, filenames in os.walk(directory):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            total_size += os.path.getsize(fp)
    return total_size


def cleanup_audio_buffer(directory, max_size_mb):
    """Clean up oldest files until directory is under max size"""
    max_size_bytes = max_size_mb * 1024 * 1024  # Convert MB to bytes

    # Get list of files with their creation times
    files = []
    for filename in os.listdir(directory):
        filepath = os.path.join(directory, filename)
        if os.path.isfile(filepath):
            files.append((filepath, os.path.getctime(filepath)))

    # Sort by creation time (oldest first)
    files.sort(key=lambda x: x[1])

    # Remove oldest files until we're under the limit
    current_size = get_directory_size(directory)
    for filepath, _ in files:
        if current_size <= max_size_bytes:
            break
        try:
            file_size = os.path.getsize(filepath)
            os.remove(filepath)
            current_size -= file_size
            logger.debug(f"Cleaned up old audio file: {filepath}")
        except Exception as e:
            logger.error(f"Error cleaning up old audio file: {e}")


def _resolve_dotted(data, dotted_path):
    current = data
    for part in dotted_path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return None
    return current


def _get_skill_config_properties():
    global _skill_config_properties_cache
    if _skill_config_properties_cache is not None:
        return _skill_config_properties_cache

    fetcher = OrakleCapabilityFetcher(
        config.get("orakle.servers", ["http://127.0.0.1:8100"])
    )
    _skill_config_properties_cache = fetcher.fetch_config_properties()
    return _skill_config_properties_cache


def _validate_skill_config(config_data, properties):
    errors = []
    for full_key, prop in (properties or {}).items():
        schema = prop.get("schema")
        if not isinstance(schema, dict):
            continue

        value = _resolve_dotted(config_data, full_key)
        if value is None:
            continue

        try:
            Draft7Validator(schema).validate(value)
        except Exception as e:
            errors.append(
                f"{full_key}: {getattr(e, 'message', str(e))}"
            )

    return errors


app = Flask(__name__)
# Cross-origin access is restricted to the app's own surfaces: Polaris
# renderer windows load local files (Origin: "null") and the docs portal
# runs on PyBridge's own origin. Unrestricted CORS would let any website
# the user visits read PyBridge responses (and exploit reflected endpoints)
# cross-origin.
_api_url = urlparse(config.get("pybridge.api_url", "http://127.0.0.1:8101"))
_api_port = _api_url.port or 8101
CORS(app, resources={r"/*": {"origins": [
    "null",
    f"http://127.0.0.1:{_api_port}",
    f"http://localhost:{_api_port}",
]}})
sock = Sock(app)


# Add at module level
startup_time = datetime.now(timezone.utc)

_skill_config_properties_cache = None


def parse_args():
    parser = argparse.ArgumentParser(description="PyBridge Server")
    parser.add_argument(
        "--port",
        type=int,
        default=8101,
        help="Port to run the server on (default: 8101)",
    )
    parser.add_argument(
        "--log-level",
        type=str,
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Logging level (default: INFO)",
    )
    parser.add_argument(
        "--profile",
        action="store_true",
        help="Enable profiling for the server",
    )
    return parser.parse_args()


# def setup_app()


_HEX_DIGITS = set("0123456789abcdefABCDEF")


def _is_evm_address(value: str) -> bool:
    """Return True for a valid EVM address: 0x + 40 hex characters."""
    return (
        isinstance(value, str)
        and value.startswith("0x")
        and len(value) == 42
        and all(c in _HEX_DIGITS for c in value[2:])
    )


def _validate_skill_key(service: str, keys: dict):
    """Performs a simple API call to validate credentials for a given service."""
    logger.info(f"Validating API key for service: {service}")
    headers = {}
    params = {}

    try:
        if service == "tavily":
            api_key = keys.get("api_key")
            if not api_key:
                return False, "API key is missing"
            response = requests.post(
                "https://api.tavily.com/search",
                json={"api_key": api_key, "query": "test", "max_results": 1},
                timeout=10,
            )
            response.raise_for_status()
            return True, "Key is valid."

        elif service == "google":
            api_key = keys.get("api_key")
            cse_id = keys.get("cx")
            if not api_key or not cse_id:
                return False, "API Key and Search Engine ID are required"
            params = {"key": api_key, "cx": cse_id, "q": "test"}
            response = requests.get(
                "https://www.googleapis.com/customsearch/v1",
                params=params,
                timeout=10,
            )
            response.raise_for_status()
            return True, "Key and CSE ID are valid."

        elif service == "coinmarketcal":
            api_key = keys.get("api_key")
            if not api_key:
                return False, "API key is missing"
            # CoinMarketCal API v2 (docs: coinmarketcal.com/developer/docs):
            # x-api-key header, base https://api.coinmarketcal.com,
            # events use `limit` (v1's `max` is gone).
            headers = {
                "x-api-key": api_key,
                "Accept": "application/json",
            }
            response = requests.get(
                "https://api.coinmarketcal.com/v2/events",
                headers=headers,
                params={"limit": 1},
                timeout=10,
            )
            response.raise_for_status()
            return True, "Key is valid."

        elif service == "coinmarketcap":
            api_key = keys.get("api_key")
            if not api_key:
                return False, "API key is missing"
            headers = {"X-CMC_PRO_API_KEY": api_key}
            response = requests.get(
                "https://pro-api.coinmarketcap.com/v1/cryptocurrency/listings/latest",
                headers=headers,
                params={"limit": 1},
                timeout=10,
            )
            response.raise_for_status()
            return True, "Key is valid."

        elif service == "newsapi":
            api_key = keys.get("api_key")  # Note: key is apiKey
            if not api_key:
                return False, "API key is missing"
            params = {"q": "test", "apiKey": api_key}
            response = requests.get(
                "https://newsapi.org/v2/everything", params=params, timeout=10
            )
            response.raise_for_status()
            return True, "Key is valid."

        elif service == "perplexity":
            api_key = keys.get("api_key")
            if not api_key:
                return False, "API key is missing"
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            data = {
                "model": "sonar",
                "messages": [{"role": "user", "content": "test"}],
            }
            response = requests.post(
                "https://api.perplexity.ai/chat/completions",
                headers=headers,
                json=data,
                timeout=10,
            )
            response.raise_for_status()
            return True, "Key is valid."

        elif service == "metaphor":
            api_key = keys.get("api_key")
            if not api_key:
                return False, "API key is missing"
            headers = {
                "x-api-key": api_key,
                "Content-Type": "application/json",
            }
            data = {"query": "test", "numResults": 1}
            response = requests.post(
                "https://api.metaphor.systems/search",
                headers=headers,
                json=data,
                timeout=10,
            )
            response.raise_for_status()
            return True, "Key is valid."

        elif service == "weather":
            api_key = keys.get("openweathermap_api_key")
            if not api_key:
                return False, "API key is missing"
            params = {"q": "London", "appid": api_key}
            response = requests.get(
                "https://api.openweathermap.org/data/2.5/weather",
                params=params,
                timeout=10,
            )
            response.raise_for_status()
            return True, "Key is valid."

        elif service == "helius":
            api_key = keys.get("api_key")
            if not api_key:
                return False, "API key is missing"
            data = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "getAsset",
                "params": ["So11111111111111111111111111111111111111112"]
            }
            response = requests.post(
                f"https://mainnet.helius-rpc.com/?api-key={api_key}",
                json=data,
                timeout=10,
            )
            response.raise_for_status()
            return True, "Key is valid."

        elif service == "brave":
            api_key = keys.get("api_key")
            if not api_key:
                return False, "API key is missing"
            headers = {
                "Accept": "application/json",
                "X-Subscription-Token": api_key,
            }
            response = requests.get(
                "https://api.search.brave.com/res/v1/web/search",
                params={"q": "test", "count": 1},
                headers=headers,
                timeout=10,
            )
            response.raise_for_status()
            return True, "Key is valid."

        elif service == "hyperliquid":
            secret = (keys.get("secret") or "").strip()
            api_key = (keys.get("api_key") or "").strip()
            wallet_address = (keys.get("wallet_address") or "").strip()

            # All fields are mandatory for Hyperliquid (agent-wallet model)
            missing = [
                name
                for name, value in (
                    ("api_key", api_key),
                    ("secret", secret),
                    ("wallet_address", wallet_address),
                )
                if not value
            ]
            if missing:
                return False, (
                    "All Hyperliquid fields are required (missing: "
                    + ", ".join(missing)
                    + ")"
                )

            # 1) secret must be a valid EVM private key; derive the address
            derived_address = None
            try:
                from eth_account import Account

                derived_address = Account.from_key(secret).address
            except ImportError:
                # Fallback: 64-hex shape check (0x prefix optional)
                clean = (
                    secret[2:] if secret.lower().startswith("0x") else secret
                )
                if len(clean) != 64 or not all(
                    c in _HEX_DIGITS for c in clean
                ):
                    return False, "Invalid private key format (secret)."
            except Exception:
                return False, "Invalid private key (secret)."

            # 2) api_key must be a valid EVM address and must match the
            #    address derived from secret. Hyperliquid verifies the
            #    signature against this address, so a mismatch would break
            #    every signed action at trade time.
            if not _is_evm_address(api_key):
                return False, (
                    "Invalid api_key: expected a 0x-prefixed 40-hex address."
                )
            if (
                derived_address
                and derived_address.lower() != api_key.lower()
            ):
                return False, (
                    "api_key does not match the address derived from secret "
                    f"(expected {derived_address})."
                )

            # 3) wallet_address (master account) must be a valid address
            if not _is_evm_address(wallet_address):
                return False, (
                    "Invalid wallet_address: expected a 0x-prefixed 40-hex"
                    " address."
                )

            # 4) Live check against the public info endpoint
            sandbox = keys.get("sandbox_mode")
            if sandbox is None:
                sandbox = config.get(
                    "apis.cryptoexchanges.hyperliquid.sandbox_mode", False
                )
            host = (
                "https://api.hyperliquid-testnet.xyz"
                if sandbox
                else "https://api.hyperliquid.xyz"
            )
            response = requests.post(
                f"{host}/info",
                json={"type": "clearinghouseState", "user": wallet_address},
                timeout=10,
            )
            response.raise_for_status()
            try:
                data = response.json()
            except ValueError:
                return False, (
                    "Hyperliquid endpoint responded, but not with JSON."
                )
            if isinstance(data, dict) and data.get("error"):
                return False, f"Hyperliquid API error: {data['error']}"
            return True, "Key is valid."

        elif service == "searxng":
            base_url = (keys.get("base_url") or "").strip().rstrip("/")
            if not base_url:
                # Opt-out semantics: empty base_url means SearXNG is
                # intentionally disabled; treat as valid so the wizard
                # can proceed.
                return True, "SearXNG is disabled (no base_url configured)."
            headers = {"Accept": "application/json"}
            # TODO api_key has been hidden in the Wizard on purpose because
            # it can be confusing next to base_url, detect later on whenever
            # the user might have confused one value for another
            if keys.get("api_key"):
                headers["Authorization"] = f"Bearer {keys['api_key']}"
            try:
                response = requests.get(
                    f"{base_url}/search",
                    params={"q": "test", "format": "json"},
                    headers=headers,
                    timeout=10,
                )
            except requests.ConnectionError:
                return False, f"Could not reach SearXNG instance at {base_url}"
            if response.status_code == 403:
                return False, (
                    "Instance reachable, but JSON output is disabled: add"
                    " 'json' to 'search.formats' in the instance's"
                    " settings.yml and restart it"
                )
            response.raise_for_status()
            try:
                data = response.json()
            except ValueError:
                return False, "Endpoint responded, but not with JSON."
            if not isinstance(data.get("results"), list):
                return False, (
                    "Endpoint responded, but not with a SearXNG JSON result"
                    " set."
                )
            return True, "Instance reachable and JSON output enabled."

        else:
            return (
                False,
                f"Validation for service '{service}' is not implemented.",
            )

    except requests.HTTPError as e:
        # Attempt to get a more specific error from the response body
        error_message = str(e)
        try:
            error_details = e.response.json()
            if "error" in error_details:
                if isinstance(error_details["error"], dict):
                    error_message = error_details["error"].get(
                        "message", str(error_details)
                    )
                else:
                    error_message = error_details["error"]
            elif "message" in error_details:
                error_message = error_details["message"]
        except json.JSONDecodeError:
            pass  # Stick with the original HTTPError message
        return False, error_message
    except requests.RequestException as e:
        return False, str(e)


def _send_progress(status: str, progress: int, message: str):
    """Sends a progress update to stdout for the parent process."""
    update = {"status": status, "progress": progress, "message": message}
    # Prefix to make it easy to parse from Node.js
    print(f"PYBRIDGE_PROGRESS:{json.dumps(update)}")
    sys.stdout.flush()


def check_resources():
    """Check if required resources are available"""
    try:
        results = {"status": "success", "initialized": False, "details": {}}

        # Check Whisper models
        whisper_status = {"initialized": False}
        stt_selected_module = config.get(
            "stt.selected_module", "faster_whisper"
        )
        if stt_selected_module == "faster_whisper":
            try:
                # FasterWhisperSTT reads config to determine model size
                stt_checker = FasterWhisperSTT()
                whisper_status = stt_checker.check_model()
            except Exception as e:
                logger.error(f"Error checking whisper model: {e}")
                whisper_status["initialized"] = False
                whisper_status["message"] = f"Error checking model: {e}"
        else:  # whisper http
            whisper_status["initialized"] = True
        results["details"]["whisper"] = whisper_status

        # Check embedding model
        embedding_status = check_embedding_model()
        results["details"]["embedding"] = embedding_status

        # Review the overall status
        if whisper_status["initialized"] and embedding_status["initialized"]:
            results["initialized"] = True

        return results
    except Exception as e:
        logger.error(f"Error checking resources: {e}")
        import traceback

        logger.error(traceback.format_exc())
        return {
            "status": "error",
            "message": str(e),
            "initialized": False,
        }


def initialize_resources(status: dict):
    """
    Initialize required resources and stream progress to stdout.
    """
    # Temporarily disable offline mode to allow downloads
    original_hf_offline = os.environ.get("HF_HUB_OFFLINE")
    if "HF_HUB_OFFLINE" in os.environ:
        del os.environ["HF_HUB_OFFLINE"]
    try:
        _send_progress("running", 0, "Starting initialization...")

        resources_to_init = []
        if not status.get("details", {}).get("whisper", {}).get("initialized"):
            resources_to_init.append("whisper")
        if (
            not status.get("details", {})
            .get("embedding", {})
            .get("initialized")
        ):
            resources_to_init.append("embedding")

        # Check if embedding model needs initialization
        embedding_check = check_embedding_model()
        if not embedding_check.get("initialized"):
            resources_to_init.append("embedding")
        if not resources_to_init:
            _send_progress(
                "complete", 100, "All resources already initialized"
            )
            logger.info("Initialization: Resources already present.")
            return True

        completed_resources = 0
        total_resources = len(resources_to_init)
        progress_per_resource = (
            80 / total_resources if total_resources > 0 else 80
        )

        # --- Initialize Whisper models if needed ---
        if "whisper" in resources_to_init:
            current_progress = int(completed_resources * progress_per_resource)
            _send_progress(
                "running", current_progress, "Setting up Whisper models..."
            )
            logger.info("Initialization: Setting up Whisper models...")
            # Instantiating the class will trigger the download
            stt = FasterWhisperSTT()
            whisper_result = stt.setup_model()
            if not whisper_result["success"]:
                message = f"Whisper setup failed: {whisper_result['message']}"
                _send_progress("error", current_progress, message)
                logger.error(message)
                return False
            stt.load_model()
            completed_resources += 1
            _send_progress(
                "running",
                int(completed_resources * progress_per_resource),
                "Whisper setup complete.",
            )

        # --- Initialize Embedding model if needed ---
        if "embedding" in resources_to_init:
            current_progress = int(completed_resources * progress_per_resource)
            _send_progress(
                "running",
                current_progress,
                "Setting up embedding model...",
            )
            logger.info("Initialization: Setting up embedding model...")
            embedding_result = setup_embedding_model()  # Blocking call
            if not embedding_result["success"]:
                message = (
                    "Embedding model setup failed:"
                    f" {embedding_result['message']}"
                )
                _send_progress("error", current_progress, message)
                logger.error(message)
                return False
            completed_resources += 1
            _send_progress(
                "running",
                int(completed_resources * progress_per_resource),
                "Embedding model setup complete.",
            )

        # --- Final success message ---
        _send_progress("complete", 80, "Initialization completed successfully")
        logger.info("Initialization: Completed successfully.")
        return True

    except Exception as e:
        logger.error(f"Error during initialization: {e}")
        import traceback

        logger.error(traceback.format_exc())
        _send_progress("error", 0, f"Initialization error: {str(e)}")
        return False

    finally:
        # Restore the original offline mode setting
        if original_hf_offline is not None:
            os.environ["HF_HUB_OFFLINE"] = original_hf_offline
        else:
            os.environ.pop("HF_HUB_OFFLINE", None)


def check_download_capability():
    """Check if Hugging Face Hub is reachable for resource downloads."""
    try:
        # Use a lightweight HEAD request to check connectivity without downloading content
        response = requests.head("https://huggingface.co", timeout=10)
        response.raise_for_status()  # Raises HTTPError for 4xx/5xx status
        logger.info("Hugging Face Hub is reachable.")
        return {
            "can_download": True,
            "message": "Hugging Face Hub is reachable.",
        }
    except requests.RequestException as e:
        logger.warning(f"Could not reach Hugging Face Hub: {e}")
        return {
            "can_download": False,
            "message": f"Could not reach Hugging Face Hub: {str(e)}",
        }


def _iter_docs_sites(nexus_paths):
    """Collect doc sites across all Nexus roots, in precedence order.

    First-wins on (publisher, application): the highest-precedence root
    containing the app owns its docs even when its site/ is missing — same
    no-silent-fallback semantics as skill discovery.

    Root shapes: app repos (``<root>/payload/nexus.json``, site under
    ``payload/``), installed bundles (``<root>/nexus.json``, site at the
    top), and the legacy vendor-layout primary root
    (``<root>/<vendor>/<app>/site``).
    """
    sites = []
    seen = set()

    def _consider(publisher, application, bundle_dir):
        key = (publisher, application)
        if key in seen:
            return
        seen.add(key)
        if (bundle_dir / "site" / "index.html").is_file():
            sites.append({"publisher": publisher, "application": application})

    for base in nexus_paths:
        if not base.is_dir():
            continue
        app = resolve_app_payload(base)
        if app:
            vendor, name, bundle_dir = app
            _consider(vendor, name, bundle_dir)
            continue
        try:
            vendor_entries = sorted(base.iterdir())
        except OSError:
            continue
        for vendor_dir in vendor_entries:
            if not vendor_dir.is_dir() or vendor_dir.name.startswith(("_", ".")):
                continue
            for app_dir in sorted(vendor_dir.iterdir()):
                if not app_dir.is_dir() or app_dir.name.startswith(("_", ".")):
                    continue
                _consider(vendor_dir.name, app_dir.name, app_dir)
    sites.sort(key=lambda s: (s["publisher"], s["application"]))
    return sites


def _resolve_docs_site(nexus_paths, publisher: str, application: str):
    """Site dir for (publisher, application) per first-wins ownership.

    Returns None when no root contains the app, or when the owning root
    has no generated site/ (no fallback to lower-precedence copies).
    """
    if ".." in publisher or ".." in application:
        return None
    for base in nexus_paths:
        app = resolve_app_payload(base)
        if app:
            vendor, name, bundle_dir = app
            if (vendor, name) == (publisher, application):
                site_dir = bundle_dir / "site"
                return site_dir if site_dir.is_dir() else None
            continue
        app_dir = base / publisher / application
        if app_dir.is_dir():
            site_dir = app_dir / "site"
            return site_dir if site_dir.is_dir() else None
    return None


def create_app():
    llm = create_llm_backend(config.get("llm", {}))
    app.llm = llm

    # Request-level source-network guard (framework-wide policy)
    register_network_guard(app)

    # Initialize background event queue
    app.background_queue = []

    # # --- DEBUG: ChromaDB Dependency Check ---
    # import sys
    # import traceback
    # logger.info("Starting ChromaDB dependency debug check...")
    # logger.info(f"Platform: {sys.platform}, Frozen: {getattr(sys, 'frozen', False)}")
    # if getattr(sys, 'frozen', False):
    #     logger.info(f"MEIPASS path: {sys._MEIPASS}")
    #
    # chroma_deps = [
    #     ('chromadb', 'import chromadb'),
    #     ('chromadb-hnswlib', 'import hnswlib'),
    #     ('onnxruntime', 'import onnxruntime'),
    #     ('onnxruntime.capi', 'from onnxruntime import capi as onnx_capi'),  # Check binary extension
    # ]
    #
    # for dep, import_stmt in chroma_deps:
    #     try:
    #         exec(import_stmt)
    #         logger.info(f"SUCCESS: Imported {dep}")
    #         # Check for a key file in MEIPASS (e.g., hnswlib binary)
    #         if dep == 'hnswlib' and getattr(sys, 'frozen', False):
    #             hnswlib_path = os.path.join(sys._MEIPASS, 'hnswlib', 'hnswlib.pyd')  # Adjust for Windows .pyd
    #             if os.path.exists(hnswlib_path):
    #                 logger.info(f"SUCCESS: Found hnswlib binary at {hnswlib_path}")
    #             else:
    #                 logger.info(f"WARNING: hnswlib binary not found at {hnswlib_path}")
    #     except Exception as e:
    #         logger.info(f"FAILURE: {dep} - {str(e)}\n{traceback.format_exc()}")
    # logger.info("ChromaDB dependency debug check complete.")
    # # --- END DEBUG ---

    # Get audio buffer size from config
    AUDIO_BUFFER_SIZE_MB = config.get("audio.buffer_size_mb", 10)

    # Check STT dependencies
    try:
        DependencyChecker.print_stt_dependency_report()

        # Log more detailed information about hardware acceleration
        cuda_available, cuda_version, missing_libs, cuda_details = (
            DependencyChecker.check_cuda_availability()
        )
        if cuda_available:
            logger.info(
                f"CUDA {cuda_version} is available for hardware acceleration"
            )
            if cuda_details.get("device_name"):
                logger.info(f"Using GPU: {cuda_details['device_name']}")
        elif cuda_details["has_nvidia_hardware"]:
            logger.warning("NVIDIA GPU detected but CUDA is not available")
            logger.warning("Speech recognition will use CPU mode (slower)")
            if sys.platform == "win32":
                logger.warning(
                    "On Windows, you may need to install NVIDIA CUDA drivers"
                    " manually"
                )
                logger.warning(
                    "Visit https://www.nvidia.com/Download/index.aspx to"
                    " download drivers"
                )
    except ImportError:
        logger.info(
            "Dependency checker not available, skipping dependency check"
        )

    # Choose STT backend based on configuration. This is safe now because
    # the main script block ensures models are downloaded before this runs.
    # TODO Remove the STT configuration and setup from the server code
    stt_selected_module = config.get("stt.selected_module", "faster_whisper")
    if stt_selected_module == "faster_whisper":
        stt = FasterWhisperSTT()
        logger.info("Using FasterWhisper STT backend")
    else:
        stt = WhisperSTT()
        logger.info("Using HTTP Whisper STT backend")

    # Initialize TTS with auto-setup
    try:
        logger.info("Initializing TTS system...")
        tts_config = config.get("tts", {})
        tts = create_tts_backend(tts_config)
        logger.info(
            "TTS system initialized successfully using"
            f" {tts.__class__.__name__}"
        )
    except Exception as e:
        logger.error(f"Failed to initialize TTS system: {e}")
        import traceback

        logger.error(traceback.format_exc())
        raise

    # --- Initialize Wake Word Backend ---
    try:
        logger.info("Initializing Wake Word backend...")
        app.wakeword = create_wakeword_backend(config)
        app.wakeword.load_model()
        logger.info(f"Wake Word backend initialized. Models: {app.wakeword.get_loaded_models()}")
    except Exception as e:
        logger.error(f"Failed to initialize Wake Word backend: {e}")
        app.wakeword = None

    # Use the appropriate user data directory
    user_data_dir = config.get("data.directory")
    static_dir = os.path.join(user_data_dir, "pybridge", "static")
    os.makedirs(static_dir, exist_ok=True)
    app.static_folder = static_dir
    cleanup_audio_directory(app.static_folder)

    # Register cleanup function to run on server shutdown
    def cleanup_on_shutdown():
        try:
            audio_dir = os.path.join(app.static_folder, "audio")
            shutil.rmtree(audio_dir)
            os.makedirs(audio_dir)
            logger.info("Audio buffer cleaned up on shutdown")
        except Exception as e:
            logger.error(f"Error cleaning audio buffer on shutdown: {e}")

    atexit.register(cleanup_on_shutdown)

    # --- Initialize Core Managers ---

    # 1. Initialize System Storage (Required for Auth and Memory)
    from ainara.framework.storage import create_system_storage

    try:
        system_storage = create_system_storage()
        app.storage = system_storage
        logger.info(
            f"System storage initialized: {system_storage.__class__.__name__}"
        )
    except Exception as e:
        logger.critical(f"Failed to initialize system storage: {e}")
        # We cannot proceed without storage for Auth
        sys.exit(1)

    # 2. Initialize ChatMemory if enabled (Injecting system storage)
    chat_memory = None
    if config.get("memory.enabled", True):

        def chat_index_progress(done: int, total: int):
            # Vector index rebuild happens inline at boot so the UI
            # reports it and readiness gates on a complete mirror.
            pct = 20 + int((done / total) * 30) if total else 50
            _send_progress(
                "running",
                pct,
                f"Rebuilding conversation index... ({done}/{total})",
            )

        chat_memory = ChatMemory(
            storage_backend=system_storage,
            vector_rebuild_callback=chat_index_progress,
        )
        logger.info("Chat memory initialized")
    else:
        logger.info("Chat memory disabled by configuration")

    # 3. Nexus subscription licensing (fail-closed adapter over the closed
    # core; see framework/nexus_licensing.py)
    subscription_manager = SubscriptionManager(system_storage)

    # Initialize GREENMemories
    green_memories = None
    user_profile_summary = None
    if chat_memory:
        # GREENMemories are completely dependant of ChatMemory so is ok to enable
        # them only if chat_memory is present, with a direct reference

        def memory_index_progress(done: int, total: int):
            pct = 50 + int((done / total) * 15) if total else 65
            _send_progress(
                "running",
                pct,
                f"Rebuilding memory index... ({done}/{total})",
            )

        green_memories = GREENMemories(
            llm=app.llm,
            chat_memory=chat_memory,
            sync_progress_callback=memory_index_progress,
        )
        logger.info("User Memories Manager initialized")
        # Perform initial consolidation at startup
        logger.info("Processing new messages for user profile...")

        def memory_progress_callback(progress, report):
            def progress_msg(base: str, p1: str, p2: str, prefix: str = "") -> str:
                if p1 == 1 and p2 == 1:
                    return base.rstrip()
                return base + f" ({prefix}{p1}/{p2})"

            # Scale progress from 0-100 to 70-90.
            scaled_progress = 70 + int(progress * 0.20)
            # Phase-aware labels: the two-phase consolidation reports chunks (Phase A,
            # holistic extraction) and candidates (Phase B, per-candidate
            # assimilation) as separate honest units of work. The supersession
            # sweep (prefix + suffix of the run) reports its own events — its
            # judgment calls are LLM work and the bar must not appear hung.
            # Sweep labels carry candidate-level progress (judged/pool, both
            # framework-computed, pool persisted on the event queue): the
            # count advances across boots, so a long multi-boot drain reads
            # as forward motion instead of a stuck retry. "Resumed" marks
            # an event that already had persisted progress; when the pool
            # is not yet known (first label of a legacy event) the label
            # stays count-free until the traversal reports it.
            if report.get("phase") == "sweep":
                judged = report.get("judged") or 0
                pool = report.get("pool")
                if pool:
                    # The bar crawls with the drain across the same
                    # 70-90 window; the pool is a live count, never a
                    # promise of remaining work.
                    scaled_progress = 70 + int(
                        min(1.0, judged / pool) * 20
                    )
                    verb = (
                        "Resuming memory declutter"
                        if report.get("resumed")
                        else "Decluttering memories"
                    )
                    message = f"{verb}... ({judged}/{pool})"
                elif judged > 0:
                    message = "Resuming memory declutter..."
                else:
                    message = progress_msg(
                        "Decluttering memories...",
                        report['event'],
                        report['events']
                    )
            elif report.get("phase") == "assimilation":
                message = progress_msg(
                    "Consolidating memories...",
                    report["candidate"],
                    report["candidates"]
                )
            else:
                message = progress_msg(
                    "Analyzing last chat...",
                    report["chunk"],
                    report["chunks"],
                    "chunk"
                )
            _send_progress("running", scaled_progress, message)

        green_memories.process_new_messages_for_update(
            progress_callback=memory_progress_callback, max_progress=90
        )
        logger.info("Message processing complete.")

        # Generate the narrative user profile summary
        user_profile_summary = green_memories.generate_user_profile_summary()
        if user_profile_summary:
            logger.info("User profile summary generated successfully.")

    # Create chat_manager as app attribute so it's accessible to all routes
    app.chat_manager = ChatManager(
        llm=app.llm,
        tts=tts,
        flask_app=app,
        orakle_servers=config.get("orakle.servers", ["http://127.0.0.1:8100"]),
        chat_memory=chat_memory,
        green_memories=green_memories,
        user_profile_summary=user_profile_summary,
        storage_backend=system_storage
    )

    # Initialize Notification Manager
    # It uses the system storage for persistence
    # Don't activate notifications without memory, anyway
    if chat_memory and hasattr(chat_memory, "storage"):
        app.notification_manager = NotificationManager(app.llm, system_storage)
        # Real-time wake (push end-to-end): wired here because ChatManager
        # is constructed above, before this manager exists — its own
        # init-time attempt finds nothing in that order.
        app.notification_manager.on_events_stored = (
            app.chat_manager._update_notifications_in_background
        )
    else:
        logger.info("Notifications disabled (Chat Memory not available)")

    # Initialize and start the backup manager
    app.backup_manager = BackupManager(config)
    app.backup_manager.start()
    # Ensure the backup thread is stopped cleanly on exit
    atexit.register(app.backup_manager.stop)

    # --- Health Monitor ---
    app.health_monitor = HealthMonitor(shutdown_callback=shutdown_server)
    atexit.register(app.health_monitor.stop)

    # ------------------------------------------------------------------
    # Unified audio socket (voice-pipeline.md A2)
    # ------------------------------------------------------------------

    # Duration cap for dictation turns transported over the socket:
    # resource guard, mirrors the client-side and legacy-path caps.
    # Phrase endpointing constants (voice-pipeline.md, Phase B):
    # Silero threshold 0.4, silence window 500-700ms (user-tunable),
    # minimum speech 250ms so breath noises never close a phrase, 40ms
    # trailing pad, and a 30s phrase ceiling so constant noise can never
    # grow an unbounded transcription.
    AUDIO_TURN_MAX_SECONDS = config.get("stt.streaming.max_turn_seconds", 600)
    VAD_SPEECH_THRESHOLD = 0.4
    VAD_MIN_SILENCE_MS = config.get("stt.streaming.min_silence_ms", 600)
    VAD_MIN_SPEECH_MS = 250
    VAD_SPEECH_PAD_MS = 40
    VAD_MAX_PHRASE_S = 30
    # Phase C correction pass (voice-pipeline.md): enabled by
    # default — field evidence is strong and the fail-open path is safe
    # (raw text is already on screen when the LLM fails). Timeout is
    # bounded via the provider's request_timeout override.
    STT_CORRECTION_ENABLED = config.get("stt.correction.enabled", True)
    STT_CORRECTION_MODEL = config.get("stt.correction.model", None)
    STT_CORRECTION_TIMEOUT_S = config.get("stt.correction.timeout_s", 25)
    STT_CORRECTION_HOTWORDS = config.get(
        "stt.modules.faster_whisper.hotwords", [])

    def _make_ww_probe():
        """[WakeWordProbe] opt-in diagnostics for the unified audio socket
        (same tooling as the legacy /wakeword socket, AINARA_WW_PROBE=1):
        keeps a rolling capture of the audio the wakeword branch actually
        receives and logs its level, to discriminate "the model is deaf"
        from "the frames arrive attenuated". OFF by default — it buffers
        raw user voice in memory and dumps it to /tmp."""
        enabled = os.environ.get("AINARA_WW_PROBE") == "1"
        buf = bytearray()
        buf_max = 16000 * 2 * 60      # 60s of 16-bit mono @16k
        rms_state = [time.time(), 0.0, 0]

        def note(pcm_int16: "np.ndarray"):
            if not enabled:
                return
            raw = pcm_int16.tobytes()
            buf.extend(raw)
            del buf[:-buf_max]
            samples = pcm_int16.astype(np.float64)
            rms = float(np.sqrt(np.mean(samples * samples))) if samples.size else 0.0
            st = rms_state
            st[1] += rms
            st[2] += 1
            now = time.time()
            if now - st[0] >= 2.0:
                logger.info(f"[WakeWordProbe] received {st[2]} chunks in "
                            f"{now - st[0]:.1f}s, avg RMS={st[1] / max(st[2], 1):.0f}")
                st[0], st[1], st[2] = now, 0.0, 0

        def dump():
            if not enabled or len(buf) < 16000:
                return
            path = f"/tmp/ww_dump_{int(time.time())}.wav"
            with wave.open(path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(bytes(buf))
            logger.info(f"[WakeWordProbe] dumped {len(buf) / 32000:.1f}s of "
                        f"received audio to {path}")

        return note, dump

    @sock.route('/audio')
    def audio_socket(ws):
        """Unified audio socket (voice-pipeline.md A2).

        ONE socket for the whole voice pipeline; the legacy /wakeword
        route stays frozen for compat until the new path is verified.

        Text frames  = JSON control:
          {"type": "hello", "sample_rate": <capture rate>}
              first frame; arms server-side soxr resampling to 16k
          {"type": "mode", "value": "wakeword"|"dictation"|"off"}
          {"type": "turn_start"} / {"type": "turn_end"}
              dictation turn lifecycle (PTT press/release)
        Binary frames = float32 mono PCM at the declared capture rate.

        Server → client frames (JSON):
          {"type": "wakeword", "detected": true, "model", "score"}
          {"type": "phrase", "text", "confidence"}
          {"type": "transcription", "text", "confidence", "language", "turn"}
          {"type": "corrected", "text", "turn"}
          {"type": "error", "message"}

        Wake word frames stream continuously; dictation frames are only
        meaningful between turn_start/turn_end. Phase B (§5.2): Silero
        endpointing closes phrases WHILE the user talks — each closed
        phrase is transcribed greedily (beam_size=1) immediately and sent
        back as a {"type": "phrase"} frame; the turn summary (weakest-link
        confidence) still arrives as {"type": "transcription"} on turn_end
        so the client's review modes keep their turn-level meaning.
        Phase C (§5.4): a LLM correction pass runs async after turn_end;
        when it succeeds and passes the mechanical divergence guard, its
        result arrives as a {"type": "corrected"} frame keyed by turn id
        (fail-open: the client swaps it into the draft only if the raw
        turn text is still there verbatim; raw text already on screen is
        never blocked by the pass).
        """
        logger.info("Unified audio socket connected")

        state = {
            "capture_rate": None,
            "resampler": None,
            "mode": "off",
            "turn_started": 0.0,
            "cooldown_until": 0.0,
            # Phase C: monotonic turn id — the client matches the
            # corrected frame to the turn it may still be editing
            "turn_id": 0,
            # Cached correction LLM (Phase C): building LiteLLM costs
            # seconds (provider resolve + context-window init) — built
            # once on the first correction, reused for the connection
            # lifetime (config changes apply on service restart).
            "correction_llm": None,
            # Phrase streaming (dictation branch, Phase B)
            "vad": None,
            "segmenter": None,
            "phrases": [],  # (text, confidence) turn summary
        }
        ww_probe_note, ww_probe_dump = _make_ww_probe()

        def get_resampler():
            if state["resampler"] is None:
                import soxr

                rate = state["capture_rate"] or 48000
                state["resampler"] = (
                    None if rate == 16000
                    else soxr.ResampleStream(rate, 16000, 1, dtype="float32")
                )
            return state["resampler"]

        def to_16k(pcm: "np.ndarray") -> "np.ndarray":
            resampler = get_resampler()
            if resampler is None:
                return pcm
            return resampler.resample_chunk(pcm)

        def shared_vad():
            """Process-wide Silero sessions (the expensive, stateless
            part); per-connection streams clone them via from_shared().
            onnxruntime sessions support concurrent run() calls, so
            simultaneous connections sharing them is safe."""
            if not hasattr(app, "silero_vad_base"):
                app.silero_vad_base = SileroStreamVAD()
                logger.info("Silero streaming VAD loaded (Phase B endpointing)")
            return app.silero_vad_base

        def process_wakeword(pcm_16k: "np.ndarray"):
            """Feed the wake word detector and send a detection frame on
            trigger (threshold + cooldown + model reset, Phase D items
            4-5 semantics carried over from the legacy socket)."""
            if not (hasattr(app, 'wakeword') and app.wakeword):
                return
            pcm_int16 = np.clip(pcm_16k, -1.0, 1.0)
            pcm_int16 = (pcm_int16 * 32767).astype(np.int16)
            ww_probe_note(pcm_int16)
            try:
                scores = app.wakeword.process_chunk(pcm_int16.tobytes())
            except Exception as e:
                logger.error(f"Wake word processing error: {e}")
                return

            if time.time() < state["cooldown_until"]:
                return

            threshold = config.get("wakeword.threshold", 0.5)
            for model_name, score in scores.items():
                if score > threshold:
                    logger.info(
                        f"Wake word detected: {model_name} (score: {score:.4f})"
                    )
                    # Comment says 2s, code sets 4s — the code is right
                    # (proposal §3.4); keep 4s until Phase D retunes it
                    state["cooldown_until"] = time.time() + 4.0

                    # Phase D item 4: clear the model's rolling feature
                    # buffers after a firing so state never drags over
                    try:
                        app.wakeword.model.reset()
                    except Exception:
                        pass

                    ww_probe_dump()
                    try:
                        ws.send(json.dumps({
                            "type": "wakeword",
                            "detected": True,
                            "model": model_name,
                            "score": float(score),
                        }))
                    except Exception:
                        pass
                    break

        def correct_turn(raw_text: str, turn_id: int, sock: "ws") -> None:
            """Phase C (§5.4): async LLM correction pass over the turn's
            raw text. Runs in a daemon thread — phrases already landed
            raw and instantly; the corrected turn swaps in whenever it
            is ready (the client replaces the raw substring it still
            holds, keyed by turn id). Fail-open: any error, timeout,
            guard rejection or disabled config means the frame never
            ships and nothing happens — silence (raw) beats a blocked
            input.

            The correction is a standalone completion with its OWN
            system prompt (correction.py contract): it must NOT go
            through ChatManager, which would wrap it in the assistant's
            persona and answer the user. The resident chat provider is
            resolved through LiteLLM; `stt.correction.model` swaps the
            model, and request_timeout bounds the wait. Previous-turn
            context (§5.4 optional) is not wired yet — the eval shows
            the pass works without it; adding it means reading chat
            history here.
            """
            logger.info(
                f"Correction turn {turn_id}: pass started "
                f"(enabled={STT_CORRECTION_ENABLED})")
            if not STT_CORRECTION_ENABLED or not raw_text.strip():
                return
            try:
                from ainara.framework.llm.litellm import LiteLLM

                if state["correction_llm"] is None:
                    provider_cfg = dict(LiteLLM().provider)
                    provider_cfg["request_timeout"] = STT_CORRECTION_TIMEOUT_S
                    if STT_CORRECTION_MODEL:
                        provider_cfg["model"] = STT_CORRECTION_MODEL
                    state["correction_llm"] = LiteLLM(
                        provider_config=provider_cfg)
                llm = state["correction_llm"]
                t0 = time.time()
                out = llm.chat(
                    build_correction_messages(
                        raw_text, hotwords=STT_CORRECTION_HOTWORDS),
                    temperature=0.0,
                )
                corrected = (out or "").strip() if isinstance(out, str) \
                    else ""
                latency = time.time() - t0
                if not corrected:
                    logger.info(
                        f"Correction turn {turn_id}: empty output, "
                        "raw kept")
                    return
                if correction_diverges(raw_text, corrected):
                    logger.info(
                        f"Correction turn {turn_id}: mechanical guard "
                        "rejected implausible divergence, raw kept")
                    return
                if corrected == raw_text.strip():
                    logger.info(
                        f"Correction turn {turn_id}: nothing to fix")
                    return
                logger.info(
                    f"Correction turn {turn_id}: {latency:.2f}s "
                    f"raw={raw_text[:50]!r} "
                    f"corrected={corrected[:50]!r}")
                sock.send(json.dumps({
                    "type": "corrected", "text": corrected,
                    "turn": turn_id,
                }))
            except Exception as e:  # noqa: BLE001 — fail-open by design
                logger.info(
                    f"Correction turn {turn_id} failed (raw kept): {e}")

        def finish_turn():
            """Close the dictation turn: flush the phrase in progress,
            then send the turn summary (concatenated text, weakest-link
            confidence) so the client's review modes keep their
            turn-level meaning."""
            if state["segmenter"]:
                state["segmenter"].close()
            state["turn_started"] = 0.0
            phrases, state["phrases"] = state["phrases"], []
            text = " ".join(t for t, _ in phrases)
            confidence = min(c for _, c in phrases) if phrases else 0.0
            try:
                ws.send(json.dumps({
                    "type": "transcription", "text": text,
                    "confidence": confidence, "language": None,
                    "turn": state["turn_id"],
                }))
            except Exception:
                pass
            # Phase C: the correction pass races the user's review —
            # phrases are already in the input, the corrected turn
            # arrives as its own frame whenever ready (fail-open). The
            # socket reference is captured because the handler closes
            # over `ws`, which stays valid for this connection's life.
            if text:
                threading.Thread(
                    target=correct_turn,
                    args=(text, state["turn_id"], ws),
                    daemon=True,
                ).start()

        def transcribe_phrase(pcm: "np.ndarray") -> None:
            """Greedy per-phrase transcription (§5.2: beam_size=1 on CPU
            is cheap enough to keep up conversationally). Runs
            synchronously in the receive loop: frames arriving during a
            decode are buffered by the socket and processed right after,
            order preserved.

            The temperature fallback chain is capped at two levels:
            on low-confidence audio the full ladder multiplies decode
            up to 3x (measured 2.64s -> 8.11s for one 2.4s phrase) and
            the confidence gates drop the result anyway — pure waste on
            the latency-sensitive path."""
            duration = pcm.size / 16000.0
            try:
                t0 = time.time()
                result = stt.transcribe_pcm(
                    pcm, beam_size=1, temperature=[0.0, 0.2]
                )
                text = (result.get("text") or "").strip()
                confidence = float(result.get("confidence") or 0.0)
                logger.info(
                    f"Audio socket phrase: {duration:.1f}s -> "
                    f"{time.time() - t0:.2f}s conf={confidence:.2f} "
                    f"text={text[:60]!r}"
                )
            except Exception as e:
                logger.error(f"Audio socket phrase transcription failed: {e}")
                return
            if not text:
                return
            state["phrases"].append((text, confidence))
            try:
                ws.send(json.dumps({
                    "type": "phrase",
                    "text": text, "confidence": confidence,
                }))
            except Exception:
                pass

        def arm_segmenter():
            """Fresh VAD state + phrase machine per turn: stale speech
            dynamics from a previous turn must never bleed into
            endpointing here."""
            if state["vad"] is None:
                state["vad"] = SileroStreamVAD.from_shared(shared_vad())
            state["vad"].reset()
            state["segmenter"] = PhraseSegmenter(
                state["vad"], transcribe_phrase,
                threshold=VAD_SPEECH_THRESHOLD,
                min_silence_ms=VAD_MIN_SILENCE_MS,
                min_speech_ms=VAD_MIN_SPEECH_MS,
                speech_pad_ms=VAD_SPEECH_PAD_MS,
                max_phrase_s=VAD_MAX_PHRASE_S,
            )

        def handle_control(frame: str):
            try:
                msg = json.loads(frame)
            except (ValueError, TypeError):
                logger.warning(f"Audio socket: bad control frame: {frame!r}")
                return
            mtype = msg.get("type")
            if mtype == "hello":
                state["capture_rate"] = int(msg.get("sample_rate") or 48000)
                state["resampler"] = None
                logger.info(
                    f"Audio socket: capture rate {state['capture_rate']}Hz"
                )
            elif mtype == "mode":
                value = msg.get("value")
                if value in ("wakeword", "dictation", "off"):
                    state["mode"] = value
                    logger.info(f"Audio socket: mode -> {value}")
                else:
                    logger.warning(
                        f"Audio socket: unknown mode {value!r} ignored"
                    )
            elif mtype == "turn_start":
                if not isinstance(stt, FasterWhisperSTT):
                    # Streaming is faster_whisper-only initially (§9.4):
                    # the remote module keeps the legacy batch path; the
                    # client degrades to its frozen MediaRecorder fallback
                    try:
                        ws.send(json.dumps({
                            "type": "error",
                            "message": (
                                "stt.selected_module is not faster_whisper: "
                                "the streaming transport only supports it "
                                "for now"
                            ),
                        }))
                    except Exception:
                        pass
                    return
                state["turn_started"] = time.time()
                state["phrases"] = []
                state["turn_id"] += 1
                arm_segmenter()
                logger.info("Audio socket dictation turn started")
            elif mtype == "turn_end":
                finish_turn()
            else:
                logger.warning(
                    f"Audio socket: unknown control type {mtype!r} ignored"
                )

        def handle_binary(data: bytes):
            pcm = np.frombuffer(data, dtype=np.float32)
            if pcm.size == 0:
                return
            try:
                pcm_16k = to_16k(pcm)
            except Exception as e:
                logger.error(f"Audio socket resample error: {e}")
                return
            if state["mode"] == "wakeword":
                process_wakeword(pcm_16k)
            elif state["mode"] == "dictation":
                if not state["turn_started"]:
                    return  # frames outside a turn are discarded
                if (
                    time.time() - state["turn_started"]
                    > AUDIO_TURN_MAX_SECONDS
                ):
                    return  # duration cap: keep the connection, drop audio
                if pcm_16k.size:
                    if state["segmenter"] is None:
                        arm_segmenter()
                    state["segmenter"].feed_audio(pcm_16k)
            # mode 'off': discard (client should not be sending)

        try:
            while True:
                data = ws.receive()
                if data is None:
                    break
                if isinstance(data, (bytes, bytearray)):
                    handle_binary(bytes(data))
                else:
                    handle_control(data)
        except Exception as e:
            logger.warning(f"Audio socket Exception: {e}")
        finally:
            ww_probe_dump()
            logger.debug("Unified audio socket disconnected")

    # ------------------------------------------------------------------
    # Nexus apps & bundle subscriptions
    # ------------------------------------------------------------------

    def _iter_nexus_bundles():
        """Yield (vendor, app, payload_dir, manifest) for every discovered
        Nexus bundle; first occurrence wins on identity dedup. Legacy
        vendor-layout roots are skipped (not app-shaped)."""
        seen = set()
        for root in config.get_nexus_base_paths():
            resolved = resolve_app_payload(root)
            if not resolved:
                continue
            vendor, application, payload_dir = resolved
            key = f"{vendor}/{application}"
            if key in seen:
                continue
            seen.add(key)
            manifest = read_manifest(Path(payload_dir) / "nexus.json")
            if not manifest:
                continue
            yield vendor, application, Path(payload_dir), manifest

    def _find_nexus_bundle(vendor, application):
        vendor = (vendor or "").strip().lower()
        application = (application or "").strip().lower()
        for v, a, payload_dir, manifest in _iter_nexus_bundles():
            if v == vendor and a == application:
                return v, a, payload_dir, manifest
        return None

    @app.route("/nexus/apps", methods=["GET"])
    def nexus_apps():
        """Discovered Nexus bundles with protection and subscription state.
        Identity verification (manifest ed25519 signature vs creatorId) is
        surfaced but not yet enforced at this endpoint."""
        apps = []
        for vendor, application, payload_dir, manifest in _iter_nexus_bundles():
            protection = manifest.get("protection") or {}
            gated = protection.get("mode") == "nft-license"
            identity_ok, identity_reason = verify_manifest_identity(manifest)
            entry = {
                "vendor": vendor,
                "app": application,
                "version": manifest.get("version"),
                "description": manifest.get("description"),
                # Surface identity fields so installed-app cards can keep
                # the creator/NFT-collection explorer links visible
                "creatorId": manifest.get("creatorId"),
                "collection": (protection.get("collection") or "").strip() or None,
                "protection": protection.get("mode") or "open",
                "gated": gated,
                "identity_verified": identity_ok,
                "identity_reason": identity_reason,
                "source": "dev" if payload_dir.name == "payload" else "installed",
                "path": str(payload_dir),
            }
            if gated:
                try:
                    entry["message"] = subscription_manager.subscription_message(
                        vendor, application
                    )
                    entry["subscription"] = subscription_manager.get_status(
                        vendor, application
                    )
                except ValueError as e:
                    entry["message"] = None
                    entry["subscription"] = {
                        "subscribed": False,
                        "reason": "invalid_identity",
                        "detail": str(e),
                    }
            apps.append(entry)
        return jsonify(apps)

    @app.route("/nexus/subscription/portal", methods=["GET"])
    def nexus_subscription_portal():
        """Per-bundle wallet-signing portal (opened in the user's browser)."""
        from ainara.framework.template_manager import TemplateManager

        app_id = request.args.get("app", "")
        vendor, sep, application = app_id.partition("/")
        vendor = vendor.strip().lower()
        application = application.strip().lower()
        if not sep or not vendor or not application:
            return jsonify({"error": "Missing app parameter (expected vendor/app)"}), 400
        found = _find_nexus_bundle(vendor, application)
        if found:
            v, a, payload_dir, manifest = found
            protection = manifest.get("protection") or {}
            if protection.get("mode") != "nft-license":
                return jsonify({"error": f"Nexus app '{app_id}' is not license-gated"}), 400
            version = manifest.get("version") or ""
        else:
            # Not installed: subscribe pre-install using doc-provided
            # targets (passed by the UI from a verified resolve response)
            collection = request.args.get("collection", "").strip()
            creator = request.args.get("creator", "").strip()
            if not collection and not creator:
                return jsonify({"error": f"Nexus app '{app_id}' not found"}), 404
            v, a = vendor, application
            version = request.args.get("version", "")
        if not subscription_manager.available:
            return jsonify({"error": "Licensing backend unavailable (closed core not loaded). For source runs set AINARA_NEXUS_LICENSING_PATH to the closed licensing checkout; packaged builds ship the compiled nexuslicensing package."}), 503
        try:
            message = subscription_manager.subscription_message(v, a)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        bundle_label = request.args.get("label") or (
            f"{v}/{a}" + (f" v{version}" if version else "")
        )
        return TemplateManager().render(
            "framework.nexus_subscription.portal",
            {
                "auth_message": message,
                "bundle_label": bundle_label,
                "vendor": v,
                "app": a,
                # pre-install targets: echoed back by the portal so
                # /nexus/subscription/verify can issue without a local
                # manifest (fail-closed if neither is present)
                "collection": request.args.get("collection", "").strip(),
                "creator": request.args.get("creator", "").strip(),
            },
        )

    @app.route("/nexus/subscription/verify", methods=["POST"])
    def nexus_subscription_verify():
        """Portal callback: verify wallet signature + NFT targets and issue
        the per-bundle subscription token + receipt code."""
        if not subscription_manager.available:
            return (
                jsonify({"success": False, "message": "Licensing backend unavailable (closed core not loaded). For source runs set AINARA_NEXUS_LICENSING_PATH to the closed licensing checkout; packaged builds ship the compiled nexuslicensing package."}),
                503,
            )
        data = request.get_json(silent=True) or {}
        wallet = data.get("wallet")
        signature = data.get("signature")
        message = data.get("message")
        vendor = (data.get("vendor") or "").strip().lower()
        application = (data.get("app") or "").strip().lower()
        if not all([wallet, signature, message, vendor, application]):
            return (
                jsonify({"success": False, "message": "Missing parameters"}),
                400,
            )
        found = _find_nexus_bundle(vendor, application)
        if found:
            v, a, payload_dir, manifest = found
            protection = manifest.get("protection") or {}
            if protection.get("mode") != "nft-license":
                return (
                    jsonify({"success": False, "message": "App is not license-gated"}),
                    400,
                )
            creator_id = manifest.get("creatorId")
        else:
            # Pre-install subscription: targets from the verified doc,
            # passed explicitly by the UI
            creator_id = data.get("creator")
            collection = data.get("collection")
            if not (collection or creator_id):
                return jsonify({"success": False, "message": "Nexus app not found"}), 404
            protection = {"mode": "nft-license", "collection": collection or ""}
            v, a = vendor, application
        success, msg, info = subscription_manager.verify_subscription(
            v, a, protection, creator_id,
            wallet, signature, message,
        )
        result = {"success": success, "message": msg}
        if info:
            result["code"] = info.get("code")
            result["expires_at"] = info.get("expires_at")
            result["wallet"] = info.get("wallet")
        return jsonify(result), (200 if success else 403)

    @app.route("/nexus/subscription/<vendor>/<application>", methods=["DELETE"])
    def nexus_subscription_revoke(vendor, application):
        """Local unsubscribe: clears the bundle's stored license state."""
        if not subscription_manager.available:
            return (
                jsonify({"success": False, "message": "Licensing backend unavailable (closed core not loaded). For source runs set AINARA_NEXUS_LICENSING_PATH to the closed licensing checkout; packaged builds ship the compiled nexuslicensing package."}),
                503,
            )
        try:
            ok = subscription_manager.revoke(vendor, application)
        except ValueError as e:
            return jsonify({"success": False, "message": str(e)}), 400
        return jsonify({"success": ok})

    @app.route("/nexus/install/resolve", methods=["POST"])
    def nexus_install_resolve():
        """Fetch + verify the bundle doc for a name/source and return the
        UI summary (no download)."""
        source = (request.get_json(silent=True) or {}).get("source", "")
        try:
            summary = resolve_source(source)
        except InstallerError as e:
            return jsonify({"ok": False, "reason": e.reason, "message": str(e)}), 400
        installed = _find_nexus_bundle(summary["vendor"], summary["app"])
        summary["installed_version"] = (
            installed[3].get("version") if installed else None
        )
        if summary["gated"]:
            summary["subscription"] = subscription_manager.get_status(
                summary["vendor"], summary["app"]
            )
        return jsonify(summary)

    @app.route("/nexus/install", methods=["POST"])
    def nexus_install():
        """Install (or update) a Nexus app from its name-addressed doc:
        verify -> download -> verify artifact -> atomic swap."""
        source = (request.get_json(silent=True) or {}).get("source", "")
        data_dir = config.get("data.directory")
        if not data_dir:
            return (
                jsonify({"ok": False, "reason": "no_data_dir",
                         "message": "Data directory not configured"}),
                503,
            )
        apps_dir = Path(str(data_dir)).expanduser() / "nexus" / ".apps"

        def subscription_ok(vendor, app):
            return subscription_manager.get_status(vendor, app).get(
                "subscribed"
            ) is True

        try:
            result = install_source(source, apps_dir, subscription_ok)
        except InstallerError as e:
            status = 409 if e.reason == "subscription_required" else 400
            return jsonify({"ok": False, "reason": e.reason, "message": str(e)}), status
        return jsonify(result)

    @app.route("/nexus/app/<vendor>/<application>", methods=["DELETE"])
    def nexus_app_uninstall(vendor, application):
        """Remove an installed bundle. The subscription token is kept (a
        reinstall does not need to re-subscribe)."""
        data_dir = config.get("data.directory")
        if not data_dir:
            return (
                jsonify({"ok": False, "reason": "no_data_dir",
                         "message": "Data directory not configured"}),
                503,
            )
        apps_dir = Path(str(data_dir)).expanduser() / "nexus" / ".apps"
        try:
            return jsonify(uninstall_app(apps_dir, vendor, application))
        except InstallerError as e:
            return jsonify({"ok": False, "reason": e.reason, "message": str(e)}), 400

    @app.route("/nexus/app/<vendor>/<application>/changes", methods=["GET"])
    def nexus_app_changes(vendor, application):
        """Full changelog of an installed bundle: the CHANGES.md shipped
        at the bundle root, read straight from disk. Consumed by the
        Polaris wizard's 'Changelog' modal — no external URL involved."""
        found = _find_nexus_bundle(vendor, application)
        if not found:
            return jsonify({
                "success": False,
                "message": f"Nexus app '{vendor}/{application}' not found",
            }), 404
        v, a, payload_dir, manifest = found
        changes_path = payload_dir / "CHANGES.md"
        if not changes_path.is_file():
            return jsonify({
                "success": False,
                "message": "This bundle does not ship a CHANGES.md",
            }), 404
        try:
            content = changes_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            return jsonify({
                "success": False,
                "message": f"Failed to read changelog: {e}",
            }), 500
        return jsonify({
            "success": True,
            "vendor": v,
            "app": a,
            "version": manifest.get("version"),
            "content": content,
        })

    @app.route("/config/status", methods=["GET"])
    def get_config_status():
        """Return the validation status of the initial user configuration."""
        return jsonify(
            {
                "initial_config_valid": config.initial_config_valid,
                "errors": config.validation_errors,
            }
        )

    @app.route("/health", methods=["GET"])
    def health_check():
        """Comprehensive health check endpoint"""
        start_time = time.time()

        # Get memory configuration
        backup_enabled = config.get("backup.enabled", False)

        status = {
            "status": "ok",
            "version": __version__,
            "uptime_seconds": (
                (datetime.now(timezone.utc) - startup_time).total_seconds()
            ),
            "services": {
                "chat_manager": app.chat_manager is not None,
                "config_manager": config is not None,
                "logging": logging_manager is not None,
                "backup_manager": app.backup_manager is not None,
            },
            "dependencies": {
                "llm_available": app.llm is not None,
                "storage_available": hasattr(app, "storage"),
            },
        }

        # Add backup status details
        if backup_enabled and hasattr(app, "backup_manager"):
            bm = app.backup_manager
            status["backup"] = {
                "enabled": True,
                "status": bm.last_backup_status,
                "last_run": bm.last_backup_timestamp,
                "error": bm.last_backup_error,
            }
        else:
            status["backup"] = {"enabled": False, "status": "disabled"}

        # Check if all essential services are available
        all_services_ok = all(status["services"].values())
        all_dependencies_ok = all(status["dependencies"].values())

        if not all_services_ok or not all_dependencies_ok:
            status["status"] = "degraded"
            status["message"] = "Some services or dependencies are unavailable"
        # Also mark as degraded if the last backup failed
        elif (
            status["backup"]["enabled"]
            and status["backup"]["status"] != "success"
        ):
            status["status"] = "degraded"
            if status["backup"]["status"] == "failure":
                status["message"] = (
                    "The last backup attempt failed. Please check the logs."
                )
            else:
                status["message"] = (
                    "A backup has not been successfully completed yet."
                )

        # Add response time measurement
        status["response_time_ms"] = (time.time() - start_time) * 1000

        # Record health check status to conditionally start the monitor
        app.health_monitor.record_health_check(status=status["status"])

        return status

    @app.route("/config", methods=["GET"])
    def get_config():
        """Return the current configuration with sensitive information masked"""
        # Check if the request includes a parameter to show unmasked values
        show_sensitive = (
            request.args.get("show_sensitive", "false").lower() == "true"
        )

        if show_sensitive:
            # Return the full config without masking
            return jsonify(config.config)
        else:
            # Return the masked config for normal use
            safe_config = config.get_safe_config()
            return jsonify(safe_config)

    @app.route("/config", methods=["PUT"])
    def update_config():
        """Update the configuration"""
        try:
            data = request.get_json()
            if not data:
                return (
                    jsonify({"success": False, "error": "No data provided"}),
                    400,
                )

            # Mask round-trip guard (issue #34): a client that reads the
            # masked GET /config, changes an unrelated field and PUTs the
            # result back must not store mask strings over real secrets.
            # Values that are exactly the mask of the stored secret are
            # substituted with the secret itself before the merge.
            data = config.restore_masked_values(data)

            # Fetch and cache skill property schemas from Orakle
            skill_properties = _get_skill_config_properties()
            if skill_properties is None:
                return (
                    jsonify(
                        {
                            "success": False,
                            "error": (
                                "Cannot validate skill configuration: unable"
                                " to fetch property schemas from Orakle."
                            ),
                        }
                    ),
                    503,
                )

            # Validate the configuration structure
            validation_result = config.validate_config(data)
            if not validation_result["valid"]:
                return (
                    jsonify(
                        {
                            "success": False,
                            "error": "Invalid configuration",
                            "errors": validation_result["errors"],
                        }
                    ),
                    400,
                )

            # Apply changes to the in-memory copy and validate skill values
            original_config = copy.deepcopy(config.config)
            config.update_config(data, save=False)
            skill_errors = _validate_skill_config(
                config.config, skill_properties
            )
            if skill_errors:
                config.config = original_config
                return (
                    jsonify(
                        {
                            "success": False,
                            "error": "Invalid skill configuration",
                            "errors": skill_errors,
                        }
                    ),
                    400,
                )

            config.save()

            new_llm = create_llm_backend(config.get("llm", {}))
            app.llm = new_llm
            app.chat_manager.update_llm(new_llm)

            return jsonify({"success": True})
        except Exception as e:
            logger.error(f"Error updating configuration: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route("/static/audio/<filename>")
    def serve_audio(filename):
        """Serve audio files and maintain buffer size"""
        audio_dir = os.path.join(app.static_folder, "audio")

        # Check buffer size and" cleanup if needed
        cleanup_audio_buffer(audio_dir, AUDIO_BUFFER_SIZE_MB)

        return send_from_directory(audio_dir, filename, mimetype="audio/wav")

    @app.route("/docs/list", methods=["GET"])
    def docs_list():
        """Return list of available documentation sites across all Nexus roots."""
        return jsonify(_iter_docs_sites(config.get_nexus_base_paths()))

    @app.route("/docs/<publisher>/<application>/", defaults={"filename": "index.html"})
    @app.route("/docs/<publisher>/<application>/<path:filename>")
    def serve_docs(publisher, application, filename):
        """Serve static documentation files for a given publisher/application."""
        if ".." in publisher or ".." in application or ".." in filename:
            return jsonify({"error": "Invalid path"}), 400
        site_dir = _resolve_docs_site(
            config.get_nexus_base_paths(), publisher, application
        )
        if site_dir is None:
            return jsonify({"error": "Documentation site not found"}), 404
        return send_from_directory(str(site_dir), filename)

    @app.route("/framework/chat", methods=["POST"])
    def framework_chat():
        data = request.get_json()

        # Per-turn cancellation (slow-model proposal §2): the client
        # supplies the turn id so it can cancel by id while the
        # keep-alive stream runs; callers that don't care (curl,
        # unattended POSTs) get a server-side one that simply never
        # gets cancelled.
        turn_id = data.get("turn_id") or str(uuid.uuid4())

        def generate():
            app.chat_manager.begin_chat_turn(turn_id)
            inner = app.chat_manager.chat_completion(
                data["message"], stream="json", turn_id=turn_id
            )
            try:
                for event in inner:
                    yield event
            except GeneratorExit:
                # SSE client disconnect (the com-ring reader.cancel() on
                # Escape). This is already an implicit cancel — the turn
                # must not keep generating nobody is reading — so mark
                # the flag before propagating the interpreter unwind.
                app.chat_manager.cancel_chat_turn(turn_id)
                raise
            finally:
                # Deterministic close of the engine generator: delivers
                # GeneratorExit inside chat_completion at its current
                # yield point immediately, instead of waiting for GC
                # finalization (previously the only, accidental and
                # late, cancellation).
                inner.close()
                app.chat_manager.end_chat_turn(turn_id)

        return Response(generate(), mimetype="text/event-stream")

    @app.route("/framework/chat/cancel", methods=["POST"])
    def framework_chat_cancel():
        """Cancel an in-flight chat turn (slow-model proposal §2).

        Same contract as /agent/run/<run_id>/cancel (#35): the command
        is user-authoritative — stopping work is not a grant, so no
        one-shot token — and the registry is the validation (unknown or
        already-finished turn ids simply report nothing to stop). The
        explicit endpoint exists because TCP teardown timing is
        unreliable with keep-alive connections: main-process code must
        be able to cancel even when the stream is a connection nobody
        is reading.
        """
        data = request.get_json(silent=True) or {}
        turn_id = data.get("turn_id", "")
        if not turn_id:
            return jsonify({"error": "missing turn_id"}), 400
        cancelled = app.chat_manager.cancel_chat_turn(turn_id)
        return jsonify({"cancelled": cancelled})

    @app.route("/consent/<decision_id>", methods=["POST"])
    def consent_decision(decision_id):
        """Consent-card decision endpoint (issue #26 P2; the pilot client
        of #18's confirmation primitive).

        Consent authority is the mechanical button click: the body must
        carry the one-shot, TTL'd decision token issued with the card —
        no stale, replayed or conversational "yes" can satisfy this
        route. Approval resumes the deferred digestion out-of-band and
        streams the digest back as a system-initiated segment (NDJSON,
        same event shapes as /framework/chat). Denial and expiry are
        no-ops that only retire the card.
        """
        data = request.get_json(silent=True) or {}
        token = data.get("token", "")
        decision = data.get("decision", "")
        if decision not in ("approve", "always_allow", "deny", "dismiss"):
            return jsonify({"error": "invalid decision"}), 400

        middleware = app.chat_manager.orakle_middleware
        if decision in ("deny", "dismiss"):
            # A denial/dismissal is the user's act and fails closed by
            # construction: nothing runs whether the offer was live,
            # already consumed or unknown — the answer is always
            # "denied". (It is the approval path that distinguishes a
            # live offer from an unknown/expired token.) The consume
            # happens inside deny_offload_consent, so a live offer dies
            # with the act; when one was consumed the mechanical
            # decision record is written, and an explicit deny
            # additionally streams the conversational outcome segment
            # (#37): the free bounded feedback comment — the model
            # reacting to the outcome, never to the decision surface.
            # A quietly expired offer leaves no record and no segment
            # (the trail says walked-away, not decided); dismiss
            # (Escape / put-it-away) is recorded distinctly from deny
            # (rejected the analysis) so the history is honest about
            # what the user did.
            entry = middleware.deny_offload_consent(
                decision_id, token, decision
            )
            if entry is not None:
                # Mechanical decision record: persisted standalone (as
                # its own history/memory entry) so the trail survives
                # even a client that never reads the denial stream.
                app.chat_manager.record_consent_decision(
                    decision_id, decision
                )
            if entry is not None and decision == "deny":
                # Explicit deny gets the conversational outcome segment
                # (#37): a free, bounded feedback comment — the model
                # reacting to the outcome, never to the decision
                # surface. dismiss (Escape / put-it-away) stays a
                # silent no-op: the user did not answer, and the
                # fire-and-forget client fetch never reads a stream.
                def generate_denial():
                    yield from app.chat_manager.consent_denial_segment(
                        decision_id, decision, entry
                    )

                return Response(
                    generate_denial(), mimetype="text/event-stream"
                )
            return jsonify({"status": "denied"})

        def generate():
            yield from app.chat_manager.consent_resume(
                decision_id, token, decision
            )

        return Response(generate(), mimetype="text/event-stream")

    @app.route("/framework/browse", methods=["POST"])
    def framework_browse():
        """Mechanical navigation for the file browser surface
        docs/architecture/polaris-windowing-model.md.

        Browsing is a UI activity, not a conversation activity: clicks
        never send messages, so navigation runs out-of-band. The
        payload is composed by the framework browse composer
        (framework/filebrowse.py) — a STATIC endpoint dependency on
        purpose: skills are the user-configurable routing tier, and a
        wizard-disabled skill must never break a UI surface, so this
        never routes through the capability /run seam. Conversational
        opens ("open my Documents") go through the filescanner skill,
        which wraps the same composer.
        """
        data = request.get_json(silent=True) or {}
        path = data.get("path")
        if not path or not isinstance(path, str):
            return jsonify({"success": False, "error": "missing path"}), 400

        listing = browse_directory(Path(path))
        return jsonify(listing)

    @app.route("/agent/run/<run_id>/cancel", methods=["POST"])
    def agent_run_cancel(run_id):
        """Stop an in-flight agent run (issue #35).

        The cancel command is user-authoritative — unlike the consent
        decision it needs no one-shot token: stopping work is not a
        grant. The middleware's active-run registry is the validation
        (unknown or already-finished run ids simply report nothing to
        stop); a delivered request forwards the kill to Bureau. The
        run's poll picks up the cancellation report and the
        conversation ends the segment with the mechanical
        agent_cancelled status pill.
        """
        middleware = app.chat_manager.orakle_middleware
        cancelled = middleware.cancel_agent_run(run_id)
        return jsonify({"cancelled": cancelled})

    @app.route("/attachments/<blob_id>", methods=["GET"])
    def get_attachment(blob_id):
        """Render-blob hydration endpoint (issue #26 P2, §6.8).

        Polaris fetches a UI-skill payload stored above the render
        inline ceiling by id (live render and history replay). Local-
        first: ids are content hashes (sha256 hex) — not guessable, not
        enumerable — and the store lives in this process's data
        directory. Unknown or malformed ids return 404; the payload is
        the exact bytes the skill returned (full render fidelity).
        """
        middleware = app.chat_manager.orakle_middleware
        blob = middleware._render_blob_store().get(blob_id)
        if blob is None:
            return jsonify({"error": "not found"}), 404
        return jsonify(blob)

    @app.route("/framework/chat/search", methods=["GET"])
    def search_chat_history():
        """
        Search chat history with syntax support.
        Query params:
            q: Search query (supports "phrase", -exclude, ~semantic)
            limit: Max results (default 10)
            offset: Pagination offset (default 0)
        """
        query = request.args.get("q", "")
        limit = int(request.args.get("limit", 10))
        offset = int(request.args.get("offset", 0))

        if not query:
            return jsonify({"results": []})

        try:
            results = app.chat_manager.chat_memory.search_entries(
                query, limit=limit, offset=offset
            )
            return jsonify({"results": results})
        except Exception as e:
            logger.error(f"Error searching chat history: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route("/framework/deep_recall", methods=["POST"])
    def deep_recall_investigation():
        """Deliberative recall over the memory corpora (REST surface).

        PyBridge owns both corpora (GREEN memories + chat logs) and the
        DeepRecallEngine, so the engine's canonical invocation is this
        endpoint; the Orakle core skill `deep_recall` consumes it and
        Bureau agents reach it through that skill.

        Blocking by design: an investigation is a bounded multi-turn
        LLM loop (deep_recall.max_turns), same as the conversational
        path it replaces.

        Body:
            query (str, required): the recall topic.
            timeframe (str | [str], optional): user-stated period(s).
            history_tail ([{role, content}], optional): recent
                conversation for reference resolution; defaults to the
                current session's last messages.

        Returns the engine contract: {"success": true, "digest": ...,
        "turns": n} or {"success": false, "result": <why>} (fail to
        silence — the caller speaks the failure, never a canned text).
        """
        if not hasattr(app, "chat_manager"):
            return jsonify(
                {"success": False, "result": "ChatManager unavailable."}
            ), 503
        engine = getattr(app.chat_manager, "deep_recall_engine", None)
        if engine is None:
            return jsonify(
                {
                    "success": False,
                    "result": (
                        "Deep Recall is unavailable (memory system"
                        " disabled or not initialized)."
                    ),
                }
            ), 503

        payload = request.get_json(force=True, silent=True) or {}
        query = str(payload.get("query") or "").strip()
        if not query:
            return jsonify(
                {"success": False, "result": "A recall query is required."}
            ), 400
        timeframe = payload.get("timeframe")
        history_tail = payload.get("history_tail")
        if not history_tail:
            # Default: the current session's recent turns (user/
            # assistant only). The engine clips to its own window; 12
            # messages here give reference resolution headroom.
            history_tail = [
                {"role": m["role"], "content": m["content"]}
                for m in (app.chat_manager.chat_history or [])[-12:]
                if m.get("role") in ("user", "assistant")
                and m.get("content")
            ]

        try:
            result = engine.run(
                query, history_tail=history_tail, timeframe=timeframe
            )
        except Exception as e:
            logger.error(f"Deep Recall investigation failed: {e}")
            return jsonify(
                {
                    "success": False,
                    "result": "The recall investigation failed.",
                }
            ), 500
        if result is None:
            # All memory-tier providers exhausted: fail to silence.
            return jsonify(
                {
                    "success": False,
                    "result": (
                        "The recall investigation could not be completed."
                    ),
                }
            )
        return jsonify(result)

    @app.route("/framework/chat/history", methods=["GET"])
    def get_chat_history():
        """
        Retrieve and format chat history for a specific day.
        Accepts a 'date' query parameter in YYYY-MM-DD format.
        Defaults to the most recent day with history if no date is provided.
        """
        if (
            not hasattr(app, "chat_manager")
            or not app.chat_manager.chat_memory
        ):
            return (
                jsonify(
                    {"error": "Chat memory is not available or disabled."}
                ),
                503,
            )

        try:
            memory = app.chat_manager.chat_memory
            since_timestamp = request.args.get("since")

            if since_timestamp:
                # Fetch messages since the provided timestamp
                new_messages = memory.get_chat_history(
                    start_date=since_timestamp, limit=100
                )

                # Exclude the message with the exact start timestamp to avoid duplication
                filtered_messages = [
                    m
                    for m in new_messages
                    if m.get("timestamp") != since_timestamp
                ]

                if not filtered_messages:
                    # Return empty history and no new timestamp if nothing new
                    return jsonify({"history": "", "last_timestamp": None})

                # Format into a concise Markdown string
                history_md = memory.format_messages_to_markdown(
                    filtered_messages
                )
                # Get the timestamp of the very last message to send back to the client
                last_timestamp = filtered_messages[-1].get("timestamp")

                return jsonify(
                    {"history": history_md, "last_timestamp": last_timestamp}
                )

            date_str = request.args.get("date")
            if date_str:
                try:
                    target_date = date.fromisoformat(date_str)
                except ValueError:
                    return (
                        jsonify(
                            {"error": "Invalid date format. Use YYYY-MM-DD."}
                        ),
                        400,
                    )
            else:
                # Default to the date of the most recent message (UTC)
                last_message = memory.get_recent_entries(limit=1)
                if not last_message:
                    return jsonify(
                        {
                            "history": "# Chat History\n\nNo history found.",
                            "date": (
                                datetime.now(timezone.utc).strftime("%Y-%m-%d")
                            ),
                            "has_previous": False,
                            "has_next": False,
                        }
                    )
                # Timestamps are ISO strings in UTC
                target_date = datetime.fromisoformat(
                    last_message[0]["timestamp"]
                ).date()

            # Define the UTC day boundaries
            start_of_day = datetime.combine(
                target_date, datetime.min.time(), tzinfo=timezone.utc
            )
            end_of_day = datetime.combine(
                target_date, datetime.max.time(), tzinfo=timezone.utc
            )

            # Fetch messages for the target day
            messages_for_day = memory.get_chat_history(
                start_date=start_of_day.isoformat(),
                end_date=end_of_day.isoformat(),
                limit=5000,  # A generous limit for a single day
                sort="DESC",
            )
            # The backend returns newest first, so we reverse for chronological order
            messages_for_day.reverse()

            # Format into a concise Markdown string
            markdown_lines = [
                f"<h3>History for {target_date.strftime('%A, %B %d, %Y')}</h3>"
            ]
            if not messages_for_day:
                markdown_lines.append("\n_No messages for this day._")
            else:
                formatted_messages = memory.format_messages_to_markdown(
                    messages_for_day
                )
                markdown_lines.append(formatted_messages)
            history_md = "\n".join(markdown_lines)

            # Efficiently check for previous/next days with history
            # Check for any message before the start of the target day
            prev_day_check_end = start_of_day - timedelta(microseconds=1)
            has_previous = bool(
                memory.get_chat_history(
                    end_date=prev_day_check_end.isoformat(), limit=1
                )
            )

            # Check for any message after the end of the target day
            next_day_check_start = end_of_day + timedelta(microseconds=1)
            has_next = bool(
                memory.get_chat_history(
                    start_date=next_day_check_start.isoformat(), limit=1
                )
            )

            output = {
                "history": history_md,
                "date": target_date.strftime("%Y-%m-%d"),
                "has_previous": has_previous,
                "has_next": has_next,
            }
            if messages_for_day:
                output["last_timestamp"] = (
                    messages_for_day[-1].get("timestamp"),
                )
            return jsonify(output)
        except Exception as e:
            logger.error(f"Error fetching chat history: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return jsonify({"error": "Failed to retrieve chat history."}), 500

    @app.route("/framework/chat/context", methods=["GET"])
    def get_chat_context_usage():
        """
        Report current context-window usage for the active LLM session.

        Returns the token count of the live conversation history (system
        message included — the same accounting trim_context uses)
        against the model's context window.
        """
        if not hasattr(app, "chat_manager"):
            return jsonify({"error": "Chat manager is not available."}), 503

        try:
            return jsonify(app.chat_manager.get_context_usage())
        except Exception as e:
            logger.error(f"Error fetching context usage: {e}")
            return jsonify({"error": "Failed to retrieve context usage."}), 500

    @app.route("/framework/tts", methods=["POST"])
    def framework_tts():
        data = request.get_json()
        success = tts.speak(data["text"])
        return jsonify({"success": success})

    # Add a new route for GET requests to the same endpoint
    @app.route("/framework/stt", methods=["GET"])
    def framework_stt_status():
        """Simple endpoint to check if the STT service is available"""
        return jsonify(
            {
                "status": "available",
                "service": "PyBridge STT",
                "models": ["whisper-1"],
            }
        )

    @app.route("/framework/stt", methods=["POST"])
    def framework_stt():
        logger.info(
            f"Received STT request with files: {list(request.files.keys())}"
        )
        logger.info(f"Form data: {dict(request.form)}")

        if "file" not in request.files:
            # Try the 'audio' key as fallback for backward compatibility
            if "audio" not in request.files:
                return jsonify({"error": "No audio file provided"}), 400
            audio_file = request.files["audio"]
        else:
            audio_file = request.files["file"]

        # Extract other parameters that might be sent by Polaris
        model = request.form.get("model", "whisper-1")
        response_format = request.form.get("response_format", "json")
        language = request.form.get("language", "auto")
        task = request.form.get("task", "transcribe")

        logger.info(
            f"STT request: model={model}, format={response_format},"
            f" language={language}, task={task}"
        )

        # Always save the uploaded file to a temporary location for consistent handling
        import os
        import tempfile

        # Create a temporary file
        fd, temp_path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)

        try:
            # Save the uploaded file
            audio_file.save(temp_path)
            # Transcribe using the saved file path
            result = stt.transcribe_file(temp_path)

            # [MODIFIED] Handle both dictionary (FasterWhisper) and string (Legacy/HTTP) returns
            text = ""
            confidence = 0.0
            detected_language = language

            if isinstance(result, dict):
                text = result.get("text", "")
                confidence = result.get("confidence", 0.0)
                # Use detected language if available and not manually set
                if language == "auto" and "language" in result:
                    detected_language = result["language"]
            else:
                text = str(result)
                confidence = 1.0 if text else 0.0

            # Format response to match what OpenAI Whisper API returns
            response = {
                "text": text,
                "confidence": confidence,  # [NEW] Add confidence score
                "task": task,
                "language": detected_language,
                "duration": 0,  # We don't have actual duration info
                "model": model,
            }
            return jsonify(response)
        except Exception as e:
            logger.error(f"Error transcribing audio: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return jsonify({"error": str(e), "text": ""}), 500
        finally:
            # Clean up
            if os.path.exists(temp_path):
                os.remove(temp_path)

    @app.route("/capabilities/refresh", methods=["POST"])
    def refresh_capabilities():
        """Hot-refresh the capability roster from Orakle (no restart)."""
        middleware = app.chat_manager.orakle_middleware
        if middleware is None:
            return (
                jsonify({"success": False, "error": "Middleware unavailable"}),
                503,
            )
        try:
            refreshed = middleware.refresh_capabilities()
            roster = getattr(middleware, "capabilities", []) or []
            return jsonify(
                {
                    "success": bool(refreshed),
                    "count": len(roster),
                }
            )
        except Exception as e:
            logger.error(f"Capability refresh failed: {e}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route("/providers", methods=["GET"])
    def get_providers():
        """Return a list of available LLM providers from LiteLLM with optional filtering"""
        try:
            # Get filter parameter (comma-separated list of model name fragments)
            filter_models = request.args.get("filter", "").lower().split(",")
            filter_models = [
                f.strip() for f in filter_models if f.strip()
            ]  # Clean up filters

            logger.info(
                "Model filter requested:"
                f" {filter_models if filter_models else 'None'}"
            )

            litellm_provider = LiteLLM()
            providers = litellm_provider.get_available_providers()
            # logger.info(f"PROVIDERS1:\n{pprint.pformat(providers)}")

            # Format the response
            formatted_providers = {}
            for provider_name, provider_data in providers.items():
                models = provider_data["models"]

                # Format models for the UI
                formatted_models = []
                for model in models:
                    # Only include chat models
                    if model.get("mode") in [
                        "chat",
                        "completion",
                        None,
                        "unknown",
                    ]:
                        # Apply filter if specified
                        model_name_lower = model["name"].lower()

                        if filter_models:
                            # Split into positive and negative filters
                            positive_filters = [
                                f
                                for f in filter_models
                                if not f.startswith("-")
                            ]
                            negative_filters = [
                                f[1:]
                                for f in filter_models
                                if f.startswith("-")
                            ]

                            # Check if model matches any positive filter (if there are any)
                            if positive_filters and not any(
                                f in model_name_lower for f in positive_filters
                            ):
                                continue

                            # Check if model matches any negative filter (exclude if it does)
                            if any(
                                f in model_name_lower for f in negative_filters
                            ):
                                continue

                        formatted_models.append(
                            {
                                "id": model["full_name"],
                                "name": model["name"],
                                # "default": (
                                #     False
                                # ),  # First one will be set to default below
                                "context_window": model.get("context_window"),
                            }
                        )

                # Skip providers with no usable models
                if not formatted_models:
                    continue

                # # Set first model as default if available
                # if formatted_models:
                #     formatted_models[0]["default"] = True

                formatted_providers[provider_name.lower()] = {
                    "name": provider_name,
                    "models": formatted_models,
                    "fields": [
                        {
                            "id": "api_key",
                            "name": "API Key",
                            "type": "password",
                            "required": True,
                        }
                    ],
                }

                # Add api_base field for providers that might need it
                if provider_name.lower() not in [
                    "openai",
                    "anthropic",
                    "google",
                ]:
                    formatted_providers[provider_name.lower()][
                        "fields"
                    ].append(
                        {
                            "id": "api_base",
                            "name": "API Base URL",
                            "type": "text",
                            "required": False,
                        }
                    )

            # Add a custom provider option
            formatted_providers["custom"] = {
                "name": "Custom API",
                "fields": [
                    {
                        "id": "api_base",
                        "name": "API Base URL",
                        "type": "text",
                        "placeholder": "http://127.0.0.1:8000/v1",
                        "required": True,
                    },
                    {
                        "id": "api_key",
                        "name": "API Key (if required)",
                        "type": "password",
                        "required": False,
                    },
                    {
                        "id": "model",
                        "name": "Model Name",
                        "type": "text",
                        "required": True,
                    },
                ],
            }

            # Add filter information to response
            response_data = {
                "providers": formatted_providers,
                "meta": {
                    "filtered": bool(filter_models),
                    "filters": filter_models if filter_models else [],
                },
            }

            logger.info(
                f"Returning {len(formatted_providers)} providers with filter:"
                f" {filter_models}"
            )
            return jsonify(response_data)
        except Exception as e:
            logger.error(f"Error getting providers: {str(e)}")
            import traceback

            logger.error(traceback.format_exc())
            return jsonify({"error": str(e), "providers": {}}), 500

    @app.route("/test-skill-key", methods=["POST"])
    def test_skill_key():
        """Test API key for a given skill/service."""
        try:
            data = request.get_json()
            logger.info(f"data: {data}")
            service = data.get("service")
            keys = data.get("keys")

            if not service or not keys:
                return (
                    jsonify(
                        {
                            "success": False,
                            "message": "Service and keys are required.",
                        }
                    ),
                    400,
                )

            is_valid, message = _validate_skill_key(service, keys)

            if is_valid:
                return jsonify({"success": True, "message": message})
            else:
                # Return 200 OK on validation failure so frontend can parse it
                return jsonify({"success": False, "message": message})

        except requests.exceptions.HTTPError as e:
            # Surface the API's own error message so failures are
            # self-diagnosing in the wizard (e.g. RapidAPI's
            # "You are not subscribed to this API").
            status = e.response.status_code if e.response is not None else "?"
            detail = ""
            if e.response is not None:
                try:
                    detail = e.response.json().get("message", "")
                except Exception:
                    detail = (e.response.text or "").strip()[:200]
            msg = f"API returned {status}" + (f": {detail}" if detail else "")
            logger.warning(f"Key validation failed: {msg}")
            return jsonify({"success": False, "message": msg})

        except Exception as e:
            logger.error(f"Error in /test-skill-key: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return jsonify({"success": False, "message": str(e)}), 500

    @app.route("/test-llm", methods=["POST"])
    def test_llm_connection():
        """Test LLM connection with provided parameters"""
        try:
            data = request.get_json()
            if "model" not in data:
                return (
                    jsonify(
                        {
                            "success": False,
                            "error": (
                                "Missing required parameters: model is"
                                " required"
                            ),
                        }
                    ),
                    400,
                )

            # Extract parameters
            model = data.get("model")
            provider = data.get("provider")
            api_key = data.get("api_key", None)  # Optional
            api_base = data.get("api_base", None)  # Optional

            # Create a temporary provider config for the LLM backend
            normalized_model = app.llm.normalize_model_name(model, provider)

            logger.info(
                f"Testing LLM connection for model: provider: {provider} "
                f" model (normalized): {normalized_model}"
            )

            temp_provider = {"model": normalized_model}

            # Add optional parameters if provided
            if api_key:
                temp_provider["api_key"] = api_key
            if api_base:
                temp_provider["api_base"] = api_base

            # Test with a simple conversation
            test_message = (
                "Hello, this is a test message. Please respond with a short"
                " greeting."
            )
            try:
                response = app.llm.chat(
                    chat_history=[
                        {
                            "role": "system",
                            "content": (
                                "You are a helpful assistant. Keep responses"
                                " very brief for this test."
                            ),
                        },
                        {"role": "user", "content": test_message},
                    ],
                    stream=False,
                    provider=temp_provider,
                )

                return jsonify(
                    {
                        "success": bool(response),
                        "message": (
                            "LLM connection test successful"
                            if response
                            else "LLM connection test failed"
                        ),
                        "test_prompt": test_message,
                        "response": response,
                    }
                )
            except Exception as e:
                logger.error(f"Error during LLM test chat: {e}")
                import traceback

                logger.error(traceback.format_exc())
                return (
                    jsonify(
                        {
                            "success": False,
                            "error": (
                                f"Error during test conversation: {str(e)}"
                            ),
                        }
                    ),
                    500,
                )

        except Exception as e:
            logger.error(f"Error in test-llm endpoint: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route("/hardware/acceleration", methods=["GET"])
    def check_hardware_acceleration():
        """Check if hardware acceleration is available"""
        try:
            # Get detailed acceleration information and recommendations
            cuda_available, cuda_version, missing_libs, details = (
                DependencyChecker.check_cuda_availability()
            )
            recommendations = (
                DependencyChecker.get_acceleration_recommendation()
            )

            return jsonify(
                {
                    "cuda_available": cuda_available,
                    "cuda_version": cuda_version,
                    "has_nvidia_hardware": details["has_nvidia_hardware"],
                    "platform": sys.platform,
                    "gpu_list": details["gpu_list"],
                    "missing_libs": missing_libs,
                    "details": details,
                    "recommendations": recommendations,
                }
            )
        except Exception as e:
            logger.error(f"Error checking hardware acceleration: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return jsonify({"error": str(e)}), 500

    @app.route("/config/defaults", methods=["GET"])
    def get_default_config():
        """Return the default configuration"""
        try:
            import os
            import sys

            import yaml

            # Check if we're running in a PyInstaller bundle
            if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
                # Running in PyInstaller bundle
                # Use the bundled resource path
                default_config_path = os.path.join(
                    sys._MEIPASS, "resources", "ainara.yaml.defaults"
                )
                logger.info(
                    "Running from PyInstaller bundle, looking for config at:"
                    f" {default_config_path}"
                )
            else:
                # Running from source - use the original approach
                default_config_path = os.path.join(
                    os.path.dirname(
                        os.path.dirname(os.path.abspath(__file__))
                    ),
                    "..",
                    "resources",
                    "ainara.yaml.defaults",
                )
                logger.info(
                    "Running from source, looking for config at:"
                    f" {default_config_path}"
                )

            # Check if the file exists
            if not os.path.exists(default_config_path):
                logger.error(
                    f"Default config file not found at: {default_config_path}"
                )
                return (
                    jsonify({"error": "Default configuration file not found"}),
                    404,
                )

            # Load the default config
            with open(default_config_path, "r") as f:
                default_config = yaml.safe_load(f)

            return jsonify(default_config)
        except Exception as e:
            logger.error(f"Error loading default configuration: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return jsonify({"error": str(e)}), 500

    @app.route("/framework/queue/push", methods=["POST"])
    def push_to_queue():
        """Endpoint for Orakle to push background skill results"""
        try:
            data = request.get_json()
            if not data:
                return jsonify({"error": "No data provided"}), 400

            # Basic validation (Orakle sends 'result', not 'content')
            if "source" not in data or "result" not in data:
                return jsonify({"error": "Missing source or result"}), 400

            # Pass to Notification Manager if available
            if hasattr(app, "notification_manager"):
                app.notification_manager.process_payload(data)
                logger.info(
                    f"Processing background event from {data.get('source')}"
                )
                return jsonify({"status": "processing"})
            else:
                return jsonify(
                    {"status": "ignored", "reason": "notifications_disabled"}
                )

        except Exception as e:
            logger.error(f"Error pushing to queue: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route("/framework/notifications/status", methods=["GET"])
    def get_notification_status():
        """Check if there are pending notifications for the tray icon"""
        pending_count = 0
        if hasattr(app, "notification_manager"):
            pending_count = app.notification_manager.pending_notifications()
            show_report = request.args.get("report", False)
            if show_report:
                pending_items = (
                    app.notification_manager.get_and_clear_notifications(
                        do_clear=False
                    )
                )
                for item in pending_items:
                    logger.info(f" [{item['source']}]: {item['summary']}\n")
        return jsonify({"pending": pending_count})

    @app.route("/vault/status", methods=["GET"])
    def vault_status():
        """Check keystore availability and whether the master key exists."""
        provider = KeystoreProvider()
        available = provider.is_available()
        has_key = False
        if available:
            try:
                provider.get_key()
                has_key = True
            except Exception as e:
                logger.info(f"/vault/status check: master key not found or unavailable ({e})")
                has_key = False
        logger.info(f"/vault/status: keystore_available={available}, has_master_key={has_key}")
        return jsonify({
            "keystore_available": available,
            "has_master_key": has_key,
        })

    @app.route("/vault/policy", methods=["GET"])
    def vault_policy():
        """Return encryption policy rules for sensitive configuration paths."""
        return jsonify({
            "prefixes": list(VAULT_PREFIXES),
            "markers": list(SENSITIVE_KEY_MARKERS),
        })

    @app.route("/vault/setup", methods=["POST"])
    def vault_setup():
        """Verify a wallet signature and derive/store the master key."""
        data = request.get_json(force=True)
        wallet = data.get("wallet")
        signature = data.get("signature")

        logger.info(f"/vault/setup request received for wallet: {wallet}")

        if not wallet or not signature:
            logger.warning("/vault/setup failed: Missing wallet or signature")
            return (
                jsonify({"success": False, "error": "Missing wallet or signature"}),
                400,
            )

        try:
            if isinstance(signature, list):
                sig_bytes = bytes(signature)
            else:
                logger.warning(f"/vault/setup invalid signature format: {type(signature).__name__}")
                return (
                    jsonify({"success": False, "error": "Invalid signature format"}),
                    400,
                )

            if not WalletKeyDerivation.verify_signature(
                wallet, sig_bytes, WalletKeyDerivation.MESSAGE
            ):
                logger.warning(f"/vault/setup failed signature verification for wallet: {wallet}")
                return (
                    jsonify({"success": False, "error": "Invalid signature"}),
                    401,
                )

            master_key = WalletKeyDerivation.derive_signature(sig_bytes, wallet)
            provider = KeystoreProvider()
            provider.set_key(master_key)
            logger.info("/vault/setup master key stored successfully. Triggering migrate_all()...")

            migrated = get_vault().migrate_all()
            if migrated:
                logger.info(f"/vault/setup migrated {len(migrated)} config key(s): {', '.join(migrated)}")
            else:
                logger.info("/vault/setup migration complete: no new keys to encrypt.")

            return jsonify({"success": True, "migrated": migrated})
        except Exception as e:
            logger.error(f"Vault setup failed: {e}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route("/vault/encrypt", methods=["POST"])
    def vault_encrypt():
        """Return an encrypted blob for a path without writing config."""
        data = request.get_json(force=True)
        path = data.get("path")
        value = data.get("value")

        if not path or value is None:
            return (
                jsonify({"success": False, "error": "path and value are required"}),
                400,
            )

        try:
            blob = get_vault().encrypt(path, value)
            return jsonify({"success": True, "blob": blob})
        except SecretVaultUnavailable as e:
            logger.error(f"Vault unavailable during encrypt: {e}")
            return jsonify({"success": False, "error": "vault_unavailable"}), 503
        except Exception as e:
            logger.error(f"Vault encrypt failed: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route("/vault/reveal", methods=["POST"])
    def vault_reveal():
        """Decrypt multiple config values (used by the wizard to display them)."""
        data = request.get_json(force=True)
        paths = data.get("paths", [])

        if not isinstance(paths, list) or not paths:
            return (
                jsonify({"success": False, "error": "paths must be a non-empty list"}),
                400,
            )

        vault = get_vault()
        values = {}
        errors = {}
        for path in paths:
            try:
                values[path] = vault.get_secret(path)
            except SecretVaultUnavailable:
                errors[path] = "vault_unavailable"
            except Exception as e:
                errors[path] = str(e)

        return jsonify({"success": True, "values": values, "errors": errors})

    @app.route("/vault/scrub-backup", methods=["POST"])
    def vault_scrub_backup():
        """Rewrite the config backup file from the current (encrypted) config.

        Note: this relies on ConfigManager.save() overwriting the .bak from
        the current in-memory config. If your ConfigManager does something
        different, this endpoint will need a follow-up tweak.
        """
        try:
            config.save()
            return jsonify({"success": True})
        except Exception as e:
            logger.error(f"Vault scrub-backup failed: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    return app


if __name__ == "__main__":
    args = parse_args()
    # Set up logging first, before any logger calls
    logging_manager.setup(log_level=args.log_level, log_name="pybridge.log")
    # logging_manager.addFilter(["pybridge", "chat_completion"])

    # Set up profiling if enabled
    if args.profile:
        import cProfile
        import pstats

        # import os
        # Use the log directory from logging_manager
        log_dir = logging_manager._log_directory
        profile_output = os.path.join(log_dir, "pybridge_profile.prof")
        logger.info(
            f"Profiling enabled. Output will be saved to {profile_output}"
        )
        profiler = cProfile.Profile()
        profiler.enable()

    # --- Startup Resource Initialization ---
    logger.info("--- Starting PyBridge Service ---")
    logger.info("Step 1: Checking if local resources are initialized...")
    resources_status = check_resources()
    logger.info(json.dumps(resources_status))

    if not resources_status.get("initialized"):
        logger.info("Resources not initialized. Proceeding with setup.")
        logger.info(
            "Step 2: Checking download capability from Hugging Face Hub..."
        )
        download_check = check_download_capability()

        if not download_check.get("can_download"):
            error_msg = (
                "Cannot download required models. No internet connection or"
                " Hugging Face Hub is unreachable."
            )
            logger.critical(error_msg)
            # Send one final progress update for the UI before exiting
            _send_progress("error", 100, error_msg)
            sys.exit(1)  # Exit with error code

        logger.info(
            "Download is possible. Starting resource initialization..."
        )
        logger.info(
            "Step 3: Initializing resources (this may take a while)..."
        )
        success = initialize_resources(resources_status)
        if not success:
            error_msg = (
                "Failed to initialize required resources. The service cannot"
                " start."
            )
            logger.critical(error_msg)
            # initialize_resources already sends a final progress update on error
            sys.exit(1)  # Exit with error code
        logger.info("Resource initialization complete.")
    else:
        logger.info("All resources are already initialized.")

    # Prevent dynamic downloads from HuggingFace Hub
    os.environ["HF_HUB_OFFLINE"] = "1"

    app = create_app()

    # Run the app with or without profiling
    try:
        app.run(port=args.port)
    finally:
        # If profiling is enabled, save the profile data
        if args.profile:
            profiler.disable()
            logger.info(f"Saving profiling data to {profile_output}")
            profiler.dump_stats(profile_output)
            # Print some basic stats to the log
            stats = pstats.Stats(profile_output)
            logger.info("Top 10 functions by cumulative time:")
            stats.sort_stats("cumulative").print_stats(10)
