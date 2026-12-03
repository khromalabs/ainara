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

const { EventEmitter } = require('events');
const { spawn } = require('child_process');
const Logger = require('./logger');

class Service extends EventEmitter {
    constructor(id, { name, executablePath, args, url }) {
        super();
        this.id = id;
        this.name = name;
        this.executablePath = executablePath;
        this.args = args;
        this.url = url; // Health check URL
        this.errorMsg = null;
        this.process = null;
        this.healthy = false;
        this.isStopping = false;
        this.isStarting = false;
        this.crashed = false;
        // True when this service was already running (e.g. started by the
        // headless scheduler) and we adopted it rather than spawning our own.
        // An attached service holds no child process here, so we must never
        // start, restart, or stop it — its lifecycle belongs to its owner.
        this.attached = false;
    }

    start(timeout) {
        return new Promise((resolve, reject) => {
            Logger.log(`Starting ${this.name} service from: ${this.executablePath}`);
            try {
                if (this.isStopping) {
                    throw new Error(
                        `Service ${this.name} is stopping, can't be started now.`
                    );
                }
                this.crashed = false;
                this.isStarting = true;
                this.process = spawn(this.executablePath, this.args, {
                    stdio: 'pipe',
                    shell: false,
                    // Own process group on POSIX so a negative-PID kill
                    // reaches the whole tree (server-spawned agent/skill
                    // children included).
                    detached: process.platform !== 'win32'
                });

                this.process.stdout.on('data', (data) => {
                    this.emit('stdout', data.toString());
                });

                this.process.stderr.on('data', (data) => {
                    this.emit('stderr', data.toString());
                });

                this.process.on('exit', (code) => {
                    const wasIntentional = this.isStopping;
                    this.healthy = false;
                    if (!wasIntentional) {
                        Logger.error(`${this.name} process exited unexpectedly with code ${code}.`);
                        this.crashed = true;
                    }
                    this.emit('exit', code);
                });

                this.process.on('error', (err) => {
                    this.healthy = false;
                    Logger.error(`Error on ${this.name} process: ${err.message}`);
                    this.errorMsg = err.message;
                    reject(err);
                });

                this.waitForHealth(timeout)
                    .then(() => {
                        this.isStarting = false;
                        resolve();
                    })
                    .catch(err => {
                        this.isStarting = false;
                        this.errorMsg = err.message;
                        reject(err)
                    });

            } catch (error) {
                Logger.error(`Failed to spawn ${this.name} process:`, error);
                this.errorMsg = error.message;
                reject(error);
            }
        });
    }

    async waitForHealth(timeout) {
        const startTime = Date.now();
        // Progress lines are liveness signals: while a service reports
        // running progress, the health deadline keeps extending so a long
        // but active boot is never killed. Two channels:
        //   - SERVICE_PROGRESS: generic, any service (e.g. the requirements
        //     guard heartbeating during a dependency install).
        //   - PYBRIDGE_PROGRESS: PyBridge's richer structured stream
        //     (model setup, index rebuilds, memory sync).
        let deadline = startTime + timeout;
        const progressHandler = (data) => {
            for (let line of data.toString().split('\n')) {
                line = line.trim();
                const isService = line.startsWith('SERVICE_PROGRESS:');
                const isPybridge = line.startsWith('PYBRIDGE_PROGRESS:');
                if (!isService && !isPybridge) {
                    continue;
                }
                try {
                    const prefix = isService
                        ? 'SERVICE_PROGRESS:'
                        : 'PYBRIDGE_PROGRESS:';
                    const update = JSON.parse(line.substring(prefix.length));
                    if (update.status === 'running') {
                        deadline = Date.now() + timeout;
                    }
                } catch {
                    // Malformed progress lines are logged upstream
                }
            }
        };
        this.on('stdout', progressHandler);

        // Detect death of ANY kind, including signal kills (OOM SIGKILL,
        // external kill): a signalled child keeps exitCode === null and
        // sets signalCode instead, so the exitCode-only check below never
        // fires and the health deadline would be burned to the end against
        // a dead process.
        let exitError = null;
        const exitHandler = (code, signal) => {
            exitError = new Error(
                `${this.name} process exited unexpectedly `
                + `(code ${code}, signal ${signal}) before becoming healthy.`
                + ` Error: ${this.errorMsg}`
            );
        };
        this.process.once('exit', exitHandler);

        try {
            while (Date.now() < deadline) {
                if (exitError) {
                    throw exitError;
                }
                if (this.process && this.process.exitCode !== null) {
                    throw new Error(
                        `${this.name} process exited unexpectedly with code ${this.process.exitCode} before becoming healthy. Error: ${this.errorMsg}`
                    );
                }
                try {
                    const response = await fetch(this.url);
                    if (response.ok) {
                        this.healthy = true;
                        // Logger.log(`${this.name} is healthy`);
                        return;
                    }
                } catch (error) {
                    // Ignore connection errors during startup, just keep polling
                    this.errorMsg = error.message;
                }

                this.emit('progress-tick');
                await new Promise(resolve => setTimeout(resolve, 500));
            }
        } finally {
            this.removeListener('stdout', progressHandler);
            if (this.process) {
                this.process.removeListener('exit', exitHandler);
            }
        }

        throw new Error(`Timeout waiting for ${this.name} to become healthy`);
    }

    async checkHealth() {
        try {
            const response = await fetch(this.url);
            // Logger.log(JSON.stringify(response));
            this.healthy = response.ok;
        } catch (error) {
            // Don't log here, as it can be noisy. The caller can log if needed.
            this.errorMsg = error.message;
            this.healthy = false;
        }
        return this.healthy;
    }

    /**
     * Sends a signal to the service's whole process tree.
     * On POSIX the child was spawned detached, i.e. as a process-group
     * leader, so a negative PID reaches its children too. Falls back to
     * signalling only the direct child if the group kill fails or on
     * Windows.
     */
    _signalTree(signalName) {
        if (!this.process) return;
        const pid = this.process.pid;
        if (pid && process.platform !== 'win32') {
            try {
                process.kill(-pid, signalName);
                return;
            } catch (err) {
                Logger.warn(
                    `Process-group ${signalName} failed for ${this.name}` +
                    ` (${err.message}); signalling direct child only`
                );
            }
        }
        this.process.kill(signalName);
    }

    stop({ force = false } = {}) {
        // Never stop a service we only attached to — killing it here would take
        // down, e.g., the scheduler's Orakle and with it every scheduled plan.
        // (We also hold no child handle for it, so the guard below would return
        // anyway; this makes the intent explicit.)
        if (this.attached) {
            Logger.log(`${this.name} is attached (externally owned) — not stopping it.`);
            return Promise.resolve();
        }
        // exitCode !== null covers processes that already exited (a second
        // stopServices call must not wait 20s on a dead child).
        if (!this.process || this.process.killed || this.process.exitCode !== null) {
            return Promise.resolve();
        }

        this.isStopping = true;

        return new Promise((resolve, reject) => {
            if (force) {
                Logger.log(`Force killing ${this.name} immediately (SIGKILL)`);
                this._signalTree('SIGKILL');
                this.healthy = false;
                this.isStopping = false;
                return resolve();
            }

            Logger.log(`Gracefully stopping ${this.name} (SIGINT)`);
            this._signalTree('SIGINT');

            const maxWaitTime = 20000; // 20 seconds
            const timeout = setTimeout(() => {
                Logger.error(`Timeout: ${this.name} (PID: ${this.process.pid}) did not terminate within ${maxWaitTime / 1000} seconds after SIGINT.`);
                if (this.process && !this.process.killed) {
                    this._signalTree('SIGKILL'); // Force kill
                }
                this.errorMsg = "Failed";
                reject(new Error(`${this.name} failed to terminate gracefully`));
                this.isStopping = false;
            }, maxWaitTime);

            this.process.once('exit', (code, signal) => {
                clearTimeout(timeout);
                this.isStopping = false;
                Logger.log(`${this.name} exited gracefully with code ${code} signal ${signal}`);
                resolve();
            });

            this.process.once('error', (err) => {
                clearTimeout(timeout);
                Logger.error(`Error on ${this.name} process during stop: ${err.message}`);
                this.isStopping = false;
                this.errorMsg = err.message;
                reject(err);
            });
        });
    }
}

module.exports = Service;
