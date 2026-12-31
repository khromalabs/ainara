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
import json
import os
import queue
import re
import threading
from datetime import datetime
from typing import Generator, Iterable, List, Optional, Union

import litellm
import pkg_resources

from ainara.framework.config import ConfigManager
from ainara.framework.utils import (
    reflex_artifact_provider_message,
    strip_command_trace_records,
)

from .base import LLMBackend

# Liveness policy (docs/proposals/slow-model-timeouts-user-cancel.md):
# the framework detects death, never slowness. There is no whole-call
# wall-clock cap on interactive calls — a stream that keeps producing
# runs as long as it takes; the user watching it has Escape. The two
# timers are:
#
# - first_chunk_deadline (seconds, from call start until the first sign
#   of life): covers cold model loads, slow disks, queueing. For
#   non-streaming calls it bounds the whole call — the complete response
#   IS the first token — which also keeps the keep-alive-trick providers
#   (blank keep-alive bytes every ~60s defeating a naive read timeout,
#   e.g. an overloaded DeepSeek) from hanging the caller forever: this
#   deadline is wall-clock and does not reset on bytes. 0 disables it.
#   Legacy key `response_deadline` is still honored as a fallback.
# - stall_timeout (seconds, between consecutive stream chunks): a
#   silent gap declares the connection dead. Blank SSE keep-alive lines
#   produce no chunks, so they never reset this timer. 0 disables it.
#
# The per-read transport timeout is `request_timeout` (default 300s).
DEFAULT_FIRST_TOKEN_TIMEOUT = 600.0
DEFAULT_STALL_TIMEOUT = 300.0

_STREAM_END = object()


def _deadline(value, default):
    """Normalize a deadline config value.

    Returns seconds as float, or None for an unbounded wait (value 0,
    negative, or unparseable means disabled — fail open: a mistyped
    override should never shorten a wait).
    """
    if value is None:
        return _deadline(default, None) if default is not None else None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _provider_liveness(provider: dict):
    """Resolve (first_token, stall) deadlines for one provider call."""
    raw_first = provider.get("first_chunk_deadline")
    if raw_first is None:
        raw_first = provider.get("response_deadline")
    first = _deadline(raw_first, DEFAULT_FIRST_TOKEN_TIMEOUT)
    stall = _deadline(
        provider.get("stall_timeout", DEFAULT_STALL_TIMEOUT),
        DEFAULT_STALL_TIMEOUT,
    )
    return first, stall


def _call_with_deadline(fn, deadline: Optional[float], label: str, /, **kwargs):
    """Run ``fn(**kwargs)`` and raise TimeoutError after ``deadline``s.

    The call runs in a daemon thread. On timeout that thread is abandoned
    and ends when the provider finally closes the connection. A None
    deadline waits unboundedly (liveness policy: disabled by config 0).
    """
    outcome = queue.Queue(maxsize=1)

    def run():
        try:
            outcome.put((True, fn(**kwargs)))
        except BaseException as e:
            outcome.put((False, e))

    threading.Thread(target=run, daemon=True, name="llm-completion").start()
    try:
        ok, value = outcome.get(timeout=deadline)
    except queue.Empty:
        raise TimeoutError(
            f"{label} returned no response within {deadline:.0f}s"
        ) from None
    if not ok:
        raise value
    return value


def _first_chunk_deadline(
    stream: Iterable,
    first_deadline: Optional[float],
    stall_deadline: Optional[float],
    model: str,
) -> Generator:
    """Yield from ``stream`` under the liveness timers.

    ``first_deadline`` bounds the wait for the first chunk (wall-clock
    from call start; keep-alive bytes do not reset it). ``stall_deadline``
    bounds every silent gap AFTER the first chunk — a stream that keeps
    producing chunks is never interrupted, no matter its total duration.
    A None deadline means unbounded for that phase.
    """
    chunks = queue.Queue()

    def pump():
        try:
            for chunk in stream:
                chunks.put((True, chunk))
            chunks.put((True, _STREAM_END))
        except BaseException as e:
            chunks.put((False, e))

    threading.Thread(target=pump, daemon=True, name="llm-stream").start()
    first = True
    while True:
        timeout = first_deadline if first else stall_deadline
        try:
            ok, item = chunks.get(timeout=timeout)
        except queue.Empty:
            phase = "streamed nothing" if first else "stream stalled"
            bound = first_deadline if first else stall_deadline
            raise TimeoutError(
                f"{model} {phase} for {bound:.0f}s"
            ) from None
        if not ok:
            raise item
        if item is _STREAM_END:
            return
        first = False
        yield item


class LiteLLM(LLMBackend):
    """LiteLLM implementation of LLM backend"""

    def __init__(self, provider_config: dict = None):
        litellm.telemetry = False
        self.global_config = (
            ConfigManager()
        )  # For fallback or general settings
        super().__init__(
            self.global_config
        )  # Base class might need global config
        self.completion = litellm.completion
        self.acompletion = litellm.acompletion
        self.thinking_available = False
        # In-flight streaming registry (chat-turn cancel, slow-model §2):
        # cancel_stream() closes these from the endpoint thread to drop
        # the blocked read immediately.
        self._active_streams = set()
        self._stream_registry_lock = threading.Lock()

        try:
            if provider_config and "model" in provider_config:
                # If a specific provider_config is given (e.g., from evaluator), use it directly
                self.logger.info(
                    "Initializing LiteLLM with specific provider config:"
                    f" {provider_config.get('name', provider_config.get('model'))}"
                )
                # Ensure all necessary keys are present, potentially merging with some defaults if needed.
                # The provider_config should already contain model, api_base, api_key etc.
                self.provider = {**provider_config}  # Make a copy
                if not self.provider.get("model"):
                    raise ValueError("Model not specified in provider_config")
            else:
                # Fallback to old behavior if no specific config is given (e.g., for normal app use)
                self.provider = self.initialize_provider(
                    config=self.global_config
                )
        except Exception as e:
            self.provider = {"_placeholder": True, "model": "gpt-3.5-turbo"}
            self.logger.warning(
                "No LLM providers configured. Creating placeholder provider"
                f" for initialization only. Exception: {str(e)}"
            )
        self._context_window = self._initialize_context_window(
            model_name=self.provider.get("model"),
            provider_config=self.provider,
        )

    def _fetch_backend_context_window(self, model_name: str) -> Optional[int]:
        """Fetch the true context window from LiteLLM's model registry.

        Uses `max_input_tokens` (the full input/context window), NOT
        `get_max_tokens()`, which returns the max *output* cap and can
        undercount the usable window by an order of magnitude (e.g.
        16384 vs 128000 for gpt-4o, 8192 vs 131072 for deepseek-chat).
        Returns None for models missing from the registry (or entries
        without an input window) so the kind-aware default governs —
        an honest assumption beats a plausible wrong number.
        """
        if not model_name:
            return None
        try:
            model_info = litellm.get_model_info(model_name)
        except Exception as e:
            self.logger.warning(
                f"Model {model_name} not found in LiteLLM's registry,"
                f" cannot resolve its context window: {str(e)}"
            )
            return None

        input_window = model_info.get("max_input_tokens")
        if not input_window:
            self.logger.warning(
                f"LiteLLM's registry entry for {model_name} has no"
                " 'max_input_tokens'; cannot resolve its context window"
            )
            return None

        return input_window

    def get_context_window(self) -> int:
        """Return the cached context window size"""
        return self._context_window

    def _strip_think_blocks(self, text: str) -> str:
        """
        Strips <think>...</think> blocks from the text.
        If an opening <think> tag is found without a closing tag,
        it logs an error and returns an empty string.
        """
        open_tags = text.count("<think>")
        close_tags = text.count("</think>")

        if open_tags > close_tags:
            self.logger.warning(
                "Incomplete <think> block found in LLM response "
                f"({open_tags} open, {close_tags} close). "
                "The response will be discarded."
            )
            # self.logger.info(f"Incomplete response: {text}")
            return ""

        # If tags are balanced or no tags, just strip them out
        return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()

    def normalize_model_name(self, model: str, provider: str) -> str:
        """Ensure model name follows <provider>/<model> format"""
        if not model or not provider or provider in ["custom", "custom_api"]:
            return model

        provider = provider.lower()
        provider_prefix = f"{provider}/"

        # Case-insensitive check if model already starts with provider
        if model.lower().startswith(provider_prefix):
            return model

        return f"{provider_prefix}{model}"

    def get_available_providers(self):
        """
        Get a list of available LLM providers and their models from LiteLLM's model info file.

        Returns:
            dict: Dictionary of provider information including models, keyed by provider name
        """
        try:
            # # Find the path to the LiteLLM package, handling PyInstaller bundling
            # if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
            #     # Running in a PyInstaller bundle
            #     litellm_path = os.path.join(sys._MEIPASS, "litellm")
            # else:
            #     # Running in a normal Python environment
            #     litellm_path = pkg_resources.resource_filename("litellm", "")

            litellm_path = pkg_resources.resource_filename("litellm", "")

            model_info_path = os.path.join(
                litellm_path, "model_prices_and_context_window_backup.json"
            )

            self.logger.info(
                f"Loading model information from: {model_info_path}"
            )

            # Load the model information file
            with open(model_info_path, "r") as f:
                model_info = json.load(f)

            # Remove the sample_spec entry which is just documentation
            if "sample_spec" in model_info:
                del model_info["sample_spec"]

            # Organize by provider
            providers = {}

            for model_name, model_data in model_info.items():
                # Skip entries that don't have provider information
                if "litellm_provider" not in model_data:
                    continue

                provider = model_data["litellm_provider"]

                # Initialize provider entry if it doesn't exist
                if provider not in providers:
                    providers[provider] = {"name": provider, "models": []}

                # Get context window size
                context_window = None
                if "max_tokens" in model_data:
                    context_window = model_data["max_tokens"]
                elif "max_input_tokens" in model_data:
                    context_window = model_data["max_input_tokens"]

                # Add model information
                providers[provider]["models"].append(
                    {
                        "name": model_name,
                        "full_name": model_name,
                        "context_window": context_window,
                        "mode": model_data.get("mode", "unknown"),
                        "supports_vision": model_data.get(
                            "supports_vision", False
                        ),
                        "supports_function_calling": model_data.get(
                            "supports_function_calling", False
                        ),
                    }
                )

            self.logger.info(
                f"Retrieved {len(providers)} providers with"
                f" {sum(len(p['models']) for p in providers.values())} models"
                " from LiteLLM"
            )
            return providers

        except Exception as e:
            self.logger.error(
                "Error getting available providers from LiteLLM model info"
                f" file: {str(e)}"
            )
            import traceback

            self.logger.error(traceback.format_exc())
            return {}

    def initialize_provider(self, config=None) -> dict:
        """Initialize provider configuration"""
        provider = {}

        self.logger.info("initialize_provider")

        current_config = config or self.global_config

        # Try each provider until we find one that works
        for p_conf in current_config.get(
            "llm.providers", []
        ):  # Ensure it's a list
            config_selected_provider = current_config.get(
                "llm.selected_provider"
            )
            # Check if this is the selected provider
            if config_selected_provider == p_conf.get(
                "model"
            ) or config_selected_provider == p_conf.get("name"):
                provider.update(p_conf)
                self.logger.info(
                    "Using selected LLM provider:"
                    f" {p_conf.get('name', p_conf.get('model', 'unknown'))}"
                )
                self.thinking_available = litellm.supports_reasoning(
                    model=config_selected_provider
                )
                return provider

        raise RuntimeError("No working LLM providers found")

    def _get_provider_type(self, provider: dict = None) -> str:
        """Extract the provider type from the model string.

        Returns the provider prefix (e.g. 'anthropic', 'openai', 'ollama')
        or an empty string if unknown.
        """
        model = (provider or self.provider).get("model", "")
        if "/" in model:
            return model.split("/", 1)[0].lower()
        return ""

    # Canonical reasoning-effort levels accepted on provider entries and
    # per-call kwargs. Unknown values are ignored with a warning rather
    # than passed through, so a typo can never reach the provider API.
    #
    # TODO(llm): inline effort modifiers on the model string (e.g.
    # "groq/openai/gpt-oss-120b:low") would let ANY call site tune effort
    # per selection — plan llm_providers chains, memories_processors —
    # without config edits, completing the precedence chain (modifier >
    # provider-entry default > provider default). Parse at provider
    # resolution (single point) and only treat the trailing colon segment
    # as a modifier when it exactly matches one of these keywords (model
    # ids legitimately contain colons, e.g. ollama "gpt-oss:120b");
    # unknown suffixes must fail loudly at config load. Discussed in the
    # 2026-11 sentinel phantom-trade follow-up (green memories effort
    # migration).
    VALID_REASONING_EFFORTS = ("low", "medium", "high", "minimal")

    def _resolve_reasoning_effort(
        self, provider: dict, explicit_effort: Optional[str]
    ) -> Optional[str]:
        """Resolve the reasoning effort for a completion call.

        Precedence: explicit per-call kwarg > per-model configured
        default (`reasoning_effort` on the llm.providers entry) > None
        (no parameter sent; the provider's own default applies).

        Parameter support is preflighted with
        litellm.get_supported_openai_params(): supports_reasoning()
        reports model *capability*, not parameter support, and returns
        True even for providers that reject reasoning_effort (e.g. zai;
        2026-10-20 probe). Sending an unsupported parameter raises
        UnsupportedParamsError client-side and burns a provider
        fallback, so models the registry cannot preflight are skipped
        too — the configured effort degrades to the provider default
        instead of failing the call.
        """
        model = provider.get("model", "")

        effort = explicit_effort
        if effort is not None and effort not in self.VALID_REASONING_EFFORTS:
            self.logger.warning(
                f"Invalid reasoning effort '{effort}' requested for"
                f" model {model}; ignoring"
            )
            effort = None

        configured = provider.get("reasoning_effort")
        if configured is not None:
            if configured not in self.VALID_REASONING_EFFORTS:
                self.logger.warning(
                    f"Invalid reasoning_effort '{configured}' configured"
                    f" for model {model}; ignoring"
                )
            elif effort is None:
                effort = configured

        if effort is None:
            return None

        try:
            supported = litellm.get_supported_openai_params(model=model)
        except Exception as e:
            self.logger.warning(
                "Cannot preflight reasoning_effort support for model"
                f" {model}: {e}; not sending the parameter"
            )
            return None

        if not supported or "reasoning_effort" not in supported:
            self.logger.warning(
                f"Model {model} does not accept reasoning_effort;"
                f" ignoring requested '{effort}' effort"
            )
            return None

        return effort

    def _apply_cache_hints(
        self, messages: list, provider: dict = None
    ) -> list:
        """Apply provider-specific KV cache hints to messages.

        For Anthropic: converts the system message content to a content-block
        list with cache_control marker, enabling prompt prefix caching.
        For other providers: returns messages unchanged (OpenAI caches
        automatically, others don't support client-side hints).

        This can be disabled per-provider by setting cache_hints: false
        in the provider configuration.

        Args:
            messages: Cleaned message list (no internal metadata).
            provider: Provider config dict (defaults to self.provider).

        Returns:
            Message list with cache hints applied where supported.
        """
        provider = provider or self.provider

        # Allow opt-out via provider config
        if not provider.get("cache_hints", True):
            return messages

        provider_type = self._get_provider_type(provider)

        if provider_type == "anthropic":
            return self._apply_anthropic_cache_hints(messages)

        # OpenAI: automatic prefix caching, nothing to do
        # Others: no client-side cache hint support
        return messages

    def _apply_anthropic_cache_hints(self, messages: list) -> list:
        """Apply Anthropic-specific cache_control markers.

        Places a single cache breakpoint on the system message, which is
        the largest stable prefix and the most valuable content to cache.

        The system message content is converted from a plain string to a
        content-block list as required by Anthropic's caching API.
        """
        if not messages:
            return messages

        result = list(messages)  # Shallow copy

        # Find and transform the system message
        for i, msg in enumerate(result):
            if msg.get("role") == "system" and isinstance(
                msg.get("content"), str
            ):
                result[i] = {
                    "role": "system",
                    "content": [
                        {
                            "type": "text",
                            "text": msg["content"],
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                }
                self.logger.debug(
                    "Applied Anthropic cache_control to system message"
                )
                break  # Only one system message expected

        return result

    def _get_token_count(self, text: str, role: str) -> int:
        """Get accurate token count using LiteLLM"""
        if not text:
            return 0

        try:
            count = litellm.token_counter(
                model=self.provider["model"],
                messages=[{"role": role, "content": text}],
            )
            return count
        except Exception:
            raise RuntimeError("Can't get the amount of tokens for " + role)

    def add_msg(
        self, new_message: str, chat_history: List, role: str
    ) -> List[dict]:
        """Format user chat message for LLM processing with token count"""
        if role == "user":
            timestamp = datetime.now()
            new_message = f"[{timestamp.strftime("%H:%M")}] {new_message}"
        token_count = self._get_token_count(new_message, role)
        chat_history.append(
            {"role": role, "content": new_message, "tokens": token_count}
        )
        self.logger.debug(f"Added {role} message with {token_count} tokens")
        return chat_history

    def chat(
        self,
        chat_history: list = None,
        stream: bool = False,
        provider: dict = None,
        reasoning_level: Optional[float] = None,
        reasoning_effort: Optional[str] = None,
        temperature: Optional[float] = None,
    ) -> Union[str, Generator]:
        """Process text using LiteLLM"""
        # Check if we're using the placeholder provider
        if not provider and self.provider.get("_placeholder", False):
            self.logger.error("Cannot chat: No LLM providers configured")
            return ""

        try:
            # self.logger.info(" LITELLM ---------------- ")
            # self.logger.info(str(type(chat_history)))
            # self.logger.info(pprint.pformat(chat_history))

            # Create a clean copy of chat history without internal metadata.
            # Command-trace records are stripped from assistant content:
            # persistence/UI-bound trail records, never model-visible
            # syntax (see framework.utils.strip_command_trace_records).
            clean_messages = []
            for msg in chat_history:
                clean_msg = {
                    k: v
                    for k, v in msg.items()
                    if k not in ("tokens", "sticky")
                }
                if clean_msg.get("role") == "reflex_profile":
                    # Reflex Recall artifact (framework/topic_profile.py):
                    # advisory context, never user/assistant speech —
                    # carried as a user-role message wrapped in
                    # <system_hint> tags (the markup the system prompt
                    # teaches); framework metadata dropped. See
                    # framework.utils.reflex_artifact_provider_message.
                    clean_msg = reflex_artifact_provider_message(clean_msg)
                if (
                    clean_msg.get("role") == "assistant"
                    and isinstance(clean_msg.get("content"), str)
                ):
                    clean_msg["content"] = strip_command_trace_records(
                        clean_msg["content"]
                    )
                clean_messages.append(clean_msg)

            if not provider:
                provider = self.provider

            # Apply provider-specific KV cache hints
            clean_messages = self._apply_cache_hints(
                clean_messages, provider
            )

            completion_kwargs = {
                "model": provider["model"],
                "messages": clean_messages,
                # "temperature": 0.2,
                "stream": stream,
                # Per-read transport timeout (stall detection at the TCP
                # level). Streaming chunk gaps are governed by the
                # liveness wrapper's stall_timeout instead.
                "timeout": float(provider.get("request_timeout", 300.0)),
                **(
                    {"temperature": temperature}
                    if temperature is not None
                    else {}
                ),
                **(
                    {"api_base": provider["api_base"]}
                    if "api_base" in provider
                    else {}
                ),
                **(
                    {"api_key": provider["api_key"]}
                    if "api_key" in provider
                    else {"api_key": "nokey"}
                ),
                "logger_fn": self.my_custom_logging_fn,
            }

            # Add reasoning effort if requested and supported
            #
            # TODO(llm): Resume adaptive reasoning for LiteLLM providers.
            #
            # This block used to translate ChatManager's text-heuristic
            # reasoning level (see ChatManager.
            # _calculate_reasoning_level_heuristic — spaCy-based score of how
            # much reasoning a query needs) into an effort level. It was
            # disabled here and gated to ollama/ providers only (2025-10)
            # after some providers rejected the parameter on every main-chat
            # call, breaking conversations with no fallback.
            #
            # What we learned since (2026-10-20 investigation of empty GREEN
            # recent-memories summaries):
            #   - litellm.supports_reasoning() is the WRONG guard: it reports
            #     capability, not parameter support, and returns True even for
            #     providers that reject reasoning_effort (e.g. zai).
            #   - litellm.get_supported_openai_params(model) is the correct
            #     preflight: it correctly flagged zai/glm-5.3-flash as the
            #     only rejector in the memories chain.
            #   - Rejection raises UnsupportedParamsError CLIENT-side (no API
            #     call, no quota), so it is cheap to catch and skip.
            #   - Live probe (2026-10-20): mimo/gemini/deepseek/claude/grok
            #     accept or silently ignore the param; only zai rejects.
            #   - The explicit-effort mechanism below (reasoning_effort
            #     kwarg, added for GREEN memory summaries) already works and
            #     degrades gracefully via _run_with_memory_llm's provider
            #     fallback.
            #
            # The float reasoning_level→effort mapping that used to live
            # here is GONE (2026-11-28): it was inert since 2025-10 — the
            # assignment was commented out, yet the "Requesting 'X'
            # reasoning" log line kept firing, making calls look
            # effort-pinned when nothing was sent and the provider's own
            # default applied. Reasoning effort reaches the wire
            # exclusively via _resolve_reasoning_effort: an explicit
            # reasoning_effort kwarg, else the provider entry's configured
            # default, else the provider's own default. Callers that want
            # a specific effort pass reasoning_effort= explicitly (e.g.
            # Orakle selection → orakle.selection.reasoning_effort).

            # Reasoning effort resolution: explicit per-call kwarg
            # (internal tier calls such as GREEN memories generation),
            # then the per-model configured default on the provider
            # entry — see _resolve_reasoning_effort.
            effort = self._resolve_reasoning_effort(
                provider, reasoning_effort
            )
            if effort is not None:
                completion_kwargs["reasoning_effort"] = effort
                self.logger.info(
                    f"Requesting '{effort}' reasoning effort for model"
                    f" {provider['model']}"
                )

            self.logger.info(
                f"Sending completion request to model: {provider['model']}"
            )
            self.logger.info(
                f"API base: {provider.get('api_base', 'default')}"
            )

            first_deadline, stall_deadline = _provider_liveness(provider)
            try:
                if stream:
                    response = self.completion(**completion_kwargs)
                else:
                    # Liveness: first-token deadline only — for a
                    # non-streaming call the complete response IS the
                    # first token, so this bounds the whole call (and
                    # keeps keep-alive-trick providers from hanging the
                    # caller). A disabled (0) value waits unboundedly:
                    # the user watching has Escape (slow-model §1).
                    response = _call_with_deadline(
                        self.completion,
                        first_deadline,
                        provider["model"],
                        **completion_kwargs,
                    )
                # self.logger.info(
                #     "Received response from LLM:" + pprint.pformat(response)
                # )

                if stream:
                    self.logger.info("Streaming response enabled")
                    # Register the raw response for cancel_stream(), and
                    # unregister deterministically when the stream chain
                    # ends (completion, error or GeneratorExit) — never
                    # waiting for GC.
                    with self._stream_registry_lock:
                        self._active_streams.add(response)
                    return self._tracked_stream(
                        self._handle_streaming_response(
                            _first_chunk_deadline(
                                response,
                                first_deadline,
                                stall_deadline,
                                provider["model"],
                            )
                        ),
                        response,
                    )
                else:
                    self.logger.info("Got complete response")
                    full_response = self._handle_normal_response(response)
                    # Strip <think> blocks for non-streaming responses
                    cleaned_response = self._strip_think_blocks(full_response)
                    return cleaned_response

            except Exception as e:
                self.logger.error(f"LiteLLM completion error: {str(e)}")
                # Add more detailed error logging
                if hasattr(e, "response"):
                    self.logger.error(
                        "Response status:"
                        f" {e.response.status_code if hasattr(e.response, 'status_code') else 'unknown'}"
                    )
                    self.logger.error(
                        "Response content:"
                        f" {e.response.text if hasattr(e.response, 'text') else 'unknown'}"
                    )

                # # Log the actual chat that caused the error
                # self.logger.error("chat that caused the error:")
                # for i, msg in enumerate(chat_history):
                #     role = msg.get("role", "unknown")
                #     content = msg.get("content", "")
                #     self.logger.error(
                #         f"Message {i} (role={role}, length={len(content)}):"
                #         f" {content[:200]}..."
                #     )

                raise

        except Exception as e:
            msg_error = (
                f"Error: Unable to get a response from the AI: {str(e)}"
            )
            self.logger.error(msg_error)
            raise ValueError(msg_error)

    def _tracked_stream(self, gen, response) -> Generator:
        """Unregister the raw response when the stream chain ends —
        completion, error or GeneratorExit — never waiting for GC."""

        def wrapper():
            try:
                yield from gen
            finally:
                with self._stream_registry_lock:
                    self._active_streams.discard(response)

        return wrapper()

    def cancel_stream(self) -> bool:
        """Abort every in-flight streaming response (chat-turn cancel,
        slow-model proposal §2). Closing the underlying HTTP stream from
        the endpoint thread makes the engine's blocked read raise at
        once — for a local runtime this is what actually frees the
        generation slot. Best-effort: engine boundary checks remain the
        fallback."""
        with self._stream_registry_lock:
            targets = list(self._active_streams)
        aborted = False
        for response in targets:
            if self._close_stream_handle(response):
                aborted = True
        return aborted

    async def achat(
        self,
        chat_history: list = None,
        stream: bool = False,
        provider: dict = None,
        reasoning_level: Optional[float] = None,
        reasoning_effort: Optional[str] = None,
        temperature: Optional[float] = None,
    ) -> Union[str, Generator]:
        """Process text using LiteLLM (async version)"""
        # Check if we're using the placeholder provider
        if not provider and self.provider.get("_placeholder", False):
            self.logger.error("Cannot chat: No LLM providers configured")
            return ""

        try:
            # Add detailed logging of the chat being sent
            self.logger.info("Preparing to send chat to LLM (async):")
            for i, msg in enumerate(chat_history):
                self.logger.info(
                    f"Message {i}: role={msg.get('role')},"
                    f" content_length={len(msg.get('content', ''))}"
                )
                # Log a preview of the content (first 100 chars)
                content_preview = msg.get("content", "")[:100] + (
                    "..." if len(msg.get("content", "")) > 100 else ""
                )
                self.logger.info(f"Content preview: {content_preview}")

            # Log chat history details if present
            if chat_history:
                self.logger.info(
                    f"Chat history length: {len(chat_history)} chat"
                )
                for i, msg in enumerate(chat_history):
                    self.logger.info(
                        f"History {i}: role={msg.get('role')},"
                        f" content_length={len(msg.get('content', ''))}"
                    )

            # Create a clean copy of chat history without internal metadata.
            # Command-trace records are stripped from assistant content:
            # persistence/UI-bound trail records, never model-visible
            # syntax (see framework.utils.strip_command_trace_records).
            clean_messages = []
            for msg in chat_history:
                clean_msg = {
                    k: v
                    for k, v in msg.items()
                    if k not in ("tokens", "sticky")
                }
                if clean_msg.get("role") == "reflex_profile":
                    # Reflex Recall artifact: same sanitization as the
                    # main chat() path above — user-role message in
                    # <system_hint> tags, metadata keys dropped.
                    clean_msg = reflex_artifact_provider_message(clean_msg)
                if (
                    clean_msg.get("role") == "assistant"
                    and isinstance(clean_msg.get("content"), str)
                ):
                    clean_msg["content"] = strip_command_trace_records(
                        clean_msg["content"]
                    )
                clean_messages.append(clean_msg)

            if not provider:
                provider = self.provider

            # Apply provider-specific KV cache hints
            clean_messages = self._apply_cache_hints(
                clean_messages, provider
            )

            completion_kwargs = {
                "model": provider["model"],
                "messages": clean_messages,
                # "temperature": 0.2,
                "stream": stream,
                # Per-read transport timeout (stall detection at the TCP
                # level), same default as chat().
                "timeout": float(provider.get("request_timeout", 300.0)),
                **(
                    {"temperature": temperature}
                    if temperature is not None
                    else {}
                ),
                **(
                    {"api_base": provider["api_base"]}
                    if "api_base" in provider
                    else {}
                ),
                **(
                    {"api_key": provider["api_key"]}
                    if "api_key" in provider
                    else {}
                ),
                "logger_fn": self.my_custom_logging_fn,
                # disable model tools
                # "tool_choice": "none",
            }

            # Add reasoning effort if requested and supported.
            # The float reasoning_level→effort mapping is INERT here too
            # (async mirror of the chat() cleanup, 2026-11-28): effort
            # reaches the wire only via _resolve_reasoning_effort.

            # Reasoning effort resolution (see chat()).
            effort = self._resolve_reasoning_effort(
                provider, reasoning_effort
            )
            if effort is not None:
                completion_kwargs["reasoning_effort"] = effort
                self.logger.info(
                    f"Requesting '{effort}' reasoning effort for model"
                    f" {provider['model']} (async)"
                )

            self.logger.info(
                "Sending async completion request to model:"
                f" {provider['model']}"
            )
            self.logger.info(
                f"API base: {provider.get('api_base', 'default')}"
            )

            first_deadline = _provider_liveness(provider)[0]
            try:
                if stream:
                    response = await self.acompletion(**completion_kwargs)
                else:
                    # Liveness: same first-token deadline as chat(); a
                    # disabled (0) value waits unboundedly.
                    try:
                        response = await asyncio.wait_for(
                            self.acompletion(**completion_kwargs),
                            first_deadline,
                        )
                    except asyncio.TimeoutError:
                        raise TimeoutError(
                            f"{provider['model']} returned no response"
                            f" within {first_deadline:.0f}s"
                        ) from None
                self.logger.info("Received async response from LLM")

                if stream:
                    self.logger.info("Streaming response enabled")
                    return self._handle_streaming_response(response)
                else:
                    self.logger.info("Got complete response")
                    full_response = self._handle_normal_response(response)
                    # Strip <think> blocks for non-streaming responses
                    cleaned_response = self._strip_think_blocks(full_response)
                    return cleaned_response

            except Exception as e:
                self.logger.error(f"LiteLLM async completion error: {str(e)}")
                # Add more detailed error logging
                if hasattr(e, "response"):
                    self.logger.error(
                        "Response status:"
                        f" {e.response.status_code if hasattr(e.response, 'status_code') else 'unknown'}"
                    )
                    self.logger.error(
                        "Response content:"
                        f" {e.response.text if hasattr(e.response, 'text') else 'unknown'}"
                    )

                # Log the actual message that caused the error
                self.logger.error("chat that caused the error:")
                for i, msg in enumerate(chat_history):
                    role = msg.get("role", "unknown")
                    content = msg.get("content", "")
                    self.logger.error(
                        f"Message {i} (role={role}, length={len(content)}):"
                        f" {content[:200]}..."
                    )

                raise

        except Exception as e:
            self.logger.error(
                f"Unable to get a response from the AI: {str(e)}"
            )
            return ""
