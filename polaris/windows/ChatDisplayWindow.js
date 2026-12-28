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

const BaseWindow = require('./BaseWindow');
const Logger = require('../framework/logger');

class ChatDisplayWindow extends BaseWindow {
    static getHandlers() {
        return {
            onBlur: (window, manager) => {
                const chatDisplay = manager.getWindow('chatDisplay');
                if (chatDisplay.isTypingMode) {
                    // Focus loss during typing exits typing mode (the
                    // floating bar's onMouseDown relies on it). The old
                    // code sent 'set-typing-mode-state' to the renderer —
                    // an event no renderer listens for (it is an invoke
                    // handle), so the flag silently persisted. Route it
                    // through the real mutator instead.
                    chatDisplay.setTypingModeState(false);
                }
                chatDisplay.window.setFocusable(false);
            },
            onShow: (window, manager) => {
                const chatDisplay = manager.getWindow('chatDisplay');
                chatDisplay.window.setFocusable(true);
                // Defensive z-order: the input bar is always-on-top and the
                // ring overlay is too — keep the bar deterministic on top
                // while both are visible in ring mode. (Document view never
                // shows this window: it is ring-mode-only.)
                chatDisplay.window.moveTop();
                if (chatDisplay) {
                    chatDisplay.send('ready-for-transcription');
                    if (chatDisplay.isTypingMode) {
                        chatDisplay.window.setFocusable(true);
                    }
                }
            },
            onFocus: (window, manager) => {
                const chatDisplay = manager.getWindow('chatDisplay');
                if (!chatDisplay.isTypingMode) {
                    const comRing = manager.getWindow('comRing');
                    comRing.focus();
                }
            },
            onHide: (window, manager) => {
                const chatDisplay = manager.getWindow('chatDisplay');
                chatDisplay.window.setFocusable(false);
            }
        };
    }

    constructor(config, screen, manager, basePath) {
        const { width: screenWidth, height: screenHeight } = screen.getPrimaryDisplay().size;
        const windowWidth = Math.floor(screenWidth * 0.7);
        const windowHeight = 600; // config.get('chatDisplay.height', 300);
        const windowX = Math.floor((screenWidth / 2) - (windowWidth / 2));
        // const windowY = Math.floor(screenHeight * (5/6)) - (windowHeight / 2);

        // Adjust position based on OS
        let windowY;
        if (process.platform === 'win32') {
            // Windows: Position higher on screen
            windowY = Math.floor(screenHeight * 0.68) - (windowHeight / 2);
        } else if (process.platform === 'darwin') {
            // macOS: Account for menu bar
            windowY = Math.floor(screenHeight * 0.7) - (windowHeight / 2);
        } else {
            // Linux: Position lower as before
            windowY = Math.floor(screenHeight * 0.8) - (windowHeight / 2);
        }

        Logger.log(`ChatDisplayWindow: Positioning at Y=${windowY} (${process.platform}, screen height=${screenHeight})`);


        const options = {
            width: windowWidth,
            height: windowHeight,
            x: windowX,
            y: windowY,
            // type: 'toolbar',
            titleBarStyle: 'customButtonsOnHover', // macOS: Prevents ghost draggable area
            focusable: true,
            skipTaskbar: true, // Explicitly hide taskbar icon for ChatDisplayWindow
            frame: false,
            transparent: true,
            // backgroundColor: 'rgba(0,0,0,0)', // Explicit transparent background
            opacity: 1.0, // Full window opacity
            alwaysOnTop: true,
            show: false,
            hasShadow: false,
            level: 'floating'
        };

        super(config, 'chatDisplay', options, basePath);

        this.window.setIgnoreMouseEvents(true);

        this.manager = manager; // Store reference to window manager
        this.loadContent('./components/chat-display.html');
        this.setupEventHandlers();
        this.isTypingMode = false;
        this.pendingRestore = false;
        // Composer unification: the float's ring-mode bounds, captured at
        // creation so view switches can restore them exactly.
        this.defaultBounds = this.window.getBounds();
        this.geometryAnimation = null;

        // #19: background STT/LLM completion must not pop this window up
        // on its own while the application is hidden (user switched to
        // another app mid-processing). Content keeps landing in the hidden
        // renderer; the next visibility restore (F1, tray click, ...)
        // surfaces it with everything the user missed while away.
        this.manager.on('visibility-changed', (state) => {
            if (state === 'active' && this.pendingRestore) {
                this.pendingRestore = false;
                this.restoreAfterBackgroundWork();
            }
        });

        this.window.webContents.on('did-finish-load', () => {
            Logger.log('ChatDisplayWindow: Window finished loading');
            // Move debug messages here
            // setTimeout(() => {
            //     Logger.log('ChatDisplayWindow: Attempting to send debug messages');
            //     try {
            //         if (!this.window || !this.window.webContents) {
            //             Logger.error('ChatDisplayWindow: Window or WebContents not available!');
            //             return;
            //         }
            //         Logger.log('ChatDisplayWindow: Window and WebContents available, sending messages...');
            //         this.window.webContents.send('add-message', 'Debug: Test Message');
            //         Logger.log('ChatDisplayWindow: Sent user message');
            //         this.window.webContents.send('add-ai-message', 'Debug: AI Response Test');
            //         Logger.log('ChatDisplayWindow: Sent AI message');
            //     } catch (error) {
            //         Logger.error('ChatDisplayWindow: Error sending debug messages:', error);
            //     }
            // }, 1000);
        });
    }

    /**
     * Show the window only if the application is visible; otherwise defer.
     * (#19) STT/LLM completion while the user has abandoned the application
     * must not surface this window alone, without the ComRing. The next
     * visibility restore handles the deferred reveal.
     *
     * This window is RING-MODE-ONLY (document-view composer proposal): in
     * document view it stays hidden and every stream/typing path routes to
     * the embedded composer and the in-surface stream layer instead — the
     * senders are view-gated in the com-ring renderer.
     */
    showOrDefer() {
        // Composer unification: the float is the ONLY input control, in
        // every view — the old document gate (defer while the document
        // surface is active) is gone. The float window is re-geometried
        // per view by the view-mode handler in ComRingWindow (it wraps
        // just the bar strip in document mode), so summoning here can
        // never cover the document frame.
        if (this.manager && !this.manager.isAnyVisible()) {
            this.pendingRestore = true;
            return;
        }
        this.show();
    }

    /**
     * Deferred reveal on return (#19): the app comes back with everything
     * that landed while the user was away already in the transcript.
     * Focus goes to this window only when the user has a review decision
     * pending (typing mode); otherwise the default restore focus (comRing,
     * next question ready) applies — matching the uninterrupted flow.
     */
    restoreAfterBackgroundWork() {
        // Composer unification: no view gate here — the float is the
        // input control in every view, so surfacing pending input is
        // always correct (in document view its window sits in the strip
        // below the frame).
        this.show();
        if (this.isTypingMode) {
            this.window.focus();
            this.send('focus-pending-input');
        }
    }

    /**
     * True while the ring window is expanded as a document view. NOT a
     * composer concern anymore (composer unification: the float is the
     * input control in every view) — this gates RESPONSE-STREAM routing:
     * answers render in the document surface's karaoke layer while it is
     * active, not in the float.
     */
    isDocumentViewActive() {
        if (!this.manager) {
            return false;
        }
        const comRing = this.manager.getWindow('comRing');
        return !!(comRing && comRing.isDocumentView);
    }

    /**
     * Composer unification: re-wrap the float window around the bar
     * strip below the document frame (document view) or back to the
     * ring-mode bounds. Animated so the bar glides between spots
     * instead of teleporting.
     */
    setGeometry(targetBounds, animate) {
        if (!this.window || this.window.isDestroyed()) return;
        if (!animate) {
            this.window.setBounds(targetBounds, false);
            return;
        }
        if (this.geometryAnimation) {
            clearInterval(this.geometryAnimation);
            this.geometryAnimation = null;
        }
        const startBounds = this.window.getBounds();
        const startTime = Date.now();
        const duration = 300;
        this.geometryAnimation = setInterval(() => {
            const progress = Math.min((Date.now() - startTime) / duration, 1);
            const eased = 1 - Math.pow(1 - progress, 3);
            this.window.setBounds({
                x: Math.round(startBounds.x + (targetBounds.x - startBounds.x) * eased),
                y: Math.round(startBounds.y + (targetBounds.y - startBounds.y) * eased),
                width: Math.round(startBounds.width + (targetBounds.width - startBounds.width) * eased),
                height: Math.round(startBounds.height + (targetBounds.height - startBounds.height) * eased),
            }, false);
            if (progress >= 1) {
                clearInterval(this.geometryAnimation);
                this.geometryAnimation = null;
                this.window.setBounds(targetBounds, false);
            }
        }, 16);
    }

    restoreGeometry(animate) {
        this.setGeometry(this.defaultBounds, animate);
    }

    /**
     * The single mutator for typing mode (A3a single authority): flag,
     * click-through capture and the renderer broadcast live here. Used by
     * the 'set-typing-mode-state' invoke handle AND by window handlers
     * (onBlur) that previously duplicated or dead-dropped the logic.
     */
    setTypingModeState(isTyping) {
        const oldState = this.isTypingMode;
        this.isTypingMode = isTyping;

        // When typing, capture mouse events. Otherwise, let them pass through.
        if (this.window) {
            this.window.setIgnoreMouseEvents(!isTyping);

            // Only broadcast if state actually changed
            if (oldState !== isTyping) {
                Logger.log(`ChatDisplayWindow: Typing mode changed to ${isTyping}`);

                // Broadcast to all relevant components
                this.window.webContents.send('typing-mode-changed', isTyping);
                const comRing = this.manager.getWindow('comRing');
                if (comRing) {
                    comRing.window.webContents.send('typing-mode-changed', isTyping);
                }
            }
        }

        return this.isTypingMode;
    }

    setupEventHandlers() {
        super.setupBaseEventHandlers();

        // Add ChatDisplay specific IPC handlers
        const { ipcMain } = require('electron');
        Logger.log('ChatDisplayWindow: Setting up IPC handlers');

        // Handle for any component to query typing mode state
        ipcMain.handle('get-typing-mode-state', () => {
            return this.isTypingMode;
        });

        // A3b accumulator: does the floating-bar draft hold pre-existing
        // text? ('auto' review mode appends-and-reviews into occupied
        // drafts, sends straight from an empty one.) The value lives in
        // the renderer, so this is a round-trip query with a timeout.
        ipcMain.handle('get-draft-occupied', () => {
            if (!this.window || this.window.isDestroyed()) return false;
            return new Promise((resolve) => {
                const requestId = `q${Date.now()}-${Math.floor(Math.random() * 1e6)}`;
                const timer = setTimeout(() => {
                    ipcMain.removeAllListeners(`draft-occupied-reply-${requestId}`);
                    resolve(true); // fail safe: review rather than blind-send
                }, 300);
                ipcMain.once(`draft-occupied-reply-${requestId}`, (event, occupied) => {
                    clearTimeout(timer);
                    resolve(!!occupied);
                });
                this.window.webContents.send('draft-occupied-query', requestId);
            });
        });

        // Handle for setting typing mode state
        ipcMain.handle('set-typing-mode-state', (event, isTyping) => {
            try {
                return this.setTypingModeState(isTyping);
            } catch (error) {
                Logger.error('ChatDisplayWindow: Error in setupEventHandlers: ', error);
            }

            return this.isTypingMode;
        });

        ipcMain.on('transcription-received', (event, text) => {
            Logger.log('ChatDisplayWindow: Transcription received:', text);
            if (!this.window) {
                Logger.error('ChatDisplayWindow: Window not available!');
                return;
            }
            if (!this.window.webContents) {
                Logger.error('ChatDisplayWindow: WebContents not available!');
                return;
            }
            // Show window before sending message
            // this.show();
            this.window.webContents.send('add-message', text);
            Logger.log('ChatDisplayWindow: Message forwarded to chat display');
        });

        ipcMain.on('llm-stream', (event, text) => {
            Logger.log('ChatDisplayWindow: Chat response received:', JSON.stringify(text));
            if (this.isDocumentViewActive()) {
                // The sender's view gate lives in the com-ring renderer and
                // can lose to the async view switch: a chunk routed while
                // the ring was still current arrives here after the
                // document surface took over. Reroute it to the in-surface
                // karaoke layer instead of revealing it in this hidden
                // window — the answer's visual trace follows the view, and
                // the float never pops over the document surface.
                const comRing = this.manager.getWindow('comRing');
                if (comRing) {
                    comRing.window.webContents.send(
                        'llm-stream:document-relay', text
                    );
                }
                return;
            }
            // Ensure window is visible (deferred if the app is hidden)
            this.showOrDefer();
            this.window.webContents.send('add-ai-message', text);
            Logger.log('ChatDisplayWindow: AI message forwarded to chat display');
        });

        // Add handler for LLM abort
        ipcMain.on('llm-aborted', () => {
            Logger.log('ChatDisplayWindow: LLM response aborted');
            // this.hide();
            // Reset window state for next interaction
            this.window.webContents.send('reset-state');
        });

        ipcMain.on('typing-key-pressed', (event, key) => {
            Logger.log('ChatDisplayWindow: Typing key received:', key);
            this.showOrDefer();
            this.window.webContents.send('typing-key-pressed', key);
        });

        // A3b accumulator relay: dictation flows com-ring → main → the
        // chat display renderer through its own channel (never
        // typing-key-pressed, which keeps serving only keystrokes).
        // Missing relay = transcription processed but never rendered: the
        // 2026-12-27 trace showed the FSM settling to idle with no text
        // in the box because this hop did not exist.
        ipcMain.on('stt-phrase', (event, text) => {
            Logger.log('ChatDisplayWindow: Dictation phrase received');
            this.showOrDefer();
            this.window.webContents.send('stt-phrase', text);
        });

        // #19 item 7: the ChatDisplay renderer stashed a draft into its
        // input history on hide. Relay to the ring, which owns the
        // transient hint UI. ui.educationalHints is the single switch for
        // educative reminders — expert users can silence them all here.
        ipcMain.on('draft-stashed', () => {
            if (!this.config.get('ui.educationalHints', true)) {
                return;
            }
            const comRing = this.manager.getWindow('comRing');
            if (comRing) {
                comRing.window.webContents.send('draft-stashed');
            }
        });

        ipcMain.on('focus-chat-display', () => {
            Logger.log('ChatDisplayWindow: Focusing window');
            this.showOrDefer();
            if (this.window.isVisible()) {
                this.window.focus();
            }
        });

        // Add handlers for animation events
        ipcMain.on('animation-started', (event, data) => {
            Logger.log('ChatDisplayWindow: Animation started:', data);
            // Forward to ComRing
            const comRing = this.manager?.getWindow('comRing');
            if (comRing) {
                comRing.window.webContents.send('animation-started', data);
            }
        });

        // In ChatDisplayWindow.js
        ipcMain.on('animation-completed', (event, data) => {
            // Logger.log('ChatDisplayWindow: Animation completed event received:', data);

            // Forward to ComRing with additional error handling
            try {
                const comRingWindowWebContents =
                    this.manager?.getWindow('comRing').window.webContents;
                if (!comRingWindowWebContents) {
                    Logger.error('ChatDisplayWindow: ComRing window webContents not available');
                    return;
                }
                comRingWindowWebContents.send('animation-completed', data);
            } catch (error) {
                Logger.error('ChatDisplayWindow: Error forwarding animation-completed event:', error);
            }
        });

    }
}

module.exports = ChatDisplayWindow;
