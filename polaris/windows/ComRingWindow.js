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
const ConfigHelper = require('../framework/ConfigHelper');
const Notifier = require('../framework/notifier');
const KeyState = require('../framework/key-state');
const loudness = require('loudness');
// const { EventEmitter } = require('events');

// const myEmitter = new EventEmitter();

class ComRingWindow extends BaseWindow {
    static getHandlers() {
        return {
            onShow: (window, manager) => {
                const comRing = manager.getWindow('comRing');
                if (comRing) {
                    // comRing.focus();
                    comRing.window.webContents.send('window-show');
                }
            },
            beforeHide: (window) => {
                if (window.prefix === 'comRing') {
                    window.window.webContents.send('window-hide');
                    window.window.webContents.send('stopRecording');
                    window.stopPTTKeyWatch();
                }
            },
            onBlur: async (window, manager) => {
                const chatDisplay = manager.getWindow('chatDisplay');
                // Don't auto-hide if in typing mode
                if (window.prefix !== 'comRing' ||
                    !window.isVisible() || chatDisplay.isTypingMode) {
                    return;
                }
                // DevTools freeze (UI-tweaking workflow): while the ring's
                // own DevTools are open, yield-on-blur is suspended — the
                // detached inspector steals focus on every click, and the
                // surface being inspected would hide itself mid-tweak.
                // Self-disabling: no DevTools, no freeze (production
                // unaffected). Pairs with AINARA_DEVTOOLS=1.
                // NOTE (2026-12-29): this handler is currently DEAD CODE —
                // WindowManager never delegates blur to per-window
                // handlers (the call is commented out in its blur
                // listener); ALL blur policy lives in the WindowManager
                // sweep, which carries its own copy of the DevTools
                // freeze. Kept in sync until the layering is consolidated
                // (see docs/proposals/com-ring-ui-disappearance.md).
                if (window.window.webContents.isDevToolsOpened()) {
                    return;
                }
                // Yield-on-blur stays a ring-mode default. In document
                // view the window only stays up when the user PINNED it
                // (pin button next to the document close button):
                // visibility on focus loss is opt-in. Unpinned document
                // view falls through to the ring-mode hide — the WINDOW
                // hides, but the document session survives it (the
                // renderer no longer reverts to ring mode on
                // window-hide), so the next summon restores the
                // accumulated workspace. Either way, an in-flight capture
                // must not survive focus loss (#19 item 5).
                if (window.isDocumentView && window.documentPinned) {
                    window.window.webContents.send('stopRecording');
                    window.stopPTTKeyWatch();
                    return;
                }
                window.window.webContents.send('window-hide');
                window.hide();
            },
            onFocus: () => {
                Logger.log('ComRingWindow RECEIVED FOCUS');
            }
        };
    }

    constructor(config, screen, manager, basePath) {
        const { width: screenWidth, height: screenHeight } = screen.getPrimaryDisplay().workAreaSize;
        const windowWidth = config.get('comRing.width', 300);
        const windowHeight = config.get('comRing.height', 200);
        const options = {
            width: windowWidth,
            height: windowHeight,
            x: config.get('comRing.x', (screenWidth / 2) - (windowWidth / 2)),
            y: config.get('comRing.y', (screenHeight / 2) - (windowHeight / 2)),
            skipTaskbar: false, // Show taskbar icon for ComRingWindow
            type: 'normal',  // Override to normal for keyboard focus
            focusable: true,  // Explicitly set focusable
            alwaysOnTop: true
        };

        super(config, 'comRing', options, basePath);

        this.manager = manager; // Store reference to window manager
        this.loadContent('./components/com-ring.html');
        this.setupEventHandlers();
        this.originalSize = [windowWidth, windowHeight];
        this.originalPosition = [options.x, options.y];
        this.isDocumentView = false;
        // Document view pin (#19 follow-up): session-level, reset on
        // construction; toggled from the document surface's pin button
        // and cleared whenever the view returns to ring mode.
        this.documentPinned = false;
        this.originalVolume = null;
        this.onAnimation = false;
        // Latest view switch requested while a resize animation was running
        // (#19 item 3); applied when the animation completes.
        this.pendingViewMode = null;
        // Switch choreography: guards the async applyViewMode chain
        // (fade → morph → move → fade-in) against re-entrant switches.
        this._switchingView = false;
        this.floatAnchorResolve = null;
        // Session-level backend trust for the PTT key watch (#19 item 5): set
        // once the OS key-state backend has ever reported the trigger key
        // down. From then on an "up" report is trusted even within a
        // recording that never showed a down (e.g. the key was released
        // before the first poll after a fast tap).
        this.pttKeyWatchTrusted = false;
    }

    setupEventHandlers() {
        super.setupBaseEventHandlers();

        const { ipcMain } = require('electron');

        ipcMain.on('show-window', async () => {
            if (this.manager && !this.isVisible()) {
                this.manager.showAll(true);
            }
        });

        // Pin state for the document view (#19 follow-up): unpinned,
        // the expanded surface hides on blur exactly like the ring;
        // pinned, it keeps the old yield-on-blur persistence. Main owns
        // the authoritative state (blur decisions happen here) and
        // echoes it back so every renderer-side pin button mirrors it.
        ipcMain.on('document-pin:set', (event, args) => {
            this.documentPinned = !!(args && args.pinned);
            this.window.webContents.send('document-pin:state', this.documentPinned);
            Logger.log(`ComRingWindow: document view pin -> ${this.documentPinned}`);
        });

        // Layered Tab (A3b follow-up): the float requests a surface
        // switch while it holds keyboard focus (ring mode, typing).
        ipcMain.on('composer-tab-switch', () => {
            const comRing = this.manager.getWindow('comRing');
            if (comRing) {
                comRing.window.webContents.send('composer-tab-switch');
            }
        });

        // Staged references (file/cwd terminal picks): the com-ring
        // renderer owns the file browser; the float owns the draft —
        // renderer-to-renderer IPC doesn't exist, so this relay carries
        // the pick to the one input surface (composer unification).
        ipcMain.on('stage-reference', (event, text) => {
            const chatDisplay = this.manager.getWindow('chatDisplay');
            if (chatDisplay && !chatDisplay.window.isDestroyed()) {
                chatDisplay.showOrDefer();
                chatDisplay.window.webContents.send('stage-reference', text);
            }
        });

        // Composer unification: the com-ring renderer measures the bar
        // anchor rect (same spot the embedded composer occupied — just
        // below the document frame). The pending measurement (switch
        // choreography) consumes the reply; stray later adjustments fall
        // through to a direct geometry apply.
        ipcMain.on('float-geometry:set', (event, rect) => {
            if (!rect || !this.window || this.window.isDestroyed()) {
                return;
            }
            if (this.floatAnchorResolve) {
                this.floatAnchorResolve(rect);
                return;
            }
            if (!this.isDocumentView) {
                return;
            }
            const chatDisplay = this.manager.getWindow('chatDisplay');
            if (!chatDisplay || chatDisplay.window.isDestroyed()) {
                return;
            }
            const { screen } = require('electron');
            const contentBounds = this.window.getContentBounds();
            const { height: screenHeight } = screen.getPrimaryDisplay().size;
            const x = contentBounds.x + rect.x;
            const y = contentBounds.y + rect.y;
            // The bar grows downward into the strip below the frame; the
            // window wraps the strip and stops at the screen bottom.
            const height = Math.max(120, Math.min(240, screenHeight - y));
            chatDisplay.setGeometry({ x, y, width: rect.width, height }, true);
        });

        ipcMain.on('ptt-start', async (event, pollKey) => {
            // Arm the OS key-state watcher (#19 item 5): if Electron drops
            // the Space keyup, this is what forces the release. The paired
            // stop happens in the 'ptt-stop' handler / beforeHide.
            // pollKey: the key that actually started this recording (the
            // show key doubles as PTT when the UI is focused, A3a) — the
            // watch must poll the held key, not the configured one.
            this.startPTTKeyWatch(pollKey);
            if (this.config.get('stt.lowerVolume', true)) {
                try {
                    this.originalVolume = await loudness.getVolume();
                    const newVolume = 0; // Math.round(this.originalVolume * 0.2);
                    await loudness.setVolume(newVolume);
                    Logger.log(`Volume lowered to ${newVolume}% (from ${this.originalVolume}%)`);
                } catch (err) {
                    Logger.error('Failed to lower system volume:', err);
                    this.originalVolume = null; // Reset on error
                }
            }
        });

        ipcMain.on('ptt-stop', async () => {
            this.stopPTTKeyWatch();
            if (this.config.get('stt.lowerVolume', true) && this.originalVolume !== null) {
                try {
                    await loudness.setVolume(this.originalVolume);
                    Logger.log(`Volume restored to ${this.originalVolume}%`);
                } catch (err) {
                    Logger.error('Failed to restore system volume:', err);
                } finally {
                    this.originalVolume = null;
                }
            }
        });

        ipcMain.on('set-view-mode', (event, args) => {
            // #19 item 3: never drop a view switch. During a resize
            // animation OR an in-flight choreographed switch (fade → morph
            // → move → fade-in), remember the latest requested target and
            // apply it when the current one completes — dropping it here
            // left renderer and main with divergent views.
            if (this._switchingView || this.onAnimation) {
                this.pendingViewMode = args;
                return;
            }
            this._switchingView = true;
            Promise.resolve(this.applyViewMode(args))
                .catch(err => Logger.log('ComRingWindow: view switch failed:', err))
                .finally(() => {
                    this._switchingView = false;
                    if (this.pendingViewMode) {
                        const pending = this.pendingViewMode;
                        this.pendingViewMode = null;
                        Logger.log(`[ViewTrace] applying queued view switch: ${pending.view}`);
                        this._switchingView = true;
                        Promise.resolve(this.applyViewMode(pending))
                            .catch(err => Logger.log('ComRingWindow: view switch failed:', err))
                            .finally(() => { this._switchingView = false; });
                    }
                });
        });

        ipcMain.on('com-ring-focus', () => {
            this.window.focus();
        });

        ipcMain.on('process-typed-message', (event, message) => {
            Logger.log('Received typed message:', message);
            this.window.webContents.send('process-typed-message', message);
        });

        ipcMain.on('exit-typing-mode', () => {
            Logger.log('ComRingWindow: Exiting typing mode');
            this.window.focus();
            this.window.webContents.send('exit-typing-mode');
            Logger.log('ComRingWindow: Focusing window');
        });

        ipcMain.on('send-notification', (event, message) => {
            Notifier.show(message);
        });

        // ipcMain.on('ready-to-show', (event, message) => {
        //     this.window.focus();
        // });

        this.window.webContents.on('did-finish-load', async () => {
            // DevTools behind AINARA_DEVTOOLS=1 (same convention as
            // AINARA_LOG_ELECTRON): a debug aid that must never depend
            // on the backend config fetch succeeding — pybridge may
            // still be booting when this fires, and fetchBackendConfig
            // rethrows, which would kill this async handler before the
            // call. Detached, so the always-on-top transparent overlay
            // never swallows it.
            if (process.env.AINARA_DEVTOOLS === '1') {
                this.window.webContents.openDevTools({ mode: 'detach' });
            }
            try {
                this.backendConfig = await ConfigHelper.fetchBackendConfig();
                const memoryEnabled = this.backendConfig?.memory?.enabled || false;
                this.window.webContents.send('set-memory-state', memoryEnabled);
            } catch (err) {
                Logger.error(
                    'ComRingWindow: backend config fetch failed:', err
                );
            }
        });

        // Add ComRing specific IPC handlers
        this.window.webContents.on('ipc-message', (event, channel, ...args) => {
            switch (channel) {
                case 'recording-started':
                    Logger.log('Recording started');
                    break;
                case 'recording-stopped':
                    Logger.log('Recording stopped');
                    break;
                case 'recording-error':
                    Logger.error('Recording error:', ...args);
                    break;
                case 'typing-mode-changed':
                    Logger.log('Typing mode changed:', ...args);
                    break;
            }
        });
    }

    /**
     * Polls the OS-level state of the PTT trigger key while recording.
     *
     * Electron can silently drop the DOM keyup event (see #19 item 5), leaving
     * push-to-talk stuck. This watcher is the games-style fix: instead of
     * trusting the event stream, it samples the physical key state and forces
     * a stop when the OS reports the key up.
     *
     * The watcher "arms" either immediately (the renderer only sends
     * 'ptt-start' in response to a physical keydown, so the key is down *now*
     * - an immediate first poll confirms it) or on the first poll that
     * observes the key down. If the platform backend cannot actually see the
     * key (e.g. XWayland not seeing native Wayland clients, unmapped key), it
     * never trusts a "no" answer and degrades to the pre-existing event-only
     * behavior instead of force-stopping valid recordings. However, once the
     * backend has proven it can see the trigger key at any point in this
     * session (pttKeyWatchTrusted), an "up" report is trusted even if this
     * particular recording never showed a down - that means the key was
     * released before the first poll (fast tap, delayed start), and if the
     * recording is still going the keyup event was dropped and the force-stop
     * is exactly what is needed.
     */
    startPTTKeyWatch(pollKey = null) {
        this.stopPTTKeyWatch();
        if (!KeyState.isAvailable()) {
            Logger.warn('PTT key watch: no OS key-state backend available, '
                + 'relying on keyup events only');
            return;
        }
        // No separate PTT key exists anymore (the show key doubles as
        // push-to-talk); the fallback polls the show key. Recordings
        // started via 'trigger-key-press' always pass the held key.
        const triggerKey = pollKey || this.config.get('shortcuts.show', 'F1');
        const pollMs = 250;
        const armTimeoutPolls = 4; // 1s to observe the key down, else untrust
        // Immediate first poll: arm without waiting for the first interval
        // tick, so a short tap or a delayed ptt-start cannot slip past.
        let armed = KeyState.isDown(triggerKey) === true;
        if (armed) this.pttKeyWatchTrusted = true;
        let polls = 0;
        Logger.log(`PTT key watch: polling state of ${triggerKey} every ${pollMs}ms`
            + (armed ? ' (armed immediately)' : ''));
        this.pttKeyWatcher = setInterval(() => {
            const down = KeyState.isDown(triggerKey);
            if (down === null) {
                Logger.warn('PTT key watch: key state query failed, disarming');
                this.stopPTTKeyWatch();
                return;
            }
            if (down) {
                if (!armed) Logger.log('PTT key watch: armed (key observed down)');
                armed = true;
                this.pttKeyWatchTrusted = true;
                return;
            }
            if (armed || this.pttKeyWatchTrusted) {
                Logger.log('PTT key watch: OS reports key released '
                    + '(keyup event missed?) - stopping recording');
                this.window.webContents.send('stopRecording');
                this.stopPTTKeyWatch();
            } else if (++polls >= armTimeoutPolls) {
                Logger.warn('PTT key watch: backend never reported ' + triggerKey
                    + ' down, disabling force-stop (untrustworthy backend)');
                this.stopPTTKeyWatch();
            }
        }, pollMs);
    }

    stopPTTKeyWatch() {
        if (this.pttKeyWatcher) {
            clearInterval(this.pttKeyWatcher);
            this.pttKeyWatcher = null;
        }
    }

    // Applies a view switch: expands the window to document size or
    // restores it to ring size. Async — runs the full switch
    // choreography (fade float → morph → move float while hidden →
    // fade float in). Called by the set-view-mode handler (which guards
    // re-entrancy and applies pending switches), or after a resize
    // animation finishes.
    async applyViewMode(args) {
        const { screen } = require('electron');
        console.log(`[ViewTrace] applyViewMode: ${args.view} (isDocumentView=${this.isDocumentView}, pending=${!!this.pendingViewMode})`);
        if (args.view === 'document' && !this.isDocumentView) {
            const display = screen.getPrimaryDisplay();
            const workArea = display.workArea;
            const { width: screenWidth, height: screenHeight } = workArea;

            // Near-full use of the screen: work area (excludes system
            // taskbars/docks) minus a slim 1% breathing border per edge.
            const docHeight = Math.round(screenHeight * .98);
            const docWidth = Math.round(screenWidth * .98);

            // Switch choreography (composer unification): every window
            // moves while nothing is visible. Phase 1+2 — fade the float
            // out and hide it, so the com-ring morph below races nobody.
            const stash = await this.stashFloatForSwitch();

            // Store current position before resizing
            if (!this.isDocumentView) {
                const [currentX, currentY] = this.window.getPosition();
                this.originalPosition = [currentX, currentY];
            }

            const targetX = Math.round(workArea.x + (screenWidth - docWidth) / 2);
            const targetY = Math.round(workArea.y + (screenHeight - docHeight) / 2);

            this.window.setResizable(true);
            this.window.setMinimumSize(400, 300);
            // Document view is a peer window, not an overlay: drop
            // always-on-top so the expanded surface can go behind other
            // apps (yield-on-blur already lets it stay up on focus loss).
            // Ring mode restores the overlay behavior.
            this.window.setAlwaysOnTop(false);
            // Phase 3 — the ring morphs into the document surface.
            await this.animateBounds({ x: targetX, y: targetY, width: docWidth, height: docHeight }, 400);
            this.isDocumentView = true;

            // Phase 4+5 — re-wrap the float window around the bar strip
            // (measured AFTER the morph: the anchor depends on the final
            // bounds) while it is still hidden, then reveal it with a
            // fade-in at its new spot. The draft never moves.
            await this.restoreFloatForSwitch(stash, async (chatDisplay) => {
                chatDisplay.window.webContents.send('view-context', { mode: 'document' });
                const rect = await this.measureFloatAnchor();
                if (rect) {
                    const contentBounds = this.window.getContentBounds();
                    const x = contentBounds.x + rect.x;
                    const y = contentBounds.y + rect.y;
                    const height = Math.max(120, Math.min(240, screenHeight - y));
                    chatDisplay.setGeometry({ x, y, width: rect.width, height }, false);
                } else {
                    chatDisplay.restoreGeometry(false);
                }
            });

        } else if (args.view === 'ring' && this.isDocumentView) {
            // Restore original size and position
            const [originalWidth, originalHeight] = this.originalSize;
            this.window.setMinimumSize(originalWidth, originalHeight);
            // Post-blur revert: when the revert arrives while the window
            // is hidden (unpinned document view hides on blur and the
            // renderer reverts on window-hide), there is nothing to
            // animate. Resizing a hidden, 1 FPS-throttled window frame
            // by frame is what leaves the next summon mapped with a
            // stale wrong-size buffer — apply the ring bounds directly.
            if (!this.window.isVisible()) {
                this.window.setBounds({
                    x: this.originalPosition[0],
                    y: this.originalPosition[1],
                    width: originalWidth,
                    height: originalHeight,
                }, false);
                this.window.setResizable(false);
                this.window.setAlwaysOnTop(true);
                this.isDocumentView = false;
                // Composer unification: the float returns to ring bounds
                // even when the revert arrives while hidden (next summon
                // must not inherit document geometry).
                const chatDisplay = this.manager.getWindow('chatDisplay');
                if (chatDisplay && !chatDisplay.window.isDestroyed()) {
                    chatDisplay.window.webContents.send('view-context', { mode: 'ring' });
                    chatDisplay.restoreGeometry(false);
                }
                return;
            }
            // Switch choreography: same fade-out → hide → morph →
            // move-while-hidden → fade-in sequence as the document path.
            const stash = await this.stashFloatForSwitch();
            let fixMouse = 'fixMouse' in args ? args.fixMouse : true;
            await this.animateBounds({ x: this.originalPosition[0], y: this.originalPosition[1], width: originalWidth, height: originalHeight }, 400, fixMouse);
            this.window.setResizable(false);
            // Ring mode is the ambient overlay again: restore
            // always-on-top. This MUST happen before the float reveal:
            // raising the ring AFTER the float took focus re-maps the
            // window and steals the OS focus straight back, leaving the
            // visible bar keyboard-dead.
            this.window.setAlwaysOnTop(true);
            this.isDocumentView = false;
            await this.restoreFloatForSwitch(stash, (chatDisplay) => {
                chatDisplay.window.webContents.send('view-context', { mode: 'ring' });
                chatDisplay.restoreGeometry(false);
            });
        }
    }

    /**
     * Switch choreography, phase 1+2: fade the float out (renderer CSS,
     * 250ms) and hide it — the view morph then moves every window while
     * nothing is visible, which is the only race-free way to relocate
     * windows in Electron.
     */
    async stashFloatForSwitch() {
        const chatDisplay = this.manager.getWindow('chatDisplay');
        if (!chatDisplay || chatDisplay.window.isDestroyed()) {
            return { chatDisplay: null, wasVisible: false };
        }
        const wasVisible = chatDisplay.window.isVisible();
        if (wasVisible) {
            chatDisplay.window.webContents.send('float-fade', false);
            await new Promise(resolve => setTimeout(resolve, 280));
            chatDisplay.window.hide();
        }
        return { chatDisplay, wasVisible };
    }

    /**
     * Switch choreography, phase 4+5: apply the float's geometry for the
     * NEW view while it is still hidden, then show + fade it back in at
     * its new spot. A visible float returns; a typing session always
     * does (the preserved draft must be typable after the switch).
     */
    async restoreFloatForSwitch(stash, geometryFn) {
        const { chatDisplay, wasVisible } = stash;
        if (!chatDisplay || chatDisplay.window.isDestroyed()) {
            return;
        }
        await geometryFn(chatDisplay);
        if (wasVisible || this.isTypingMode) {
            // setFocusable(true) FIRST: onHide marks the float
            // non-focusable, and the WindowManager's onShow restore runs
            // on the (asynchronous) 'show' event — which on X11 lands
            // AFTER the focus() below, making a bare show()+focus() a
            // silent no-op and leaving the revealed bar keyboard-dead.
            chatDisplay.window.setFocusable(true);
            chatDisplay.window.show();
            chatDisplay.window.moveTop();
            chatDisplay.window.webContents.send('float-fade', true);
            // The bar was on screen when the switch started (or a typing
            // session is live): it takes focus back, whichever view it
            // landed in — the user continues typing immediately.
            chatDisplay.window.focus();
            chatDisplay.window.webContents.send('focus-float-input');
        }
    }

    /**
     * Switch choreography, geometry measurement: round trip to the
     * com-ring renderer for the bar-anchor rect (the spot the old
     * embedded composer occupied). Resolves null on timeout — the float
     * then falls back to its ring bounds, never blocks the switch.
     */
    measureFloatAnchor() {
        return new Promise((resolve) => {
            const timeout = setTimeout(() => {
                this.floatAnchorResolve = null;
                resolve(null);
            }, 500);
            this.floatAnchorResolve = (rect) => {
                clearTimeout(timeout);
                this.floatAnchorResolve = null;
                resolve(rect);
            };
            this.requestFloatGeometry();
        });
    }

    /**
     * Composer unification: ask the com-ring renderer to measure the bar
     * anchor (the spot the embedded composer occupied) — the reply on
     * 'float-geometry:set' re-wraps the float window around the strip
     * below the document frame. Sent AFTER the view animation settles:
     * the anchor rect depends on the final window size.
     */
    requestFloatGeometry() {
        if (this.window && !this.window.isDestroyed()) {
            this.window.webContents.send('request-float-geometry');
        }
    }

    animateBounds(targetBounds, duration, fixMouse = true) {
        return new Promise(resolve => {
            const startBounds = this.window.getBounds();
            const startTime = Date.now();

            this.onAnimation = true;
            this.window.webContents.send('on-animation');

            const animationInterval = setInterval(() => {
                const elapsedTime = Date.now() - startTime;
                const progress = Math.min(elapsedTime / duration, 1);

                // Ease-out function for a smoother stop
                const easeOutProgress = 1 - Math.pow(1 - progress, 3);

                const newBounds = {
                    x: Math.round(startBounds.x + (targetBounds.x - startBounds.x) * easeOutProgress),
                    y: Math.round(startBounds.y + (targetBounds.y - startBounds.y) * easeOutProgress),
                    width: Math.round(startBounds.width + (targetBounds.width - startBounds.width) * easeOutProgress),
                    height: Math.round(startBounds.height + (targetBounds.height - startBounds.height) * easeOutProgress)
                };

                // Use animate: false because we are creating the animation frames manually
                this.window.setBounds(newBounds, false);

                if (progress >= 1) {
                    clearInterval(animationInterval);
                    // Ensure the final size is exact
                    this.window.setBounds(targetBounds, false);

                    if (fixMouse) {
                        // Fix for mouse event capture post-animation
                        this.window.hide();
                        this.window.show();
                        this.window.focus();
                        this.window.setFocusable(true);
                        this.window.setIgnoreMouseEvents(false, { forward: false });
                    }
                    this.onAnimation = false;
                    this.window.webContents.send('not-on-animation');
                    // Pending switches are applied by the set-view-mode
                    // handler once the choreographed applyViewMode settles
                    // (the old here-recursion could re-enter mid-switch).
                    resolve();
                }
            }, 16); // ~60 FPS
        });
    }
}

module.exports = ComRingWindow;
