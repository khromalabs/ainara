// Ainara AI Companion Framework Project
// Copyright (C) 2025 Rubén Gómez - khromalabs.org
//
// This file is dual-licensed under:
// 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
//    (See the included LICENSE_LGPL3.txt file or look into
//    <https://www.gnu.org/licenses/lgpl-3.0.html> for details)
// 2. Commercial license
//    (Contact: rgomez@khromalabs.org for licensing options)
//
// You may use, distribute and modify this code under the terms of either license.
// This notice must be preserved in all copies or substantial portions of the code.
//
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
// Lesser General Public License for more details.

/**
 * Com-Ring Interface Design
 * Original concept and implementation by Rubén Gómez for Ainara/Polaris Project
 * Copyright (c) 2025 Rubén Gómez - khromalabs.org
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation; version 2.
 *
 * The Com-Ring interface design is additionally licensed under
 * Creative Commons Attribution 4.0 International License.
 * To view a copy of this license, visit http://creativecommons.org/licenses/by/4.0/
 *
 * When using or adapting this design, please provide attribution:
 * "Com-Ring Interface Design by Rubén Gómez - Ainara/Polaris Project (ainara.app)"
 */

const WhisperSTT = require('../services/stt/whisper');
const VoiceSession = require('../services/voice/session');
const VoiceFSM = require('../framework/voice-fsm');
const ConfigManager = require('../framework/config');
const ConfigHelper = require('../framework/ConfigHelper');
const BaseComponent = require('./base');
const electron = require('electron');

var ipcRenderer = electron.ipcRenderer;
console.log('com-ring.js loaded');

const ERROR_WITH_CALL_TRACE = false

var me;

class ComRing extends BaseComponent {
    constructor() {
        try {
            super();
            me = this;

            /*
             * TODO: REFACTORING PROPOSAL - STATE MACHINE
             * The current implementation relies on multiple boolean flags (isRecording, isProcessingLLM,
             * wakeWordEnabled, etc.) which leads to complex edge cases and race conditions, particularly
             * with audio resource management.
             *
             * Future refactoring should implement a Finite State Machine (FSM) with explicit states:
             * - IDLE: Waiting for input (WakeWord active if enabled)
             * - LISTENING: Active recording (PTT or WakeWord triggered)
             * - PROCESSING: Sending audio/text to LLM
             * - SPEAKING: Playing TTS response
             *
             * This would decouple the UI state from the underlying audio resource management and
             * prevent issues where stopping TTS accidentally kills the microphone input loop.
             */

            this.ignoreIncomingEvents = false;
            this.showInitialMessages = true;
            console.log('ComRing: Initializing constructor');
            this.config = new ConfigManager();
            this.text = null;
            this.memoryEnabled = null;
            this.notificationCount = 0;

            // Add tracking for animations and message queue
            this.pendingAnimations = new Map();  // Track pending animations by message ID
            this.messageQueue = [];              // Queue for combined text and audio messages
            this.isProcessingMessage = false;    // Flag to track if a message is being processed
            this.currentMessageId = null;        // Track the ID of the current message being processed
            this.animationResolvers = new Map(); // Store animation completion resolvers
            this.animationTimeouts = new Map();  // Store animation timeouts
            this.audioTimeouts = new Map();      // Store audio timeouts

            // Get pybridge API endpoint from config
            this.pybridgeEndpoint = this.config.get('pybridge.api_url', 'http://127.0.0.1:8101');
            this.pybridgeEndpoints = {
                chat: `${this.pybridgeEndpoint}/framework/chat`,
                history: `${this.pybridgeEndpoint}/framework/chat/history`,
                notifications: `${this.pybridgeEndpoint}/framework/notifications/status`
            };
            this.isWindowVisible = false;
            this.isProcessingUserMessage = false;
            // #19 item 7: a ChatDisplay draft was stashed into the input
            // history (relayed via main, gated by ui.educationalHints);
            // consumed by showDraftRecoveryHint() on the next window-show.
            this.hasStashedDraft = false;
            // #19 items 3/4: user turns arriving while an exchange is in
            // flight are queued here, never dropped, and dispatched
            // newline-joined when the current answer finishes streaming.
            this.pendingUserMessages = [];
            // Duplicate-send guard (2026-12-28): the transcription turn id
            // whose send decision was already made. One send decision per
            // turn, whatever races the frame delivery. Reset on socket
            // (re)open — the server restarts turn ids per connection.
            this.handledTurnId = null;
            this.keyCheckInterval = null;
            console.log('ComRing: Config manager initialized');
            this.currentView = 'ring';
            this.docFormat = 'text';
            // Document view pin (#19 follow-up): renderer mirror of the
            // main-process authoritative state.
            this.documentPinned = false;
            this.navigatingHistory = false;
            this.isLLMStreaming = false;
            // #19 item 3: TTS playback muted by abort (Escape or implicit
            // voice barge-in). The LLM stream keeps running and text keeps
            // flowing (fast karaoke in ring view, in-document stream in
            // chat-history); cleared on 'completed'.
            this.playbackMuted = false;
            // Renderer-local mirror of the main-process typing-mode flag
            // (ChatDisplayWindow.isTypingMode). Flipped SYNCHRONOUSLY in
            // enterTypingMode()/exitTypingMode() before their IPC round
            // trips, and re-synced from the authoritative
            // 'typing-mode-changed' broadcast: the keydown handler must
            // never gate PTT Space on a stale async read of main's flag —
            // a Space typed right after entering typing mode could beat
            // the set invoke and start a recording over the composer text
            // (post-stage-3 the composer lives in this window, so every
            // keystroke crosses the global keydown handler).
            this.isTypingMode = false;
            // #19 item 3: hold-Esc silence gesture — stops TTS playback
            // and karaoke display for the rest of the exchange.
            this.escapeHoldTimer = null;
            // Ring pointer grammar (ring-press-pointer-grammar.md):
            // hold-to-talk / click-to-type on the ring graphic. ringPress
            // tracks an in-flight pointer press { downAt }; the discard
            // flag swallows the transcription of a mic blip that turns
            // out to be a click (input summon). Release edge: the OS
            // mouse watch polls 'MouseLeft' via ptt-start, same as F1.
            this.ringPress = null;
            this.ringClickDiscard = false;
            // #19 item 3: muted-mode fast karaoke queue — chunks are
            // released to chat-display one at a time, waiting for each
            // reveal to complete (animation-completed backpressure), so
            // the visual stream stays strictly sequential.
            this.mutedStreamQueue = [];
            this.mutedStreamActive = false;
            this.mutedStreamRelease = null;
            // Long-recording transcription hint (#19)
            this.recordingStartedAt = null;
            this.transcriptionHintActive = false;
            // Offload agent progress (#26): a journal label from a spawned
            // digestion agent is on the status line; the first answer
            // chunk or 'completed' clears it.
            this.agentProgressActive = false;
            // Agent run cancel (#35): the com-ring captures the run id
            // from the progress signals — the address the Ctrl+C stop
            // command posts against. agentCancelling freezes the label
            // at 'Cancelling…' until the run actually ends.
            this.agentRunId = null;
            this.agentCancelling = false;
            // Chat-turn cancel (slow-model §2): per-request id sent with
            // /framework/chat — the address Ctrl+C posts to
            // /framework/chat/cancel for plain (non-agent) answers.
            this.currentChatTurnId = null;
            // Set by the chat_cancelled signal; gates the loading-stop
            // status clear so the 'Answer stopped' flash survives until
            // its own timeout, and dies with the exchange on 'completed'.
            this.exchangeCancelled = false;

            this.state = {
                keyPressed: false,
                isRecording: false,
                isAwaitingResponse: false,
                isProcessingLLM: false,
                volume: this.config.get('ring.volume', 0)
            };
            console.log('ComRing: State initialized');
            // VoiceFSM (voice-pipeline.md A3a): single state authority
            // for the voice loop. The flags above become derived mirrors;
            // gating (wake trigger, capture admission) reads the FSM.
            this.fsm = new VoiceFSM();
            this.historyDate = null;
            this.lastMessageTimestamp = null;

            // Setup keyboard shortcut configuration
            // The show key doubles as push-to-talk (voice-pipeline.md
            // A3a/A3b): hidden it summons the UI, while visible it is
            // hold-to-talk (dictating into a draft included). There is no
            // separate PTT key anymore — the legacy `shortcuts.trigger`
            // config key is inert.
            this.showKey = this.config.get('shortcuts.show', 'F1');
            console.log('ComRing: Keyboard shortcuts initialized:', { show: this.showKey });

            this.stt = new WhisperSTT();
            console.log('ComRing: WhisperSTT initialized');

            this.llmClient = null;
            this.setupTranscriptionHandler();
            this.onAnimation = false;

            // Add Wake Word configuration
            this.wakeWordEnabled = this.config.get('wakeword.enabled', false);
            // VoiceSession (voice-pipeline.md A2): owns the unified
            // /audio transport (wake word + dictation). Created when the
            // audio stream initializes; MediaRecorder stays as the frozen
            // dictation fallback for socket outages.
            this.voiceSession = null;
            this._voiceLimitedHintShown = false;

            // VAD Configuration
            this.vadThreshold = 0.30; // Volume threshold (0.0 - 1.0)
            this.silenceStartTimestamp = null;
            this.maxSilenceDuration = 2000; // 2 seconds

            // Media Recorder for the new flow
            this.mediaRecorder = null;
            this.audioChunks = [];

            this.wizardActive = false;

        } catch (error) {
            console.error('ComRing constructor error:', error);
            throw error;
        }
    }

    async connectedCallback(recursion=null) {
        try {
            console.log('ComRing: connectedCallback started');

            console.log('ComRing: Initializing STT');
            // Initialize STT
            // TODO disabled this check as doesn't allow early component load
            // (before services are started)
            // await this.stt.initialize();
            console.log('ComRing: STT initialized');

            // Component is added to the DOM
            this.dispatchEvent(new CustomEvent('com-ring-connected'));
            console.log('ComRing: connected event dispatched');

            const template =
                this.requireTemplate('com-ring-template');
            await this.loadStyles('com-ring.css');

            // Attach template content
            this.shadowRoot.appendChild(template.content.cloneNode(true));

            console.log('ComRing: Looking for ring elements');
            // Get required elements
            this.circle = this.assert(
                this.shadowRoot.querySelector('.ring-circle'),
                'ring-circle element not found'
            );
            console.log('ComRing: Found ring-circle element');
            this.innerCircle = this.assert(
                this.shadowRoot.querySelector('.inner-circle'),
                'inner-circle element not found'
            );
            this.ringContainer = this.assert(
                this.shadowRoot.querySelector('.ring-container'),
                'ring-container element not found'
            );
            this.documentView = this.assert(document.querySelector('document-view'), 'document-view element not found');
            // Render-blob hydration (#26 P2, §6.8): document-view is
            // strictly presentational — it consumes this injected
            // resolver for history-replay frames carrying data-nexus-ref
            // (the live path hydrates here, in the transport owner).
            this.documentView.attachmentFetcher = (blobId) =>
                this.hydrateAttachment(blobId);
            this.llmProviderDisplay = this.assert(
                this.shadowRoot.querySelector('.llm-provider-display'),
                'llm-provider-display element not found'
            );

            this.audioContext = null;
            this.mediaStream = null;
            this.analyser = null;
            this.animationFrame = null;

            this.initializeEventListeners();
            await this.updateLLMProviderDisplay();

            // Initialize Audio Stream immediately if Wake Word is enabled
            if (this.wakeWordEnabled) {
                async function checkPybridgeAndInitializeAudio() {
                    let retries = 0;
                    while (retries < 20) {
                        // console.log('Attempt connection to pybridge health:' + retries);
                        const url = me.config.get('pybridge.api_url') + '/health';
                        // console.log('url: ' + url);
                        try {
                            const response = await fetch(url);
                            // console.log('response');
                            // console.log(response);
                            if (response.ok) {
                                me.initializeAudioStream();
                                break;
                            }
                        } catch (error) {
                            // console.log('RUBEN failed to fetch');
                            console.log(error);
                        }
                        await new Promise(resolve => setTimeout(resolve, 5000));
                        retries++;
                    }
                }
                // Launch parallel process
                setTimeout(() => checkPybridgeAndInitializeAudio(), 10);
            }

            this.emitEvent('ready');

        } catch (error) {
            if (recursion < 10) {
                recursion++;
                // wait two seconds and try again if an error happened
                console.log('ComRing: Attempt ' + recursion + ' in connectedCallback...')
                await new Promise(resolve => setTimeout(resolve, 3000));
                await this.connectedCallback(recursion)
            } else {
                this.showInfo(error, true);
                throw error;
            }
        }
    }


    disconnectedCallback() {
        console.log('ComRing: Disconnecting and cleaning up resources');
        // Clean up when component is removed
        if (this.keyCheckInterval) {
            clearInterval(this.keyCheckInterval);
            this.keyCheckInterval = null;
        }

        // Force cleanup of audio resources
        this.stopRecording();

        // VoiceSession owns the /audio socket — close it with the component
        if (this.voiceSession) {
            this.voiceSession.destroy();
            this.voiceSession = null;
        }
        // VoiceFSM: nothing survives the component
        if (this.fsm) {
            this.fsm.reset('component disconnected');
        }

        // Additional cleanup
        if (this.stt) {
            console.log('Cleaning up STT resources');
            this.stt.cleanup && this.stt.cleanup();
        }

        if (this.mediaStream) {
            console.log('Ensuring media stream is stopped');
            this.mediaStream.getTracks().forEach(track => {
                if (track.readyState === 'live') {
                    track.stop();
                }
            });
            this.mediaStream = null;
        }

        console.log('ComRing: Cleanup complete');
    }

    setMemoryState(enabled) {
        this.memoryEnabled = enabled;
        if (enabled) {
            this.ringContainer.classList.remove('no-memory');
        } else {
            this.ringContainer.classList.add('no-memory');
        }
    }

    _formatProviderName(provider) {
        if (!provider) return '';
        // Take the last part of the path (e.g., "deepseek/deepseek-chat" -> "deepseek-chat")
        const parts = provider.split('/');
        const modelName = parts[parts.length - 1];

        // Capitalize each word separated by a hyphen (e.g., "deepseek-chat" -> "Deepseek-Chat")
        return modelName
            .split('-')
            .map(word => word.charAt(0).toUpperCase() + word.slice(1))
            .join('-');
    }

    async updateLLMProviderDisplay() {
        try {
            const { selected_provider } = await ConfigHelper.getLLMProviders();

            if (selected_provider) {
                const displayName = this._formatProviderName(selected_provider);
                this.llmProviderDisplay.textContent = displayName;
            } else {
                this.llmProviderDisplay.textContent = 'No LLM Provider';
            }
        } catch (error) {
            console.error('Error updating LLM provider display:', error);
            this.llmProviderDisplay.textContent = 'Provider Unknown';
        }
    }

    _formatTokenCount(n) {
        if (n == null || n === undefined) return '?';
        if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
        return String(n);
    }

    async showContextUsage() {
        try {
            const response = await fetch(`${this.pybridgeEndpoints.chat}/context`);
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const data = await response.json();
            const used = this._formatTokenCount(data.used_tokens);
            const window = this._formatTokenCount(data.context_window);
            const pct =
                data.percentage != null ? ` (${data.percentage}%)` : '';
            this.llmProviderDisplay.textContent = `Context: ${used} / ${window}${pct}`;
        } catch (error) {
            console.error('Error fetching context usage:', error);
            this.llmProviderDisplay.textContent = 'Context Unknown';
        }
        this.llmProviderDisplay.classList.add('visible');
        setTimeout(() => {
            this.llmProviderDisplay.classList.remove('visible');
        }, 4000);
    }

    initializeEventListeners() {
        console.log('ComRing: Initializing event listeners');
        console.log('ComRing: Setting up IPC event listeners');

        // Add debug logs for keyboard setup
        console.log('ComRing: Keyboard setup:', {
            modifierKey: this.modifierKey,
            mainKey: this.mainKey
        });

        try {
            console.log('ComRing: Successfully imported electron and got ipcRenderer');
        } catch (error) {
            console.error('ComRing: Failed to get ipcRenderer:', error);
            return;
        }

        // Main-process force-stop for missed keyup events (see #19 item 5):
        // ComRingWindow polls the OS key state while recording and sends this
        // when the physical key is up but no keyup event arrived.
        ipcRenderer.on('stopRecording', () => {
            if (this.state.isRecording) {
                console.log('ComRing: Received stopRecording (forced by key watch)');
                this.stopRecording();
            }
        });

        // A3a dual-role: the show key doubles as hold-to-talk when the UI
        // is focused (main forwards from the global-shortcut callback —
        // the registration swallows the key before any renderer keydown
        // could see it, which is why in-window attempts never worked).
        // Hold semantics without keyup events: the OS key watch polls the
        // held key (ptt-start carries it) and forces the release.
        ipcRenderer.on('trigger-key-press', (event, key) => {
            if (this.state.isRecording) return; // keyboard auto-repeat guard
            this.state.keyPressed = true;
            this.startRecording('ptt', { key });
        });

        // Add window visibility listeners
        ipcRenderer.on('window-show', async () => {
            console.log('ComRing: Received window-show event');
            this.isWindowVisible = true;
            this.showDraftRecoveryHint();
            console.log('window-show: isWindowVisible true');
            var backendConfig;
            try {
                backendConfig = await ConfigHelper.fetchBackendConfig();
            } catch {
                this.showInfo("Couldn't read backend configuration", true);
                this.showInfo("Please reboot the application", true);
            }

            // console.log('MEMORYINFO 1');
            // console.log(JSON.stringify(backendConfig));

            if (this.showInitialMessages &&
                backendConfig &&
                backendConfig.memory &&
                backendConfig.backup) {

                // console.log('MEMORYINFO 2');
                // this.showInfo("MEMORYINFO 2");
                this.memoryEnabled = backendConfig.memory.enabled || false;
                this.setMemoryState(this.memoryEnabled);
                if (this.memoryEnabled === false) {
                    // console.log('MEMORYINFO 3');
                    // this.showInfo("MEMORYINFO 3");
                    this.showInfo("Memory is disabled, to enable type: /memory");
                }
                if (!backendConfig.backup.enabled) {
                    this.showInfo("Backups are disabled. Use Setup Wizard to enable.");
                }
                this.showInitialMessages = false;
            }

            // Check for backup configuration on first show
            // if (this.isFirstShow) {
            //     this.showInfo("MEMORYINFO 2");
            //     this.isFirstShow = false; // Ensure this only runs once
            //     if (!backendConfig?.backup?.enabled) {
            //         this.showInfo("Backups are disabled. Use Setup Wizard to enable.");
            //     }
            //     if (this.memoryEnabled == false) {
            //         this.showInfo("Memory is disabled, to enable type: /memory");
            //     }
            //     this.showInfo("MEMORYINFO 3");
            // }

        });

        ipcRenderer.on('set-memory-state', (event, enabled) => {
            console.log('ComRing: Received set-memory-state event');
            this.setMemoryState(enabled);
        });

        function truncateMiddle(str, maxLength) {
            if (str.length <= maxLength) {
                return str;
            }

            const startLength = Math.ceil((maxLength - 3) / 2);
            const endLength = Math.floor((maxLength - 3) / 2);

            const start = str.substring(0, startLength);
            const end = str.substring(str.length - endLength);

            return start + '...' + end;
        }

        ipcRenderer.on('wizard-status', async (event, wizardStatus) => {
            console.log('ComRing: Setup Wizard is ', wizardStatus);
            this.wizardActive = wizardStatus;
        });

        // Add listener for LLM provider changes
        ipcRenderer.on('llm-provider-changed', async (event, providerName) => {
            console.log('ComRing: LLM provider changed to', providerName);
            await this.updateLLMProviderDisplay();
            if (this.isWindowVisible) {
                // Show provider change notification
                const sttStatus = this.shadowRoot.querySelector('.stt-status');
                sttStatus.innerHTML = `Switched LLM model to:<br><i>${truncateMiddle(providerName, 44)}</i>`;
                sttStatus.classList.add('active2');

                // Hide the message after 4 seconds
                setTimeout(() => {
                    sttStatus.classList.remove('active2');
                    sttStatus.textContent = '';
                    this.updateIdleStatus();
                }, 4000);
            }
        });

        ipcRenderer.on('window-hide', () => {
            console.log('ComRing: Received window-hide event');
            this.isWindowVisible = false;
            // Hide is NOT dismissal: an unpinned document view hides like
            // the ring, but the document SESSION survives it — workspace
            // blocks included — and the next summon restores the expanded
            // surface exactly as it was (main keeps isDocumentView, so
            // bounds and the embedded composer persist too). Only the
            // explicit exits end a session: Esc/Tab back to ring, or
            // closing the last document item ('documentview-empty'). The
            // pin stays an independent opt-in for keeping the window
            // VISIBLE on focus loss, not for preserving content.
            //
            // The old revert-to-ring here is gone: it turned a plain blur
            // into 'the blocks view is lost', forcing the user through
            // chat history to recover a still-alive surface. A duplicate
            // window-hide echo from animateBounds' fixMouse hide/show
            // trick is now a no-op by construction.
            console.log('window-hide: isWindowVisible false');
            if (this.state.isRecording) {
                console.log('Window hidden while recording - stopping recording');
                this.stopRecording();
            }

            // if (this.state.isProcessingLLM) {
            //     this.abortLLMResponse();
            //     this.cleanAudio();
            //     this.state.isAwaitingResponse = false;
            // }

            this.exitTypingMode();

            // Composer unification: no embedded composer to close here —
            // the float's own hide path preserves its draft.

            // TODO Unsure about what to do here
            // if (!this.onAnimation &&
            //     this.currentView === 'document' &&
            //     this.docFormat === "chat-history") {
            //     // auto shrink if on chat-history mode
            //     this.switchToRingView();
            // }
        });

        // #19 item 7: the ChatDisplay renderer stashed a draft on hide
        ipcRenderer.on('draft-stashed', () => {
            this.hasStashedDraft = true;
        });

        ipcRenderer.on('not-on-animation', () => {
            this.onAnimation = false;
        });

        ipcRenderer.on('on-animation', () => {
            this.onAnimation = true;
        });

        ipcRenderer.on('process-typed-message', async (event, message) => {
            this.isProcessingUserMessage = true;

            if (message.trim() === '/history') {
                console.log('Handling /history command');
                if (!this.onAnimation) {
                    await this.fetchAndDisplayChatHistory();
                }
            } else if (message.trim() === '/provider') {
                console.log('Handling /provider command');
                await this.updateLLMProviderDisplay();
                this.llmProviderDisplay.classList.add('visible');
                setTimeout(() => {
                    this.llmProviderDisplay.classList.remove('visible');
                }, 4000);
            } else if (message.trim() === '/context') {
                console.log('Handling /context command');
                await this.showContextUsage();
            } else if (message.trim() === '/documents') {
                if (this.documentView && this.documentView.shadowRoot.querySelector('.document-container').childElementCount > 0 && this.docFormat !== 'chat-history') {
                    this.switchToDocumentView(this.docFormat);
                } else {
                    this.showInfo('No documents to display.');
                }
            } else if (message.trim() === '/help') {
                console.log('Handling /help command');
                await this.showHelp();
            } else if (message.trim() === '/about') {
                console.log('Handling /about command');
                await this.showAbout();
            } else if (message.trim() === '/refresh') {
                console.log('Handling /refresh command');
                ipcRenderer.send('refresh-frontend');
            } else {
                await this.queueOrProcessUserMessage(message, true);
            }
            this.isProcessingUserMessage = false;
        });

        ipcRenderer.on('exit-typing-mode', () => {
            console.log("ComRing: exit typing mode");
            this.exitTypingMode();
        });

        // Add listener for typing mode changes from window
        ipcRenderer.on('typing-mode-changed', (event, isTypingMode) => {
            console.log('ComRing: Typing mode changed to', isTypingMode);
            // Re-sync the synchronous local mirror from the main-process
            // broadcast: covers typing sessions ended from another surface
            // (ChatDisplayWindow blur reset).
            this.isTypingMode = isTypingMode;
            this.fsm.setTypingMode(isTypingMode);
            // Update UI based on typing mode
            this.circle.style.opacity = isTypingMode ? '0.3' : '1';
        });

        // Composer state migration, document→ring half (stage 3): REMOVED
        // with the composer unification — the float never surrenders its
        // state, so there is nothing to adopt on view entry.

        // Layered Tab (A3b follow-up): the floating bar holds keyboard
        // focus while typing in ring mode, so the com-ring window never
        // sees the keydown — the float requests the switch through main
        // and this renderer owns the view logic.
        ipcRenderer.on('composer-tab-switch', async () => {
            console.log('[ViewTrace] composer-tab-switch relay received');
            await this.handleTabSwitch();
        });

        // Composer unification: measure the bar anchor — the exact spot
        // the embedded composer occupied (just below the document frame,
        // column width minus 30px). Main converts content coords to
        // screen coords and re-wraps the float window around that strip.
        ipcRenderer.on('request-float-geometry', () => {
            const anchor = this.documentView.shadowRoot.querySelector('.composer-anchor');
            if (!anchor) return;
            const rect = anchor.getBoundingClientRect();
            ipcRenderer.send('float-geometry:set', {
                x: Math.round(rect.left),
                y: Math.round(rect.top),
                width: Math.round(rect.width),
            });
        });

        // Late stream chunks that crossed the view switch (document-view
        // composer proposal): the sender's view gate in this renderer can
        // lose to the async applyViewMode, so the main process reroutes
        // them here from the hidden float — the in-surface karaoke layer
        // stays the answer's visual trace no matter which window the
        // chunk was first addressed to.
        ipcRenderer.on('llm-stream:document-relay', (e, streamEvent) => {
            const content = streamEvent && streamEvent.content &&
                streamEvent.content.content;
            const text = (content && typeof content.content === 'string')
                ? this.sanitizeText(content.content)
                : '';
            if (!text || !this.documentView) {
                return;
            }
            console.log(`[StreamTrace] rerouted chunk reaching document layer: len=${text.length} messageId=${content.messageId}`);
            this.documentView
                .showStreamReveal(
                    text,
                    content.flags && content.flags.duration,
                    content.messageId
                )
                .then(() => {
                    this.pendingAnimations.set(content.messageId, false);
                })
                .catch(() => {})
                .finally(() => {
                    // Full backpressure parity with the float: re-emit the
                    // same animation-completed event the float's renderer
                    // would have sent for this chunk. Every consumer
                    // releases on it — the queue's animationResolvers AND
                    // the muted fast queue's onCompleted — so rerouted
                    // chunks (unmuted or muted) advance the streams at
                    // reveal pace instead of stalling on watchdogs.
                    if (content.messageId) {
                        ipcRenderer.send('animation-completed', {
                            messageId: content.messageId,
                        });
                    }
                });
        });

        // Listen for document-view becoming empty (all items closed)
        this.documentView.addEventListener('documentview-empty', () => {
            if (!this.onAnimation) {
                this.switchToRingView();
            }
        });

        // Skill panels can ask to close themselves (#28): a panel iframe
        // posts {type: 'ainara:close-documents'} to its parent and we close
        // only the sender's document — other open panels are left alone.
        // When the surface empties, the 'documentview-empty' listener above
        // returns us to the ring view.
        window.addEventListener('message', (e) => {
            const d = e.data;
            if (d && typeof d === 'object' && d.type === 'ainara:close-documents') {
                console.log('ComRing: a skill panel asked to close itself');
                this.documentView.closeDocumentBySource(e.source);
            }
        });

        // Listen for history navigation events from the document-view component
        this.documentView.addEventListener('documentview-history-prev-clicked', () => this.navigateHistory('prev'));
        this.documentView.addEventListener('documentview-history-next-clicked', () => this.navigateHistory('next'));
        this.documentView.addEventListener('documentview-history-today-clicked', () => this.fetchAndDisplayChatHistory());
        this.documentView.addEventListener('documentview-history-date-picked', (e) => this.fetchAndDisplayChatHistory(e.detail.date, false));

        // Consent card decisions (#26 P2): the document-view is strictly
        // presentational; com-ring owns the POST to the one-shot decision
        // endpoint and the resumed system-initiated segment stream.
        this.documentView.addEventListener('documentview-consent-decision', (e) => {
            this.handleConsentDecision(e.detail);
        });

        // File browser picks (docs/architecture/polaris-windowing-model.md,
        // slice 3 interaction model): browsing is a UI activity, not a
        // conversation activity — clicks NEVER send messages, and the
        // composer is never touched while browsing (no focus fight, no
        // overlap: the ChatDisplay input stays hidden until a terminal
        // action). Directory navigation runs out-of-band through the
        // pybridge mechanical browse endpoint; the current-directory
        // chip inside the surface and file rows are the terminal
        // actions that stage a reference and summon typing mode.
        // Escape cancels: nothing was ever staged, so there is nothing
        // to undo.
        this.documentView.addEventListener('documentview-file-pick', (e) => {
            const { path, is_dir } = e.detail || {};
            if (!path) {
                return;
            }
            if (is_dir) {
                // Pure navigation: the pick chip inside the surface
                // always mirrors where the user is.
                this.navigateFileBrowser(path);
                return;
            }
            // Terminal pick: stage the reference into the float — the one
            // input control (composer unification) — and summon typing
            // mode with focus; the user is done picking and will want to
            // type around the reference. The view stays: the browser
            // dissolves by the user's hand, not by the pick.
            ipcRenderer.send('stage-reference', `${path} `);
        });

        // Current-directory chip ('pick where I am'): the terminal
        // action for directories — same staging into the float as a
        // file pick.
        this.documentView.addEventListener('documentview-cwd-pick', (e) => {
            const { path } = e.detail || {};
            if (!path) {
                return;
            }
            ipcRenderer.send('stage-reference', `${path} `);
        });

        // Escape-dismissal (#26): the offer is already dissolved client-
        // side; com-ring only consumes it server-side. Recorded as
        // 'dismiss' — distinct from the No button's 'deny' so the
        // history is honest about what the user did (put it away vs
        // rejected the analysis). Fire-and-forget: if the POST fails,
        // the TTL retires the offer.
        // Pin toggle from the document surface (#19 follow-up): main
        // owns the authoritative state (blur decisions happen there);
        // the echo returns via 'document-pin:state'.
        this.documentView.addEventListener('documentview-pin-toggled', (e) => {
            ipcRenderer.send('document-pin:set', { pinned: e.detail.pinned });
        });

        // Pin state echo: every pin button in the document surface
        // mirrors the main-process value.
        ipcRenderer.on('document-pin:state', (event, pinned) => {
            this.documentPinned = !!pinned;
            this.documentView?.setPinned(this.documentPinned);
        });

        this.documentView.addEventListener('documentview-consent-dismissed', (e) => {
            const { decisionId, token } = e.detail;
            fetch(`${this.pybridgeEndpoint}/consent/${decisionId}`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ token, decision: 'dismiss' }),
            }).catch((err) =>
                console.warn('Consent dismissal consume failed', err)
            );
        });

        // Listen for search events
        this.documentView.addEventListener('documentview-search-requested', async (e) => {
            const query = e.detail.query;
            if (!query) return;

            try {
                // Use the new search endpoint
                const response = await fetch(`${this.pybridgeEndpoints.chat}/search?q=${encodeURIComponent(query)}&limit=20`);
                const data = await response.json();
                if (data.results) {
                    this.documentView.showSearchResults(data.results);
                }
            } catch (err) {
                console.error('Search failed', err);
                this.showInfo('Search failed: ' + err.message, true);
            }
        });

        this.documentView.addEventListener('documentview-search-result-selected', async (e) => {
            const { date, timestamp } = e.detail;
            // Load history for that date, but don't auto-scroll to bottom (pass false)
            await this.fetchAndDisplayChatHistory(date, false);

            // Scroll to the specific message
            // Give the DOM a moment to render the markdown
            setTimeout(() => {
                this.documentView.scrollToTimestamp(timestamp);
            }, 500);
        });

        // Add event listeners for animation events
        ipcRenderer.on('animation-started', (event, data) => {
            console.log('Animation started:', data);
            this.pendingAnimations.set(data.messageId, true);
        });

        ipcRenderer.on('animation-completed', async (event, data) => {
            console.log('Animation completed:', data, 'Current message:', this.currentMessageId);
            this.pendingAnimations.set(data.messageId, false);

            // Resolve the animation promise if it exists
            const resolver = this.animationResolvers.get(data.messageId);
            if (resolver) {
                console.log(`Resolving animation promise for message: ${data.messageId}`);
                resolver();
                this.animationResolvers.delete(data.messageId);
            } else {
                console.warn(`No resolver found for message: ${data.messageId}`);
            }

            // Only try to process the next message if we're not already processing one
            // and this is not for the current message being processed
            if (!this.isProcessingMessage && data.messageId !== this.currentMessageId) {
                console.log('Not currently processing a message, trying to process next one');
                this.processMessageQueue();
            } else {
                console.log('Still processing a message or this is for the current message, not starting next one yet');
            }
        });

        // // Helper function to check if a character is printable
        // function isPrintableChar(key) {
        //     // First check if it's a single character
        //     if (key.length !== 1) return false;
        //
        //     // Get the character code
        //     const charCode = key.charCodeAt(0);
        //
        //     // Check if it's a control character
        //     if (charCode < 32 || // ASCII control characters
        //         (charCode >= 127 && charCode <= 159)) { // Extended ASCII control characters
        //         return false;
        //     }
        //
        //     // Check if it's a printable character
        //     // This includes all Unicode printable characters
        //     return true;
        // }

        // Debug keyboard events
        document.addEventListener('keydown', async (event) => {
            // console.log("EVENT KEYDOWN");
            // console.log(event);

            // Capture the composed path SYNCHRONOUSLY, before any await:
            // Chromium invalidates an event's composed path once
            // synchronous dispatch ends, and this handler awaits
            // get-typing-mode-state before branching — a path read
            // after that await is emptied (target= undefined), which
            // silently defeated the in-surface-editable guard.
            const eventPath = event.composedPath
                ? event.composedPath()
                : [event.target];

            // Ctrl+C stops in-flight work (slow-model §2, generalizing
            // #35): a live agent run when one is active, otherwise the
            // plain chat turn. Escape's playback axis (mute) is
            // untouched — the persistent status-line hint is the
            // discovery surface. Guards keep legitimate copy working: a
            // text selection or an editable focus passes through
            // untouched.
            if (
                (event.ctrlKey || event.metaKey) &&
                !event.altKey &&
                !event.shiftKey &&
                event.key.toLowerCase() === 'c' &&
                (this.state.isProcessingLLM ||
                    this.isProcessingMessage ||
                    this.messageQueue.length > 0)
            ) {
                const inner = event.composedPath
                    ? event.composedPath()[0]
                    : event.target;
                const editable =
                    (inner &&
                        (inner.isContentEditable ||
                            (inner.tagName &&
                                ['INPUT', 'TEXTAREA'].includes(
                                    inner.tagName.toUpperCase()
                                )))) ||
                    (window.getSelection && String(window.getSelection()));
                if (!editable) {
                    event.preventDefault();
                    event.stopPropagation();
                    if (
                        this.agentProgressActive &&
                        this.agentRunId &&
                        !this.agentCancelling
                    ) {
                        this.cancelAgentRun();
                    } else {
                        this.cancelChatTurn();
                    }
                    return;
                }
            }

            if (this.currentView === 'document' && event.key === this.config.get('shortcuts.hide', 'Escape')) {
                // Composer unification: the composer layer lives in the
                // float now — this branch only owns the view-level Esc
                // (exchange mute gesture, view switch on second press).
                if (this.state.isProcessingLLM || this.isProcessingMessage || this.messageQueue.length > 0) {
                    this.onEscapeDuringExchange(event);
                } else if (!event.repeat) {
                    // A pending consent offer (#26) dies first: the
                    // user's hand dismissing it outranks the view switch.
                    if (this.documentView.dismissPendingConsent()) {
                        event.preventDefault();
                        event.stopPropagation();
                        return;
                    }
                    // File browser two-staged Esc (slice 3): while a
                    // filter holds text, Esc clears it instead of
                    // closing the view — the cancel (×) equivalence,
                    // surface-wide (works whichever element is focused).
                    if (this.documentView.clearBrowserFilters()) {
                        event.preventDefault();
                        event.stopPropagation();
                        return;
                    }
                    console.log('Escape in document view: switching back to ring view.');
                    this.switchToRingView();
                }
                event.preventDefault();
                event.stopPropagation();
                return;
            }

            if (event.key === this.config.get('shortcuts.hide', 'Escape')) {
                // console.log("EVENT ESCAPE");
                // Always abort any ongoing LLM response first
                if (this.state.isProcessingLLM || this.isProcessingMessage || this.messageQueue.length > 0) {
                    this.onEscapeDuringExchange(event);
                    event.preventDefault();
                    event.stopPropagation();
                    ipcRenderer.send('com-ring-focus');
                    return;
                } else if (!event.repeat) {
                    // Press-only: auto-repeats of a held Escape must not
                    // hide the UI if the exchange ended mid-hold (#19 item 3)
                    console.log("Escape triggers hide-window-all");
                    this.ignoreIncomingEvents = true;
                    ipcRenderer.send('hide-window-all');
                }
            }

            if (this.isWindowVisible) {
                // Typing-mode gate: the synchronous local mirror wins over
                // the async main-process read — a fetch issued while the
                // summons keystroke's set invoke is still in flight used to
                // come back stale-false and let Space start a recording
                // over the composer text. When the mirror is false we
                // still consult main, which owns external resets.
                const isTypingMode = this.isTypingMode ||
                    await ipcRenderer.invoke('get-typing-mode-state');

                if (event.key === 'Tab' && !event.repeat) {
                    console.log('[ViewTrace] keydown Tab in com-ring');
                    // Tab ALWAYS switches surfaces now (A3b follow-up):
                    // typing mode no longer swallows it, and the live
                    // draft migrates to the other surface's composer via
                    // the composer-state seam — switching while composing
                    // keeps every character. (When the float holds
                    // keyboard focus, Tab arrives via the
                    // 'composer-tab-switch' relay instead — same method.)
                    event.preventDefault();
                    event.stopPropagation();
                    // #19 item 3: view switching is never gated on the window-
                    // resize animation lock — ComRingWindow queues the latest
                    // resize target instead of dropping the switch, so the
                    // gesture can't be silently eaten mid-exchange.
                    await this.handleTabSwitch();
                    return;
                }

                // console.log('ComRing: key detected: ' + event.key);
                // Space is text now: the show key (hidden → summon,
                // visible → hold-to-talk) is the only voice trigger, and
                // it is routed from the main-process global-shortcut
                // callback ('trigger-key-press'), never from renderer
                // keydowns. Removing the old triggerKey branch also stops
                // Space from starting stray recordings when the ring is
                // visible but unfocused.
                if (
                    !isTypingMode &&
                    !this.state.isRecording &&
                    !event.ctrlKey &&
                    // Alt is reserved for in-surface accelerators (e.g. the
                    // consent card's Alt+<letter>, #26) — never a typing prefix
                    !event.altKey &&
                    // don't process control+v
                    ( !(event.key.toLowerCase() === 'v' && event.ctrlKey) ) &&
                    // In-surface editables (the file browser's filter) are
                    // the keyboard anchor: keys typed into them are surface
                    // input, not the any-letter summons — otherwise the
                    // composer hijacks every character. Scan the whole
                    // composed path (captured synchronously above): key
                    // events retarget across the nested shadow roots
                    // (com-ring → document-view).
                    !eventPath.some((el) =>
                        el && (
                            (el.tagName && /^(INPUT|TEXTAREA)$/i.test(el.tagName))
                            || el.isContentEditable
                        )
                    ) &&
                    // Arrow keys never summon from document view: they
                    // belong to the surface's own navigation (e.g. the
                    // file browser list) — landing in the composer on
                    // ArrowDown is a hijack, not a convenience.
                    !(this.currentView === 'document' &&
                        (event.key === 'ArrowUp' || event.key === 'ArrowDown')) &&
                    (
                        // process arrows
                        event.key == "ArrowUp" ||
                        event.key == "ArrowDown" ||
                        // process alphanumeric keys
                        ( event.key.length === 1 && /[a-zA-Z0-9/]/.test(event.key) )
                    )
                ) {
                    // console.log("EVENT KEYDOWN");
                    // Only handle the first keystroke to enter typing mode
                    console.log('[SummonsTrace] any-letter summons fired:',
                        event.key,
                        'target=', eventPath[0]?.tagName);
                    console.log('ComRing: Entering typing mode');
                    // First key + focus change routed per view (stage 3):
                    // the document surface keeps both inside its own window.
                    await this.openComposerWithText(event.key);
                    // Prevent further key handling
                    event.preventDefault();
                }
            }
        });


        // NOTE: no keyup listener — the old trigger-key keyup branch is
        // gone (the show key is the only PTT trigger and its releases
        // never reach the renderer as keyups; the global shortcut
        // swallows them — the OS key watch forces the stop instead, and
        // any leftover hold flag is cleared in stopRecording()). The
        // Escape-hold keyup mirror is retired with the long-press
        // gesture (slow-model §2).

        // Handle click outside
        document.addEventListener('click', (event) => {
            if (event.target === document.body && !this.state.isRecording) {
                console.log('ComRing: Escape pressed - hiding window');
                ipcRenderer.send('hide-window');
            }
        });

        document.addEventListener('paste', async (event) => {
            // Pasting into an in-surface editable (the file browser's
            // filter) belongs to the surface, not the any-letter summons.
            const inner = event.composedPath
                ? event.composedPath()[0]
                : event.target;
            if (inner && inner.tagName &&
                /^(INPUT|TEXTAREA)$/i.test(inner.tagName)) {
                return;
            }
            const isTypingMode = this.isTypingMode ||
                await ipcRenderer.invoke('get-typing-mode-state');
            if (!isTypingMode) {
                const clipboardText = electron.clipboard.readText();
                await this.openComposerWithText(clipboardText);
                event.preventDefault();
            }
        });

        // ------------------------------------------------------------------
        // Ring pointer grammar (ring-press-pointer-grammar.md)
        // ------------------------------------------------------------------
        // One verb — press the ring to talk — plus its companions:
        //   hold          talk (PTT, capture starts NOW)
        //   click         summon the typing input
        //   right-click   the Escape twin (in-flight: mute/stop; idle: leave)
        //   corner toggle history (the Tab twin, separate element below)
        // All DOM-level, all platforms; the release edge rides the OS
        // mouse watch (startPTTKeyWatch polls 'MouseLeft' once ptt-start
        // carries it) exactly as F1's does.
        const RING_CLICK_MAX_MS = 150; // release below = click (summon input)

        this.ringTipEl = this.shadowRoot.querySelector('.ring-tip');
        const showRingTip = (text) => {
            if (!this.ringTipEl || this.state.isRecording) return;
            this.ringTipEl.textContent = text;
            this.ringTipEl.classList.add('visible');
        };
        const hideRingTip = () => {
            if (this.ringTipEl) this.ringTipEl.classList.remove('visible');
        };

        this.circle.addEventListener('mouseenter', () => {
            showRingTip(`Push to talk (${this.showKey}) · Click or press any key to type`);
            // Soft hover glow: the ring answers the hand before the
            // press. Gated to idle — the inner circle's inline opacity
            // IS the volume visualizer while recording, and the loop
            // must own it then.
            if (!this.state.isRecording) {
                this.innerCircle.style.opacity = '0.18';
            }
        });
        this.circle.addEventListener('mouseleave', () => {
            hideRingTip();
            if (!this.state.isRecording) {
                this.innerCircle.style.opacity = '0';
            }
        });

        // Left press: capture starts immediately (the instant visual wake
        // IS the feedback — an accidental press is self-evident and its
        // fast release discards silently). setPointerCapture keeps the
        // release edge ours even if the pointer leaves the element.
        // Synchronous before any await: startRecording sets isRecording
        // and sends ptt-start before its first await (set-state-before-
        // await), so a fast release cannot slip through the gap.
        this.circle.addEventListener('pointerdown', (event) => {
            if (event.button === 2) {
                this._onRingRightPress(event);
                return;
            }
            if (event.button !== 0) return;
            if (this.state.isRecording ||
                this.ringContainer.classList.contains('composer-active')) {
                return;
            }
            event.preventDefault();
            event.stopPropagation();
            try {
                this.circle.setPointerCapture(event.pointerId);
            } catch { /* capture is best-effort; the watch covers release */ }
            hideRingTip();
            this.ringPress = { downAt: Date.now() };
            this.startRecording('ptt', { key: 'MouseLeft' });
        });

        this.circle.addEventListener('pointerup', async (event) => {
            if (event.button === 2) {
                // Right-release: nothing (the Escape-twin branches act at
                // press time — the hold mirror is retired with the
                // long-press gesture, slow-model §2).
                return;
            }
            if (!this.ringPress) return;
            const heldMs = Date.now() - this.ringPress.downAt;
            this.ringPress = null;
            if (heldMs < RING_CLICK_MAX_MS) {
                // Click: summon the typing input; the mic blip is
                // discarded deterministically (ringClickDiscard in the
                // transcription handler) — never an accidental send.
                console.log('Ring pointer: click - summoning typing input');
                this.ringClickDiscard = true;
                if (this.state.isRecording) this.stopRecording();
                this.state.isAwaitingResponse = false;
                this.circle.classList.remove('awaiting');
                this.clearTranscribingHint();
                await this.openComposerWithText('');
            } else if (this.state.isRecording) {
                this.stopRecording();
            }
        });

        this.circle.addEventListener('pointercancel', () => {
            // Drag interference or capture loss: release-without-click —
            // end any capture the press started, never summon.
            this.ringPress = null;
            if (this.state.isRecording) this.stopRecording();
        });

        // The default context menu would fight the right-click verb.
        this.circle.addEventListener('contextmenu', (event) => {
            event.preventDefault();
            event.stopPropagation();
        });

        // Corner toggle: the Tab twin, pointer edition. handleTabSwitch is
        // the exact surface-switch contract Tab uses (ring -> history,
        // history -> ring); the toggle only intercepts in ring/history
        // view (CSS hides it everywhere else).
        const historyToggle = this.shadowRoot.querySelector('.ring-history-toggle');
        if (historyToggle) {
            historyToggle.addEventListener('mouseenter', () => {
                showRingTip('Chat history (Tab)');
            });
            historyToggle.addEventListener('mouseleave', hideRingTip);
            historyToggle.addEventListener('click', async (event) => {
                event.preventDefault();
                event.stopPropagation();
                hideRingTip();
                await this.handleTabSwitch();
            });
        }

        console.log('ComRing: Event listeners initialized');
        console.log('ComRing: Sending ready confirmation to main process');
        ipcRenderer.send('com-ring-ready');
        ipcRenderer.send('comRing-ready');

        ipcRenderer.on('show-help', async () => {
            await this.showHelp();
        });
        ipcRenderer.on('show-about', async () => {
            await this.showAbout();
        });

        // Start polling for notifications every minute
        this.doingNotificationPolling = false;
        this.notificationPollingInterval =
            setInterval(this.notificationPolling, 60000);
    }

    updateIdleStatus() {
        const sttStatus = this.shadowRoot.querySelector('.stt-status');
        if (!sttStatus) return;

        // #19 items 3/4: the exchange status (muted hint, queue count)
        // takes precedence over idle notification text.
        if (this.playbackMuted || this.pendingUserMessages.length > 0)
            return;

        // Check if busy with higher priority states
        // Note: isProcessingLLM is excluded so notifications can show while text streams (after thinking stops)
        const isBusy = this.state.isRecording ||
                       this.isShowingInfo ||
                       this.circle.classList.contains('loading') ||
                       this.circle.classList.contains('skill-active');

        if (isBusy)
            return;

        if (!this.config.get('ui.comringNotifications', false))
            return;
        if (this.notificationCount > 0) {
            ipcRenderer.send('notifications-available', true);
            sttStatus.textContent = `${this.notificationCount} notification${this.notificationCount > 1 ? 's' : ''}`;
            sttStatus.classList.remove('active2', 'active3', 'error');
            sttStatus.classList.add('notification');
        } else {
            ipcRenderer.send('notifications-available', false);
            sttStatus.classList.remove('notification');
            setTimeout(() => {
                sttStatus.textContent = '';
            }, 4000);
        }
    }

    async notificationPolling() {
        if (me.doingNotificationPolling) {
            // avoid re-entry
            return;
        }
        me.doingNotificationPolling = true;
        try {
            console.log(me.pybridgeEndpoints)
            const response = await fetch(me.pybridgeEndpoints.notifications);
            if (response.ok) {
                const data = await response.json();
                // // Send to main process to update tray
                // ipcRenderer.send('update-tray-icon', {
                //     hasNotifications: data.pending
                // });
                // Update local state and UI
                me.notificationCount = data.pending || 0;
                me.updateIdleStatus();
            }
        } catch (e) {
            console.error('Notification Error:', e);
            console.error(e.stack);
        }
        me.doingNotificationPolling = false;
    }


    // #19 items 3/4: user turns arriving while an exchange is in flight are
    // queued, never dropped and never started concurrently. Queued turns are
    // newline-joined and dispatched when the current answer finishes
    // streaming (flush points: processUserMessage tail, TTS queue drain).
    queueUserMessage(text) {
        this.pendingUserMessages.push(text);
        console.log(`User message queued during in-flight exchange (${this.pendingUserMessages.length} pending)`);
        this.updateExchangeStatus();
    }

    async queueOrProcessUserMessage(text, typed = false) {
        if (this.state.isProcessingLLM || this.isProcessingMessage || this.messageQueue.length > 0) {
            this.queueUserMessage(text);
            return;
        }
        await this.processUserMessage(text, typed);
    }

    // Transient exchange status (#19 item 3): muted-state hint while
    // playback is muted and the answer is still streaming; queue count
    // while user turns are waiting. Cleared on 'completed' / flush.
    updateExchangeStatus() {
        const sttStatus = this.shadowRoot.querySelector('.stt-status');
        if (!sttStatus) return;
        const queued = this.pendingUserMessages.length;
        if (!this.state.isProcessingLLM && !this.isProcessingMessage) return;
        if (this.playbackMuted) {
            sttStatus.textContent = queued > 0
                ? `Muted (${queued} queued) — answer continues in background`
                : 'Muted — answer continues in background';
            sttStatus.classList.add('active');
        } else if (queued > 0) {
            sttStatus.textContent = `Queued (${queued}), waiting for response completion...`;
            sttStatus.classList.add('active');
        }
    }

    // #19 item 3: karaoke continues (fast) while playback is muted — the
    // text stream is the clue that the answer is still being produced.
    // Pacing: never slower than the chunk's TTS duration, floored at a
    // brisk reading speed (~30 chars/s, roughly double the ~13 chars/s of
    // natural speech — muted playback should feel faster than listening),
    // bounded to keep tiny chunks from
    // strobing and huge ones from outstaying their welcome.
    fastStreamDuration(content) {
        const text = (content && typeof content.content === 'string')
            ? content.content
            : '';
        const original = content && content.flags && content.flags.duration;
        const byReading = Math.min(5, Math.max(0.25, text.length / 30));
        return Math.min(typeof original === 'number' ? original : Infinity, byReading);
    }

    streamChunkFast(event) {
        const content = event && event.content && event.content.content;
        if (!content) return;
        // #19 item 3: backpressure — one chunk is released to chat-display
        // at a time; the next waits for the previous reveal to complete
        // (animation-completed), mirroring the TTS queue's sequencing.
        this.mutedStreamQueue.push(event);
        this.processMutedStreamQueue();
    }

    processMutedStreamQueue() {
        if (this.mutedStreamActive || this.mutedStreamQueue.length === 0) return;
        const event = this.mutedStreamQueue.shift();
        const content = event.content.content;
        const messageId = content.messageId;
        const fastDuration = this.fastStreamDuration(content);
        // chat-display's karaoke reveal derives its speed from
        // flags.duration, so a compressed duration is the whole trick.
        const fastEvent = JSON.parse(JSON.stringify(event));
        fastEvent.content.content.flags.duration = fastDuration;
        let done = false;
        const finish = () => {
            if (done) return;
            done = true;
            clearTimeout(watchdog);
            ipcRenderer.removeListener('animation-completed', onCompleted);
            this.mutedStreamActive = false;
            this.mutedStreamRelease = null;
            this.processMutedStreamQueue();
        };
        const onCompleted = (evt, data) => {
            if (data && data.messageId === messageId) finish();
        };
        // Watchdog: a lost animation-completed must not stall the stream.
        const watchdog = setTimeout(finish, fastDuration * 1000 + 2000);
        // Document view (document-view composer proposal, stage 2): the
        // fast reveal happens in-surface, same-renderer — no llm-stream
        // round trip, and the reveal promise IS the backpressure signal.
        if (this.currentView === 'document' && this.documentView) {
            // Extract the TEXT, not the chunk object: sanitizeText on the
            // object stringifies to "[object Object]" and the karaoke line
            // renders that garbage. Same shape guard as the relay and the
            // unmuted doc branch.
            const text = (content && typeof content.content === 'string')
                ? this.sanitizeText(content.content)
                : '';
            if (text) {
                this.documentView
                    .showStreamReveal(text, fastDuration, messageId)
                    .then(finish, finish);
                this.mutedStreamActive = true;
                this.mutedStreamRelease = finish;
                return;
            }
            clearTimeout(watchdog);
            finish();
            return;
        }
        ipcRenderer.on('animation-completed', onCompleted);
        this.mutedStreamActive = true;
        this.mutedStreamRelease = finish;
        ipcRenderer.send('llm-stream', fastEvent);
    }

    // Escape while an exchange is in flight: the playback-axis verb
    // (slow-model §2). First press mutes playback for the rest of the
    // exchange — text keeps flowing as silent fast-karaoke and the full
    // answer completes into the record. Further presses are no-ops.
    // Stopping the work itself is Ctrl+C (cancelChatTurn) — the old
    // hold-Esc gesture is retired: "silence the display but keep
    // generating" was a half-measure that read as a stop without being
    // one, and the real stop now exists.
    onEscapeDuringExchange(event) {
        if (event.repeat) return;
        if (this.playbackMuted) {
            console.log('Escape while muted: no-op (Ctrl+C stops the answer)');
            return;
        }
        this.abortLLMResponse();
    }

    /**
     * Ring pointer grammar: right-press on the ring is the Escape twin —
     * identical semantics, pointer edition. Press carries the same
     * branches as the Escape keydown (consent dismiss / filter clear /
     * view switch in document view; mute during an exchange; leave
     * when idle). Pointer events have no auto-repeat, so the
     * event.repeat guards are naturally satisfied.
     */
    _onRingRightPress(event) {
        if (this.currentView === 'document') {
            if (
                this.state.isProcessingLLM ||
                this.isProcessingMessage ||
                this.messageQueue.length > 0
            ) {
                this.onEscapeDuringExchange(event);
                return;
            }
            // A pending consent offer (#26) dies first, then the file
            // browser two-staged Esc — the exact keydown branch order.
            if (this.documentView.dismissPendingConsent()) return;
            if (this.documentView.clearBrowserFilters()) return;
            console.log('Ring right-press: switching back to ring view (Escape twin)');
            this.switchToRingView();
            return;
        }
        if (
            this.state.isProcessingLLM ||
            this.isProcessingMessage ||
            this.messageQueue.length > 0
        ) {
            this.onEscapeDuringExchange(event);
            ipcRenderer.send('com-ring-focus');
            return;
        }
        console.log('Ring right-press: hide-window-all (Escape twin)');
        this.ignoreIncomingEvents = true;
        ipcRenderer.send('hide-window-all');
    }

    async processUserMessage(message, typed = false) {
        console.log('processUserMessage:', message);
        this.ignoreIncomingEvents = false;
        // A new exchange always starts with playback live; a lingering mute
        // can only exist if the previous stream ended without 'completed'.
        this.playbackMuted = false;
        if (!typed) {
            // Show user message in display window
            ipcRenderer.send('transcription-received', message);
        }
        try {
            if (message) {
                // TODO this is not working yet it should retrieve the users' message before the answer is available
                // // Optimistically pull the just-persisted user message into chat-history.
                // // Awaiting before the LLM request starts orders this fetch ahead of the
                // // 'completed' fetch, preventing duplicate appends.
                // if (this.currentView === 'document' && this.docFormat === 'chat-history') {
                //     await this.fetchAndAppendNewChatMessages();
                // }
                await this.processAIResponse(message);
                this.circle.classList.add('faded');
            }
        } catch (error) {
            await this.showInfo('LLM Processing Error in message "' + message + '": ' + error.message, true)
            ipcRenderer.send('llm-error', error.message);
        }
        // VoiceFSM (A3a): the exchange settled (success or error). If a
        // barge-in already restarted a capture, leave the machine alone.
        if (!this.fsm.is('listening') && !this.fsm.isIdle()) {
            this.fsm.toIdle();
        }
        this.state.isAwaitingResponse = false;
        this.circle.classList.remove('awaiting');

        // #19 items 3/4: dispatch user turns queued while this exchange was
        // in flight, newline-joined into a single conversational turn.
        if (this.pendingUserMessages.length > 0) {
            const queued = this.pendingUserMessages.splice(0).join('\n');
            console.log('Flushing queued user messages:', queued);
            // Show the combined turn in the display window
            ipcRenderer.send('transcription-received', queued);
            await this.processUserMessage(queued, true);
        }
    }


    // [NEW] Helper to determine if we should review based on settings and confidence
    shouldReview(text, confidence) {
        const reviewSetting = this.config.get('stt.review', 'on');
        const threshold = this.config.get('stt.smart_send_threshold', 0.80);

        // Legacy boolean support
        if (reviewSetting === 'on')
            return true;
        if (reviewSetting === 'off')
            return false;
        // Smart mode ('auto')
        if (reviewSetting === 'auto') {
            // If we have no confidence data (e.g. OpenAI direct), default to review for safety
            if (confidence === undefined || confidence === null) return true;
            // If confidence is high, skip review
            if (confidence >= threshold) {
                console.log(`Smart Send: Confidence ${confidence.toFixed(2)} >= ${threshold}. Auto-sending.`);
                return false;
            }
            console.log(`Smart Send: Confidence ${confidence.toFixed(2)} < ${threshold}. Reviewing.`);
            return true;
        }

        return true; // Default safe fallback
    }

    setupTranscriptionHandler() {
        this.stt.onTranscriptionResult = (result) =>
            this._handleTranscriptionResult(result);
    }

    // Shared result routing for every STT path (voice transport event,
    // frozen MediaRecorder fallback, whisper remote module callback)
    async _handleTranscriptionResult(result) {
        // Ring click discard (pointer grammar): the press was a click
        // (input summon), not a dictation — its mic blip must never
        // reach the send paths. Deterministic discard, then reset.
        if (this.ringClickDiscard) {
            this.ringClickDiscard = false;
            console.log('Ring press was a click (input summon): discarding mic blip');
            if (!this.fsm.isIdle()) this.fsm.toIdle();
            this.state.isAwaitingResponse = false;
            this.circle.classList.remove('awaiting');
            return;
        }
        this.clearTranscribingHint();

        // Handle both object (new) and string (legacy) formats
        let text = '';
        let confidence = undefined;

        if (typeof result === 'object' && result !== null) {
            text = result.text;
            confidence = result.confidence;
        } else if (typeof result === 'string') {
            text = result;
        }

        if (text && text.trim()) {
            // One-shot per turn (2026-12-28 duplicate-send): a repeated
            // transcription frame for a turn whose send decision was
            // already made must never reach the send paths again. A
            // second handling re-runs queueOrProcessUserMessage with the
            // same text; while the first copy's exchange is in flight it
            // lands in pendingUserMessages and a later flush point
            // re-sends it as its own conversational turn — the observed
            // duplicate (same query POSTed 64s apart, the second exactly
            // at the TTS queue drain). Turn ids are per-connection and
            // restart on reconnect: reset handledTurnId on socket open.
            if (result && typeof result.turn === 'number') {
                if (this.handledTurnId === result.turn) {
                    console.log(`Transcription turn ${result.turn} already dispatched, dropping duplicate frame`);
                    return;
                }
                this.handledTurnId = result.turn;
            }
            // Phase C: remember what this turn appended (the streamed
            // phrases, or the whole-turn text) and its server turn id,
            // so a late `corrected` frame can find and swap its own
            // turn's text in the draft — never a newer turn's.
            this.turnId = result.turn;
            this.turnRawText = text;
            if (this.turnPhrasesStreamed) {
                // Phase B: the phrases already live in the draft —
                // re-routing result.text here would duplicate them. Only
                // the turn-level send decision remains (review modes).
                this.turnPhrasesStreamed = false;
                const streamedSetting = this.config.get('stt.review', 'on');
                const autoSend =
                    streamedSetting === 'off' ||
                    (streamedSetting === 'auto' &&
                     !this.turnDraftOccupiedAtStart &&
                     !this.shouldReview(text, confidence));
                if (autoSend) {
                    // Sent text is dead text (2026-12-28 duplicate-send):
                    // the accumulator draft is cleared NOW, before the
                    // dispatch await — the old order cleared it only after
                    // the whole exchange settled (queueOrProcessUserMessage
                    // resolves when the answer finishes), keeping the
                    // already-sent text alive in the composer for the
                    // exchange's full duration where any second submit
                    // path could re-send it. The content is captured in
                    // `text`; queueOrProcess either dispatches it or
                    // stores it in pendingUserMessages — neither reads
                    // the draft.
                    ipcRenderer.send('exit-typing-mode');
                    this.turnRawText = '';
                    await this.queueOrProcessUserMessage(text);
                }
                this.state.isAwaitingResponse = false;
                if (!this.fsm.isIdle()) this.fsm.toIdle();
                this.circle.classList.remove('awaiting');
                return;
            }
            // A3b accumulator routing (voice-pipeline.md): dictation
            // reaches the composer through its own channel and APPENDS into
            // the draft — typing-key-pressed keeps serving only actual
            // keystrokes, and the replace bug dies with the old relay.
            const setting = this.config.get('stt.review', 'on');
            if (setting === 'off') {
                // 'off': send blind, never review — unchanged behavior
                await this.queueOrProcessUserMessage(text);
            } else if (setting === 'auto') {
                // 'auto': an occupied draft always appends and stays for
                // review; from an empty box the confidence gate decides
                const occupied = await this._draftOccupied();
                if (!occupied && !this.shouldReview(text, confidence)) {
                    await this.queueOrProcessUserMessage(text);
                } else {
                    await this.sendDictationToComposer(text);
                }
            } else {
                // 'on': always review (append into the draft)
                await this.sendDictationToComposer(text);
            }
        } else {
            // Empty transcription - reset state
            console.log('Empty transcription, resetting state');
            if (!this.fsm.isIdle()) this.fsm.toIdle();
            this.state.isAwaitingResponse = false;
            this.circle.classList.remove('awaiting');
        }
    }

    /**
     * Phase B (voice-pipeline.md): a phrase closed by the
     * server-side Silero endpointing lands in the draft IMMEDIATELY —
     * the input visibly fills while the user keeps talking. The FSM
     * stays in LISTENING (the turn is still open, PTT held); only the
     * turn summary (transcription frame) settles it and runs the
     * review/send decision.
     */
    _handleLivePhrase(msg) {
        if (this.ignoreIncomingEvents) return;
        const text = ((msg && msg.text) || '').trim();
        if (!text) return;
        this.turnPhrasesStreamed = true;
        ipcRenderer.send('stt-phrase', text);
        ipcRenderer.send('focus-chat-display');
    }

    /**
     * Phase C (voice-pipeline.md): the server's LLM correction
     * pass finished. Relay the swap to the composer surface — it owns
     * the draft and replaces this turn's raw text only if the draft
     * still holds it verbatim (fail-open: edited, sent or cleared
     * drafts just ignore the frame).
     */
    _handleCorrected(msg) {
        if (this.ignoreIncomingEvents) return;
        const corrected = ((msg && msg.text) || '').trim();
        if (!corrected || !this.turnRawText) return;
        if (msg.turn !== undefined && this.turnId !== undefined &&
            msg.turn !== this.turnId) {
            console.log('[VoiceCorrection] stale corrected frame', msg.turn,
                'vs turn', this.turnId, '- dropped');
            return;
        }
        ipcRenderer.send('stt-corrected', {
            raw: this.turnRawText,
            corrected: corrected,
        });
    }

    /**
     * A3b accumulator: route a dictation result into the active composer
     * surface. The FSM settles here — the voice loop is done, the turn
     * now lives in the input for review/editing.
     */
    async sendDictationToComposer(text) {
        if (!this.fsm.isIdle()) this.fsm.toIdle();
        // Composer unification: dictation always lands in the float —
        // the one input control, whatever view is behind it.
        ipcRenderer.send('stt-phrase', text);
        ipcRenderer.send('focus-chat-display');
        this.state.isAwaitingResponse = false;
        this.circle.classList.remove('awaiting');
    }

    /**
     * 'auto' review mode needs to know whether the draft held
     * pre-existing text before this turn. Queried from the ChatDisplay
     * renderer via main (fail safe: assume occupied).
     */
    async _draftOccupied() {
        try {
            return await ipcRenderer.invoke('get-draft-occupied');
        } catch (err) {
            console.warn('Draft occupancy query failed, assuming occupied:', err);
            return true;
        }
    }



    // NEW: Persistent Audio Stream Initialization
    // TODO Falla lógica ahora esto no se muestra en segunda grabación
    async initializeAudioStream() {
        try {
            if (this.mediaStream) return; // Already initialized

            console.log('ComRing: Initializing persistent audio stream...');
            // DSP flags are config-driven (voice-pipeline.md test 1).
            // Bare `false` values are only `ideal` constraints — Chromium may
            // still run its APM (AEC3) and duck capture after TTS playback.
            // `{exact: false}` forbids it; retry with plain values if the
            // platform rejects the exact form.
            const flag = (v, name) => {
                if (v === false) return { exact: false };
                if (v === true) return true;
                console.warn(`[WakeWordWatch] invalid wakeword.${name}:`, v);
                return true;
            };
            const audioConstraints = {
                channelCount: 1,
                echoCancellation: flag(this.config.get('wakeword.echoCancellation', true), 'echoCancellation'),
                noiseSuppression: flag(this.config.get('wakeword.noiseSuppression', true), 'noiseSuppression'),
                autoGainControl: flag(this.config.get('wakeword.autoGainControl', true), 'autoGainControl')
            };
            console.log('[WakeWordWatch] getUserMedia constraints:', JSON.stringify(audioConstraints));
            try {
                this.mediaStream = await navigator.mediaDevices.getUserMedia({ audio: audioConstraints });
            } catch (err) {
                console.warn('[WakeWordWatch] exact DSP constraints rejected, retrying plain:', err.message);
                this.mediaStream = await navigator.mediaDevices.getUserMedia({
                    audio: {
                        channelCount: 1,
                        echoCancellation: this.config.get('wakeword.echoCancellation', true) === false ? false : true,
                        noiseSuppression: this.config.get('wakeword.noiseSuppression', true) === false ? false : true,
                        autoGainControl: this.config.get('wakeword.autoGainControl', true) === false ? false : true
                    }
                });
            }

            this.audioContext = new AudioContext();
            this.analyser = this.audioContext.createAnalyser();
            this.analyser.fftSize = this.config.get('ring.fftSize', 256);

            const source = this.audioContext.createMediaStreamSource(this.mediaStream);
            source.connect(this.analyser);

            // VoiceSession (A2): unified /audio transport owner — wake
            // word (when enabled) and dictation both ride it. On attach
            // failure: wake word stays down (no parity pretense) and
            // dictation degrades to the frozen MediaRecorder fallback at
            // PTT time.
            this.voiceSession = new VoiceSession({
                pybridgeEndpoint: this.pybridgeEndpoint,
                config: this.config
            });
            this.voiceSession.setMediaStream(this.mediaStream);
            try {
                await this.voiceSession.attach(this.audioContext, source);
                this.voiceSession.connect();
                this._setupVoiceSessionHandlers();
                if (this.wakeWordEnabled) {
                    this.voiceSession.setMode('wakeword');
                }
            } catch (err) {
                console.error('[VoiceSession] attach failed:', err);
                this.voiceSession.destroy();
                this.voiceSession = null;
            }

            // Start visualization loop (runs continuously for VAD)
            this.startVisualizationLoop();

        } catch (error) {
            console.error('Audio Initialization Error:', error);
            this.showInfo('Microphone access failed', true);
        }
    }

    // VoiceSession handlers (voice-pipeline.md A2): com-ring is a
    // subscriber of the unified /audio transport, nothing more. The
    // ScriptProcessorNode wake-word path and the JS downsampleBuffer are
    // retired; the server resamples with soxr (aliasing bug killed).
    _setupVoiceSessionHandlers() {
        const vs = this.voiceSession;

        vs.on('wakeword', (data) => {
            // VoiceFSM is the single wake gate (A3a): one settled state
            // instead of four booleans that could diverge (the stuck-flag
            // failure class)
            if (data.detected &&
                this.fsm.isIdle() &&
                !this.fsm.typingMode &&
                !this.wizardActive
            ) {
                console.log(`WakeWord: Detected (${data.score})`);
                this.triggerWakeWordActivation();
            } else if (data.detected) {
                // [WakeWordWatch] server fired but the client suppressed
                // it; stuck flags swallowing real detections must stay
                // visible.
                console.log(`[WakeWordWatch] server detected (${data.score}) but suppressed: ` +
                    `fsm=${this.fsm.state} typing=${this.fsm.typingMode} wizard=${this.wizardActive}`);
            }
        });

        vs.on('phrase', (msg) => this._handleLivePhrase(msg));

        vs.on('transcription', (result) => this._handleTranscriptionResult(result));

        vs.on('corrected', (msg) => this._handleCorrected(msg));

        vs.on('error', (err) => {
            console.error('[VoiceSession] error:', err.message);
        });

        vs.on('turn_overflow', (info) => {
            console.warn('[VoiceSession] turn overflow:', info.durationMs, 'ms');
            this.showInfo('Voice: turn limit reached (10 min)', true);
            // Finalize the capped turn so its transcription lands and the
            // UI releases instead of waiting forever
            if (this.state.isRecording) {
                this.stopRecording();
            } else {
                this.voiceSession.turnEnd();
                this.voiceSession.setMode(this.wakeWordEnabled ? 'wakeword' : 'off');
            }
        });

        vs.on('state', (s) => {
            if (s.socket === 'open') {
                // Turn ids restart per server connection: a stale
                // handledTurnId from the previous connection would drop
                // the first legitimate turn after a reconnect.
                this.handledTurnId = null;
                if (this.wakeWordEnabled) {
                    this.emitEvent('wakeword-active');
                    ipcRenderer.send('wakeword-status', 'listening');
                }
                // Transport recovered: the limited-voice hint may clear
                this._voiceLimitedHintShown = false;
            } else if (s.socket === 'down' && this.wakeWordEnabled) {
                this.emitEvent('wakeword-inactive');
                ipcRenderer.send('wakeword-status', 'inactive');
            }
            if (s.socket === 'down' && this.state.isRecording) {
                // Mid-turn drop: that turn's audio is lost (the frozen
                // MediaRecorder fallback cannot cover an in-flight turn);
                // reset the UI so the user is not stuck awaiting
                console.warn('[VoiceSession] socket dropped mid-turn, resetting UI');
                this.state.isAwaitingResponse = false;
                this.circle.classList.remove('awaiting');
                this.clearTranscribingHint();
            }
        });
    }

    // NEW: Trigger Activation
    async triggerWakeWordActivation() {
        // 1. Visual Feedback
        this.circle.classList.add('recording'); // Pulse effect
        // 2. Audio Feedback (Generated Beep)
        this.playFeedbackSound();
        // 3. Show Window
        ipcRenderer.send('show-window');
        // 4. Start Recording
        await this.startRecording('wakeword');
    }

    playFeedbackSound() {
        if (!this.audioContext) return;
        const oscillator = this.audioContext.createOscillator();
        const gainNode = this.audioContext.createGain();

        oscillator.connect(gainNode);
        gainNode.connect(this.audioContext.destination);

        oscillator.type = 'sine';
        oscillator.frequency.setValueAtTime(880, this.audioContext.currentTime); // A5
        oscillator.frequency.exponentialRampToValueAtTime(1760, this.audioContext.currentTime + 0.1); // A6

        gainNode.gain.setValueAtTime(0.1, this.audioContext.currentTime);
        gainNode.gain.exponentialRampToValueAtTime(0.01, this.audioContext.currentTime + 0.1);

        oscillator.start();
        oscillator.stop(this.audioContext.currentTime + 0.1);
    }

    // REFACTORED: Start Recording (Uses existing stream)
    // source: 'ptt' (physical trigger key) | 'wakeword' (voice trigger).
    // The main-process key watch (ptt-start) only makes sense for a real
    // keypress — arming it on a wake-word trigger polls a Space that was
    // never pressed and force-stops the recording ~250ms in (verified in
    // the 2026-12-27 electron trace: this was the long-standing wake-word
    // killer).
    async startRecording(source = null, opts = {}) {
        // VoiceFSM admission (A3a): one authority decides whether a
        // capture can start. isRecording below stays as a derived mirror
        // for the not-yet-refactored orchestration code. Rejections are
        // logged, never silent — a wedged machine must be visible in the
        // trace (the 2026-12-28 post-answer PROCESSING wedge showed up
        // as "F1 does nothing" with zero evidence).
        if (!this.fsm.canListen()) {
            console.log(`ComRing: capture rejected by FSM (state=${this.fsm.state})`);
            return;
        }
        if (this.state.isRecording) return;
        // A new user-initiated capture invalidates any pending click-
        // discard (pointer grammar): if the discarded blip's transcription
        // never arrived, a stale flag must not swallow this turn's result.
        this.ringClickDiscard = false;

        // Implicit playback barge-in (#19 item 3): the user starting to
        // speak while the assistant is talking means "stop talking" — mute
        // playback (same semantics as the Escape abort) while the answer
        // keeps streaming. The resulting transcription then flows through
        // the normal queueing policy (items 3/4). Synchronous, before any
        // await, so it cannot race the recording state below.
        if (this.state.isProcessingLLM || this.isProcessingMessage || this.messageQueue.length > 0) {
            this.abortLLMResponse();
        }

        // Flag the recording synchronously, BEFORE any await (#19 item 5):
        // initializeAudioStream() can take hundreds of ms (first use, or after
        // every cleanAudio() when the wake word is off), and a keyup landing
        // inside that window used to be dropped by the isRecording check in
        // the keyup handler - the recording then started with the key already
        // up and stayed stuck. ptt-start also goes out first so the
        // main-process key watch arms while the key is still physically down.
        // Only for real keypresses: a wake-word trigger has no key down and
        // the OS key watch would immediately force-stop the recording.
        this.state.isRecording = true;
        this.recordingStartedAt = Date.now();
        this.fsm.toListening({
            source: source || 'ptt',
            triggerKey: opts.key || null,
        });
        if (source === 'ptt') {
            // Press-and-hold semantics (F1 dual-role and the pointer
            // holds): the VAD auto-stop gate stays closed — the release
            // edge is owned by the OS watch polling the held key/button,
            // not by trailing silence. Set only after admission passed:
            // a rejected capture must not leak the flag into a later
            // wake-word recording (whose endpointing NEEDS the gate open).
            this.state.keyPressed = true;
            ipcRenderer.send('ptt-start', opts.key || null);
        }

        // Ensure audio is initialized
        if (!this.mediaStream) {
            await this.initializeAudioStream();
            if (!this.state.isRecording) {
                // The key was released (and stopRecording ran) while audio
                // was initializing: nothing was captured, so undo the
                // 'awaiting' UI that stopRecording already applied.
                console.log('ComRing: recording aborted during audio init');
                this.state.isAwaitingResponse = false;
                this.circle.classList.remove('awaiting');
                this.clearTranscribingHint();
                return;
            }
        }

        ipcRenderer.send('wakeword-status', 'active'); // Update tray to purple

        this.ignoreIncomingEvents = false;
        this.state.isAwaitingResponse = false;
        this.silenceStartTimestamp = null; // Reset VAD

        // this.circle.classList.remove('faded', 'listening');
        this.circle.classList.remove('faded');
        this.circle.classList.add('recording');
        this.innerCircle.style.opacity = 0;

        try {
            // A2 voice transport (voice-pipeline.md): dictation streams
            // as float32 PCM over the unified /audio socket. The frozen
            // MediaRecorder path is the fallback for a socket outage
            // (§5.1): entered never extended, its known bugs not fixed
            // there, degradation user-visible.
            if (this.voiceSession) {
                const ready = this.voiceSession.isReady()
                    || await this.voiceSession.waitReady(700);
                if (ready) {
                    console.log('Recording via voice transport (/audio)');
                    // Phase B per-turn state: whether phrases stream live
                    // into the draft, and whether the draft was occupied
                    // BEFORE the turn (the 'auto' review decision needs
                    // the pre-turn answer, not the end-state).
                    this.turnPhrasesStreamed = false;
                    this.turnDraftOccupiedAtStart = await this._draftOccupied();
                    this.voiceSession.setMode('dictation');
                    this.voiceSession.turnStart();
                } else {
                    this._startLegacyMediaRecorder();
                }
            } else {
                this._startLegacyMediaRecorder();
            }
            if (this.logWatchMarker) this.logWatchMarker('rec-start');

            // Visuals
            const ringContainer = this.shadowRoot.querySelector('.ring-container');
            ringContainer.style.setProperty('--border-color', 'rgba(255, 255, 255, 1)');
            ringContainer.classList.add('recording-active');

        } catch (error) {
            console.error('Recording Error:', error);
            this.stopRecording();
            // A failed start must never leave the FSM wedged: stopRecording
            // settles it into PROCESSING, but nothing is pending here — a
            // wedged machine silently rejects every further trigger (the
            // F1-auto-repeat + socket-down case, 2026-12-27). Reset hard.
            if (!this.fsm.isIdle() && !this.fsm.is('listening')) {
                this.fsm.reset('recording start failed');
            }
            this.state.isAwaitingResponse = false;
            this.circle.classList.remove('awaiting');
        }
    }

    // Frozen fallback (§5.1): MediaRecorder capture → whisper.js client →
    // POST /framework/stt. Entered only when the voice transport is down,
    // covering PTT dictation ONLY (wake word has no fallback — it stays
    // down during an outage, user-visibly); extended never, its known
    // bugs (e.g. the replace bug) not fixed here.
    _startLegacyMediaRecorder() {
        console.log('Voice transport unavailable - MediaRecorder fallback (voice: limited)');
        if (!this._voiceLimitedHintShown) {
            this._voiceLimitedHintShown = true;
            this.showInfo('Voice: limited mode (transport down)', true);
        }
        console.log('Starting MediaRecorder...');
        this.audioChunks = [];
        this.mediaRecorder = new MediaRecorder(this.mediaStream, { mimeType: 'audio/webm' });

        this.mediaRecorder.ondataavailable = (event) => {
            if (event.data.size > 0) {
                this.audioChunks.push(event.data);
            }
        };

        this.mediaRecorder.onstop = async () => {
            console.log('MediaRecorder stopped, processing audio...');
            const audioBlob = new Blob(this.audioChunks, { type: 'audio/webm' });
            console.log(`[WakeWordWatch] rec blob size=${audioBlob.size}`);

            try {
                const result = await this.stt.transcribe(audioBlob);
                await this._handleTranscriptionResult(result);
            } catch (e) {
                console.error('Transcription failed:', e);
                this.showInfo('Transcription failed', true);
                this._handleTranscriptionResult('');
            }
        };

        this.mediaRecorder.start();
    }

    async enterTypingMode() {
        // If a recording is still in flight (e.g. a previous transcription
        // result opened review mode while the user had already started a
        // second recording), stop the capture first: once focus moves to the
        // ChatDisplay window, Space keyup events no longer reach this window
        // and the recording would stay stuck. Stopping here preserves the
        // audio captured so far and sends it through the normal STT flow.
        if (this.state.isRecording) {
            console.log('enterTypingMode: recording in flight - stopping capture first');
            this.stopRecording();
        }
        this.text = "";
        // Flipped synchronously, BEFORE the IPC round trip
        // (set-state-before-await): keydowns landing while the invoke is
        // in flight must already see typing mode active.
        this.isTypingMode = true;
        this.fsm.setTypingMode(true);
        // Set state in window
        await ipcRenderer.invoke('set-typing-mode-state', true);
        // Update UI
        this.circle.style.opacity = '0.4';
        // Composer unification: the float is the ONLY input control, in
        // every view — typing always opens the floating bar (main
        // re-wraps its window around the document frame's bar strip when
        // document view is active).
        ipcRenderer.send('enter-typing-mode');
    }

    /**
     * Open the input surface for a review/summons payload: always the
     // floating bar now (composer unification — one input control).
     */
    async openComposerWithText(text) {
        await this.enterTypingMode();
        ipcRenderer.send('typing-key-pressed', text);
        ipcRenderer.send('focus-chat-display');
    }

    async exitTypingMode() {
        this.text = "";
        // Cleared synchronously before the round trip (mirror of
        // enterTypingMode); the broadcast re-sync keeps it honest when
        // typing mode ends from another surface.
        this.isTypingMode = false;
        this.fsm.setTypingMode(false);
        // Set state in window
        await ipcRenderer.invoke('set-typing-mode-state', false);
        // Update UI
        this.circle.style.opacity = '1';
        // this.isWindowVisible = true;
        // console.log('exitTypingMode: isWindowVisible true');
        ipcRenderer.send('com-ring-focus');
    }

    // NEW: Helper to stop only the TTS output without killing input resources
    stopTTSPlayback() {
        if (this.currentAudio) {
            if (this.logWatchMarker) this.logWatchMarker('tts-abort');
            // VoiceFSM: playback aborted, the LLM stream may still be
            // running (barge-in / hold-Esc) — back to PROCESSING. Guarded:
            // aborts can also land on idle paths (history replay).
            if (this.fsm.is('speaking')) {
                this.fsm.toProcessing();
            }
            this.closeTTSAudioContext(this.currentAudio);
            this.currentAudio.pause();
            this.currentAudio.src = '';
            this.currentAudio = null;
        }
    }

    // Each streamed TTS message gets its own AudioContext (for the ring visualization).
    // These were never being closed, so every spoken message during a conversation
    // leaked one open AudioContext (and its OS-level audio stream) for the life of the
    // renderer. In long conversations this eventually exhausts the audio device/
    // WebAudio renderer's concurrent stream limit and playback silently fails
    // ("The AudioContext encountered an error from the audio device or the WebAudio
    // renderer"). Call this whenever a given audio element is done being used
    // (ended, errored, timed out, replaced, or discarded unplayed).
    closeTTSAudioContext(audio) {
        if (audio && audio._ttsAudioContext) {
            const ctx = audio._ttsAudioContext;
            audio._ttsAudioContext = null;
            if (ctx.state !== 'closed') {
                ctx.close().catch(err => console.error('Error closing TTS AudioContext:', err));
            }
        }
    }

    // REFACTORED: Clean Audio (Don't kill context if Wake Word is on)
    cleanAudio() {
        if (this.keyCheckInterval) {
            clearInterval(this.keyCheckInterval);
            this.keyCheckInterval = null;
            console.log('Cleared key check interval');
        }

        // Clean up audio visualization
        if (this.animationFrame) {
            console.log('Canceling animation frame');
            cancelAnimationFrame(this.animationFrame);
            this.animationFrame = null;
        }

        // Clean up current audio
        this.stopTTSPlayback();

        // Only fully kill audio if we are destroying the component or disabling wake word
        if (!this.wakeWordEnabled) {
            // Cleanup analyser node
            if (this.analyser) {
                console.log('Cleaning up analyser node');
                this.analyser.disconnect();
                this.analyser = null;
            }

            // Enhanced MediaStream cleanup
            if (this.mediaStream) {
                console.log('MediaStream cleanup starting');
                try {
                    const tracks = this.mediaStream.getTracks();
                    console.log(`Found ${tracks.length} tracks to clean up`);

                    tracks.forEach((track, index) => {
                        console.log(`Track ${index}: kind=${track.kind}, state=${track.readyState}, enabled=${track.enabled}`);
                        track.stop();
                        console.log(`Track ${index} stopped, new state=${track.readyState}`);
                    });

                    this.mediaStream = null;
                    console.log('MediaStream cleanup completed');
                } catch (error) {
                    console.error('Error during MediaStream cleanup:', error);
                }
            }

            // Enhanced AudioContext cleanup
            if (this.audioContext) {
                console.log(`AudioContext cleanup starting (current state: ${this.audioContext.state})`);
                try {
                    this.audioContext.close().then(() => {
                        console.log('AudioContext closed successfully');
                    }).catch(error => {
                        console.error('Error closing AudioContext:', error);
                    });
                } catch (error) {
                    console.error('Error during AudioContext cleanup:', error);
                } finally {
                    this.audioContext = null;
                }
            }
        }
        // If Wake Word is enabled, we keep the stream/context alive!
    }


    // REFACTORED: Stop Recording
    stopRecording() {
        if (!this.state.isRecording) return;
        console.log('Stopping recording...');
        this.state.isRecording = false;
        // A hold started via the show-key dual role never sees a keyup
        // (the global shortcut swallows it) — clear the hold flag here so
        // the VAD auto-stop gate cannot stay stuck closed.
        this.state.keyPressed = false;
        // VoiceFSM (A3a): capture over, outcome pending (transcription
        // flight / LLM exchange) — wake gating reads this state.
        this.fsm.toProcessing();
        ipcRenderer.send('ptt-stop');

        // Close the voice-transport turn (A2) or stop the frozen fallback
        if (this.voiceSession && this.voiceSession.turnActive) {
            this.voiceSession.turnEnd();
            this.voiceSession.setMode(this.wakeWordEnabled ? 'wakeword' : 'off');
        } else if (this.mediaRecorder && this.mediaRecorder.state !== 'inactive') {
            this.mediaRecorder.stop();
            if (this.logWatchMarker) this.logWatchMarker('rec-stop');
        }

        // UI Updates
        const ringContainer = this.shadowRoot.querySelector('.ring-container');
        ringContainer.classList.remove('recording-active');
        this.circle.classList.remove('recording');
        this.circle.classList.add('awaiting');

        this.state.isAwaitingResponse = true;
        this.maybeShowTranscribingHint();
        this.innerCircle.style.opacity = 0;

        // Resume Wake Word Listening state (if enabled)
        if (this.wakeWordEnabled) {
            // this.circle.classList.add('listening');
            ipcRenderer.send('wakeword-status', 'listening');
        } else {
            ipcRenderer.send('wakeword-status', 'inactive');
        }
    }

    // REFACTORED: Visualization & VAD Loop
    // TODO Not showing 2nd time
    startVisualizationLoop() {
        // Ensure we don't start multiple loops
        if (this.animationFrame) {
            cancelAnimationFrame(this.animationFrame);
        }

        const bufferLength = this.analyser.frequencyBinCount;
        const dataArray = new Uint8Array(bufferLength);

        const update = () => {
            // console.log("startVisualizationLoop 1")
            if (!this.analyser) {
                // Skip logic but run again
                this.animationFrame = requestAnimationFrame(update);
                return;
            }

            // console.log("startVisualizationLoop PROCESSING")

            this.analyser.getByteFrequencyData(dataArray);
            const average = dataArray.reduce((a, b) => a + b) / bufferLength;
            const volume = Math.pow(average / 255, 0.4); // Normalize 0-1

            // 1. Update Visuals
            if (this.state.isRecording) {
                const finalOpacity = volume < 0.4 ? 0 : Math.min(1, volume * 1.2);
                this.innerCircle.style.opacity = finalOpacity;
            }

            // 2. VAD Logic (Auto-stop on silence)
            if (this.state.isRecording && !this.state.keyPressed) {
                if (volume < this.vadThreshold) {
                    if (this.silenceStartTimestamp === null) {
                        this.silenceStartTimestamp = Date.now();
                        // VoiceFSM: trailing-silence wait begins
                        // (mechanical mapping of today's energy-VAD
                        // endpointing; Phase B moves it server-side)
                        this.fsm.toEndpointing();
                    } else {
                        const silenceDuration = Date.now() - this.silenceStartTimestamp;
                        if (silenceDuration > this.maxSilenceDuration) {
                            console.log(`VAD: Silence detected (${silenceDuration}ms), stopping recording.`);
                            this.stopRecording();
                        }
                    }
                } else {
                    // Speech resumed before the endpoint fired
                    if (this.fsm.is('endpointing')) {
                        this.fsm.toListening({ source: this.fsm.source });
                    }
                    this.silenceStartTimestamp = null;
                }
            } else {
                this.silenceStartTimestamp = null;
            }

            this.animationFrame = requestAnimationFrame(update);
        };
        update();
    }


    updateVisualization(type, volume) {
        if (type === 'mic') {
            // User's microphone volume affects inner circle
            const finalOpacity = volume < 0.4 ? 0 : Math.min(1, volume * 1.2);
            this.innerCircle.style.opacity = finalOpacity;
        } else if (type === 'tts') {
            // TTS volume affects outer ring glow
            const ringCircle = this.shadowRoot.querySelector('.ring-circle');
            if (volume > 0.1) {  // Only show effect if volume is significant
                ringCircle.classList.add('tts-active');
            } else {
                ringCircle.classList.remove('tts-active');
            }
        }
    }

    async processAIResponse(userInput) {
        // Reset ignore flag when starting new request
        this.ignoreIncomingEvents = false;
        // A new exchange always starts with playback live; a lingering mute
        // can only exist if the previous stream ended without 'completed'.
        this.playbackMuted = false;
        // Drop any muted-stream backlog from a previous exchange (#19 item 3)
        this.mutedStreamQueue = [];
        // Consent-card remnants (#26 P2): a follow-up user message is
        // the moment resolved/dead cards (answered, Esc'd, expired)
        // dissolve — pending offers are never touched here.
        this.documentView.sweepResolvedConsentCards();
        // The user turn of the exchange — echoed into an open chat-history
        // view immediately, since the persisted pair only lands on
        // 'completed' (#19 item 3).
        this.exchangeUserTurn = '';
        this.exchangeCancelled = false;
        this.state.isProcessingLLM = true;
        // Per-turn cancellation address (slow-model §2): the client
        // generates the id so the Ctrl+C stop command posts against a
        // known address even while the keep-alive stream runs.
        this.currentChatTurnId = crypto.randomUUID();
        if (this.currentView === 'document' && this.docFormat === 'chat-history') {
            this.documentView.appendUserTurn(userInput);
        }
        try {
            const response = await fetch(this.pybridgeEndpoints.chat, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify({
                    message: userInput,
                    use_tts: true,
                    turn_id: this.currentChatTurnId
                })
            });

            // Refresh notifications immediately as they were likely consumed by this request
            if (this.notificationCount > 0) {
                this.notificationPolling();
            }

            const reader = response.body.getReader();
            const decoder = new TextDecoder();
            let buffer = '';

            while (true) {
                // Check if processing was aborted
                if (!this.state.isProcessingLLM) {
                    reader.cancel();
                    break;
                }

                const {value, done} = await reader.read();
                if (done) break;

                buffer += decoder.decode(value, {stream: true});
                const lines = buffer.split('\n');
                buffer = lines.pop();

                for (const line of lines) {
                    if (line.trim()) {
                        const event = JSON.parse(line);
                        await this.handleEvent(event);
                    }
                }
            }
        } catch (error) {
            // A renderer exception here is what strands the 'Answering'
            // badge and the ring states: 'completed' never runs after a
            // throw inside the stream loop, so log the throw with a tag
            // — the red showInfo alone disappears in seconds.
            console.error('[Agent] processAIResponse stream loop failed:', error);
            // await this.showError(event.content.message + " " + error);
            await this.showInfo(error, true);
            this.state.isProcessingLLM = false;
        } finally {
            this.state.isProcessingLLM = false;
            // The cancel address dies with the turn
            this.currentChatTurnId = null;
            // The transient user-turn echo is superseded by the persisted
            // history
            this.exchangeUserTurn = '';
            // this.window.focus();
        }
    }

    /**
     * Consent-card decision handler (#26 P2). Posts the one-shot decision
     * token to PyBridge; on approval the response is the resumed
     * digestion as a system-initiated NDJSON segment, fed through the
     * regular handleEvent machinery (loading signals, agent progress,
     * streaming text, completed). Consent authority is this click — a
     * spoken "yes" never reaches this path.
     */
    async handleConsentDecision({ decisionId, token, decision }) {
        if (this.state.isProcessingLLM) {
            // Another exchange owns the stream; the decision token stays
            // valid until its TTL — the user can click again after it.
            this.showInfo('Please wait for the current exchange to finish.');
            this.documentView.updateConsentCard(decisionId, 'pending');
            return;
        }
        this.state.isProcessingLLM = true;
        if (decision === 'deny') {
            // The decision is made: the card's job is done. The
            // receipt lives in the conversation now — the decision-
            // record pill — not on the card (#26 P2). The POST still
            // consumes the offer server-side; if it fails, the TTL
            // retires it. When the offer was live, the denial streams
            // back as a system-initiated segment (#37): the free
            // bounded feedback comment (or just silence on generation
            // failure — the record is persisted server-side either
            // way).
            this.documentView.removeConsentCard(decisionId);
        } else {
            this.documentView.updateConsentCard(decisionId, 'started');
        }
        try {
            const response = await fetch(
                `${this.pybridgeEndpoint}/consent/${decisionId}`,
                {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ token, decision }),
                }
            );
            const contentType = response.headers.get('content-type') || '';
            if (!response.ok || contentType.includes('application/json')) {
                const body = await response.json().catch(() => ({}));
                // A denial never reads "expired": the user's act is
                // the answer, whatever state the token was in.
                const expired =
                    (body.status === 'expired' || response.status === 410) &&
                    decision !== 'deny';
                this.documentView.updateConsentCard(
                    decisionId,
                    expired ? 'expired' : 'denied'
                );
                if (decision !== 'deny' && !expired) {
                    this.showInfo('The analysis could not be started.', true);
                }
                return;
            }
            // The offer was honored or explicitly denied: the card has
            // no further role and dissolves now; agent progress (com-
            // ring status) and the streamed segment are the feedback
            // from here (#26 P2; denial feedback #37). A second
            // removeConsentCard for deny is a no-op — the card went
            // away before the POST.
            this.documentView.removeConsentCard(decisionId);
            // Streamed resumed segment — same event shapes as a chat turn.
            const reader = response.body.getReader();
            const decoder = new TextDecoder();
            let buffer = '';
            while (true) {
                if (!this.state.isProcessingLLM) {
                    reader.cancel();
                    break;
                }
                const { value, done } = await reader.read();
                if (done) break;
                buffer += decoder.decode(value, { stream: true });
                const lines = buffer.split('\n');
                buffer = lines.pop();
                for (const line of lines) {
                    if (line.trim()) {
                        const event = JSON.parse(line);
                        await this.handleEvent(event);
                    }
                }
            }
        } catch (error) {
            console.error('[Consent] decision failed:', error);
            this.showInfo(error, true);
            this.documentView.updateConsentCard(decisionId, 'expired');
        } finally {
            this.state.isProcessingLLM = false;
        }
    }

    async showInfo(info, isError = false) {
        if (ERROR_WITH_CALL_TRACE) {
            let callstack = null;
            try {
                throw new Error('Stack Trace');
            } catch (e) {
                callstack = e.stack;
            }
            console.error('Info:', info, callstack);
        }
        if (isError) {
            ipcRenderer.send('chat-error', info.toString());
        }

        // Create error queue if it doesn't exist
        if (!this.infoQueue) {
            this.infoQueue = [];
            this.infoQueueIndex = 0;
            this.isShowingInfo = false;
        }

        // Add info to queue
        this.infoQueueIndex++;
        if (isError) {
            this.infoQueue.push(
                "Error #" +
                this.infoQueueIndex +
                ": " +
                info.toString()
            );
        } else {
            this.infoQueue.push(info.toString());
        }

        // Start processing the queue if not already doing so
        if (!this.isShowingInfo) {
            this.processInfoQueue();
        }
    }

    async processInfoQueue() {
        // If queue is empty or already showing an error, return
        if (this.infoQueue.length === 0 || this.isShowingInfo) {
            return;
        }

        // Set flag to indicate we're showing an error
        this.isShowingInfo = true;

        // Get the next error from the queue
        const infoMessage = this.infoQueue.shift();
        let isError = infoMessage.startsWith("Error #")

        // Show the info message/error
        const sttStatus = this.shadowRoot.querySelector('.stt-status');
        sttStatus.innerHTML = infoMessage;
        if (isError) {
            sttStatus.classList.add('active3');
        } else {
            sttStatus.classList.add('active2');
        }

        // Keep the message visible by refreshing it periodically
        const refreshInterval = 1000; // 1 second
        const totalDuration = 4000;   // 5 seconds total
        const refreshCount = Math.floor(totalDuration / refreshInterval);

        // Use a single interval instead of multiple timeouts
        let count = 0;
        const intervalId = setInterval(() => {
            count++;
            // Refresh the message
            const sttStatus = this.shadowRoot.querySelector('.stt-status');
            sttStatus.innerHTML = infoMessage;
            if (isError) {
                sttStatus.classList.add('active3');
            } else {
                sttStatus.classList.add('active2');
            }

            // If we've reached the desired duration, clean up
            if (count >= refreshCount) {
                clearInterval(intervalId);
                if (isError) {
                    sttStatus.classList.remove('active3');
                } else {
                    sttStatus.classList.remove('active2');
                }
                this.isShowingInfo = false;

                // Process next error in queue if any
                if (this.infoQueue.length > 0) {
                    setTimeout(() => this.processInfoQueue(), 100);
                } else {
                    this.updateIdleStatus();
                }
            }
        }, refreshInterval);
    }

    async showHelp() {
        const helpTitle = 'Help & Shortcuts';
// - **/refresh**: Refresh the frontend application.
        const helpContent = `
### Keyboard Shortcuts
- **${this.showKey}**: Show the UI (when hidden) · Hold to record your voice (when the UI is up).
- **Tab**: Toggle between Ring and Document Mode chat history view.
- **Escape**: Abort current action, hide Polaris, in document view exit view."
- **ArrowUp** / **ArrowDown**: Navigate command history in typing mode.
- **Control+v**: Paste clipboard content on input control.
- **Typing mode**: Type any letter/number key to bring up the text input control, press **Escape** to close it.
### Commands
- **/browser**: Show file browser UI.
- **/compact**: Condense the current session into a summary, keeping the last two exchanges.
- **/context**: Show current context window usage.
- **/documents**: Switch to the document view.
- **/help**: Shows this help message.
- **/history**: View your chat history.
- **/memory**: Toggle conversation memory on.
- **/nomemory**: Toggle conversation memory off.
- **/provider**: Show the current LLM provider.
- **/reloadcapabilities**: Hot reload system capabilities (skills).
### Tips
- Click the tray icon (left button) to toggle visibility.
- You can switch to another application while typing in the input control and recover your edited text later with the arrow up key.
        `.trim().replace(/^\s+/gm, '');

        this.switchToDocumentView('help');
        this.documentView.clear();
        this.documentView.addDocument(helpContent, 'help', helpTitle);
    }

    async showAbout() {
        const helpTitle = 'About Ainara Polaris';
        // Live app version from the main process (package.json) — do NOT read
        // setup.version from the config, which only records the app version at
        // wizard completion and goes stale between releases.
        const appVersion = await ipcRenderer.invoke('app:get-version');
        const helpContent = `
### About Ainara Polaris v${appVersion} (beta)
Copyright 2025-2026 &copy; Rubén Gómez - https://khromalabs.org
Visit our project site at: https://ainara.app
        `.trim().replace(/^\s+/gm, '');

        this.switchToDocumentView('help');
        this.documentView.clear();
        this.documentView.addDocument(helpContent, 'help', helpTitle);
    }

    async fetchAndAppendNewChatMessages() {
        // TODO: This method is not safe against concurrent invocations.
        // If a new exchange starts while one is already pending, two fetches can
        // both append the same user message. Serialize calls by chaining on a
        // this._appendChain promise; each queued call should read the freshest
        // lastMessageTimestamp when its turn runs.
        if (!this.lastMessageTimestamp) {
            console.log('No last message timestamp, skipping append.');
            return;
        }

        try {
            const url = `${this.pybridgeEndpoints.history}?since=${this.lastMessageTimestamp}`;
            const response = await fetch(url);

            if (!response.ok) {
                console.error(`Failed to fetch new messages: ${response.status}`);
                return;
            }

            const data = await response.json();

            if (data.error) {
                console.error('Error fetching new messages:', data.error);
                return;
            }

            const historyContent = data.history ? data.history.substring(data.history.indexOf('\n')).trim() : '';

            console.log(`[DocTrace] fetchAndAppend: got ${data.history ? data.history.length : 0} chars, appending=${historyContent ? historyContent.length : 0} chars`);

            if (historyContent) {
                this.documentView.appendDocumentContent(historyContent, 'chat-history');
                this.lastMessageTimestamp = data.last_timestamp; // Update timestamp
            }
        } catch (error) {
            console.error('Error fetching new chat messages:', error);
        }
    }

    async fetchAndDisplayChatHistory(date = null, scrollBottom = true) {
        try {
            const sttStatus = this.shadowRoot.querySelector('.stt-status');
            sttStatus.textContent = 'Loading chat history...';
            sttStatus.classList.add('active');

            const url = date
                ? `${this.pybridgeEndpoints.history}?date=${date}`
                : this.pybridgeEndpoints.history;

            const response = await fetch(url);

            if (!response.ok) {
                throw new Error(`Failed to fetch history: ${response.status}, is memory enabled?`);
            }

            const data = await response.json();

            if (data.error) {
                throw new Error(data.error);
            }

            // Check if the history content exists beyond just a potential header
            const historyContent = data.history ? data.history.substring(data.history.indexOf('\n')).trim() : '';

            if (historyContent) {
                this.historyDate = data.date;
                this.lastMessageTimestamp = data.last_timestamp;
                this.switchToDocumentView('chat-history');
                this.documentView.clear();
                this.documentView.addDocument(
                    data.history,
                    'chat-history',
                    ' ',
                    scrollBottom
                );
                this.documentView.updateNavControls({
                    prev: data.has_previous,
                    next: data.has_next,
                    date: this.historyDate
                });
                // #19 item 3: the document now exists — echo the user turn
                // and restore the "Answering" badge (clear() above wipes
                // anything set before the reload).
                this.mirrorUserTurnToDocument();
                if (this.isLLMStreaming) {
                    this.documentView.setStreamingActive(true);
                }
                sttStatus.classList.remove('active');
                sttStatus.textContent = '';
                this.updateIdleStatus();
            } else {
                // If no history, just show a message and don't switch view
                sttStatus.textContent = 'No chat history for this day.';
                this.lastMessageTimestamp = null;
                setTimeout(() => {
                    sttStatus.classList.remove('active');
                    sttStatus.textContent = '';
                    this.updateIdleStatus();
                }, 4000);
            }
        } catch (error) {
            console.error('Error fetching chat history:', error);
            const sttStatus = this.shadowRoot.querySelector('.stt-status');
            sttStatus.textContent = `Error: ${error.message}`;
            sttStatus.classList.add('active', 'error');

            setTimeout(() => {
                sttStatus.classList.remove('active', 'error');
                sttStatus.textContent = '';
            }, 3000);
        }
    }


    async navigateHistory(direction) {
        if (this.navigatingHistory) {
            // prevent reentry
            return;
        }
        this.navigatingHistory = true;
        if (this.currentView != 'document') {
            this.navigatingHistory = false;
            return;
        }
        if (!this.historyDate) {
            this.navigatingHistory = false;
            return;
        }

        // The 'T12:00:00Z' avoids timezone-related date change issues
        const currentDate = new Date(`${this.historyDate}T12:00:00Z`);

        if (direction === 'prev') {
            currentDate.setUTCDate(currentDate.getUTCDate() - 1);
        } else {
            currentDate.setUTCDate(currentDate.getUTCDate() + 1);
        }

        const newDateStr = currentDate.toISOString().split('T')[0];
        await this.fetchAndDisplayChatHistory(newDateStr, false);
        this.navigatingHistory = false;
    }

    // #19 item 3: echo the current exchange's user turn into a freshly
    // loaded chat-history document — the persisted pair only lands on
    // 'completed', and without this the user's message is invisible for
    // the whole streaming period.
    mirrorUserTurnToDocument() {
        if (this.exchangeUserTurn) {
            this.documentView.appendUserTurn(this.exchangeUserTurn);
        }
    }

    /**
     * Mechanical navigation for the file browser (slice 3): out-of-band
     * fetch through the pybridge passthrough — no turn, no synthesis,
     * no history write. The listing updates the single live surface in
     * place; failures surface as the mechanical error line (the staged
     * reference stays truthful — the click did happen).
     */
    async navigateFileBrowser(path) {
        try {
            const response = await fetch(
                `${this.pybridgeEndpoint}/framework/browse`,
                {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ path }),
                }
            );
            const listing = await response.json();
            if (!listing || listing.success !== true) {
                this.showInfo(
                    (listing && listing.error) || 'Could not browse that'
                        + ' directory.',
                    true
                );
                return;
            }
            if (
                this.currentView !== 'document'
                || this.docFormat !== 'filebrowser'
            ) {
                this.switchToDocumentView('filebrowser');
            }
            this.documentView.addDocument(
                listing,
                'filebrowser',
                listing.cwd
            );
        } catch (err) {
            console.error('File browser navigation failed:', err);
            this.showInfo('Could not browse that directory.', true);
        }
    }

    switchToDocumentView(format) {
        console.log(`[ViewTrace] switchToDocumentView: ${this.currentView} -> document/${format}, streaming=${this.isLLMStreaming}, muted=${this.playbackMuted}`);
        this.currentView = 'document';
        this.docFormat = format;
        if (format === 'chat-history' && this.isLLMStreaming) {
            // "Answering" badge in the document view while the answer
            // streams — the floating lines carry the text itself (#19 item 3)
            this.documentView.setStreamingActive(true);
        }
        if (format != 'chat-history') {
            // ensure we don't mix content windows with chat-history windows
            this.documentView.closeChatHistory();
        }
        ipcRenderer.send('set-view-mode', { view: 'document' });
        this.ringContainer.classList.add('document-view');
        // Corner toggle gating: only the history surface keeps it visible
        // (bidirectional Tab twin there); other surfaces belong to reading.
        this.ringContainer.classList.toggle('history-view', format === 'chat-history');
        this.documentView.show();
    }

    /**
     * Layered Tab (A3b follow-up): the surface-switch gesture, shared by
     * the com-ring keydown path AND the 'composer-tab-switch' relay (the
     * float holds keyboard focus while typing in ring mode, so its Tab
     * arrives through main). Ring -> document fetches the chat history
     * surface; document -> ring migrates the composer draft on the way
     * out (switchToRingView).
     */
    async handleTabSwitch() {
        console.log(`[ViewTrace] handleTabSwitch entry, currentView=${this.currentView}`);
        if (this.currentView === 'ring') {
            await this.fetchAndDisplayChatHistory();
        } else if (this.currentView === 'document') {
            this.switchToRingView();
        }
    }

    switchToRingView() {
        console.log(`[ViewTrace] switchToRingView: document/${this.docFormat} -> ring, streaming=${this.isLLMStreaming}, muted=${this.playbackMuted}`);
        return (async () => {
        // Leaving document view always drops the pin (#19 follow-up):
        // re-entering starts unpinned, conversation-first. Reset the
        // local mirror and inform main (no echo loop: main only
        // echoes, the renderer value just got set here).
        if (this.documentPinned) {
            this.documentPinned = false;
            this.documentView.setPinned(false);
            ipcRenderer.send('document-pin:set', { pinned: false });
        }
        // Reset the format mirror: docFormat only changes inside document
        // view, so leaving it must clear it — a stale 'chat-history' here
        // made the setView guard swallow every later code-block switch
        // (document view never appeared from the ring again).
        this.docFormat = 'text';
        // Composer unification: no migration block — the float never
        // surrendered its draft in the first place, so leaving document
        // view is a pure surface switch.
        this.currentView = 'ring';
        this.ringContainer.classList.remove('document-view');
        this.ringContainer.classList.remove('history-view');
        ipcRenderer.send('set-view-mode', { view: 'ring', fixMouse: false });
        this.documentView.hide();
        })();
    }

    /**
     * Transcription progress hint (A3b revision).
     *
     * #19's premise — STT is near-instant, so progress chrome is noise —
     * died with the accumulator: users now chain short dictations back
     * to back, and the silent gap between release and result reads as a
     * freeze. Show 'Transcribing…' for EVERY recording end, held until
     * the result lands. stt.transcriptionHintAfterSec still exists as an
     * opt-out (set it to a large number to silence the hint entirely).
     */
    maybeShowTranscribingHint() {
        const startedAt = this.recordingStartedAt;
        this.recordingStartedAt = null;
        if (!startedAt) return;
        const thresholdSec = this.config.get('stt.transcriptionHintAfterSec', 0);
        if ((Date.now() - startedAt) / 1000 < thresholdSec) return;
        const sttStatus = this.shadowRoot.querySelector('.stt-status');
        if (!sttStatus) return;
        sttStatus.textContent = 'Transcribing…';
        sttStatus.classList.add('active');
        this.transcriptionHintActive = true;
    }

    clearTranscribingHint() {
        if (!this.transcriptionHintActive) return;
        this.transcriptionHintActive = false;
        const sttStatus = this.shadowRoot.querySelector('.stt-status');
        if (!sttStatus) return;
        sttStatus.classList.remove('active');
        sttStatus.textContent = '';
        this.updateIdleStatus();
    }

    /**
     * Transient educative hint for stashed drafts (#19 item 7).
     *
     * The draft is NOT destroyed on blur — the hide handler pushes it into
     * the input history and ↑ recovers it — but that recovery is
     * undiscoverable: the user returns to an empty input and reasonably
     * believes the recording is lost. Educate at the moment of need: when
     * the UI comes back with a stashed draft pending, flash a soft hint
     * that fades after a couple of seconds. Shown once per stash, only
     * when there is something to recover — no standing chrome.
     */
    showDraftRecoveryHint() {
        if (!this.hasStashedDraft) return;
        this.hasStashedDraft = false;
        const sttStatus = this.shadowRoot.querySelector('.stt-status');
        if (!sttStatus) return;
        sttStatus.textContent = 'Hint: Up Arrow key recovers previous text';
        sttStatus.classList.add('active');
        setTimeout(() => {
            sttStatus.classList.remove('active');
            sttStatus.textContent = '';
            this.updateIdleStatus();
        }, 3000);
    }

    cancelAgentRun() {
        // Ctrl+C stop for a live agent run (#35). Optimistic surface:
        // the status line freezes at 'Cancelling…' (further progress
        // signals don't overwrite it) until the run actually ends —
        // the kill is graceful→hard in Bureau and the poll interval is
        // the delivery latency. Fire-and-forget POST: a failed relay
        // leaves the run untouched, the next signal un-freezes the
        // label, and the run still ends on its own.
        if (!this.agentRunId || this.agentCancelling) return;
        console.log('[Agent] Ctrl+C cancel requested for run', this.agentRunId);
        this.agentCancelling = true;
        const sttStatus = this.shadowRoot.querySelector('.stt-status');
        if (sttStatus) {
            sttStatus.innerHTML = 'Processing:<br><i>Cancelling…</i>';
        }
        fetch(
            `${this.pybridgeEndpoint}/agent/run/${encodeURIComponent(this.agentRunId)}/cancel`,
            {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
            }
        )
            .then((res) => res.json())
            .then((data) => {
                if (!data || data.cancelled !== true) {
                    // Nothing was stopped (unknown run, already finished,
                    // relay failure): the surface goes back to tracking
                    // the live run — the next progress signal repaints
                    // the label.
                    this.agentCancelling = false;
                }
            })
            .catch((err) => {
                console.warn('[Agent] cancel POST failed', err);
                this.agentCancelling = false;
            });
    }

    cancelChatTurn() {
        // Ctrl+C stop for a plain chat turn (slow-model proposal §2,
        // generalizing the #35 agent-run seam). The explicit POST is
        // deliberate: TCP teardown timing is unreliable with keep-alive
        // streams, so the server needs the addressable command —
        // Escape's reader.cancel() is the mute path, not the stop path.
        // The server drops the in-flight LLM stream (freeing a local
        // generation slot at once), unwinds the turn and settles the
        // exchange with the mechanical chat_cancelled pill via
        // 'completed'. Optimistic surface only: no synthesized "I
        // stopped" speech — silence beats a recording. Fire-and-forget
        // POST: a failed relay leaves the turn running, the user can
        // press Ctrl+C again.
        if (!this.currentChatTurnId) return;
        console.log('[ChatCancel] Ctrl+C cancel requested for turn', this.currentChatTurnId);
        const sttStatus = this.shadowRoot.querySelector('.stt-status');
        if (sttStatus) {
            sttStatus.innerHTML = 'Processing:<br><i>Stopping…</i>';
        }
        fetch(`${this.pybridgeEndpoint}/framework/chat/cancel`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ turn_id: this.currentChatTurnId })
        }).catch((err) => {
            console.warn('[ChatCancel] cancel POST failed', err);
        });
    }

    abortLLMResponse() {
        console.log('Aborting speech playback (stream continues in background, #19 item 3)');

        // Mute playback only: the LLM stream keeps running and text keeps
        // flowing as fast karaoke (the floating lines are the answer's
        // single visual trace, in every view mode). Full event flow stays
        // live — dropping signals here is what created the old "limbo"
        // where the completed answer never reached the chat-history view.
        this.playbackMuted = true;

        // Release AudioContexts for any messages still sitting in the queue -
        // they were created up front when the message streamed in, so an
        // unplayed queued message still holds an open context that would
        // otherwise leak here.
        // #19 item 3: chunks queued for playback were never displayed as
        // karaoke yet — hand them to the paced fast-karaoke queue so muting
        // doesn't hide the head of the answer. Ordering stays consistent:
        // the chunk currently animating is ahead of these.
        this.messageQueue.forEach(queued => {
            if (queued && queued.event && !(queued.content && queued.content.flags && queued.content.flags.skill)) {
                this.streamChunkFast(queued.event);
            }
        });
        this.messageQueue.forEach(queued => {
            if (queued && queued.audio) {
                this.closeTTSAudioContext(queued.audio);
            }
        });

        // Clear message queue and mark no message is currently being processed
        this.messageQueue = [];
        this.isProcessingMessage = false;
        this.currentMessageId = null;

        // Clear all animation and audio tracking
        this.pendingAnimations.clear();

        // Resolve all pending animation promises to unblock any waiting code
        this.animationResolvers.forEach(resolver => resolver());
        this.animationResolvers.clear();

        // Clear all timeouts
        this.animationTimeouts.forEach(timeout => clearTimeout(timeout));
        this.animationTimeouts.clear();

        this.audioTimeouts.forEach(timeout => clearTimeout(timeout));
        this.audioTimeouts.clear();

        // Stop any playing audio
        if (this.currentAudio) {
            this.closeTTSAudioContext(this.currentAudio);
            this.currentAudio.pause();
            this.currentAudio.src = '';
            this.currentAudio = null;
        }

        // // If in document view, switch back to ring view
        // if (this.currentView === 'document') {
        //     this.switchToRingView();
        // }

        // Reset visual states
        this.circle.classList.remove('loading', 'skill-active', 'awaiting');
        const ringContainer = this.shadowRoot.querySelector('.ring-container');
        ringContainer.classList.remove('loading');

        // Keep isProcessingLLM true so processAIResponse() continues reading
        // the stream and lets the backend finish persisting the full message.
        // Keep isLLMStreaming and the streaming indicator up as well: the
        // answer is still arriving and now streams as text into chat-history
        // (#19 item 3). The 'completed' signal clears them.
        this.state.isAwaitingResponse = false;

        // NOTE (#19 item 3): no 'llm-aborted' send here — muting must keep
        // the karaoke text flowing (the currently-speaking line finishes its
        // animation; fast chunks follow). ChatDisplay cleanup will ride the
        // interrupt/cancel path instead.

        // Persistent transient status until the stream completes; if the
        // exchange had already finished streaming (playback-only abort,
        // e.g. barge-in during the TTS tail), fall back to the brief
        // "Aborted" flash.
        this.updateExchangeStatus();
        const sttStatus = this.shadowRoot.querySelector('.stt-status');
        if (sttStatus && !sttStatus.classList.contains('active')) {
            sttStatus.textContent = 'Aborted';
            sttStatus.classList.add('active');
            setTimeout(() => {
                sttStatus.classList.remove('active');
                sttStatus.textContent = '';
                this.updateIdleStatus();
            }, 1000);
        }
    }


    // Process message queue - handle text and audio in parallel
    async processMessageQueue() {
        // Add diagnostic logging
        console.log(`Queue status: length=${this.messageQueue.length}, isProcessing=${this.isProcessingMessage}, muted=${this.playbackMuted}`);

        // If already processing a message or queue is empty, return
        if (this.isProcessingMessage || this.messageQueue.length === 0 || this.playbackMuted) {
            return;
        }

        // Start processing the next message
        this.isProcessingMessage = true;
        const nextMessage = this.messageQueue.shift();
        const { event, audio, content, messageId } = nextMessage;

        try {
            console.log(`Processing message: ${messageId}`);
            this.currentMessageId = messageId;

            // Check if playback was muted (abort / barge-in)
            if (this.playbackMuted) {
                throw new Error('Processing aborted');
            }

            // Create promises for both animation and audio
            const promises = [];

            // 1. Send message to chat display if not a skill
            if (!content.flags.skill && !this.playbackMuted && this.isWindowVisible) {
                console.log(`Sending message to chat display: ${messageId}`);
                console.log(`isWindowVisible: ${this.isWindowVisible}`);

                // Create animation completion promise
                const animationPromise = new Promise((resolve) => {
                    // Store the message ID and its resolve function
                    this.animationResolvers.set(messageId, () => {
                        console.log(`Animation resolve function called for message: ${messageId}`);

                        // Clear the timeout when resolving
                        if (this.animationTimeouts.has(messageId)) {
                            clearTimeout(this.animationTimeouts.get(messageId));
                            this.animationTimeouts.delete(messageId);
                        }

                        // Call the original resolve
                        resolve();
                    });

                    // Add a timeout to prevent getting stuck
                    const timeout = setTimeout(() => {
                        console.warn(`Animation timeout for message ${messageId}`);
                        // Still resolve to continue processing
                        const resolver = this.animationResolvers.get(messageId);
                        if (resolver) {
                            resolver();
                            this.animationResolvers.delete(messageId);
                        }
                    }, 30000);

                    // Store timeout to clear it if animation completes
                    this.animationTimeouts.set(messageId, timeout);
                });

                // Document view routes the reveal to the in-surface stream
                // layer (document-view composer proposal, stage 2): the
                // karaoke happens in the document window, same-renderer, and
                // resolves the SAME animation promise when the reveal
                // completes — no cross-window round trip. Ring mode keeps
                // the floating ChatDisplay bar.
                const streamText = (content && content.content &&
                    typeof content.content.content === 'string')
                    ? this.sanitizeText(content.content.content)
                    : '';
                console.log(`[StreamTrace] chunk: view=${this.currentView}/${this.docFormat} docView=${!!this.documentView} textLen=${streamText.length} muted=${this.playbackMuted}`);
                if (this.currentView === 'document' && this.documentView &&
                    streamText) {
                    this.pendingAnimations.set(messageId, true);
                    this.documentView
                        .showStreamReveal(
                            streamText,
                            content.content.flags &&
                                content.content.flags.duration,
                            messageId
                        )
                        .then(() => {
                            this.pendingAnimations.set(messageId, false);
                            const resolver = this.animationResolvers.get(messageId);
                            if (resolver) {
                                this.animationResolvers.delete(messageId);
                                resolver();
                            }
                        })
                        .catch(() => {});
                } else {
                    ipcRenderer.send('llm-stream', event);
                }

                // Add animation promise to the list
                promises.push(animationPromise);
            } else {
                // console.log("send-notification event-------------------");
                // console.log("send-notification " + JSON.stringify(event));
                // console.log("send-notification content-------------------");
                // console.log("send-notification " + JSON.stringify(content));
                if (this.config.get("ui.backgroundNotifications", false)) {
                    ipcRenderer.send('send-notification', content.content);
                }
            }

            // 2. Start playing audio if available (in parallel with animation)
            if (audio && !this.playbackMuted) {
                console.log(`Playing audio for: ${messageId}`);

                // Create audio completion promise
                const audioPromise = new Promise((resolve) => {
                    // Clean up previous audio
                    if (this.currentAudio) {
                        this.stopTTSPlayback();
                    }

                    // Set up audio completion handler
                    audio.onended = () => {
                        console.log(`Audio completed for: ${messageId}`);
                        if (this.logWatchMarker) this.logWatchMarker(`tts-end id=${messageId}`);
                        // VoiceFSM: phrase played; the LLM stream may still
                        // be generating the next one
                        if (this.fsm.is('speaking')) {
                            this.fsm.toProcessing();
                        }

                        // Clear the timeout when audio ends
                        if (this.audioTimeouts.has(messageId)) {
                            clearTimeout(this.audioTimeouts.get(messageId));
                            this.audioTimeouts.delete(messageId);
                        }

                        // Release this message's AudioContext now that it's done playing
                        this.closeTTSAudioContext(audio);

                        // Call resolve
                        resolve();
                    };

                    // Set up error handler
                    audio.onerror = (error) => {
                        console.error(`Audio error for message ${messageId}:`, error);

                        // Clear the timeout on error
                        if (this.audioTimeouts.has(messageId)) {
                            clearTimeout(this.audioTimeouts.get(messageId));
                            this.audioTimeouts.delete(messageId);
                        }

                        // Release this message's AudioContext even on error
                        this.closeTTSAudioContext(audio);

                        // Still resolve to continue processing
                        resolve();
                    };

                    // Calculate timeout based on audio duration if available
                    let timeoutDuration = 18100; // Default 15 seconds
                    if (nextMessage.audioDuration) {
                        // Add a buffer of 3 seconds to the actual duration
                        timeoutDuration = (nextMessage.audioDuration * 1000) + 3000;
                        console.log(`Setting timeout to ${timeoutDuration}ms based on audio duration of ${nextMessage.audioDuration}s`);
                    }

                    // Add a timeout in case audio never completes
                    const timeout = setTimeout(() => {
                        console.warn(`Audio timeout ${timeoutDuration} for message ${messageId}`);

                        // Force audio to stop if it's still playing
                        if (audio && !audio.paused) {
                            audio.pause();
                            audio.currentTime = 0;
                        }

                        // Release this message's AudioContext - onended/onerror won't
                        // fire once we've forced a stop here, so this is the only
                        // place that would otherwise clean it up.
                        this.closeTTSAudioContext(audio);

                        resolve();
                    }, timeoutDuration);

                    // Store timeout to clear it if audio completes
                    this.audioTimeouts.set(messageId, timeout);

                    // Start playing the audio
                    this.currentAudio = audio;
                    if (this.logWatchMarker) this.logWatchMarker(`tts-start id=${messageId}`);
                    // VoiceFSM: TTS playback active (from PROCESSING in the
                    // live loop, IDLE on history replays)
                    this.fsm.toSpeaking();
                    audio.play().catch(error => {
                        console.error(`Error playing audio for message ${messageId}:`, error);

                        // Clear the timeout on play error
                        if (this.audioTimeouts.has(messageId)) {
                            clearTimeout(this.audioTimeouts.get(messageId));
                            this.audioTimeouts.delete(messageId);
                        }

                        resolve();
                    });
                });

                // Add audio promise to the list
                promises.push(audioPromise);
            }

            // Wait for both animation and audio to complete
            if (promises.length > 0) {
                console.log(`Starting to wait for ${promises.length} promises for message: ${messageId}`);
                promises.forEach((p, i) => {
                    p.then(() => console.log(`Promise ${i} resolved for message: ${messageId}`))
                     .catch(e => console.error(`Promise ${i} rejected for message: ${messageId}:`, e));
                });

                console.log(`Waiting for all processes to complete for message: ${messageId}`);
                try {
                    await Promise.all(promises);
                    console.log(`All processes completed for message: ${messageId}`);
                } catch (error) {
                    console.error(`Error in Promise.all for message ${messageId}:`, error);
                    // Continue processing even if there's an error
                }
            }

        } catch (error) {
            if (error.message === 'Processing aborted') {
                console.log('Message processing aborted:', messageId);
            } else {
                console.error('Error processing message:', error);
            }
        } finally {
            console.log(`Finishing processing for message: ${messageId}, queue length: ${this.messageQueue.length}`);

            // Ensure all timeouts are cleared
            if (this.animationTimeouts.has(messageId)) {
                clearTimeout(this.animationTimeouts.get(messageId));
                this.animationTimeouts.delete(messageId);
            }
            if (this.audioTimeouts.has(messageId)) {
                clearTimeout(this.audioTimeouts.get(messageId));
                this.audioTimeouts.delete(messageId);
            }

            // Ensure any remaining resolvers are removed
            if (this.animationResolvers.has(messageId)) {
                this.animationResolvers.delete(messageId);
            }

            // Reset processing state
            this.isProcessingMessage = false;
            this.currentMessageId = null;

            // Process next message if available and not aborted
            if (this.messageQueue.length > 0 && !this.playbackMuted) {
                console.log(`Scheduling next message processing, queue length: ${this.messageQueue.length}`);
                setTimeout(() => this.processMessageQueue(), 10);
            } else {
                console.log(`No more messages to process or playback muted. Queue length: ${this.messageQueue.length}, muted: ${this.playbackMuted}`);
                // VoiceFSM settle (2026-12-28 post-answer wedge): the TTS
                // queue drained — playback is over (ended, timed out or
                // aborted) and with it the speaking chain. The last
                // onended settled SPEAKING -> PROCESSING ("the LLM stream
                // may still be generating"), but when the exchange already
                // unwound (its tail ran toIdle BEFORE playback started,
                // the idle->speaking replay path) NOTHING would ever come
                // back to IDLE — the machine sat wedged in PROCESSING and
                // canListen() silently rejected every F1. Same shape as
                // the exchange tail: never touch a barge-in LISTENING.
                if (!this.fsm.isIdle() && !this.fsm.is('listening')) {
                    this.fsm.toIdle();
                }
                // #19 items 3/4: the TTS queue drained after the answer
                // finished streaming — dispatch user turns that were queued
                // while playback was still running.
                if (!this.state.isProcessingLLM && !this.playbackMuted && this.pendingUserMessages.length > 0) {
                    const queued = this.pendingUserMessages.splice(0).join('\n');
                    console.log('Flushing queued user messages (TTS drain):', queued);
                    ipcRenderer.send('transcription-received', queued);
                    this.processUserMessage(queued, true);
                }
            }
        }
    }

    async handleEvent(event) {
        // Ignore events if flag is set
        if (this.ignoreIncomingEvents) {
            console.log('Ignoring incoming events');
            return;
        }

        // console.log("\n--- EVENT ---\nevent: " + event.event + "\ntype:" + event.type + "\ncontent:"+ JSON.stringify(event.content));
        switch(event.event) {
            case 'stream':
                // Display-only stream events (mechanical status pills
                // #37/#35, usage notices, no-TTS text) carry a plain
                // string content; the canonical shape downstream is the
                // audio-event object ({content, flags}). Normalize once
                // so messageId tagging, flag checks and the queues see a
                // single shape — a raw string here used to throw
                // ('Cannot create property messageId on string') and
                // strand the whole exchange before 'completed'.
                if (
                    event.type === 'message' &&
                    event.content &&
                    typeof event.content.content === 'string'
                ) {
                    const rawText = event.content.content;
                    if (rawText.includes('_orakle_status_')) {
                        // Mechanical markers are surface records, never
                        // conversation: they must not float as raw text
                        // in the live view. The history renders them as
                        // pills (base.js) when the persisted record is
                        // appended at 'completed' — retire the progress
                        // label here, the turn is effectively over.
                        this.agentProgressActive = false;
                        const sttStatus =
                            this.shadowRoot.querySelector('.stt-status');
                        if (sttStatus) {
                            sttStatus.classList.remove('active');
                            sttStatus.textContent = '';
                        }
                        break;
                    }
                    event.content.content = {
                        content: rawText,
                        flags: event.content.flags || {
                            command: false,
                            audio: false,
                        },
                    };
                }
                if (event.type === 'message') {
                    const content = event.content.content;
                    const messageId = `msg-${Date.now()}-${Math.floor(Math.random() * 1000)}`;

                    // The digest answer supersedes the agent progress
                    // label (#26): the digestion agent is done once its
                    // findings start streaming.
                    if (this.agentProgressActive) {
                        this.agentProgressActive = false;
                        this.agentRunId = null;
                        this.agentCancelling = false;
                        const sttStatus = this.shadowRoot.querySelector('.stt-status');
                        if (sttStatus) {
                            sttStatus.classList.remove('active');
                            sttStatus.textContent = '';
                        }
                    }

                    if (event.content && event.content.content) {
                        event.content.content.messageId = messageId;
                    }

                    if (content.flags.skill) {
                        // Check flag again before showing skill status
                        if (this.ignoreIncomingEvents) return;
                    }

                    // Add message ID to the event
                    if (event.content && event.content.content) {
                        event.content.content.messageId = messageId;
                    }

                    // #19 item 3: playback muted (Escape or voice barge-in)
                    // — no TTS queueing; the text keeps flowing as fast
                    // karaoke, in every view mode: the floating lines are
                    // the answer's single visual trace.
                    if (this.playbackMuted) {
                        if (!content.flags.skill && this.isWindowVisible) {
                            this.streamChunkFast(event);
                        }
                        break;
                    }

                    if (content.flags.audio && content.audio) {
                        const audioUrl = this.pybridgeEndpoint + content.audio.url;
                        try {
                            // Create audio but don't play it yet
                            const audio = new Audio();

                            // Add error handling for audio loading
                            audio.onerror = (error) => {
                                console.error(`Error loading audio from ${audioUrl}:`, error);
                            };

                            // Set source after adding error handler
                            audio.src = audioUrl;

                            // Set up audio analysis for TTS
                            const audioContext = new AudioContext();
                            const source = audioContext.createMediaElementSource(audio);
                            const analyser = audioContext.createAnalyser();
                            analyser.fftSize = 256;
                            source.connect(analyser);
                            source.connect(audioContext.destination);

                            // Tag the audio element with its context so it can be closed
                            // later (see closeTTSAudioContext) instead of leaking it.
                            audio._ttsAudioContext = audioContext;

                            const bufferLength = analyser.frequencyBinCount;
                            const dataArray = new Uint8Array(bufferLength);

                            const updateTTSVisualization = () => {
                                // Check flag before updating visualization
                                if (this.playbackMuted) {
                                    audio.pause();
                                    this.updateVisualization('tts', 0);
                                    return;
                                }

                                analyser.getByteFrequencyData(dataArray);
                                const average = dataArray.reduce((a, b) => a + b) / bufferLength;
                                const volume = average / 255;
                                this.updateVisualization('tts', volume);

                                if (!audio.paused) {
                                    requestAnimationFrame(updateTTSVisualization);
                                } else {
                                    // Reset glow when audio ends
                                    this.updateVisualization('tts', 0);
                                }
                            };

                            // Add visualization listener
                            audio.addEventListener('play', () => {
                                updateTTSVisualization();
                            });

                            // Store the audio duration if available in the content
                            const audioDuration = content.flags.duration || null;

                            // console.log(JSON.stringify(content));

                            // Add to message queue with audio
                            this.messageQueue.push({
                                event,
                                audio,
                                content,
                                audioDuration,
                                messageId
                            });

                        } catch (error) {
                            console.error('ERROR creating audio:', error);

                            // Add to message queue without audio if there was an error
                            this.messageQueue.push({
                                event,
                                audio: null,  // No audio for this message
                                content,
                                messageId
                            });
                        }

                    } else {
                        // Add message to queue without audio
                        this.messageQueue.push({
                            event,
                            audio: null,
                            content,
                            messageId
                        });
                    }

                    // Try to process queue
                    this.processMessageQueue();
                }
                break;

            case 'thinking':
                if (event.type === 'signal') {
                    const sttStatus = this.shadowRoot.querySelector('.stt-status');
                    if (event.content.state === 'start') {
                        sttStatus.textContent = 'Reasoning...';
                        sttStatus.classList.add('active');
                    } else if (event.content.state === 'stop') {
                        // A just-cancelled turn keeps its 'Answer stopped'
                        // flash until its own timeout.
                        if (!this.exchangeCancelled) {
                            sttStatus.classList.remove('active');
                            sttStatus.textContent = '';
                        }
                        // #19 item 3: reasoning can end long before the
                        // answer finishes streaming — never wipe an active
                        // exchange status ("Aborting...", queue count).
                        this.updateExchangeStatus();
                    }
                }
                break;

            case 'setMemoryState':
                if (event.type === 'ui') {
                    this.setMemoryState(event.content.enabled);
                }
                break;

            case 'command':
                if (event.type === 'signal') {
                    const command = event.content.name;
                    this.circle.classList.add('skill-active');
                    ipcRenderer.send('command-execution', command);
                }
                break;

            case 'loading':
                if (event.type === 'signal') {
                    const sttStatus = this.shadowRoot.querySelector('.stt-status');
                    if (event.content.state === 'start') {
                        this.isLLMStreaming = true;
                        if (this.currentView === 'document' && this.docFormat === 'chat-history') {
                            // "Answering" badge in the document view (#19 item 3)
                            this.documentView.setStreamingActive(true);
                        }
                        this.circle.classList.add('loading');
                        // Also add loading state to container for border effect
                        const ringContainer = this.shadowRoot.querySelector('.ring-container');
                        ringContainer.classList.add('loading');
                        if (event.content?.type == "skill") {
                            if (event.content.skill_id === 'spawn_agent') {
                                // Agent spawn (#35): not a skill — an
                                // autonomous process is starting. Same
                                // two-line shape as the step labels that
                                // follow it.
                                sttStatus.innerHTML = 'Processing:<br><i>Preparing…</i>';
                            } else {
                                sttStatus.innerHTML = 'Using Skill:<br><i>' + event.content.skill_id + '</i>';
                            }
                        } else {
                            if ( event.content.reasoning ) {
                                sttStatus.textContent = 'Reasoning... (Control+C to stop)';
                            } else {
                                sttStatus.textContent = 'Thinking... (Control+C to stop)';
                            }
                        }
                        sttStatus.classList.add('active');
                    } else if (event.content.state === 'stop') {
                        this.circle.classList.remove('loading');
                        const ringContainer = this.shadowRoot.querySelector('.ring-container');
                        ringContainer.classList.remove('loading');
                        // Hide the message — unless an exchange status is
                        // active ("Aborting..." persists until the answer
                        // finishes streaming, #19 item 3) or the turn was
                        // just cancelled: the 'Answer stopped' flash owns
                        // the status line until its own timeout.
                        if (!this.exchangeCancelled) {
                            sttStatus.classList.remove('active');
                            sttStatus.textContent = '';
                        }
                        this.updateExchangeStatus();
                    }
                }
                break;

            case 'agent_progress':
                // Run-journal progress relay (#26/#35): stage labels from
                // a spawned agent, relayed live while Orakle polls Bureau.
                // Successive labels overwrite as the agent advances; the
                // payload carries the run id (#35) — the address the
                // Ctrl+C cancel command posts against — and the status
                // line advertises it persistently (gentle discovery, no
                // thinking required). The label derives from the agent's
                // journal and the agent reads UNTRUSTED payload content
                // — textContent only, never innerHTML.
                if (event.type === 'signal') {
                    const sttStatus = this.shadowRoot.querySelector('.stt-status');
                    if (sttStatus) {
                        this.agentRunId = (event.content && event.content.run_id) || null;
                        if (!this.agentCancelling) {
                            const label = ((event.content && event.content.label) || 'Working…').slice(0, 120);
                            // Two-line shape, same rhythm as the skill
                            // status: header + step. The step derives from
                            // the agent's journal and the agent reads
                            // UNTRUSTED content — DOM text node, never
                            // innerHTML.
                            sttStatus.innerHTML =
                                'Processing... (Control+C to abort)<br>';
                            const step = document.createElement('i');
                            step.textContent = label;
                            sttStatus.appendChild(step);
                            sttStatus.classList.add('active');
                        }
                        this.agentProgressActive = true;
                    }
                }
                break;

            case 'chat_cancelled':
                // Mechanical cancellation settlement (slow-model §2): the
                // server stopped the turn on the user's Ctrl+C. The
                // partial text and the chat_cancelled pill land in the
                // record via 'completed'; here the in-flight surfaces
                // retire — including playback: a stopped answer must not
                // keep talking (the last synthesized clip would
                // otherwise play out). Facts mechanical — the label
                // flash carries the fact, no synthesized "I stopped"
                // speech.
                if (event.type === 'signal') {
                    this.agentProgressActive = false;
                    this.agentRunId = null;
                    this.agentCancelling = false;
                    this.exchangeCancelled = true;
                    this.messageQueue.forEach(queued => {
                        if (queued && queued.audio) {
                            this.closeTTSAudioContext(queued.audio);
                        }
                    });
                    this.messageQueue = [];
                    this.isProcessingMessage = false;
                    this.currentMessageId = null;
                    this.animationResolvers.forEach(resolver => resolver());
                    this.animationResolvers.clear();
                    this.animationTimeouts.forEach(timeout => clearTimeout(timeout));
                    this.animationTimeouts.clear();
                    this.audioTimeouts.forEach(timeout => clearTimeout(timeout));
                    this.audioTimeouts.clear();
                    if (this.currentAudio) {
                        this.closeTTSAudioContext(this.currentAudio);
                        this.currentAudio.pause();
                        this.currentAudio.src = '';
                        this.currentAudio = null;
                    }
                    const sttStatus = this.shadowRoot.querySelector('.stt-status');
                    if (sttStatus) {
                        sttStatus.textContent = 'Answer stopped';
                        sttStatus.classList.add('active');
                        setTimeout(() => {
                            sttStatus.classList.remove('active');
                            sttStatus.textContent = '';
                        }, 1500);
                    }
                }
                break;

            case 'completed':
                if (event.type === 'signal') {
                    console.log(`[DocTrace] completed signal: view=${this.currentView}/${this.docFormat} muted=${this.playbackMuted}`);
                    this.circle.classList.remove('skill-active');
                    this.isLLMStreaming = false;
                    // #26: end any agent progress label with the turn.
                    this.agentProgressActive = false;
                    // #35: the run is over — the cancel address dies
                    // with it.
                    this.agentRunId = null;
                    this.agentCancelling = false;
                    // #19 item 3: end of the abort limbo — the answer has
                    // finished streaming, so muted playback and its status
                    // end here; queued user turns are flushed when the
                    // exchange unwinds (processUserMessage tail). A just-
                    // cancelled turn keeps its 'Answer stopped' flash
                    // (its own timeout clears it).
                    if (this.playbackMuted && !this.exchangeCancelled) {
                        this.playbackMuted = false;
                        const sttStatus = this.shadowRoot.querySelector('.stt-status');
                        if (sttStatus) {
                            sttStatus.classList.remove('active');
                            sttStatus.textContent = '';
                        }
                    }

                    if (this.currentView === 'document' && this.docFormat === 'chat-history') {
                        // Drop the transient user-turn echo: the formatted,
                        // persisted exchange is appended right below.
                        this.documentView.clearTransientEchoes();
                        await this.fetchAndAppendNewChatMessages();
                        this.documentView.setStreamingActive(false);
                        // The persisted pair supersedes the echo
                        this.exchangeUserTurn = '';
                        console.log('[DocTrace] completed handler: badge cleared');
                    }
                }
                break;

            case 'infoMessage':
                if (event.type === 'signal') {
                    await this.showInfo(event.content.message);
                }
                break;

            case 'error':
                if (event.type === 'signal') {
                    await this.showInfo(event.content.message, true);
                    ipcRenderer.send('chat-error', event.content.message);
                }
                break;

            case 'setView':
                if (event.type === 'ui' && event.content.view === 'document') {
                    // Chat-history is a deliberate user mode: an incoming
                    // setView must never steal the surface while the user
                    // is READING it (it used to switch the view out AND
                    // close the history via switchToDocumentView's
                    // non-history guard). The answer's text and blocks
                    // already land in the history when the exchange
                    // completes; the 'full' handler drops blocks while
                    // history is open, so no stale workspace is built
                    // behind the user's back. Live state, not the raw
                    // mirror: a stale docFormat must not suppress the
                    // switch once the user has left history (Esc/Tab).
                    if (this.currentView === 'document' &&
                        this.docFormat === 'chat-history') {
                        break;
                    }
                    // Only clear documents if we are starting a new document view session
                    // from the main ring. This allows accumulating documents.
                    if (this.currentView !== 'document') {
                        this.documentView.clear();
                    }
                    this.switchToDocumentView(event.content.format);
                }
                break;

            case 'consent_request':
                // Consent card (#26 P2): framework-rendered decision
                // surface for the offload spend axis. The payload carries
                // the one-shot decision token — signal channel only, it
                // must never enter visible conversation text. Opening
                // the document view hands off to the card (#37): the
                // action was already explained conversationally by the
                // selection preview; the card shows the framework-
                // computed numbers and the mechanical decision buttons.
                if (event.type === 'signal') {
                    this.switchToDocumentView('consent');
                    this.documentView.addDocument(
                        event.content,
                        'consent',
                        'Approval needed'
                    );
                }
                break;

            case 'file_listing':
                // Conversational open ("open my Documents"): the routed
                // skill result carries the reserved '_surface' field and
                // arrives middleware-converted as this listing — render
                // it directly, no second fetch. UI clicks and the
                // /browser command use the /framework/browse passthrough
                // instead (see navigateFileBrowser); both are fed by the
                // same framework composer
                // (docs/architecture/polaris-windowing-model.md §file
                // browser). Re-invocations update the single live
                // surface.
                if (event.type === 'signal') {
                    const listing = event.content?.data || event.content;
                    this.switchToDocumentView('filebrowser');
                    this.documentView.addDocument(
                        listing,
                        'filebrowser',
                        listing?.cwd || 'Files'
                    );
                }
                break;

            case 'file_browser':
                // File browser surface (docs/architecture/
                // polaris-windowing-model.md §file browser): the
                // /browser command only opens the surface; the listing
                // is fetched mechanically through the /framework/browse
                // passthrough — the same seam clicks use — so there is
                // exactly one transport and one envelope unwrap.
                if (event.type === 'signal') {
                    this.navigateFileBrowser(event.content?.path);
                }
                break;

            case 'consent_result':
                // Out-of-band resume status (#26 P2): 'expired' means the
                // one-shot decision token was unknown, replayed or timed
                // out — the card dies, nothing executes.
                if (event.type === 'signal') {
                    const status = event.content?.status;
                    if (status !== 'approved') {
                        this.documentView.updateConsentCard(
                            event.content?.decision_id,
                            'expired'
                        );
                    }
                }
                break;

            case 'consent_closed':
                // Conversational close (#26 P2): the model proposed
                // dismissing the pending card (user declined, deferred or
                // moved on) and the framework killed the token
                // server-side. The card dissolves quietly — no residue;
                // the conversation's record is the exchange.
                if (event.type === 'signal') {
                    this.documentView.removeConsentCard(
                        event.content?.decision_id
                    );
                }
                break;

            case 'renderNexus':
                if (event.type === 'ui') {
                    const orakleUrl = this.config.get('orakle.api_url');
                    if (!orakleUrl) {
                        this.showInfo('Orakle API URL not configured.', true);
                        return;
                    }
                    // Render inline ceiling (#26 P2, §6.8): payloads
                    // above the ceiling arrive by reference — hydrate
                    // by id from the PyBridge store, then render with
                    // full fidelity exactly as an inline payload.
                    if (event.content.data_ref && !event.content.data) {
                        this.hydrateAttachment(event.content.data_ref)
                            .then((data) => {
                                this.renderNexusContent(
                                    orakleUrl, { ...event.content, data }
                                );
                            })
                            .catch((err) => {
                                console.error(
                                    'ComRing: attachment hydration failed:', err
                                );
                                this.showInfo(
                                    'Could not load the component data.', true
                                );
                            });
                        return;
                    }
                    this.renderNexusContent(orakleUrl, event.content);
                }
                break;

                    case 'closeNexus':
                // Skill-initiated close (#30): the framework asked for a
                // panel to be dismissed by panel_id. Nothing was rendered
                // for this exchange; the interpretation text is the record.
                if (event.type === 'ui') {
                    this.documentView.closeDocumentByPanelId(event.content?.panel_id);
                }
                break;

            case 'full':
                // console.log(JSON.stringify(event));
                if (event.type === 'content') {
                    if (this.currentView === 'document' &&
                        // avoid injecting new documents if chat-history is opened
                        this.docFormat != 'chat-history') {
                        // Blocks workspace: every parser block (code,
                        // shell, plaintext, ...) becomes a labeled section
                        // of ONE accumulating workspace item. Blocks pile
                        // up across answers for as long as the document
                        // session lives; leaving document view (Esc/Tab)
                        // starts a fresh one on the next setView. The
                        // container z-stack stays exclusive to Nexus
                        // panels and view surfaces (chat-history,
                        // filebrowser, consent).
                        this.documentView.appendWorkspaceBlock(
                            event.content.content, this.docFormat
                        );
                    } else {
                        console.warn('Received full content but not in document view. Ignoring.');
                    }
                }
                break;
        }
    }

    renderNexusContent(orakleUrl, content) {
        const fullUrl = orakleUrl + content.component_path;
        const pathParts = content.component_path.split('/');
        const componentName = pathParts[pathParts.length - 2];
        this.switchToDocumentView('nexus');
        // Open-or-update keyed by the backend-computed panel_id
        // (#30): an existing panel for the same identity is
        // updated in place and brought to front, never cloned.
        this.documentView.upsertNexusDocument(
            {
                url: fullUrl,
                data: content.data,
                panelId: content.panel_id
            },
            componentName + "—" + content.query
        );
    }

    // Render-blob hydration (#26 P2, §6.8): com-ring owns the transport;
    // document-view only consumes the injected resolver (presentational
    // component doctrine). Used by the live path above and by history
    // replay (data-nexus-ref frames in document-view).
    async hydrateAttachment(blobId) {
        const response = await fetch(
            `${this.pybridgeEndpoint}/attachments/${encodeURIComponent(blobId)}`
        );
        if (!response.ok) {
            throw new Error(`attachment ${blobId}: HTTP ${response.status}`);
        }
        return response.json();
    }
}

// Register the custom element
customElements.define('com-ring', ComRing);
