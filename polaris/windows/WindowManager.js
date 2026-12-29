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

const { screen, ipcMain } = require('electron');
const { EventEmitter } = require('events');
const Logger = require('../framework/logger');

var me;

class WindowManager extends EventEmitter {
    constructor(config) {
        super();
        this.config = config;
        this.windows = new Map();
        this.handlers = {
            onBlur: () => {},
            onShow: () => {},
            onHide: () => {},
            beforeHide: () => {},
            onFocus: () => {},
        };
        this.basePath = null;
        this.lastShowTimestamp = 0;  // Track when we last showed windows
        me = this;
    }

    initialize(windowClasses, basePath) {
        this.basePath = basePath;
        this.handlers = this.collectHandlers(windowClasses);
        this.createWindows(windowClasses);
        this.setupWindowEvents();
    }

    collectHandlers() {  // ( windowClasses )
        // Just create empty base handlers - we'll handle window-specific logic directly
        return {
            onBlur: () => {},
            onShow: () => {},
            onHide: () => {},
            beforeHide: () => {},
            onFocus: () => {},
        };
    }

    createWindows(windowClasses) {
        windowClasses.forEach(WindowClass => {
            const window = new WindowClass(this.config, screen, this, this.basePath);
            this.windows.set(window.prefix, window);
        });
    }

    setupWindowEvents() {
        // Add IPC handler for window hiding
        ipcMain.on('hide-window', () => {
            Logger.log('WindowManager: Received hide-window IPC message');
            this.hideAll();
        });

        // Add new handler for transcriptions
        ipcMain.on('new-transcription', (event, transcription) => {
            Logger.log('WindowManager: Received new transcription');
            const chatDisplay = this.getWindow('chatDisplay');
            if (chatDisplay && chatDisplay.window) {
                chatDisplay.window.webContents.send('display-transcription', transcription);
            } else {
                Logger.error('ChatDisplay window not found or not initialized');
            }
        });

        ipcMain.on('hide-window-all', () => {
            Logger.log('WindowManager: Force hiding all windows');
            this.hideAll(true);
        });

        this.windows.forEach(window => {
            // Store the window class handlers directly on the window object for easy access
            window.handlers = window.constructor.getHandlers();

            window.on('blur', () => {
                // Ignore blur for 500ms after show
                const timeSinceShow = Date.now() - this.lastShowTimestamp;
                if (timeSinceShow < 500) {
                    Logger.log('Ignoring blur shortly after show');
                    return;
                }
                // Add delay to allow focus to settle on another window
                setTimeout(() => {
                    // DevTools freeze (UI-tweaking workflow): while any
                    // surface's own DevTools are open, the global
                    // focus-lost sweep is suspended — the detached
                    // inspector steals focus on every click, and the
                    // surface being inspected would hide itself
                    // mid-tweak. Self-disabling: no DevTools, no freeze
                    // (production unaffected). Pairs with
                    // AINARA_DEVTOOLS=1.
                    const devtoolsOpen = this.getWindows().some(
                        (w) => !w.window.isDestroyed()
                            && w.window.webContents.isDevToolsOpened()
                    );
                    if (devtoolsOpen) {
                        Logger.log('WindowManager: blur ignored - DevTools open (freeze)');
                        return;
                    }
                    if (!this.isAnyApplicationWindowFocused()) {
                        // Document view yield-on-blur (#19 item 1) is now
                        // opt-in: only a PINNED document surface stays up on
                        // focus loss (the user may be comparing against
                        // another app). Unpinned document view behaves like
                        // the ring — hide all; the DOCUMENT SESSION itself
                        // survives the hide (the renderer no longer reverts
                        // to ring mode on window-hide), so the next summon
                        // restores the accumulated workspace. An in-flight
                        // capture is stopped without dissolving in the
                        // pinned branch, matching ComRingWindow.onBlur.
                        const comRing = this.getWindow('comRing');
                        if (comRing && comRing.isDocumentView
                            && comRing.documentPinned) {
                            Logger.log('WindowManager: blur in document view' +
                                ' - staying up (yield-on-blur is ring-mode' +
                                ' only)');
                            comRing.window.webContents.send('stopRecording');
                            if (comRing.stopPTTKeyWatch) {
                                comRing.stopPTTKeyWatch();
                            }
                            return;
                        }
                        Logger.log(`WindowManager: Focus lost to external window - hiding all windows (blur source: ${window.prefix})`);
                        this.hideAll(true);
                        // // Call this window's specific blur handler if it exists
                        // if (window.handlers.onBlur) {
                        //     window.handlers.onBlur(window, this);
                        // }
                    } else {
                        Logger.log('WindowManager: Focus still within application windows');
                    }
                }, 300);
            });

            window.window.webContents.on('crashed', () => {
                Logger.error('Renderer process crashed');
            });

            window.window.on('unresponsive', () => {
                Logger.error('Window became unresponsive');
            });

            window.window.webContents.on('did-finish-load', () => {
                Logger.log(`${window.prefix} finished loading`);
            });

            window.window.webContents.on('dom-ready', () => {
                Logger.log(`${window.prefix} DOM is ready`);
            });

            window.window.on('show', () => {
                Logger.log(`${window.prefix} shown - waiting for window to be ready`);
                if (window.window.webContents.isLoading()) {
                    window.window.webContents.once('did-finish-load', () => {
                        Logger.log(`${window.prefix} loaded - sending window-show event`);
                        window.window.webContents.send('window-show');
                    });
                } else {
                    Logger.log(`${window.prefix} already loaded - sending window-show event`);
                    window.window.webContents.send('window-show');
                }

                // Call this window's specific show handler if it exists
                if (window.handlers.onShow) {
                    window.handlers.onShow(window, this);
                }
            });

            window.window.on('hide', () => {
                window.window.webContents.send('window-hide');
                window.window.webContents.send('stopRecording');

                // Call this window's specific hide handler if it exists
                if (window.handlers.onHide) {
                    window.handlers.onHide(window, this);
                }
            });

            window.on('focus', () => {
                Logger.log(`${window.prefix} gained focus - calling window-specific onFocus handler`);
                // Call this window's specific focus handler if it exists
                if (window.handlers.onFocus) {
                    window.handlers.onFocus(window, this);
                }
            });

            // Add restore event listener to update tray icon if any window is restored
            window.window.on('restore', () => {
                Logger.log(`${window.prefix} restored - checking if any window is visible`);
                setTimeout(() => {
                    const anyVisible = Array.from(this.windows.values()).some(w => w.isVisible());
                    if (anyVisible) {
                        Logger.log('At least one window is visible after restore - updating tray icon to active');
                        me.emit('visibility-changed', 'active');
                    }
                }, 100); // Small delay to ensure state is updated
            });

        });
    }

    isAnyApplicationWindowFocused() {
        return Array.from(this.windows.values())
            .some(window => window.isFocused());
    }

    showAll(force = false) {
        if (force || !me.isAnyVisible()) {
            // Remove throttling before showing windows
            me.applyBackgroundThrottling(false);
            this.lastShowTimestamp = Date.now();  // Update timestamp on show
            me.windows.forEach(window => {
                // Document view is ring-mode-only for the floating bar
                // (document-view composer proposal, stage 3): the composer
                // lives in the document surface, so a global show (tray,
                // shortcuts, show-window IPC) must never resurrect the
                // ChatDisplay float on top of an open document view.
                if (window.prefix === 'chatDisplay') {
                    const comRing = me.getWindow('comRing');
                    if (comRing && comRing.isDocumentView) {
                        Logger.log('showAll: skipping chatDisplay '
                            + '(document view active)');
                        return;
                    }
                }
                window.show();
                Logger.log("showAll: Shown window: " + window.prefix)
            });
            me.emit('visibility-changed', 'active');
        } else {
            Logger.log("showAll: No force and visible windows, skipping.")
        }
    }

    hideAll(force = false) {
        // #19 item 9: trace who dissolve-calls come from. The stack exposes
        // the caller (blur net timeout, IPC 'hide-window', tray, updater...);
        // the snapshot shows what the focus check saw at that instant.
        const snapshot = this.getWindows()
            .map(w => `${w.prefix}:${w.isVisible() ? 'visible' : 'hidden'}${w.isFocused() ? '+focused' : ''}`)
            .join(' ');
        Logger.log(`[HideTrace] hideAll(force=${force}) windows=[${snapshot}]`, {
            stack: new Error().stack,
        });
        if (force || !this.isAnyApplicationWindowFocused()) {
            this.windows.forEach(window => {
                if (window.isVisible()) {
                    // Call window-specific beforeHide handler if it exists
                    if (window.handlers && window.handlers.beforeHide) {
                        window.handlers.beforeHide(window, this);
                    }
                    window.hide();
                    // Background throttling is applied in the window.hide() method
                }
            });
            this.emit('visibility-changed', 'inactive');

            // Apply additional throttling to all windows
            this.applyBackgroundThrottling(true);
        }
    }

    toggleVisibility() {
        if (this.isAnyVisible()) {
            this.hideAll(true);
            return false;
        } else {
            this.showAll();
            this.lastShowTimestamp = Date.now();  // Update timestamp on show
            return true;
        }
    }

    isAnyVisible() {
        return Array.from(this.windows.values())
            .some(window => window.isVisible());
    }

    isEmpty() {
        return this.windows.size === 0;
    }

    cleanup() {
        this.windows.forEach(window => window.close());
        this.windows.clear();
    }

    getWindow(prefix) {
        return this.windows.get(prefix);
    }

    getWindows() {
        return Array.from(this.windows.values());
    }

    // New method to apply background throttling to all windows
    applyBackgroundThrottling(enable) {
        Logger.log(`${enable ? 'Enabling' : 'Disabling'} background throttling for all windows`);

        this.windows.forEach(window => {
            if (window.window && window.window.webContents) {
                window.window.webContents.setBackgroundThrottling(enable);

                // Set frame rate based on visibility
                if (enable) {
                    // Set to absolute minimum (1 FPS) when hidden
                    window.window.webContents.setFrameRate(1);
                } else {
                    // Restore normal frame rate (60 FPS) when visible
                    window.window.webContents.setFrameRate(60);
                }
            }
        });
    }
}

module.exports = { WindowManager };
