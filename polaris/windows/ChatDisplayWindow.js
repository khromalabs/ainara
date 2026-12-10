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
                    chatDisplay.send('set-typing-mode-state', false);
                }
                chatDisplay.window.setFocusable(false);
            },
            onShow: (window, manager) => {
                const chatDisplay = manager.getWindow('chatDisplay');
                chatDisplay.window.setFocusable(true);
                // Defensive z-order (#19 item 8): if the ComRing is in
                // document view, both windows are alwaysOnTop and relative
                // stacking is OS-dependent — keep the input bar on top.
                // Document-view composer proposal, stage 1: in document
                // view this float must not fight for stacking or focus —
                // the guard keeps it passive there.
                const comRing = manager.getWindow('comRing');
                if (!(comRing && comRing.isDocumentView)) {
                    chatDisplay.window.moveTop();
                }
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
        // Composer state migration (stage 3): one-shot resolve for the
        // pending input-state export pull.
        this.composerStateResolve = null;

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
     * True while the ComRing is in document view. In that mode the
     * floating bar is a guest, not a surface: it must never pop up, grab
     * focus or fight the z-order (document-view composer proposal,
     * stage 1). Ring mode keeps the current behavior untouched.
     */
    isDocumentViewActive() {
        const comRing = this.manager && this.manager.getWindow('comRing');
        return !!(comRing && comRing.isDocumentView);
    }

    /**
     * Show the window only if the application is visible; otherwise defer.
     * (#19) STT/LLM completion while the user has abandoned the application
     * must not surface this window alone, without the ComRing. The next
     * visibility restore handles the deferred reveal.
     *
     * Stage 1 of the document-view composer proposal: in document view this
     * window is never summoned by streaming or typing relays at all — the
     * known temporary cost is that streaming has no visible text trace in
     * document view until the in-surface stream layer (stage 2) exists.
     */
    showOrDefer() {
        if (this.isDocumentViewActive()) {
            return;
        }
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
        // Stage 1 (document-view composer proposal): the deferred reveal
        // surfaces the floating bar only in ring mode; in document view the
        // content stays in the hidden renderer and the ComRing's own
        // visibility restore brings the document surface back.
        if (this.isDocumentViewActive()) {
            return;
        }
        this.show();
        if (this.isTypingMode) {
            this.window.focus();
            this.send('focus-pending-input');
        }
    }

    /**
     * Pull the floating bar's input state (history, draft stash, box
     * content) for migration into the embedded document composer (stage 3
     * of the document-view composer proposal). Round trip to the renderer:
     * the state lives in the chat-display component. Resolves null on
     * timeout — migration degrades to an empty composer, never blocks the
     * view switch.
     */
    exportComposerState() {
        this.send('composer-state:export');
        return new Promise((resolve) => {
            const timeout = setTimeout(() => {
                if (this.composerStateResolve) {
                    const pending = this.composerStateResolve;
                    this.composerStateResolve = null;
                    pending(null);
                }
            }, 750);
            this.composerStateResolve = (state) => {
                clearTimeout(timeout);
                this.composerStateResolve = null;
                resolve(state);
            };
        });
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

        // Handle for setting typing mode state
        ipcMain.handle('set-typing-mode-state', (event, isTyping) => {
            try {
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

        // File browser staging (docs/architecture/polaris-windowing-model.md,
        // slice 3): com-ring stages the picked reference into the
        // composer draft — terminal only (chip or file pick), so the
        // input surface never appears during browsing. Terminal
        // staging also summons typing mode with focus: the user is
        // done picking and will want to type around the reference.
        ipcMain.on('composer-stage', (event, payload) => {
            const { text, terminal } = payload || {};
            if (!text) {
                return;
            }
            Logger.log('ChatDisplayWindow: staging reference:', text);
            this.showOrDefer();
            this.window.webContents.send('composer-stage', text);
            if (terminal) {
                this.window.webContents.send('enter-typing-mode');
            }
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

        // Composer state migration (document-view composer proposal,
        // stage 3): the renderer answers the export pull; an import from
        // the document surface is forwarded into the floating bar's
        // chat-display component.
        ipcMain.on('composer-state:export', (event, state) => {
            if (this.composerStateResolve) {
                this.composerStateResolve(state);
            }
        });

        ipcMain.on('composer-state:to-chat-display', (event, state) => {
            this.send('composer-state:import', state);
        });

        ipcMain.on('focus-chat-display', () => {
            // Stage 1 (document-view composer proposal): no focus grab from
            // the float while a document surface is up — the peer window
            // keeps the focus it has.
            if (this.isDocumentViewActive()) {
                return;
            }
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
