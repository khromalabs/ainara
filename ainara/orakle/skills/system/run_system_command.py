"""Execute an operating system command and return its stdout, stderr, and exit code"""

import logging
from typing import Annotated, Any, Dict, Optional
import shlex
import subprocess

from ainara.framework.skill import Skill


class SystemRunSystemCommand(Skill):
    """Execute an operating system command and return its stdout, stderr, and exit code

    Runs the command as a child process with Ainara's own user permissions:
    whatever that user can do from a terminal (read or modify files, install
    software, reach the network) this skill can do too. There is no sandbox
    and no per-command confirmation — command execution is authorized at the
    framework level, not here (issue #18). Consequently the skill ships
    disabled by default and is invisible to routing until the user rescues it
    via ``skills.enabled``.
    """

    # Ships disabled: executing arbitrary OS commands is not something every
    # user expects on first run. Enablement is framework-level
    # (skills.disabled / skills.enabled); while disabled this skill is
    # invisible to routing, with no refusal path of its own.
    enabled_by_default = False
    advice = (
        "Runs any operating-system command you ask for with Ainara's own user"
        " permissions and returns its output. Commands execute directly — no"
        " sandbox and no per-command confirmation — so this can read or modify"
        " files, install or remove software, and access the network, exactly"
        " like a terminal."
    )

    matcher_info = (
        'Use this skill when the user asks to run, execute, or invoke a system, shell, terminal, or OS command, or mentions keywords like bash, shell, cmd, powershell, terminal, stdout, stderr, or exit code'
    )

    def __init__(self):
        super().__init__()
        self.logger = logging.getLogger(__name__)

    async def run(
        self,
        command: Annotated[str, 'The operating system command to execute'],
        timeout: Annotated[Optional[int], 'Maximum number of seconds to wait for the command to complete'] = 30,
    ) -> Dict[str, Any]:
        """Executes the run system command skill

        Args:
            command: The operating system command to execute
            timeout: Maximum number of seconds to wait for the command to complete

        Returns:
            Dict with success (bool) and result or error keys
        """
        try:
            cmd = command.strip() if isinstance(command, str) else str(command).strip()
            if not cmd:
                return {"success": False, "error": "No command provided. Please specify the OS command to run."}

            timeout_val = timeout if isinstance(timeout, (int, float)) and timeout and timeout > 0 else None

            def _clip(text, limit=16000):
                text = (text or "").rstrip()
                if len(text) <= limit:
                    return text or "(empty)"
                return text[:limit] + "\n... (output truncated)"

            # Prefer a safely split argv with shell=False; fall back to the shell only when
            # the command relies on shell features (pipes, redirection, globs, variables...).
            needs_shell = any(ch in cmd for ch in "|;&<>()`$\n")
            argv = None
            if not needs_shell:
                try:
                    argv = shlex.split(cmd)
                except ValueError:
                    needs_shell = True  # unbalanced quotes — let the shell parse it instead
                else:
                    if not argv:
                        return {"success": False, "error": "Could not parse the command into arguments."}

            try:
                if needs_shell:
                    completed = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout_val)
                else:
                    completed = subprocess.run(argv, shell=False, capture_output=True, text=True, timeout=timeout_val)
            except subprocess.TimeoutExpired as exc:
                partial_out = exc.stdout or ""
                partial_err = exc.stderr or ""
                if isinstance(partial_out, bytes):
                    partial_out = partial_out.decode(errors="replace")
                if isinstance(partial_err, bytes):
                    partial_err = partial_err.decode(errors="replace")
                return {
                    "success": False,
                    "error": (
                        f"Command timed out after {timeout_val} second(s) and was terminated. Exit code: -1\n"
                        f"--- Partial stdout ---\n{_clip(partial_out)}\n"
                        f"--- Partial stderr ---\n{_clip(partial_err)}"
                    ),
                }
            except FileNotFoundError:
                return {"success": False, "error": f"Command not found: {cmd.split()[0]}"}
            except PermissionError:
                return {"success": False, "error": f"Permission denied while trying to execute: {cmd}"}
            except OSError as exc:
                return {"success": False, "error": f"OS error while executing '{cmd}': {exc}"}

            stdout = completed.stdout or ""
            stderr = completed.stderr or ""
            exit_code = completed.returncode

            parts = [f"Exit code: {exit_code}", f"--- stdout ---\n{_clip(stdout)}"]
            if stderr.strip():
                parts.append(f"--- stderr ---\n{_clip(stderr)}")
            if exit_code != 0:
                parts.append("The command finished with a non-zero exit status (see stderr above for details).")

            return {"success": True, "result": "\n".join(parts)}
        except Exception as e:
            self.logger.error(f"{self.name} failed: {e}")
            return {"success": False, "error": str(e)}
