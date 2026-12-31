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

const { app, Tray, Menu, dialog, globalShortcut, BrowserWindow, ipcMain, shell, screen, Notification, net } = require('electron');
const fs = require('fs');
// // AUTO-UPDATER (retired): see note above checkForUpdates()
// const { autoUpdater } = require('electron-updater');
const { EventEmitter } = require('events');
// // AUTO-UPDATER (retired): semver is only used by the auto-update block
// const semver = require('semver');
// const yargs = require('yargs/yargs');
// const { hideBin } = require('yargs/helpers');
const path = require('path');
const { migrateToSavedGamesIfNeeded } = require('./framework/WindowsMigration');
const ConfigManager = require('./framework/config');
const { WindowManager } = require('./windows/WindowManager');
const ComRingWindow = require('./windows/ComRingWindow');
const ChatDisplayWindow = require('./windows/ChatDisplayWindow');
const SplashWindow = require('./windows/SplashWindow');
// // AUTO-UPDATER (retired): progress window for the auto-update block
// const UpdateProgressWindow = require('./windows/UpdateProgressWindow');
const ServiceManager = require('./framework/ServiceManager');
const SentinelRunner = require('./framework/SentinelRunner');
const SentinelWindow = require('./windows/SentinelWindow');
const ConfigHelper = require('./framework/ConfigHelper');
const { TOS_VERSION } = require('./framework/constants');
const Logger = require('./framework/logger');
const process = require('process');
const { nativeTheme } = require('electron');
const debugMode = true;
const ollama = require('ollama');

// // Add this helper function near other helpers
// async function checkInternetConnection() {
//     const dns = require('dns').promises;
//     try {
//         await dns.resolve('google.com');
//         return true;
//     } catch (err) {
//         try {
//             // Fallback check
//             await dns.resolve('cloudflare.com');
//             return true;
//         } catch (err2) {
//             return false;
//         }
//     }
// }


const config = new ConfigManager();

function detectSentinelRequest() {
    if (process.argv.includes('--sentinel')) {
        return { sentinel: true, invalidEnvValue: null };
    }
    const raw = (process.env.AINARA_SENTINEL_MODE || '').trim().toLowerCase();
    if (!raw) return { sentinel: false, invalidEnvValue: null };
    if (['1', 'true', 'yes', 'on'].includes(raw)) {
        return { sentinel: true, invalidEnvValue: null };
    }
    if (['0', 'false', 'no', 'off'].includes(raw)) {
        return { sentinel: false, invalidEnvValue: null };
    }
    return { sentinel: false, invalidEnvValue: raw };
}

const requestedSentinel = detectSentinelRequest();
let activeMode = 'polaris'; // 'polaris' | 'sentinel'

// // AUTO-UPDATER (retired): update info tracked by the auto-update block
// let updateAvailable = null;
let windowManager = null;
let tray = null;
let shortcutRegistered = false;
let splashWindow = null;
let setupWindow = null;
let wizardActive = false;
// // AUTO-UPDATER (retired): progress window state for the auto-update block
// let updateProgressWindow = null;
let ollamaClient = null;
let appReady = false;
let docsSites = [];

const shortcutKey = config.get('shortcuts.show', 'F1');
// NOTE: `shortcuts.trigger` is retired — the show key doubles as
// push-to-talk (summon when hidden, hold-to-talk when visible), so
// there is no separate trigger key anymore. Legacy config values for
// it are inert.
const hideKey = config.get('shortcuts.hide', 'Escape');
const myEmitter = new EventEmitter();

let trayState = null;
let trayListening = null;
let trayNotifications = null;

function applyAutoStartSetting() {
    const autoStartEnabled = config.get('startup.autoStart', false);
    Logger.info(`Applying auto-start setting. Enabled: ${autoStartEnabled}`);
    // This API is cross-platform and handles the underlying OS specifics.
    app.setLoginItemSettings({
        openAtLogin: autoStartEnabled,
        path: app.getPath('exe') // This is used by Windows and ignored by others.
    });
}

// Check if this is the first run of the application
function isFirstRun() {
    return !config.get('setup.completed', false);
}

// True when the stored ToS acceptance predates the current terms version,
// meaning the setup wizard must be shown so the user can re-accept.
function needsTosReacceptance() {
    return config.get('setup.tosAcceptedVersion', '') !== TOS_VERSION;
}

var executingSetupComplete = false;

async function setupComplete() {
    if (executingSetupComplete) {
        return;
    }
    executingSetupComplete = true;
    Logger.info('Setup completed, starting application');
    wizardActive = false;
    // Notify com-ring wizard not active anymore
    BrowserWindow.getAllWindows().forEach(window => {
        if (!window.isDestroyed()) {
            window.webContents.send('wizard-status', false);
        }
    });

    // Close setup window
    try {
        if (setupWindow && !setupWindow.isDestroyed()) {
            setupWindow.destroy();
        }
    } catch (error) {
        Logger.error('Error closing setupWindow:' + error);
        app.quit();
        executingSetupComplete = false;
        return;
    }

    if (! await ServiceManager.stopServices() ) {
        splashWindow.close();
        dialog.showErrorBox(
            'Service Error',
            'Failed to stop required services. Please check the logs for details.'
        );
        app.quit();
        executingSetupComplete = false;
        return;
    }

    // Restart application
    Logger.info('Reinitializing application (firstInitialization=false)');
    if (requestedSentinel.sentinel) {
        activeMode = 'sentinel';
        await startSentinelMode();
    } else {
        await appInitialization(false);
    }
    executingSetupComplete = false;
}


// Show the setup wizard for first-time users
function showSetupWizard(validationErrors = []) {
    if (validationErrors && validationErrors.length > 0 && config.get("setup.completed", false)) {
        Logger.warn('Configuration validation failed, invalidating setup.complete because of these errors:', validationErrors);
        config.set("setup.completed", false);
    } else {
        Logger.info('Showing setup wizard');
    }

    // Notify com-ring wizard active
    BrowserWindow.getAllWindows().forEach(window => {
        if (!window.isDestroyed()) {
            window.webContents.send('wizard-status', true);
        }
    });

    if (tray) { tray.destroy(); tray = null; }
    config.set('setup.completed', false);
    globalShortcut.unregisterAll();
    shortcutRegistered = false;

    wizardActive = true;

    const theme = nativeTheme.shouldUseDarkColors ? 'dark' : 'light';
    const iconPath = path.resolve(__dirname, 'assets', `tray-icon-active-${theme}.png`);
    const { width: screenWidth, height: screenHeight } = screen.getPrimaryDisplay().workAreaSize;

    setupWindow = new BrowserWindow({
        width: Math.floor(screenWidth * 0.7),
        height: Math.floor(screenHeight * 0.95),
        webPreferences: {
            nodeIntegration: true,
            contextIsolation: false
        },
        title: 'Polaris Setup',
        show: false,
        center: true,
        resizable: false,
        frame: false,
        skipTaskbar: false,
        transparent: true,
        iconPath: iconPath,
        hasShadow: false
    });
    // setupWindow.openDevTools();

    // If the user closes the setup wizard from the taskbar/Alt+F4,
    // quit the whole app so hidden services are not left running.
    let setupQuitRequested = false;
    setupWindow.on('close', (event) => {
        if (setupQuitRequested) return;
        event.preventDefault();
        setupQuitRequested = true;
        app.quit();
    });

    setupWindow.setIcon(iconPath);
    setupWindow.loadFile(
        path.join(__dirname, 'components', 'setup.html'),
        { query: { mode: 'full' } }
    );

    setupWindow.once('ready-to-show', () => {
        if (validationErrors && validationErrors.length > 0 && config.get("setup.completed", false)) {
            dialog.showErrorBox(
                'Configuration Error',
                'The configuration is missing some required values. The setup wizard will now launch. Error(s):\n\n' + validationErrors
            );
        }
        setupWindow.show();
    });
}

async function checkConfigAndProceed() {
    // User quit during startup (splash ✕ / Alt+F4): performShutdown is
    // already running — never open the wizard or surface errors on a
    // dying app.
    if (isShuttingDown) {
        return false;
    }
    const pybridgeUrl = config.get('pybridge.api_url', 'http://127.0.0.1:8101');
    try {
        // Use Electron's net module for requests to avoid external dependencies
        const { net } = require('electron');
        const response = await net.fetch(`${pybridgeUrl}/config/status`);

        if (!response.ok) {
            throw new Error(`HTTP error! status: ${response.status}`);
        }
        const configStatus = await response.json();

        // Show wizard if it's the first run, the ToS version changed, or the original config was invalid
        if (isFirstRun() || needsTosReacceptance() || !configStatus.initial_config_valid) {
            if (splashWindow && !splashWindow.window.isDestroyed()) {
                splashWindow.close();
            }
            showSetupWizard(configStatus.errors);
            return false; // Indicates we should stop normal startup
        }
        return true; // Indicates we should proceed
    } catch (error) {
        appHandleCriticalError(new Error(`Could not verify configuration with PyBridge service. ${error.message}`));
        return false;
    }
}

function initializeOllamaClient() {
    const serverIp = config.get('ollama.serverIp', '127.0.0.1');
    const port = config.get('ollama.port', 11434);
    ollamaClient = new ollama.Ollama({ host: `http://${serverIp}:${port}` });
    Logger.info(`Ollama client initialized with server: ${serverIp}:${port}`);
}

// // AUTO-UPDATER (retired): APPX/MSIX packaged-environment detection,
// used only by the retired auto-update paths (see note above checkForUpdates()).
// TODO seems to be not working force true
// function isRunningAsAppX() {
//     return true;
//     return !!process.env.PackageFamilyName;
// }

async function appFirstInitializationTasks() {
    const singleInstanceLock = app.requestSingleInstanceLock();

    if (!singleInstanceLock) {
        // App is already running this will force visibility
        app.quit();
        return;
    }

    app.on('second-instance', () => {
        if (windowManager && appReady) {
            windowManager.showAll();
        }
    });

    Logger.setDebugMode(debugMode);
    app.isQuitting = false;
    app.isRefreshing = false;
    app.commandLine.appendSwitch('ozone-platform', 'x11');
    await app.whenReady();

    // Apply auto-start setting on launch (in case it drifted, e.g. a reinstall
    // or the user toggled it outside Ainara).
    applyAutoStartSetting();

    // --- Sentinel mode fork (before any Polaris-only initialization) ---
    if (requestedSentinel.invalidEnvValue) {
        dialog.showErrorBox(
            'Ainara Polaris',
            `Unrecognized value "${requestedSentinel.invalidEnvValue}" for the ` +
            'AINARA_SENTINEL_MODE environment variable.\n\n' +
            'Starting in normal live assistant mode.'
        );
    }

    if (requestedSentinel.sentinel) {
        if (process.env.AINARA_ONLY_POLARIS) {
            Logger.warning(
                'AINARA_ONLY_POLARIS is set but Sentinel mode was requested; ' +
                'Sentinel mode takes precedence'
            );
        }
        if (config.get('setup.completed', false)) {
            Logger.info('Sentinel mode requested and setup completed, entering Sentinel');
            activeMode = 'sentinel';
            await startSentinelMode();
            return true;
        }
        Logger.info('Sentinel mode requested but setup incomplete, running setup first');
    }

    // Initialize Ollama client
    initializeOllamaClient();

    // Initialize window manager and windows
    windowManager = new WindowManager(config);
    windowManager.initialize(
        [ComRingWindow, ChatDisplayWindow],
        __dirname
    );

    let firstTimeShow = true;

    // Listen for visibility changes to handle tray, shortcuts, and focus
    windowManager.on('visibility-changed', (state) => {
        if(updateTrayIcon) {
            updateTrayIcon(state);
        }

        if (state === 'active') {
            // Focus comRing (original showWindowsBackend logic). Shortcut
            // registration is NOT managed here anymore: it is persistent
            // (see appSetupShortcuts), so the key also works while a
            // document view sits unfocused behind other apps.
            const comRing = windowManager.getWindow('comRing');
            setTimeout(() => {
                if (comRing) {
                    // Deferred background work (#19): when a review decision
                    // is pending (typing mode restored while the app was
                    // hidden), the ChatDisplay keeps the system focus — the
                    // user must see the cursor blinking ready to send or
                    // edit. Refocusing the ring here would leave the app
                    // keyboard-dead on that surface.
                    const chatDisplay = windowManager.getWindow('chatDisplay');
                    // Composer unification: typing mode pending means the
                    // FLOAT has the caret — in every view (in document
                    // view the float window sits in the strip below the
                    // frame). Refocusing the ring here would leave the
                    // app keyboard-dead on that surface.
                    if (chatDisplay && chatDisplay.isTypingMode) {
                        chatDisplay.window.focus();
                        return;
                    }
                    if(firstTimeShow) {
                        // ugly hack to force focus
                        comRing.minimize();
                        comRing.restore();
                        firstTimeShow = false;
                    }
                    // Document view is a peer window (no overlay): the
                    // always-on-top restore belongs to ring mode only —
                    // re-showing a hidden document view must not turn it
                    // back into an always-on-top surface.
                    if (!comRing.isDocumentView) {
                        comRing.window.setAlwaysOnTop(true);
                    }
                    comRing.focus();
                    Logger.log('visibility-changed (active): focused comRing');
                }
            }, 300);
        }
    });
    appSetupEventHandlers();
    await waitForWindowsAndComponentsReady();

    // --- Port Availability Check (Packaged App Only) ---
    if (app.isPackaged) {
        const portCheckResult = await ServiceManager.checkPortsAvailability();
        if (!portCheckResult.available) {
            // Port is in use or an error occurred during check
            handlePortConflictError(portCheckResult.port, portCheckResult.serviceName);
            return; // Stop initialization
        }
        // If we reach here, ports are available.
    }
    // --- End Port Availability Check ---
}

async function appInitialization(firstInitialization = true) {
    try {
        // reset tray vars
        trayState = null;
        trayListening = null;
        trayNotifications = null;

        if (firstInitialization) {
            const sentinelEntered = await appFirstInitializationTasks();
            if (sentinelEntered) return;
        }
        // app.commandLine.appendSwitch('disable-gpu');

        // Create splash window
        splashWindow = new SplashWindow(config, null, null, __dirname);
        splashWindow.show();

        // Windows data location migration (must happen before services start)
        if (process.platform === 'win32') {
            splashWindow.updateProgress('Checking data location...', 5);
            const migrationResult = await migrateToSavedGamesIfNeeded();
            if (!migrationResult.success) {
                splashWindow.close();
                dialog.showErrorBox(
                    'Migration Error',
                    `Failed to set up data location. Polaris cannot continue.\n\nError: ${migrationResult.error}`
                );
                app.quit();
                return;
            }
            if (migrationResult.migrated) {
                // Notify user and restart the app to pick up new paths
                const notification = new Notification({
                    title: 'Ainara AI',
                    body: 'Data successfully migrated to the Saved Games folder for better performance and safety. The app will now restart.',
                    icon: path.join(__dirname, 'assets', 'icon.png')
                });
                notification.show();
                await new Promise(resolve => setTimeout(resolve, 3000));
                app.relaunch();
                app.exit();
                return; // Will not reach due to exit
            }
        }

        // If services are being managed externally alternate start without splash
        // Alternate application start for dev purposes
        if (process.env.AINARA_ONLY_POLARIS) {
            if (!firstInitialization) {
                Logger.warning("Externally managed services need manual restart. Exiting.");
                app.quit();
            }
            Logger.warning('AINARA_ONLY_POLARIS: Avoiding services launch');
            splashWindow.close();
            if(!await ServiceManager.checkServicesHealth()) {
                Logger.error('Services are not healthy');
                app.quit()
            }

            // Check config validity before proceeding
            if (!await checkConfigAndProceed()) {
                return;
            }
            startOllamaKeepAlive();
            await updateProviderSubmenu();
            // // AUTO-UPDATER (retired): packaged builds only
            // if (!isRunningAsAppX()) {
            //     initializeAutoUpdater();
            // }
            // Set shortcut just before showing windows
            appSetupShortcuts();
            await appCreateTray();
            // Read the start minimized setting
            const startMinimized = config.get('startup.startMinimized', false);
            if (!startMinimized) {
                Logger.info('Starting with windows visible.');
                windowManager.showAll(true);
            } else {
                Logger.info('Starting minimized as per configuration.');
            }
            return;
        }

        // Set up service manager progress callback
        ServiceManager.setProgressCallback((status, progress) => {
            splashWindow.updateProgress(status, progress);
        });

        // Start services
        splashWindow.updateProgress('Starting services...', 10);
        const { success: servicesStarted, message } =
            await ServiceManager.startServices();

        if (!servicesStarted) {
            // A user quit (splash ✕ / Alt+F4) during startup SIGINTs the
            // services mid-start, which the ServiceManager reports as a
            // bogus start failure ("exited unexpectedly before becoming
            // healthy"). performShutdown is already running — bail
            // silently instead of surfacing a startup error dialog.
            if (isShuttingDown) {
                Logger.info('Startup aborted by user quit during service start');
                return;
            }
            splashWindow.close();
            const options = {
                type: 'question',
                buttons: ['Yes', 'No'],
                title: 'Startup Error',
                message: 'Error: ' + message  + '. Do you want to open the setup wizard? Maybe the LLM is not responding, please try another LLM provider, if possible a faster one.'
            };
            const response = dialog.showMessageBoxSync(
                null,
                options,
            );
            if (response === 0) { // Yes
                showSetupWizard();
            } else { // No
                app.quit();
            }
            return;
        }

        // Wait for services to be healthy
        splashWindow.updateProgress('Waiting for services to be ready...', 40);

        // Poll until all services are healthy or timeout
        const startTime = Date.now();
        const timeout = 900000; // 900 seconds/15 min timeout
        let servicesHealthy = false;
        while (Date.now() - startTime < timeout) {
            if (isShuttingDown) {
                Logger.info('Startup aborted by user quit during health wait');
                return;
            }
            if (await ServiceManager.checkServicesHealth()) {
                servicesHealthy = true;
                break;
            }
            await new Promise(resolve => setTimeout(resolve, 5000));
        }
        if (!servicesHealthy) {
            // Same user-quit-during-startup case as above: the quit path
            // is already closing everything down.
            if (isShuttingDown) {
                return;
            }
            splashWindow?.close();
            dialog.showErrorBox(
                'Service Error',
                'Services did not become healthy within the timeout period. Please check the logs for details.'
            );
            app.quit();
            return;
        }

        // Start background health monitoring now that services are up
        ServiceManager.startHealthCheck();

        // Load documentation sites list from backend
        try {
            const response = await net.fetch('http://127.0.0.1:8101/docs/list');
            if (response.ok) {
                docsSites = await response.json();
                Logger.info(`Found ${docsSites.length} documentation sites.`);
            } else {
                Logger.warn('Failed to retrieve documentation sites list.');
            }
        } catch (e) {
            Logger.error('Error fetching documentation sites:', e);
        }

        // Services are ready, check config and initialize the rest of the app
        splashWindow.updateProgress('Verifying configuration...', 75);

        // Check config validity before proceeding
        if (!await checkConfigAndProceed()) {
            return;
        }

        splashWindow.updateProgress('Initializing application...', 80);

        // Update the provider submenu
        await updateProviderSubmenu();

        // Start Ollama keep-alive mechanism
        startOllamaKeepAlive();

        // Close splash and show main window
        splashWindow.updateProgress('Ready!', 100);
        await new Promise(resolve => setTimeout(resolve, 1000));
        await splashWindow.close();

        // The user may have quit (splash ✕ / Alt+F4) during this startup
        // tail — clicking close exactly when 'Ready!' shows lands here.
        // performShutdown is already running: skip tray, shortcuts and
        // window show entirely instead of running them against a dying
        // app (the provider fetch below would hit the already-stopped
        // backend and crash the tooltip setup).
        if (isShuttingDown) {
            Logger.info('Startup aborted by user quit after splash close');
            return;
        }

        // Read the start minimized setting
        await appCreateTray();
        let llmProviders = await ConfigHelper.getLLMProviders();
        if (llmProviders && llmProviders.selected_provider) {
            tray.setToolTip('Ainara Polaris v' + app.getVersion() + " - " + truncateMiddle(llmProviders.selected_provider, 44));
        }

        // // AUTO-UPDATER (retired): packaged builds only
        // if (!isRunningAsAppX()) {
        //     initializeAutoUpdater();
        // }

        checkFirstRunTasks();

        // Set shortcut just before showing windows
        appSetupShortcuts();

        // Show windows if not startMinimized
        if (!config.get('startup.startMinimized', false)) {
            Logger.info('Starting with windows visible.');
            windowManager.showAll(true);
        } else Logger.info('Starting minimized as per configuration.');
        Logger.info('Polaris initialized successfully');
        appReady = true;
    } catch (error) {
        appHandleCriticalError(error);
    }
}


function checkFirstRunTasks() {
    // New: Show one-time tray guidance notification on Windows
    // if (process.platform === 'win32' && config.get('setup.firstLaunch', true)) {
    if (config.get('setup.firstLaunch', true)) {
        const notification2 = new Notification({
            title: 'Ainara AI',
            body: `Press ${shortcutKey} to show Ainara Polaris, ${hideKey} to hide it. Keep holding ${shortcutKey} while the UI is up to push-to-talk.`,
            icon: path.join(__dirname, 'assets/icon.png')  // Use your app icon
        });
        notification2.on('click', () => windowManager.showAll());  // Click notification to show UI
        notification2.show();
        const notification = new Notification({
            title: 'Ainara AI',
            body: 'On top of the available keyboard shortcuts, click the tray icon (left button) to toggle visibility, right button will show a contextual menu.',
            icon: path.join(__dirname, 'assets/icon.png')  // Use your app icon
        });
        notification.on('click', () => windowManager.showAll());  // Click notification to show UI
        notification.show();
        config.set('setup.firstLaunch', false);  // Mark as shown
        config.saveConfig();
    }
}

/**
 * Handles the situation where a required port is already in use.
 * Shows an error dialog and quits the application.
 * @param {number} port The port number that is in use.
 * @param {string} serviceName The name of the service requiring the port.
 */
function handlePortConflictError(port, serviceName) {
    const message = port > 0
        ? `Port ${port} required by the ${serviceName} service is already in use.`
        : `Could not check port for ${serviceName}.`; // Handle error case from check
    const detail = port > 0
        ? `Polaris cannot start because another application is using port ${port}. Please close the conflicting application or configure the service to use a different port if possible, then restart Polaris.`
        : `An error occurred while checking port availability for ${serviceName}. Please check the logs.`;
    Logger.error(`${message} ${detail}`);
    // Ensure splash screen is closed if it exists
    if (splashWindow && splashWindow.window && !splashWindow.window.isDestroyed()) {
        splashWindow.close();
    }
    dialog.showErrorBox(
        'Application Startup Error',
        message + '\n\n' + detail
    );
    app.quit();
}


function appSetupShortcuts() {
    if (!wizardActive && !globalShortcut.isRegistered(shortcutKey)) {
        // The show shortcut is registered once and stays registered for the
        // whole session: registration no longer tracks visibility changes.
        // Document view never reaches the 'inactive' state (yield-on-blur
        // keeps the surfaces up), so a visibility-driven registration left
        // the key dead there (#19 follow-up). Pressing the key while
        // Polaris itself has the focus is a deliberate no-op, matching the
        // old unregister-on-show behavior.
        shortcutRegistered = globalShortcut.register(
            shortcutKey,
            () => {
                // [F1Trace] diagnosis: log which branch the summon takes and
                // the full visibility/minimized/focus state of both windows
                // at the moment of the keypress. The reported bug leaves the
                // UI invisible while Electron still considers it visible, so
                // this snapshot decides between the repair branches.
                const comRingTrace = windowManager.getWindow('comRing');
                const chatDisplayTrace = windowManager.getWindow('chatDisplay');
                const winState = (w) => w
                    ? `${w.isVisible() ? 'visible' : 'hidden'}`
                        + `${w.isMinimized() ? '+minimized' : ''}`
                        + `${w.isFocused() ? '+focused' : ''}`
                    : 'missing';
                Logger.log('[F1Trace] shortcut pressed:'
                    + ` appWindowFocused=${windowManager.isAnyApplicationWindowFocused()}`
                    + ` ring=${winState(comRingTrace)}`
                    + ` float=${winState(chatDisplayTrace)}`);
                if (windowManager.isAnyApplicationWindowFocused()) {
                    // A3a dual-role (voice-pipeline.md): with the UI up
                    // and focused, the show key buys nothing as a summon —
                    // reuse it as hold-to-talk. The user's original design:
                    // one key ever needed (F1 summons; F1 talks once it is
                    // up). The registered global shortcut swallows the
                    // keypress before any renderer sees it, which is why
                    // earlier in-window attempts never worked — forwarding
                    // from THIS callback is the only path.
                    const chatDisplayD = chatDisplayTrace;
                    if (chatDisplayD && chatDisplayD.isTypingMode) {
                        // A3b dictate-into-draft: the composer is focused;
                        // the show key appends dictation into the draft
                        // (the accumulator makes this safe — it never
                        // replaces). One key, zero re-presses.
                        Logger.log('Show shortcut: typing mode - dictate into draft');
                        comRingTrace.window.webContents.send(
                            'trigger-key-press', shortcutKey
                        );
                        return;
                    }
                    if (comRingTrace && comRingTrace.window.isVisible()
                        && comRingTrace.window.isFocused()) {
                        Logger.log('Show shortcut: UI focused - reusing as'
                            + ' push-to-talk trigger');
                        // Global shortcuts fire on press only; the release
                        // edge comes from the OS key watch polling the held
                        // key (ComRingWindow forces the stop, as with Space)
                        comRingTrace.window.webContents.send(
                            'trigger-key-press', shortcutKey
                        );
                        return;
                    }
                    Logger.log('Show shortcut ignored: Polaris already has focus');
                    return;
                }
                const comRing = windowManager.getWindow('comRing');
                if (comRing && comRing.isVisible()) {
                    // Visible but unfocused (document view sitting behind
                    // other apps): raise the surface, then run the regular
                    // 'active' pass so focus lands following the usual
                    // policy (typing mode → chat input) and a document
                    // view never regains always-on-top.
                    comRing.window.show();
                    windowManager.emit('visibility-changed', 'active');
                } else {
                    windowManager.showAll(true);
                }
            });

        if (shortcutRegistered) {
           Logger.info('Successfully registered shortcut:', shortcutKey);
        } else {
            Logger.error('Failed to register shortcut:', shortcutKey);
            app.quit();
        }

        // Hold-to-talk has NO event-based release path: the registered global
        // shortcut swallows the key release entirely (globalShortcut fires on
        // press only), so the release edge comes exclusively from the OS
        // key-state watch (ComRingWindow.startPTTKeyWatch). If that backend
        // is unavailable the recording can never stop — fail loudly here
        // instead of leaving a warn nobody reads in the log.
        const KeyState = require('./framework/key-state');
        if (!KeyState.isAvailable()) {
            Logger.error(
                'PTT hold-to-talk is BROKEN: no OS key-state backend'
                + ' available (koffi missing or failed to load?). The'
                + ` ${shortcutKey} release edge cannot be detected and`
                + ' recordings will never stop. Reinstall Node dependencies'
                + ' (npm ci).'
            );
        }
    }
}

// Convert other methods to regular functions (keeping their existing logic)
async function appCreateTray() {
    const { nativeImage } = require('electron'); // Ensure nativeImage is required
    const iconBasePath = path.join(__dirname, 'assets');
    const theme = nativeTheme.shouldUseDarkColors ? 'dark' : 'light';

    Logger.info(`appCreateTray: Called. wizardActive = ${wizardActive}, theme = ${theme}`);

    if (wizardActive) {
        Logger.info('appCreateTray: Wizard is active, skipping tray creation.');
        return;
    }
    if (trayListening === null) {
        trayListening = config.get('wakeword.enabled', false);
    }
    let listeningTail = trayListening ? "-green" : "";
    // Set initial tray icon based on service health
    const iconStatus = 'inactive';
    // Use platform-specific icon naming
    let iconFileName;
    if (process.platform === 'darwin') {
        // On macOS, use a template image with the proper naming convention
        iconFileName = `tray-icon-${iconStatus}-Template.png`;
    } else {
        // On other platforms, continue using theme-specific icons
        iconFileName = `tray-icon-${iconStatus}-${theme}${listeningTail}.png`;
    }
    const fullIconPath = path.join(iconBasePath, iconFileName);

    Logger.info(`appCreateTray: Attempting to use icon: ${fullIconPath}`);

    let image = nativeImage.createFromPath(fullIconPath);

    if (image.isEmpty()) {
        Logger.error(`appCreateTray: Failed to load image at ${fullIconPath}. Image is empty.`);
        // Try fallback to theme-specific icon if template image fails
        if (process.platform === 'darwin') {
            const fallbackPath = path.join(iconBasePath, `tray-icon-${iconStatus}-${theme}.png`);
            Logger.info(`appCreateTray: Trying fallback icon: ${fallbackPath}`);
            image = nativeImage.createFromPath(fallbackPath);
        }

        if (image.isEmpty()) {
            Logger.error('appCreateTray: Fallback image also empty or not applicable. Tray icon will likely not appear.');
            return; // Can't create tray without a valid image
        }
    } else {
        Logger.info(`appCreateTray: Image loaded successfully from ${fullIconPath}. Size: ${JSON.stringify(image.getSize())}`);
    }

    // Only resize for Windows - macOS uses properly sized template images
    // and Linux can handle various sizes
    if (process.platform === 'win32') {
        const size = image.getSize();
        // Windows: 16x16 (standard) or 32x32 (high DPI)
        // Windows typically expects small icons for the system tray
        if (size.width > 32 || size.height > 32) {
            Logger.info(`appCreateTray: Resizing image for Windows (${size.width}x${size.height} → 16x16)`);
            image = image.resize({ width: 16, height: 16 });
            Logger.info(`appCreateTray: Image resized. New size: ${JSON.stringify(image.getSize())}`);
        }
    } else if (process.platform === 'linux') {
        const size = image.getSize();
        // Linux tray implementations typically expect 22-24px icons
        if (size.width > 24 || size.height > 24) {
            Logger.info(`appCreateTray: Resizing image for Linux (${size.width}x${size.height} → 24x24)`);
            image = image.resize({ width: 24, height: 24 });
            Logger.info(`appCreateTray: Image resized. New size: ${JSON.stringify(image.getSize())}`);
        }
    }

    try {
        tray = new Tray(image);
        Logger.info('appCreateTray: Tray object created successfully.');

        // For macOS, set highlight mode
        if (process.platform === 'darwin') {
            tray.setHighlightMode('selection');
            Logger.info('appCreateTray: Set macOS highlight mode to selection');
        }


        // tray.setContextMenu(contextMenu);
        await updateProviderSubmenu();
        Logger.info('appCreateTray: Context menu set.');

        // A 'click' event now reliably corresponds to a left-click on all platforms.
        // Pointer hold-to-talk (ring-press-pointer-grammar.md): holding the
        // tray icon is the pointer twin of F1's dual role — summon when
        // hidden AND talk, in one beat. Click keeps toggling. Press/hold
        // disambiguation is temporal (TRAY_HOLD_THRESHOLD_MS); after a
        // recognized hold the click the shell delivers on release is
        // swallowed. Release edge: the OS mouse watch polls 'MouseLeft'
        // (ptt-start arms it via trigger-key-press -> startRecording),
        // the same path F1 uses. Platform note: mouse-down/mouse-up only
        // fire on Windows/macOS — on Linux tray protocols (AppIndicator)
        // expose no press events and the gesture is inert by design.
        const TRAY_HOLD_THRESHOLD_MS = 300;
        const TrayKeyState = require('./framework/key-state');
        let trayHoldCandidate = null; // { timer } while below threshold
        let suppressTrayClick = false;

        tray.on('mouse-down', () => {
            if (wizardActive) return;
            if (trayHoldCandidate) return; // already pending
            trayHoldCandidate = {
                timer: setTimeout(() => {
                    if (!trayHoldCandidate) return;
                    trayHoldCandidate = null;
                    // Button disambiguation: 'mouse-down' carries no
                    // button info and the hold is a LEFT-button gesture
                    // (click = left toggle). If the left button is not
                    // physically down now, the press was the right one
                    // (context menu) — release the candidate. No OS
                    // backend -> no hold, degrades to click-only.
                    if (TrayKeyState.isDown('MouseLeft') !== true) return;
                    suppressTrayClick = true;
                    Logger.info('Tray hold recognized: summon + push-to-talk');
                    const comRing = windowManager.getWindow('comRing');
                    if (comRing && !comRing.isVisible()) {
                        // Summon is inherent in listening: bring the UI
                        // up first, then start the capture (the ring
                        // fades in while the accumulator buffers).
                        windowManager.showAll(true);
                    }
                    if (comRing) {
                        // Same relay F1 uses: the renderer handles
                        // typing-mode (dictate into draft) and the FSM
                        // admission uniformly.
                        comRing.window.webContents.send(
                            'trigger-key-press', 'MouseLeft'
                        );
                    }
                }, TRAY_HOLD_THRESHOLD_MS),
            };
        });

        tray.on('mouse-up', () => {
            // Release below threshold: let the native click toggle happen.
            // Above threshold: the recording's release edge belongs to the
            // OS mouse watch — nothing to do here.
            if (trayHoldCandidate) {
                clearTimeout(trayHoldCandidate.timer);
                trayHoldCandidate = null;
            }
        });

        tray.on('click', () => {
            if (suppressTrayClick) {
                suppressTrayClick = false;
                Logger.info('Tray click suppressed (hold-to-talk release).');
                return;
            }
            Logger.info('Tray clicked.');
            if (wizardActive) {
                Logger.info('Wizard active, skipping visibility toggle');
                return
            }
            windowManager.toggleVisibility();
        });
        Logger.info('appCreateTray: Click listeners added.');

        // Set initial tooltip
        let llmProviders = await ConfigHelper.getLLMProviders();
        if (llmProviders && llmProviders.selected_provider) {
            tray.setToolTip('Ainara Polaris v' + app.getVersion() + " - " + truncateMiddle(llmProviders.selected_provider, 44));
        } else {
            tray.setToolTip('Ainara Polaris v' + app.getVersion());
        }
    } catch (error) {
        Logger.error(`appCreateTray: Error during tray setup: ${error.message}`, error);
    }
}

function updateTrayIcon(state, notifications=null) {
    const { nativeImage } = require('electron');
    const theme = nativeTheme.shouldUseDarkColors ? 'dark' : 'light';
    if (tray && !tray.isDestroyed()) {
        let iconFileName, listeningTail, notificationsTail;
        if (trayListening === null) {
            trayListening = config.get('wakeword.enabled', false);
        }
        listeningTail = trayListening ? "-green" : "";
        if (state !== null) {
            trayState = state;
        }
        if (notifications !== null) {
            trayNotifications = notifications;
        }
        notificationsTail = trayNotifications ? "-notifications" : "";
        if (process.platform === 'darwin') {
            // TODO darwin green icon
            iconFileName = `tray-icon-${trayState}-Template.png`;
        } else {
            iconFileName = `tray-icon-${trayState}-${theme}${listeningTail}${notificationsTail}.png`;
        }
        const iconPath = path.join(__dirname, 'assets', iconFileName);
        try {
            let image = nativeImage.createFromPath(iconPath);
            if (image.isEmpty()) {
                Logger.error(`updateTrayIcon: Failed to load image at ${iconPath}`);
                return;
            }

            // Resize for platforms that expect small tray icons
            if (process.platform === 'linux') {
                const size = image.getSize();
                if (size.width > 24 || size.height > 24) {
                    image = image.resize({ width: 24, height: 24 });
                }
            } else if (process.platform === 'win32') {
                const size = image.getSize();
                if (size.width > 32 || size.height > 32) {
                    image = image.resize({ width: 16, height: 16 });
                }
            }

            tray.setImage(image);
        } catch (e) {
            Logger.error(`Failed to set tray icon for state ${state}:`, e);
        }
    }
}

function truncateMiddle(str, maxLength) {
    if (!str) {
        // Backend config fetch can fail (e.g. quit during startup, or
        // PyBridge briefly down on a tray refresh): no string to trim.
        return '';
    }
    if (str.length <= maxLength) {
        return str;
    }

    const startLength = Math.ceil((maxLength - 3) / 2);
    const endLength = Math.floor((maxLength - 3) / 2);

    const start = str.substring(0, startLength);
    const end = str.substring(str.length - endLength);

    return start + '...' + end;
}

// Add function to load Ollama model into memory
async function loadOllamaModel(modelId) {
    if (!ollamaClient) {
        initializeOllamaClient();
    }
    try {
        // Send a simple request to ensure the model is loaded and ready
        await ollamaClient.chat({
            model: modelId,
            messages: [{ role: 'user', content: 'Hello, are you ready?' }],
            stream: false
        });
        Logger.info(`Model ${modelId} loaded and ready.`);
    } catch (error) {
        Logger.error(`Error loading model ${modelId}:`, error);
    }
}

// Add a keep-alive mechanism to ensure the selected Ollama model remains loaded
async function startOllamaKeepAlive() {
    try {
        const { selected_provider } = await ConfigHelper.getLLMProviders();
        if (selected_provider && selected_provider.startsWith('ollama/')) {
            const modelId = selected_provider.split('/')[1];
            Logger.info(`startOllamaKeepAlive: ping to selected_provider: ${selected_provider}.`);
            await loadOllamaModel(modelId);
        }
        setTimeout(startOllamaKeepAlive, 290000);
    } catch (error) {
        Logger.error('Error in Ollama keep-alive:', error);
    }
}


// Add function to update provider submenu
async function updateProviderSubmenu() {
    try {
        if (!tray) {
            Logger.warn('updateProviderSubmenu: tray not available yet, skipping.');
            return;
        }

        // // AUTO-UPDATER (retired): tray "Check for Updates" item, packaged
        // builds only. To revive, swap the two lines below.
        // const updateItems = isRunningAsAppX() ? [] : [
        //     { type: 'separator' },
        //     {
        //         label: 'Check for Updates',
        //         click: () => checkForUpdates(true)
        //     },
        // ];
        const updateItems = [];

        // Logger.info('UPDATING PROVIDER SUBMENU');

        // Get the current providers
        const { providers, selected_provider } = await ConfigHelper.getLLMProviders();

        if (!providers || providers.length === 0) {
            return;
        }

        function truncateToDecimals(num, dec = 1) {
            const calcDec = Math.pow(10, dec);
            return Math.trunc(num * calcDec) / calcDec;
        }

        // Create menu items for each provider
        const providerItems = providers.map(provider => {
            const model = provider.model || 'Unknown model';
            const context_window = provider.context_window ?
                "(C" + truncateToDecimals(provider.context_window / 1024) + "K)" :
                '';
            return {
                label: `${model} ${context_window}`,
                type: 'radio',
                checked: selected_provider === model,
                click: async () => {
                    windowManager.showAll(true);
                    myEmitter.emit('visibility-changed', 'active');
                    const success = await ConfigHelper.selectLLMProvider(model);
                    if (success) {
                        // Update the menu
                        await updateProviderSubmenu();
                        // Notify com-ring about provider change
                        BrowserWindow.getAllWindows().forEach(window => {
                            if (!window.isDestroyed()) {
                                window.webContents.send('llm-provider-changed', model);
                            }
                        });
                        tray.setToolTip('Ainara Polaris v' + app.getVersion() + " - " + truncateMiddle(model, 44));

                        // If it's an Ollama model, ensure it's loaded
                        if (model.startsWith('ollama/')) {
                            const modelId = model.split('/')[1];
                            await loadOllamaModel(modelId);
                        }
                    }
                }
            };
        });

        providerItems.sort((a,b) => a.label.localeCompare(b.label));

        // Surface the configured Show/Hide shortcuts next to their menu items
        // (same keys the wizard's shortcut step configures) so users can
        // discover them. Accelerators here are display-only: they are NOT
        // registered by Electron in tray menus. Linux tray implementations
        // (AppIndicator/StatusNotifier) don't render the accelerator column at
        // all, so on Linux the key is embedded in the label instead.
        const showShortcut = config.get('shortcuts.show', 'F1');
        const hideShortcut = config.get('shortcuts.hide', 'Escape');
        const withKeyHint = (label, key, click) => (process.platform === 'linux'
            ? { label: `${label} (${key})`, click }
            : { label, accelerator: key, click });

        // Create a new menu template
        const menuTemplate = [
            {
                label: 'Setup',
                click: () => showSetupWizard()
            },
            { type: 'separator' },
            {
                label: 'LLM Models',
                submenu: [
                    {
                        label: 'Switch LLM Model',
                        click: () => showSetupWizard()
                    },
                    { type: 'separator' },
                    ...providerItems
                ]
            },
            { type: 'separator' },
            withKeyHint('Show', showShortcut, () => windowManager.showAll()),
            withKeyHint('Hide', hideShortcut, () => windowManager.hideAll(true)),
            // TODO This should not appear on Appx
            ...updateItems,
            { type: 'separator' },
            {
                label: 'Help',
                click: () => {
                    const comRing = windowManager.getWindow('comRing');
                    if (comRing) {
                        if (!comRing.isVisible()) {
                            windowManager.showAll(true);
                        }
                        comRing.send('show-help');
                    }
                }
            },
            ...(docsSites.length > 0 ? [{
                label: 'Nexus Apps Documentation',
                submenu: docsSites.map(site => ({
                    label: `${capitalize(site.application)} by ${capitalize(site.publisher)}`,
                    click: () => shell.openExternal(`http://127.0.0.1:8101/docs/${site.publisher}/${site.application}/`)
                }))
            }] : []),
            {
                label: 'About',
                click: () => {
                    const comRing = windowManager.getWindow('comRing');
                    if (comRing) {
                        if (!comRing.isVisible()) {
                            windowManager.showAll(true);
                        }
                        comRing.send('show-about');
                    }
                }
            },
            { type: 'separator' },
            {
                label: 'Quit',
                click: () => {
                    app.isQuitting = true;
                    app.quit();
                }
            }
        ];

        // Create a new menu and set it
        const newContextMenu = Menu.buildFromTemplate(menuTemplate);
        tray.setContextMenu(newContextMenu);
    } catch (error) {
        Logger.error('Error updating provider submenu:', error);
    }
}

const capitalize = (str) => str.charAt(0).toUpperCase() + str.slice(1);

// ============================================================================
// AUTO-UPDATER (retired): distribution is source-only these days — no packaged
// builds, so electron-updater has no role. The code below is dead, kept
// commented for reference. It was ALSO already broken before retirement: the
// electron-updater require (top of file) was commented out and
// isRunningAsAppX() hard-returned true, so initializeAutoUpdater() would
// throw a ReferenceError on every packaged launch (silently, as an unhandled
// rejection).
// To revive if packaged distribution ever returns:
//   1. Uncomment the electron-updater, semver and UpdateProgressWindow
//      requires, the `let updateAvailable` / `let updateProgressWindow`
//      state, and isRunningAsAppX() (all marked AUTO-UPDATER (retired)).
//   2. Uncomment the two initializeAutoUpdater() call sites and the tray
//      "Check for Updates" item (same markers).
//   3. Uncomment the functions below. electron-updater is still a dependency
//      in package.json, but re-check its API and re-take feed/signing
//      decisions — the old setup does not carry over as-is.
// ============================================================================
// function checkForUpdates(interactive = false) {
//     Logger.info(`checkForUpdates called. Interactive: ${interactive}`);
//     if (!config.get('autoUpdate.enabled', true) && !interactive) {
//         Logger.info("checkForUpdates: Auto-update disabled and not interactive, skipping check.");
//         return;
//     }

//     Logger.info(`Checking for updates from: ${autoUpdater.getFeedURL()}`);

//     autoUpdater.checkForUpdates().then(result => {
//         Logger.info("checkForUpdates .then() received result:", JSON.stringify(result));
//         // Log the crucial updateInfo part if it exists
//         if (result && result.updateInfo) {
//             Logger.info("checkForUpdates .then() updateInfo:", JSON.stringify(result.updateInfo));
//         } else {
//             Logger.info("checkForUpdates .then(): No updateInfo in result.");
//         }

//         if (!result?.updateInfo) {
//             if (interactive) {
//                 dialog.showMessageBox({
//                     type: 'info',
//                     title: 'No Updates Available',
//                     message: 'You\'re running the latest version of Polaris.'
//                 });
//             }
//         }
//     }).catch(error => {
//         Logger.error('Update check failed:', error);
//         Logger.error("checkForUpdates .catch() full error object:", error);
//         if (interactive) {
//             dialog.showMessageBox({
//                 type: 'error',
//                 title: 'Update Error',
//                 message: 'Failed to check for updates. Please check your internet connection.'
//             });
//         }
//     });
// }

// function initializeAutoUpdater() {
//     autoUpdater.autoDownload = false;
//     autoUpdater.allowPrerelease = config.get('autoUpdate.allowPrerelease', false);
//     autoUpdater.logger = Logger;

//     Logger.info(`AutoUpdater: Initializing with version ${app.getVersion()}`);
//     Logger.info(`AutoUpdater: autoDownload=${autoUpdater.autoDownload}, allowPrerelease=${autoUpdater.allowPrerelease}`);
//     Logger.info(`AutoUpdater: Current config - autoUpdate.enabled=${config.get('autoUpdate.enabled', true)}, updates.ignoredVersion=${config.get('updates.ignoredVersion', null)}`);

//     autoUpdater.on('update-available', (info) => {
//         Logger.info('AutoUpdater: update-available event handler START', JSON.stringify(info));
//         const newVersion = info.version;
//         const ignoredVersion = config.get('updates.ignoredVersion', null);

//         // Only proceed if the new version is strictly greater than the ignored version
//         if (ignoredVersion && semver.lte(newVersion, ignoredVersion)) {
//             Logger.info(`Update available (${newVersion}) but ignored version (${ignoredVersion}) is same or newer. Skipping notification.`);
//             return;
//         }

//         // Clear any previously ignored version since a newer one is available
//         if (ignoredVersion) {
//             config.set('updates.ignoredVersion', null);
//         }

//         updateAvailable = info; // Keep track of the available update info

//         const comRing = windowManager.getWindow('comRing');
//         if ( comRing )
//             comRing.hide();

//         dialog.showMessageBox({
//             type: 'info',
//             buttons: ['Download Now', 'Ignore This Version', 'Later'],
//             title: 'Update Available',
//             message: `A new version of Polaris is available: ${newVersion}`,
//             detail: `You are currently running version ${app.getVersion()}. Would you like to update?`
//         }).then(({ response }) => {
//             if (response === 0) { // Download Now
//                 Logger.info(`User chose to download update ${newVersion}`);
//                 // Create and show the progress window BEFORE starting download
//                 if (updateProgressWindow && !updateProgressWindow.isDestroyed()) {
//                     updateProgressWindow.close(); // Close any existing instance
//                 }
//                 updateProgressWindow = new UpdateProgressWindow(config);
//                 updateProgressWindow.show();
//                 autoUpdater.downloadUpdate();
//             } else {
//                 if (response === 1) { // Ignore This Version
//                     Logger.info(`User chose to ignore update version ${newVersion}`);
//                     config.set('updates.ignoredVersion', newVersion);
//                     updateAvailable = null; // Clear update info as it's ignored
//                 } else { // Later (or closed dialog)
//                     Logger.info(`User chose to postpone update ${newVersion}`);
//                     updateAvailable = null; // Clear update info for this session
//                 }
//                 // Read the start minimized setting
//                 if (!config.get('startup.startMinimized', false)) {
//                     Logger.info('Starting with windows visible.');
//                     windowManager.showAll(true);
//                 } else {
//                     Logger.info('Starting minimized as per configuration.');
//                 }
//             }
//         }).catch(err => {
//             Logger.error('Error showing update dialog:', err);
//         });
//     });

//     autoUpdater.on('download-progress', (progress) => {
//         // updateDownloadProgress = progress.percent;
//         // Send progress to the dedicated window
//         if (updateProgressWindow && updateProgressWindow.window && !updateProgressWindow.window.isDestroyed()) {
//             updateProgressWindow.updateProgress(progress.percent);
//         }
//         // windowManager.getWindow('comRing').webContents.send('update-progress', progress);
//     });

//     autoUpdater.on('update-downloaded', (info) => {
//         Logger.info(`Update downloaded: ${JSON.stringify(info)}`);
//         // Close the progress window first
//         if (updateProgressWindow && updateProgressWindow.window && !updateProgressWindow.window.isDestroyed()) {
//             updateProgressWindow.close();
//             updateProgressWindow = null;
//         }

//         dialog.showMessageBox({
//             type: 'info',
//             buttons: ['Restart Now', 'Later'],
//             title: 'Update Ready',
//             message: 'A new version has been downloaded. Restart the application to apply the update.',
//             detail: `Version ${updateAvailable.version} is ready to install.`
//         }).then(({ response }) => {
//             if (response === 0) autoUpdater.quitAndInstall();
//         });
//     });

//     autoUpdater.on('error', (error) => {
//         Logger.error('Auto-update error:', error);
//         // Close the progress window on error
//         if (updateProgressWindow && updateProgressWindow.window && !updateProgressWindow.window.isDestroyed()) {
//             updateProgressWindow.close();
//             updateProgressWindow = null;
//         }
//         let error_msg = 'Failed to download the update. Please try again later.';
//         Logger.warning(error_msg);
//         // // Optionally show an error message to the user
//         // dialog.showMessageBox({
//         //     type: 'error',
//         //     title: 'Update Error',
//         //     message: error_msg,
//         //     detail: error.message || String(error)
//         // });
//     });

//     // Check every 6 hours
//     // setInterval(() => checkForUpdates(), 6 * 60 * 60 * 1000);
//     checkForUpdates();
// }

function appSetupEventHandlers() {
    // Diagnosis: a dying GPU/utility/helper process can leave transparent
    // windows mapped but painting nothing - UI "vanishes", taskbar entry
    // stays. Log reason/exitCode so such a death is attributable.
    app.on('child-process-gone', (event, details) => {
        Logger.error('[ChildProcGone] helper process died:', JSON.stringify(details));
    });

    // Add handler for Wake Word status updates from com-ring ('listening',
    // 'active', 'inactive'). Placeholder: the tray-icon reaction is driven by
    // the trayListening global + 'notifications-available' (see updateTrayIcon).
    ipcMain.on('wakeword-status', () => {
        // // status can be: 'listening', 'active' (recording), 'inactive'
        // var active = null, green = null;
        // if (status === 'listening') {
        //     // active = false;
        //     green = true;
        // } else if(status === 'active')  {
        //     // active = true;
        //     green = true;
        // } else if(status === 'inactive') {
        //     // active = false;
        //     green = false;
        // }
        // if (!windowManager.isAnyVisible()) {
        //     updateTrayIcon(active, green); // 2nd param green icon
        // }
    });

    ipcMain.on('notifications-available', (event, status) => {
        // Logger.info('Notifications available:' + status);
        updateTrayIcon(null, status);
    });

    ipcMain.on('refresh-frontend', () => {
        Logger.info('Refreshing frontend...');
        app.isRefreshing = true;
        app.relaunch();
        app.quit();
    });

    // Handle opening external links in the system browser
    ipcMain.on('open-external-url', (event, url) => {
        shell.openExternal(url);
    });

    // Handle auto-start setting changes from setup wizard
    ipcMain.on('set-auto-start', () => {
        applyAutoStartSetting();
    });

    // Handle backup directory selection from setup wizard
    ipcMain.on('select-backup-directory', async (event) => {
        const window = BrowserWindow.fromWebContents(event.sender);
        if (window) {
            const result = await dialog.showOpenDialog(window, {
                properties: ['openDirectory']
            });

            if (!result.canceled && result.filePaths.length > 0) {
                event.sender.send('backup-directory-selected', result.filePaths[0]);
            }
        }
    });

    // Running app version (from package.json, via Electron app metadata) for
    // renderer components. Never store this in polaris.json: the user config is
    // not an authoritative source for it and would go stale between releases.
    // (Note: setup.version in the config records a different thing — which app
    // version last completed the setup wizard.)
    ipcMain.handle('app:get-version', () => app.getVersion());

    // Copy bundled examples into a user-chosen folder (Setup wizard, finish step)
    ipcMain.handle('examples:copy', async (event) => {
        const source = config.getBundledExamplesSource();
        if (!source) {
            dialog.showErrorBox(
                'Examples not found',
                'The bundled examples folder is missing from this installation.'
            );
            return { status: 'error', message: 'source-missing' };
        }

        const parentWindow = BrowserWindow.fromWebContents(event.sender);
        const picked = await dialog.showOpenDialog(parentWindow, {
            title: 'Choose where to copy the examples',
            defaultPath: app.getPath('desktop'),
            properties: ['openDirectory', 'createDirectory']
        });
        if (picked.canceled || !picked.filePaths.length) {
            return { status: 'canceled' };
        }

        const destination = path.join(picked.filePaths[0], 'Ainara Examples');

        // Conflict check: does any bundled example file already exist at destination?
        let hasConflict = false;
        if (fs.existsSync(destination)) {
            const collectRelativeFiles = (dir, base, acc) => {
                for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
                    const rel = base ? `${base}/${entry.name}` : entry.name;
                    if (entry.isDirectory()) {
                        collectRelativeFiles(path.join(dir, entry.name), rel, acc);
                    } else {
                        acc.push(rel);
                    }
                }
                return acc;
            };
            const sourceFiles = collectRelativeFiles(source, '', []);
            hasConflict = sourceFiles.some(rel => fs.existsSync(path.join(destination, rel)));
        }

        if (hasConflict) {
            const answer = await dialog.showMessageBox(parentWindow, {
                type: 'warning',
                buttons: ['Overwrite', 'Cancel'],
                defaultId: 0,
                cancelId: 1,
                title: 'Overwrite existing examples?',
                message: `"Ainara Examples" already contains files with the same names.`,
                detail: 'Your existing example files will be replaced. Any other files in the folder will not be touched.'
            });
            if (answer.response !== 0) {
                return { status: 'canceled' };
            }
        }

        // Recursive copy; force overwrites matching files only, never deletes extras.
        fs.mkdirSync(destination, { recursive: true });
        fs.cpSync(source, destination, { recursive: true, force: true, errorOnExist: false });

        shell.openPath(destination);
        return { status: 'copied', path: destination };
    });

    // Handle user skills directory selection from setup wizard
    ipcMain.handle('select-user-skills-directory', async () => {
        const result = await dialog.showOpenDialog({
            title: 'Select User Skills Directory',
            properties: ['openDirectory']
        });
        return result;
    });

    // Handle user search engines directory selection from setup wizard
    // (search.web.user_engines_directory, issue #22)
    ipcMain.handle('select-user-engines-directory', async () => {
        const result = await dialog.showOpenDialog({
            title: 'Select User Search Engines Directory',
            properties: ['openDirectory']
        });
        return result;
    });

    // Correction: Modified 'window-all-closed' handler for tray application behavior.
    // Improvement: A tray application should not quit when all its windows are closed.
    // This handler is changed to do nothing, aligning with the app's design to run
    // in the background. Individual window 'close' events are already handled to hide
    // windows instead of quitting.
    app.on('window-all-closed', () => { });

    // Handle app activation (e.g., clicking dock icon on macOS)
    app.on('activate', () => {
        // Correction: Simplified the 'activate' event handler.
        // Improvement: The `windowManager.isEmpty()` check is unreachable because windows are
        // created at startup and never destroyed, only hidden. This simplifies the logic to
        // always handle the case where the app is running but may not have visible windows.
        // Update tray icon to active when app is activated via taskbar/dock click
        updateTrayIcon('active');
        // Ensure windows are shown if they were hidden or minimized
        if (!windowManager.isAnyVisible()) {
            windowManager.showAll();
        }
    });

    // Remove browser-window-focus handler as it conflicts with hide/show logic
    app.removeAllListeners('browser-window-focus');

    // Correction: Removed redundant 'hide' event handler.
    // Improvement: The show shortcut is registered once (appSetupShortcuts)
    // and kept for the whole session instead of being registered/unregistered
    // on visibility changes: document view surfaces stay up on blur (they
    // never reach the 'inactive' state) and the key must keep working there.
    // Its handler no-ops while Polaris has the focus.
    windowManager.windows.forEach(window => {
        // Handle Alt+F4 and other OS window close events
        window.window.on('close', (event) => {
            // If this is not part of the app quitting process, prevent default and hide instead
            if (!app.isQuitting) {
                event.preventDefault();
                window.hide();
                return false;
            }
        });
    });

    nativeTheme.on('updated', () => {
        const theme = nativeTheme.shouldUseDarkColors ? 'dark' : 'light';
        Logger.info('System theme changed:', theme);

        // Update tray based on current visibility (query WindowManager)
        const currentState = windowManager.isAnyVisible() ? 'active' : 'inactive';
        updateTrayIcon(currentState);

        // Update setup window icon if it exists
        if (setupWindow && !setupWindow.isDestroyed()) {
            const iconPath = path.join(__dirname, 'assets', `tray-icon-${currentState}-${theme}.png`);
            setupWindow.setIcon(iconPath);
        }
    });

    // Add: Handler to open the auth portal
    // Generic external opener (Nexus subscription portals, explorer links)
    ipcMain.on('open-external', (_event, url) => {
        if (typeof url === 'string' && /^https?:\/\//i.test(url)) {
            shell.openExternal(url);
        } else {
            Logger.warn('open-external: rejected URL', url);
        }
    });

    // Restart Orakle so a freshly installed Nexus App's skills/properties
    // are discovered (capabilities discovery runs at server startup)
    ipcMain.on('nexus:reload-orakle', async (event) => {
        try {
            Logger.info('Nexus: restarting Orakle to pick up installed bundle');
            await ServiceManager.restartService(ServiceManager.services.orakle);
            Logger.info('Nexus: Orakle restarted');
        } catch (e) {
            Logger.error('Nexus: Orakle restart failed:', e);
        } finally {
            if (event.sender && !event.sender.isDestroyed()) {
                event.sender.send('nexus:orakle-reloaded');
            }
        }
    });

    // Handle closing the setup wizard
    ipcMain.on('close-setup-window', async () => {
        Logger.info('close-setup-window event');
        if (setupWindow && !setupWindow.isDestroyed()) {
            setupWindow.destroy();
        }

        if (config.get('setup.completed', false)) {
            setupComplete();
        } else {
            Logger.info('Setup incomplete - forcing immediate exit');
            await ServiceManager.stopServices();
            app.quit();
        }
    });

    // Handle setup completion
    ipcMain.on('setup-complete', setupComplete);

}

// Wait for all windows to be fully loaded and ready
async function waitForWindowsAndComponentsReady() {
    Logger.info('Waiting for all windows and components to be ready...');
    const windows = windowManager.getWindows();
    const readyPromises = windows.map(window => {
        // Outer promise resolves when both loading and component ready are done for this window
        return new Promise(resolveOuter => {
            // Inner promise for the basic 'did-finish-load' event
            const loadPromise = new Promise(resolveLoad => {
                if (window.window && window.window.webContents) {
                    if (window.window.webContents.isLoading()) {
                        Logger.log(`Waiting for ${window.prefix} window to finish loading...`);
                        window.window.webContents.once('did-finish-load', () => {
                            Logger.log(`${window.prefix} window finished loading`);
                            resolveLoad(); // Resolve loadPromise when loaded
                        });
                    } else {
                        Logger.log(`${window.prefix} window already loaded`);
                        resolveLoad(); // Resolve loadPromise immediately if already loaded
                    }
                } else {
                    Logger.log(`${window.prefix} window not properly initialized, resolving anyway`);
                    resolveLoad(); // Resolve loadPromise even if window is weird
                }
            });

            // Create an additional promise to wait for the component's specific ready signal
            const readySignal = `${window.prefix}-ready`;
            const componentReadyPromise = new Promise(resolveComponent => {
                // IMPORTANT: Attach the listener only *after* this window's load is complete
                loadPromise.then(() => {
                    Logger.log(`Waiting for ${readySignal} signal from ${window.prefix}...`);
                    ipcMain.once(readySignal, () => {
                        Logger.log(`${readySignal} signal received from ${window.prefix}`);
                        resolveComponent(); // Resolve componentReadyPromise when signal received
                    });
                    // Consider adding a timeout for this ipcMain.once listener here
                    // for extra robustness, in case a component never sends its signal.
                });
            });

            // Resolve the outer promise only when BOTH load and component ready are done
            Promise.all([loadPromise, componentReadyPromise]).then(resolveOuter);
        });
    });

    // Wait for all windows to complete both loading and component ready signal
    await Promise.all(readyPromises);

    Logger.info('All windows and components are ready');
}

function appHandleCriticalError(error) {
    Logger.error('Critical error:', error);

    // Show error dialog to user
    splashWindow?.close();
    dialog.showErrorBox(
        'Critical Error',
        `Polaris encountered a critical error and needs to close.\n\nError: ${error.message}`
    );

    // Cleanup and exit
    if (windowManager) {
        windowManager.cleanup();
    }
    app.quit();
}

let isShuttingDown = false;

/**
 * Single owner of the exit path. Every quit entry point (tray Quit,
 * window close, SIGINT, critical errors) funnels through here.
 */
async function startSentinelMode() {
    Logger.info('Entering Sentinel mode');

    ipcMain.on('sentinel-stop', () => {
        Logger.info('SentinelWindow: stop requested by user');
        app.isQuitting = true;
        app.quit(); // funnels through before-quit -> performShutdown
    });

    if (splashWindow) {
        splashWindow.close();
    }

    ipcMain.handle('sentinel-list-plans', async () => {
        const { ok, stdout } = await SentinelRunner.runOnce(
            ['--list-plans'], { collect: true }
        );
        if (!ok) return [];
        const marker = 'PLANS_JSON:';
        const line = (stdout || '')
            .split('\n')
            .find((l) => l.startsWith(marker));
        if (!line) return [];
        try {
            return JSON.parse(line.slice(marker.length));
        } catch (e) {
            Logger.error('Failed to parse plans JSON:', e);
            return [];
        }
    });

    ipcMain.handle('sentinel-run-plan', (_e, name) => {
        if (typeof name !== 'string' || !name.trim()) {
            return { ok: false, message: 'invalid plan name' };
        }
        return SentinelRunner.runOnce(['--run-plan', name.trim()]);
    });

    ipcMain.handle('sentinel-get-font-size', () => {
        return config.get('sentinel.fontSize', 12);
    });

    ipcMain.handle('sentinel-set-font-size', (_e, size) => {
        const n = Math.min(24, Math.max(9, Number(size) || 12));
        config.set('sentinel.fontSize', n);
        return n;
    });

    const sentinelWindow = new SentinelWindow(config, null, __dirname);

    SentinelRunner.on('output', (line) => sentinelWindow.appendOutput(line));
    SentinelRunner.on('exit', (code) => {
        // Keep the window open so the user can see why Sentinel stopped
        sentinelWindow.showExited(code);
    });

    try {
        await SentinelRunner.start();
    } catch (error) {
        Logger.error('Failed to start Sentinel process:', error);
        sentinelWindow.appendOutput(
            `ERROR: Failed to start Sentinel: ${error.message}`
        );
        sentinelWindow.showExited(null);
    }

    appReady = true;
}

async function stopActiveModeServices({ force = false } = {}) {
    if (activeMode === 'sentinel') {
        await SentinelRunner.stop({ force });
    } else {
        await ServiceManager.stopServices({ force });
    }
}

async function performShutdown(force = false) {
    if (isShuttingDown) return;
    isShuttingDown = true;

    // Safety net: never let a hung cleanup block the exit
    setTimeout(() => app.exit(0), 30000).unref();

    try {
        if (!app.isRefreshing) {
            try {
                await stopActiveModeServices({ force });
            } catch (err) {
                Logger.error('Graceful shutdown failed:', err);
                if (!force) {
                    await stopActiveModeServices({ force: true });
                }
            }
        }
    } finally {
        globalShortcut.unregisterAll();
        shortcutRegistered = false;
        if (windowManager) {
            windowManager.cleanup();
        }
        Logger.info('Shutdown complete, exiting');
        app.exit(0);
    }
}

app.on('before-quit', (event) => {
    // We own the exit: pause Electron's quit sequence until services are
    // stopped, then exit explicitly. Fixes the old race where a concurrent
    // handler called app.exit() mid-cleanup and orphaned child servers.
    event.preventDefault();
    performShutdown(false);
});

process.on('SIGINT', () => {
    Logger.info('SIGINT received - initiating forced shutdown');
    performShutdown(true);
});


// Initialize and start the application
appInitialization().catch(err => {
    Logger.error('Failed to initialize app:', err);
    app.quit();
});
