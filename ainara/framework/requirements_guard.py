# Ainara AI Companion Framework Project
# Copyright (C) 2025 Rubén Gómez - khromalabs.org
#
# This file is dual-licensed under:
# 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
#    (See the included LICENSE_LGPL3.txt file or look into
#    <https://www.gnu.org/licenses/lgpl-3.0.html for details)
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

"""Source-checkout dependency guard.

People following the project via git get new Python dependencies the
moment they pull, and nothing in git itself can react to that (hooks do
not transfer across clones). This module closes the gap at the only
point every startup path shares: service startup.

``ensure_requirements()`` compares a digest of the checkout's
``requirements.txt`` against one stored in the virtualenv; on
mismatch (first start after a dependency bump) it runs
``pip install -r requirements.txt`` once, ensures the Playwright
Chromium browser binaries are downloaded (the browser is a separate
artifact pip knows nothing about), records the digest, and only
then lets startup continue. When the digests match the whole check
costs one stat and one small-file hash.

Behavioral contract:
  - stdlib-only and side-effect-free on the happy path, so it is safe
    to call from package import time (it runs before the heavy imports
    of every service entry point).
  - Three services may start in parallel (Polaris spawns them): a lock
    file in the venv serializes the install; the losers poll until the
    winner has recorded the new digest.
  - Fail-open: if pip fails, times out, or a poller times out, startup
    proceeds anyway and the real ImportError surfaces with its actual
    name. The digest is not written on failure, so the next start
    retries.
  - Skipped entirely for frozen (PyInstaller) builds, for checkouts
    without a ``requirements.txt`` (pip-installed installs), and when
    ``AINARA_SKIP_REQUIREMENTS_GUARD`` is set.

Process manager contract: while a long phase is active (pip install,
waiting for a concurrent install) this module emits
``SERVICE_PROGRESS:{"status": "running", ...}`` heartbeat lines on
stdout. Polaris' Service.waitForHealth extends the startup deadline on
each one, so an active install is never killed, while a silent/hung
boot fails after the short base timeout instead of hanging the splash
screen for many minutes.
"""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

DIGEST_FILE = ".ainara-requirements.sha256"
LOCK_FILE = ".ainara-requirements.lock"
LOCK_STALE_SECONDS = 15 * 60
WAIT_TIMEOUT_SECONDS = 10 * 60
POLL_INTERVAL_SECONDS = 2
PROGRESS_HEARTBEAT_SECONDS = 15
# Hard cap for a single pip install run. torch-class dependencies can
# legitimately take several minutes to download, but an install wedged
# on a dead connection must not hold the startup (and the venv lock)
# forever. Overridable for very slow networks via
# AINARA_REQUIREMENTS_INSTALL_TIMEOUT (seconds).
PIP_INSTALL_TIMEOUT_SECONDS = 15 * 60

_guard_ran = False


def _log(message: str) -> None:
    """Emit a guard log line.

    Import-time logging may not be configured yet, and service managers
    capture stderr, so print is the channel that always lands somewhere.
    """
    print(f"[requirements-guard] {message}", file=sys.stderr, flush=True)


def _progress(message: str, status: str = "running") -> None:
    """Announce a lifecycle phase on stdout for the process manager.

    See the module docstring for the contract with Polaris' Service.
    """
    print(
        "SERVICE_PROGRESS:"
        + json.dumps({"status": status, "message": message}),
        flush=True,
    )


class _ProgressHeartbeat:
    """Background emitter of SERVICE_PROGRESS running lines."""

    def __init__(self, message: str):
        self._message = message
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.wait(PROGRESS_HEARTBEAT_SECONDS):
            _progress(self._message)

    def __enter__(self):
        _progress(self._message)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._stop.set()
        self._thread.join(timeout=2)
        status = "error" if exc_type else "complete"
        _progress(self._message, status=status)
        return False


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_digest(digest_path: Path, digest: str) -> None:
    digest_path.write_text(digest + "\n", encoding="utf-8")


def requirements_digest_file(venv_dir: Path) -> Path:
    return venv_dir / DIGEST_FILE


def _lock_is_stale(lock_path: Path) -> bool:
    try:
        age = time.time() - lock_path.stat().st_mtime
    except OSError:
        return False
    return age > LOCK_STALE_SECONDS


def _acquire_lock(lock_path: Path) -> bool:
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        if _lock_is_stale(lock_path):
            # Steal: the previous holder crashed or hung far too long.
            _log(f"stealing stale lock {lock_path.name}")
            lock_path.unlink(missing_ok=True)
            return _acquire_lock(lock_path)
        return False


def _wait_for_new_digest(
    lock_path: Path, digest_path: Path, current: str
) -> None:
    """Poll while another process installs; fail-open on timeout.

    Emits SERVICE_PROGRESS heartbeats while waiting so the process
    manager keeps the startup deadline alive during a concurrent install.
    """
    message = "waiting for a concurrent dependency install"
    with _ProgressHeartbeat(message):
        deadline = time.time() + WAIT_TIMEOUT_SECONDS
        while time.time() < deadline:
            time.sleep(POLL_INTERVAL_SECONDS)
            if not lock_path.exists():
                if digest_path.is_file() and \
                        digest_path.read_text().strip() == current:
                    return
                # Lock released without a matching digest: the install
                # failed; let startup continue and surface the real error.
                return
    _log("timed out waiting for a concurrent dependency install")


def _install_timeout_seconds() -> int:
    try:
        return int(
            os.environ.get(
                "AINARA_REQUIREMENTS_INSTALL_TIMEOUT",
                PIP_INSTALL_TIMEOUT_SECONDS,
            )
        )
    except ValueError:
        return PIP_INSTALL_TIMEOUT_SECONDS


def _install(requirements: Path, install_timeout: int) -> None:
    _log(
        "requirements.txt changed since the last install; running"
        " pip install (this may take a while on the first start after a"
        " pull)"
    )
    result = None
    timed_out = False
    try:
        with _ProgressHeartbeat(
            "installing updated Python dependencies"
        ):
            result = subprocess.run(
                [
                    sys.executable, "-m", "pip", "install",
                    "--disable-pip-version-check",
                    "-r", str(requirements),
                ],
                check=False,
                timeout=install_timeout,
            )
    except subprocess.TimeoutExpired:
        timed_out = True
        _log(
            f"pip install timed out after {install_timeout}s;"
            " killing it and starting anyway (fail-open), the next"
            " start will retry"
        )
    if timed_out:
        return
    if result.returncode != 0:
        _log(
            "pip install FAILED; starting anyway (a missing-module error"
            " below names the real gap), the next start will retry"
        )


def _install_playwright_browser(install_timeout: int) -> bool:
    """Ensure the Playwright Chromium browser binaries are downloaded.

    The playwright *package* is pinned in requirements.txt and handled
    by ``_install()``, but the browser binaries are a separate, larger
    download that pip knows nothing about (fresh installs get it from
    bootstrap; existing installs from here, on the digest-mismatch
    start that pulls the package). Idempotent: playwright itself is a
    fast no-op when the browser is already present.

    Returns True when the browser is available (or when the playwright
    package is absent, because pip failed and the real ImportError will
    name it). False means fail-open: the digest is not recorded so the
    next start retries, and the webpage skill surfaces an actionable
    error until the browser lands.
    """
    if importlib.util.find_spec("playwright") is None:
        return True
    _log("ensuring the Playwright Chromium browser is downloaded")
    try:
        with _ProgressHeartbeat(
            "downloading the Playwright Chromium browser"
        ):
            result = subprocess.run(
                [
                    sys.executable, "-m", "playwright", "install",
                    "chromium",
                ],
                check=False,
                timeout=install_timeout,
            )
    except subprocess.TimeoutExpired:
        _log(
            f"playwright browser download timed out after"
            f" {install_timeout}s; continuing anyway (fail-open), the"
            " next start will retry"
        )
        return False
    if result.returncode != 0:
        _log(
            "playwright browser download FAILED; starting anyway"
            " (fail-open, the webpage skill reports the gap), the next"
            " start will retry"
        )
        return False
    return True


def ensure_requirements() -> None:
    """Bring the running virtualenv in sync with requirements.txt.

    See the module docstring for the full contract. Never raises.
    """
    global _guard_ran
    if _guard_ran:
        return
    _guard_ran = True

    try:
        _ensure_requirements_inner()
    except Exception as e:  # noqa: BLE001 - import-time safety net
        _log(f"unexpected error, skipping check: {e!r}")


def _ensure_requirements_inner() -> None:
    if getattr(sys, "frozen", False):
        return
    if os.environ.get("AINARA_SKIP_REQUIREMENTS_GUARD"):
        return

    package_root = Path(__file__).resolve().parent.parent  # .../ainara/
    requirements = package_root.parent / "requirements.txt"
    if not requirements.is_file():
        # Not a source checkout (e.g. pip-installed package).
        return

    venv_dir = Path(sys.prefix)
    digest_path = requirements_digest_file(venv_dir)
    current = _digest(requirements)

    if digest_path.is_file() and digest_path.read_text().strip() == current:
        return

    lock_path = venv_dir / LOCK_FILE
    if not _acquire_lock(lock_path):
        _wait_for_new_digest(lock_path, digest_path, current)
        return

    try:
        install_timeout = _install_timeout_seconds()
        _install(requirements, install_timeout)
        if _install_playwright_browser(install_timeout):
            _write_digest(digest_path, current)
        else:
            # Fail-open, but do not record the digest: the next start
            # re-runs the (idempotent) sync until the browser lands.
            _log(
                "digest not recorded so the browser download is retried"
                " on the next start"
            )
    finally:
        lock_path.unlink(missing_ok=True)
