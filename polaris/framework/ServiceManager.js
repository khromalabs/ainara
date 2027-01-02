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

const path = require('path');
const fs = require('fs');
const os = require('os');
const { app } = require('electron');
const net = require('net');

const ConfigManager = require('../framework/config');
const Logger = require('./logger');
const Service = require('./Service');


const config = new ConfigManager();

// Base health-wait deadline for service startup (and restarts). It only
// bounds SILENT boots — normally seconds (Orakle ~11s, Pybridge ~50s).
// Long but ACTIVE boots are not bounded by it: services emit progress
// lines that keep extending the deadline in Service.waitForHealth —
// PYBRIDGE_PROGRESS (model setup, index rebuilds, memory sync) and
// SERVICE_PROGRESS (requirements guard heartbeats while pip installs).
// If nothing reports progress within this window, the boot is hung and
// the user should see the failure, not a stuck splash screen.
const SERVICE_START_TIMEOUT_MS = 10 * 60 * 1000;

class ServiceManager {
    constructor() {

        // Singleton pattern
        if (ServiceManager.instance) {
            return ServiceManager.instance;
        }
        ServiceManager.instance = this;
        this.externalProgressReceived = false;
        this.serviceRestartCounters = {};


        // Determine executable paths based on platform
        const platform = os.platform();
        const isDevMode = !app.isPackaged;
        this.startProgress = 30
        this.initializeMsg = "Initializing services..."

        // Base directory for executables
        let executablesDir;
        if (isDevMode) { // dev-compiled mode (Polaris is source, no Electron bundle)
            // In development, look for executables in a relative path
            executablesDir = path.join(process.cwd(), 'dist', 'servers');
        } else {
            // In production, look in the resources directory
            executablesDir = path.join(process.resourcesPath, 'bin', 'servers');
        }

        // Exposed so main can locate bundled assets (e.g. the .edition marker)
        // that ship inside the servers bundle.
        this.executablesDir = executablesDir;

        // Define services with their executables and health endpoints
        if (useSourcePythonModules) {
            Logger.info('Using Python modules for services (dev-source mode)');
            // Virtualenv resolution: AINARA_VENV_DIR (absolute or relative to
            // the repo root) > .venv (bootstrap default) > legacy venv/.
            const venvName = process.env.AINARA_VENV_DIR
                || (fs.existsSync(path.join(process.cwd(), '.venv')) ? '.venv' : 'venv');
            const venvDir = path.isAbsolute(venvName)
                ? venvName
                : path.join(process.cwd(), venvName);
            const pythonExecutable = platform === 'win32'
                ? path.join(venvDir, 'Scripts', 'python.exe')
                : path.join(venvDir, 'bin', 'python');

            this.services = {
                orakle: new Service('orakle', {
                    url: config.get('orakle.api_url') + '/health',
                    name: 'Orakle',
                    executablePath: pythonExecutable,
                    args: ['-u', '-m', 'ainara.orakle.server']
                }),
                pybridge: new Service('pybridge', {
                    url: config.get('pybridge.api_url') + '/health',
                    name: 'Pybridge',
                    executablePath: pythonExecutable,
                    args: ['-u', '-m', 'ainara.framework.pybridge']
                }),
                bureau: new Service('bureau', {
                    url: config.get('bureau.api_url') + '/health',
                    name: 'bureau',
                    executablePath: pythonExecutable,
                    args: ['-u', '-m', 'ainara.bureau.server']
                })
            };
        } else {
            this.services = {
                orakle: new Service('orakle', {
                    url: config.get('orakle.api_url') + '/health',
                    name: 'Orakle',
                    executablePath: path.join(executablesDir, platform === 'win32' ? 'orakle.exe' : 'orakle'),
                    args: []
                }),
                pybridge: new Service('pybridge', {
                    url: config.get('pybridge.api_url') + '/health',
                    name: 'Pybridge',
                    executablePath: path.join(executablesDir, platform === 'win32' ? 'pybridge.exe' : 'pybridge'),
                    args: []
                }),
                bureau: new Service('bureau', {
                    url: config.get('bureau.api_url') + '/health',
                    name: 'bureau',
                    executablePath: path.join(executablesDir, platform === 'win32' ? 'bureau.exe' : 'bureau'),
                    args: []
                }),
            };
        }

        this.onProgressUpdate = null;
        this.healthCheckTimeoutId = null;
    }

    /**
     * Checks if a specific TCP port is already in use on 127.0.0.1.
     * @param {number} port The port number to check.
     * @returns {Promise<boolean>} A promise that resolves to true if the port is in use, false otherwise.
     * @private Internal helper method.
     */
    _checkPortInUse(port) {
        return new Promise((resolve, reject) => {
            const server = net.createServer();
            server.once('error', (err) => {
                if (err.code === 'EADDRINUSE') {
                    server.close();
                    resolve(true); // Port is in use
                } else {
                    reject(err); // Other error
                }
            });
            server.once('listening', () => {
                server.close(() => {
                    resolve(false); // Port is free
                });
            });
            // Listen on 127.0.0.1 which should detect conflicts even if service binds to 0.0.0.0
            server.listen(port, '127.0.0.1');
        });
    }

    /**
     * Checks if the configured ports for all managed services are available.
     * @returns {Promise<{available: boolean, port?: number, serviceName?: string}>}
     *          Resolves to {available: true} if all ports are free.
     *          Resolves to {available: false, port: number, serviceName: string} if a port is in use.
     */
    async checkPortsAvailability() {
        Logger.info('Checking availability of required network ports...');
        // for (const [serviceId, service] of Object.entries(this.services)) {
        for (const service of Object.values(this.services)) {
            try {
                const url = new URL(service.url.replace('/health', '')); // Use base URL
                const port = parseInt(url.port, 10);

                if (isNaN(port) || port <= 0 || port > 65535) {
                    Logger.warn(`Could not parse a valid port from URL for service ${service.name}: ${service.url}. Skipping check for this service.`);
                    continue; // Skip this service if port is invalid
                }

                Logger.info(`Checking port ${port} for ${service.name}...`);
                const isUsed = await this._checkPortInUse(port);
                if (isUsed) {
                    // A port in use is only a real conflict if it is NOT a
                    // healthy instance of this very service. If our own service
                    // is already answering there (e.g. the scheduler started
                    // it), that is not an error — startServices() will attach to
                    // it. Only a foreign occupant is a genuine conflict.
                    if (await service.checkHealth()) {
                        Logger.info(`Port ${port} holds a healthy ${service.name}; will attach to it.`);
                        continue;
                    }
                    Logger.error(`Port ${port} for ${service.name} is in use by something else.`);
                    return { available: false, port: port, serviceName: service.name };
                }
                Logger.info(`Port ${port} for ${service.name} is available.`);
            } catch (error) {
                Logger.error(`Error checking port for service ${service.name} (URL: ${service.url}):`, error);
                // Treat errors during check as potentially fatal, return unavailable
                return { available: false, port: -1, serviceName: `${service.name} (Error during check: ${error.message})` };
            }
        }
        Logger.info('All required network ports appear to be available.');
        return { available: true };
    }

    setProgressCallback(callback) {
        this.onProgressUpdate = callback;
    }

    updateProgress(status, progress) {
        if (this.onProgressUpdate) {
            this.onProgressUpdate(status, progress);
        }
    }
    async startServices() {
        this.externalProgressReceived = false;
        this.updateProgress('Starting services...', 10);
        Logger.info("--- starting services");

        // Check if executables exist
        for (const service of Object.values(this.services)) {
            if (!fs.existsSync(service.executablePath)) {
                const error_msg = `Executable not found: ${service.executablePath}`;
                Logger.error(error_msg);
                this.updateProgress(error_msg, 100);
                return { success: false, message: error_msg };
            }
        }

        let errorMsg = null;

        // Setup event listeners before starting
        for (const service of Object.values(this.services)) {
            service.on('stderr', (data) => {
                let msg = `[${service.name}] ${data.toString().trim()}`;
                if(msg.includes("CRITICAL")) {
                    Logger.error(msg);
                    errorMsg += ", " + msg;
                }
            });

            service.on('stdout', (output) => {
                // PyBridge can send structured progress updates
                if (service.id === 'pybridge' && output.startsWith('PYBRIDGE_PROGRESS:')) {
                    try {
                        const jsonString = output.substring('PYBRIDGE_PROGRESS:'.length);
                        const progressUpdate = JSON.parse(jsonString);
                        this.externalProgressReceived = true;
                        Logger.log(`[${service.name} Progress] ${progressUpdate.message} (${progressUpdate.progress}%)`);
                        this.updateProgress(progressUpdate.message || null, progressUpdate.progress);
                    } catch (e) {
                        Logger.error(`[${service.name}] Failed to parse progress update: ${output} ${e}`);
                    }
                } else {
                    // Log standard output from other services
                    output.trim().split('\n').forEach(line => {
                        if (line) { Logger.log(`[${service.name}] ${line}`); }
                    });
                }
            });

            service.on('progress-tick', () => {
                if (this.externalProgressReceived) {
                    return;
                }
                const remaining_decay = (70 - this.startProgress) / 70;
                this.startProgress += 0.25 * remaining_decay
                this.updateProgress(null, this.startProgress);
            });
        }

        // Start each service, or ATTACH to one that is already running (e.g.
        // started by the headless scheduler). Health-checking first makes the
        // launch idempotent: whatever is already up we adopt (never spawning a
        // duplicate, and — since we hold no child handle for it — never able to
        // stop it either), and whatever is missing we start ourselves. A
        // desktop-only user with no scheduler finds every port free, so every
        // service is started here exactly as before.
        const startPromises = Object.values(this.services).map(async (service) => {
            if (await service.checkHealth()) {
                service.attached = true;
                this.serviceRestartCounters[service.id] = 0;
                Logger.info(
                    `${service.name} is already running — attaching instead of spawning a duplicate.`
                );
                return;
            }
            service.attached = false;
            return service.start(SERVICE_START_TIMEOUT_MS);
        });

        this.startProgress = 10;

        this.updateProgress(this.initializeMsg, this.startProgress);

        try {
            await Promise.all(startPromises);
            Logger.info("--- all services started successfully");
            return { success: true };
        } catch (error) {
            let error_msg = 'Failed to start services: ' + error.message;
            if (errorMsg) {
                error_msg += " - " + errorMsg;
            }
            Logger.error(error_msg);
            this.updateProgress(error_msg);
            return { success: false, message: error_msg };
        }
    }

    startHealthCheck() {
        if (this.healthCheckTimeoutId) {
            clearTimeout(this.healthCheckTimeoutId);
        }

        const monitor = async () => {
            await this.checkServicesHealth();
            // Schedule the next check only after the current one has completed
            this.healthCheckTimeoutId = setTimeout(monitor, 5000);
        };

        // Start the monitoring loop
        // We don't await this, as it's a long-running background task
        monitor();
    }

    async restartService(service) {
        const serviceId = service.id;
        this.serviceRestartCounters[serviceId] = (
            this.serviceRestartCounters[serviceId] || 0
        ) + 1;

        if (this.serviceRestartCounters[serviceId] > 2) {
            if (this.windowManager && this.windowManager.mainWindow) {
                const { dialog } = require('electron');
                dialog.showErrorBox(
                    'Critical Service Failure',
                    `The "${service.name}" background service has failed repeatedly and could not be restarted. Please restart the application.`
                );
            }
            return;
        }

        Logger.info(`Attempting to restart service ${service.name} (Attempt ${this.serviceRestartCounters[serviceId]})...`);
        try {
            await service.stop({ force: true });
            await new Promise(resolve => setTimeout(resolve, 1000));
            await service.start(SERVICE_START_TIMEOUT_MS);
            Logger.info(`Service ${service.name} restarted successfully.`);
        } catch (error) {
            Logger.error(`Failed to restart service ${service.name}: ${error.message}`);
            if (this.serviceRestartCounters[serviceId] > 2) {
                Logger.error(`Service ${service.name} has failed to restart multiple times. Giving up.`);
            }
        }
    }

    async checkServicesHealth() {
        // Logger.info(`totalServices: ${Object.keys(this.services).length}`);
        for (const service of Object.values(this.services)) {
            // Logger.info(`------------------------`);
            // Logger.info(`SERVICE: ${service.name}`);
            if (await service.checkHealth()) {
                // is healthy
                // Logger.info(`Service ${service.id} is healthy`);
                this.serviceRestartCounters[service.id] = 0;
            } else if (service.attached) {
                // Externally owned (e.g. by the scheduler). We must NOT spawn
                // our own — that is exactly how duplicates arise — and we hold
                // no handle to restart it. Its owner (the scheduler's own
                // health loop) is responsible for bringing it back; we just
                // wait and re-attach when it returns.
                Logger.warn(
                    `${service.name} is attached (externally managed) and currently unhealthy;`
                    + ` leaving its lifecycle to its owner.`
                );
            } else {
                // is NOT healthy
                if (!service.isStarting) {
                    this.restartService(service);
                    this.serviceRestartCounters[service.id]++;
                }
            }
        }

        // All restart counters are zero = all services are healthy
        return Object.values(this.serviceRestartCounters).every(el => el === 0);
    }

    async stopServices({ force = false } = {}) {
        if (this.healthCheckTimeoutId) {
            clearTimeout(this.healthCheckTimeoutId);
            this.healthCheckTimeoutId = null;
        }

        const terminationPromises = Object.values(this.services).map(service => service.stop({ force }));

        if (terminationPromises.length > 0) {
            Logger.log(`Waiting for ${terminationPromises.length} services to terminate...`);
            try {
                await Promise.all(terminationPromises);
                Logger.log('All services stopped successfully');
                // console.trace();
                return true;
            } catch (error) {
                Logger.error(`Error stopping services: ${error.message}`);
                // If we're in force mode, we should have already killed everything
                if (force) {
                    return true;
                }

                // If graceful shutdown failed, try force kill as a last resort
                Logger.log('Attempting force kill of remaining services...');
                return await this.stopServices({ force: true });
            }
        } else {
            Logger.log('No active services to stop');
            return true;
        }
    }

    async restartServices() {
        this.updateProgress('Restarting services...', 0);

        try {
            // First stop all services
            await this.stopServices();

            // Then start them again
            const success = await this.startServices();

            if (!success) {
                throw new Error('Failed to restart services');
            }

            return true;
        } catch (error) {
            Logger.error('Error restarting services:', error);
            this.updateProgress(`Error: ${error.message}`, 100);
            return false;
        }
    }

    setWindowManager(wm) {
        this.windowManager = wm;
    }

}

const useSourcePythonModules = (
        process.env.AINARA_USE_SOURCE === 'true' ||
        process.env.AINARA_USE_SOURCE === '1'
    );
module.exports = new ServiceManager();
