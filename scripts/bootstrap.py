#!/usr/bin/env python3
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

"""Bootstrap a source-run development environment for Ainara.

Idempotent: safe to re-run at any time. It will:

  1. Create the Python virtualenv (default: .venv) if it does not exist.
  2. Install Python dependencies (requirements.txt + editable ainara package).
  3. Install Node dependencies via `npm ci`. Skipped when node_modules is
     already in sync with package-lock.json (a digest of the lockfile is
     recorded after each install); re-run automatically when the lockfile
     changes (e.g. after pulling dependency updates) or when node_modules
     predates this digest scheme.
  4. Download the Kokoro TTS model files (~354 MB, skipped when already
     present; see scripts/fetch_models.py).
  5. Print how to start the application (the first-boot setup Wizard
     handles the rest of the configuration).

Usage:
    python3 scripts/bootstrap.py [options]

Options:
    --venv-dir DIR     Virtualenv location (default: .venv, or the
                       AINARA_VENV_DIR environment variable).
    --recreate         Delete and recreate the virtualenv from scratch.
    --skip-pip         Skip the Python dependency installation step.
    --skip-npm         Skip the Node dependency installation step.
    --reinstall-npm    Force `npm ci` even if node_modules already exists.
    --skip-models      Skip the runtime model files download (Kokoro TTS).

Requirements: Python >= 3.11 (3.12 recommended), Node.js >= 18 and npm.
"""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys

MIN_PYTHON = (3, 11)
RECOMMENDED_PYTHON = (3, 12)
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def log(msg: str) -> None:
    print(f"[bootstrap] {msg}")


def fatal(msg: str, hint: str = "") -> None:
    print(f"[bootstrap] ERROR: {msg}", file=sys.stderr)
    if hint:
        print(f"[bootstrap] hint: {hint}", file=sys.stderr)
    sys.exit(1)


def check_python_version() -> None:
    version = sys.version_info[:2]
    if version < MIN_PYTHON:
        fatal(
            f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is required, "
            f"got {version[0]}.{version[1]}."
        )
    if version != RECOMMENDED_PYTHON:
        log(
            f"WARNING: dependencies are pinned against Python "
            f"{RECOMMENDED_PYTHON[0]}.{RECOMMENDED_PYTHON[1]}; you are "
            f"using {version[0]}.{version[1]}. Continuing, but a 3.12 "
            f"interpreter is recommended."
        )


def resolve_venv_dir(requested: str) -> str:
    if requested or os.environ.get("AINARA_VENV_DIR"):
        venv_dir = requested or os.environ.get("AINARA_VENV_DIR")
        return venv_dir if os.path.isabs(venv_dir) else os.path.join(REPO_ROOT, venv_dir)
    # Default to .venv, but honour a pre-existing legacy venv/ so older
    # checkouts don't grow a duplicate virtualenv on re-runs.
    if not os.path.isdir(os.path.join(REPO_ROOT, ".venv")) and os.path.isdir(
        os.path.join(REPO_ROOT, "venv")
    ):
        return os.path.join(REPO_ROOT, "venv")
    return os.path.join(REPO_ROOT, ".venv")


def venv_python(venv_dir: str) -> str:
    if os.name == "nt":
        return os.path.join(venv_dir, "Scripts", "python.exe")
    return os.path.join(venv_dir, "bin", "python")


def ensure_venv(venv_dir: str, recreate: bool) -> None:
    if recreate and os.path.isdir(venv_dir):
        log(f"Removing existing virtualenv at {venv_dir} (--recreate)")
        shutil.rmtree(venv_dir)

    if os.path.isfile(venv_python(venv_dir)):
        log(f"Virtualenv found at {venv_dir} — reusing it")
        return

    log(f"Creating virtualenv at {venv_dir} ...")
    result = subprocess.run(
        [sys.executable, "-m", "venv", venv_dir],
        cwd=REPO_ROOT,
    )
    if result.returncode != 0:
        fatal(
            f"Failed to create the virtualenv at {venv_dir}",
            hint=(
                "on Debian/Ubuntu make sure the venv/ensurepip support is "
                "installed (e.g. apt install python3.12-venv)."
            ),
        )


def run_step(cmd, description: str) -> None:
    log(f"{description} ...")
    result = subprocess.run(cmd, cwd=REPO_ROOT)
    if result.returncode != 0:
        fatal(f"{description} failed (exit code {result.returncode})")


def install_python_deps(venv_dir: str) -> None:
    python = venv_python(venv_dir)
    run_step(
        [python, "-m", "pip", "install", "--upgrade", "pip"],
        "Upgrading pip",
    )
    run_step(
        [python, "-m", "pip", "install", "-r", "requirements.txt"],
        "Installing Python dependencies (requirements.txt)",
    )
    run_step(
        [python, "-m", "pip", "install", "-e", "."],
        "Installing the ainara package in editable mode",
    )
    run_step(
        [python, "-m", "playwright", "install", "chromium"],
        "Downloading the Playwright Chromium browser (~170 MB)",
    )
    # Record the requirements digest so the startup requirements guard
    # (ainara/framework/requirements_guard.py) does not re-install on
    # first service start. Keep the file name in sync with DIGEST_FILE.
    digest = hashlib.sha256(
        open(os.path.join(REPO_ROOT, "requirements.txt"), "rb").read()
    ).hexdigest()
    with open(
        os.path.join(venv_dir, ".ainara-requirements.sha256"),
        "w",
        encoding="utf-8",
    ) as fh:
        fh.write(digest + "\n")


def _sha256_file(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


# Digest of package-lock.json recorded after a successful `npm ci`. Lives
# inside node_modules so `npm ci` (which wipes the directory) cleans it up
# with the tree it describes. Keep the name in sync with install_node_deps.
NODE_DEPS_DIGEST_FILE = os.path.join(
    REPO_ROOT, "node_modules", ".ainara-node-deps.sha256"
)


def install_node_deps(force: bool) -> None:
    npm_cmd = shutil.which("npm")
    if not shutil.which("node") or not npm_cmd:
        fatal(
            "Node.js and npm are required but were not found in PATH",
            hint="install Node.js (>= 18) from https://nodejs.org or via "
                 "your package manager, then re-run the bootstrap.",
        )
    lock_path = os.path.join(REPO_ROOT, "package-lock.json")
    marker = os.path.join(REPO_ROOT, "node_modules", "electron", "dist")
    populated = os.path.isdir(marker)

    stale_reason = None
    if populated and not force:
        if not os.path.isfile(NODE_DEPS_DIGEST_FILE):
            # Legacy node_modules from before this digest scheme: its
            # contents cannot be trusted against the current lockfile
            # (the missing-koffi stuck-PTT failure class).
            stale_reason = (
                "node_modules predates the lockfile digest scheme"
            )
        elif not os.path.isfile(lock_path):
            fatal("package-lock.json is missing from the repository")
        else:
            recorded = open(NODE_DEPS_DIGEST_FILE, encoding="utf-8").read().strip()
            if recorded != _sha256_file(lock_path):
                stale_reason = (
                    "package-lock.json changed since the last npm ci "
                    "(e.g. dependency updates were pulled)"
                )

    if populated and not force and stale_reason is None:
        log(
            "node_modules is in sync with package-lock.json — skipping "
            "npm ci (use --reinstall-npm to force a clean install)"
        )
        return
    if stale_reason:
        log(f"Stale Node dependencies detected: {stale_reason}")
    # npm must be invoked via its resolved full path: on Windows it is a
    # .CMD shim and CreateProcess (list-form, no shell) cannot resolve it
    # from bare 'npm'.
    run_step([npm_cmd, "ci"], "Installing Node dependencies (npm ci)")
    # Record the digest AFTER the install succeeds so a failed npm ci
    # leaves no marker and the next bootstrap run retries.
    with open(NODE_DEPS_DIGEST_FILE, "w", encoding="utf-8") as fh:
        fh.write(_sha256_file(lock_path) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bootstrap the Ainara source-run development environment."
    )
    parser.add_argument(
        "--venv-dir",
        default=None,
        help="Virtualenv location (default: .venv, or $AINARA_VENV_DIR).",
    )
    parser.add_argument(
        "--recreate",
        action="store_true",
        help="Delete and recreate the virtualenv from scratch.",
    )
    parser.add_argument(
        "--skip-pip", action="store_true", help="Skip Python dependency install."
    )
    parser.add_argument(
        "--skip-npm", action="store_true", help="Skip Node dependency install."
    )
    parser.add_argument(
        "--reinstall-npm",
        action="store_true",
        help="Force npm ci even if node_modules is already populated.",
    )
    parser.add_argument(
        "--skip-models",
        action="store_true",
        help="Skip the runtime model files download (Kokoro TTS, ~354 MB).",
    )
    parser.add_argument(
        "--with-nexus-licensing",
        action="store_true",
        help="Also install the prebuilt private nexuslicensing wheel "
             "(only needed for license-gated Nexus bundles; idempotent).",
    )
    args = parser.parse_args()

    check_python_version()

    venv_dir = resolve_venv_dir(args.venv_dir)
    ensure_venv(venv_dir, args.recreate)

    if args.skip_pip:
        log("Skipping Python dependencies (--skip-pip)")
    else:
        install_python_deps(venv_dir)

    if args.skip_npm:
        log("Skipping Node dependencies (--skip-npm)")
    else:
        install_node_deps(args.reinstall_npm)

    if args.skip_models:
        log("Skipping runtime model files download (--skip-models)")
    else:
        log(
            "Fetching runtime model files (Kokoro TTS, ~354 MB; "
            "use --skip-models to skip)"
        )
        run_step(
            [venv_python(venv_dir), os.path.join(REPO_ROOT, "scripts", "fetch_models.py")],
            "Downloading runtime model files",
        )

    if args.with_nexus_licensing:
        result = subprocess.run(
            [
                sys.executable,
                os.path.join(REPO_ROOT, "scripts", "install_nexus_licensing.py"),
                "--venv-dir",
                venv_dir,
            ],
            cwd=REPO_ROOT,
        )
        if result.returncode != 0:
            # Non-fatal: only license-gated Nexus bundles need this wheel.
            log(
                "WARNING: nexuslicensing wheel install failed — gated "
                "Nexus bundles won't work, everything else is unaffected."
            )
    else:
        log(
            "Skipping nexuslicensing wheel install (use "
            "--with-nexus-licensing; only needed for gated Nexus bundles)"
        )

    log("Source-run environment ready.")
    print(
        "\n"
        "  Start the application with:\n"
        "\n"
        "      npm start\n"
        "\n"
        "  (equivalent to `npm run start:source`; use `npm run start:bundle`\n"
        "  to boot against the packaged server executables instead).\n"
        "\n"
        "  The graphical setup Wizard will guide you through first-boot\n"
        "  configuration on launch.\n"
    )


if __name__ == "__main__":
    main()
