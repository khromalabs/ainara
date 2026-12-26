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

from pathlib import Path
from typing import Annotated, Any, Dict, Literal, Optional, Union

from ainara.framework.config import config
from ainara.framework.skill import Skill


class SystemFilewrite(Skill):
    """Create or replace one specific text file with the exact content provided.

    Content is written verbatim as UTF-8 text: no normalization, no trailing
    newline added, no binary support. Mode 'append' adds content after the
    existing content and never alters the bytes already in the file; mode
    'write' replaces the file's whole content and REFUSES an existing file
    unless ``overwrite`` is set to true — the refuse-if-exists guard is the
    only protection against clobbering, so it is not optional judgment.

    Hard limit: a single call refuses content above skills.filewrite.max_bytes
    (default 256000) and fails closed, mirroring the framework's cap
    convention. There is no diff preview, no trash bin, no undo.

    Deliberately NOT implemented: deleting, moving or renaming files;
    editing a slice of a file (a read-modify-write is composed by the agent
    from the file-read skill and this one); binary content; and any path
    allow/deny enforcement — whether writes to sensitive locations are
    prompted or restricted is a user-level framework policy (issue #18),
    not skill logic. This is a single-file skill: it neither searches
    directory trees (use the file scanner skill) nor locates files by name
    (use the file finder skill) nor reads content back (use the file read
    skill). Ships disabled by default (``enabled_by_default = False``):
    while disabled it is invisible to routing until the user rescues it
    via ``skills.enabled``.
    """

    # Ships disabled: writing arbitrary files on disk is not something
    # every user expects on first run. Enablement is framework-level
    # (skills.disabled / skills.enabled); while disabled this skill is
    # invisible to routing, with no refusal path of its own.
    enabled_by_default = False
    advice = (
        "Writes text files on disk with the exact content provided: 'write'"
        " replaces a file's whole content — it refuses existing files unless"
        " overwrite is set — and 'append' adds to the end. There is no diff"
        " preview, no trash bin and no undo: the refuse-if-exists guard is the"
        " only protection, and a call can create up to 256 KB of content at"
        " any path your user account can write."
    )

    matcher_info = (
        "Create or replace one specific text file given its exact path, or"
        " append content to it. Examples include: 'save this note to a"
        " file', 'write the report to report.md', 'create a file at"
        " ~/notes/todo.txt with this content', 'append this line to the"
        " log'. It refuses to replace an existing file unless overwrite is"
        " explicitly set. Keywords: write, create, save, file, append,"
        " overwrite, path, text, content, local, system. It does not read"
        " files, search directories, or delete or move files."
    )

    # Single-call content cap, mirroring the framework's cap convention
    # (fileread: skills.fileread.max_lines/max_bytes). The refuse is fail
    # closed: oversized content is rejected, never silently truncated —
    # a silently clipped write would corrupt the file while reporting
    # success. Configurable via skills.filewrite.max_bytes.
    WRITE_MAX_BYTES = 256_000

    def __init__(self):
        super().__init__()
        self.max_bytes = int(
            config.get("skills.filewrite.max_bytes", self.WRITE_MAX_BYTES)
        )

    async def run(
        self,
        path: Annotated[
            Union[str, Path], "Exact path of the file to write"
        ],
        content: Annotated[
            str,
            "Full text content to write, verbatim as UTF-8 (no trailing"
            " newline is added)",
        ],
        mode: Annotated[
            Literal["write", "append"],
            "'write' replaces the file's whole content (refuses an existing"
            " file unless overwrite is true); 'append' adds content after"
            " the existing content without modifying it",
        ] = "write",
        overwrite: Annotated[
            Optional[bool],
            "Only for mode 'write': set true to replace an existing file's"
            " content; otherwise writing to an existing path is refused",
        ] = False,
        create_parents: Annotated[
            Optional[bool],
            "Create missing parent directories instead of refusing",
        ] = False,
    ) -> Dict[str, Any]:
        """Write text content to one specific file, with a refuse-if-exists guard"""
        return await self._write_file(
            Path(path),
            content,
            mode=mode,
            overwrite=bool(overwrite),
            create_parents=bool(create_parents),
        )

    async def _write_file(
        self, path: Path, content: str, **kwargs
    ) -> Dict[str, Any]:
        """Write text content to one specific file, with a refuse-if-exists guard"""
        try:
            mode = kwargs.get("mode", "write")
            if mode not in ("write", "append"):
                return {
                    "success": False,
                    "error": (
                        f"Unknown mode '{mode}': valid modes are 'write'"
                        " (replace content) and 'append'"
                    ),
                }

            if path.is_dir():
                return {
                    "success": False,
                    "error": (
                        "Path is a directory, not a file: pick a specific"
                        " file path inside it"
                    ),
                }

            if not isinstance(content, str):
                content = str(content)

            payload = content.encode("utf-8")
            if len(payload) > self.max_bytes:
                return {
                    "success": False,
                    "error": (
                        f"Content is {len(payload)} bytes, above the"
                        f" {self.max_bytes}-byte cap for a single write"
                        " (skills.filewrite.max_bytes): split it into"
                        " several appends"
                    ),
                }

            existed_before = path.exists()
            if existed_before and mode == "write" and not kwargs.get(
                "overwrite"
            ):
                return {
                    "success": False,
                    "error": (
                        f"File already exists: {path}. Mode 'write' refuses"
                        " to replace an existing file unless overwrite is"
                        " set to true; use mode 'append' to add content"
                        " without replacing it"
                    ),
                }

            parent = path.parent
            if not parent.is_dir():
                if not kwargs.get("create_parents"):
                    return {
                        "success": False,
                        "error": (
                            f"Parent directory does not exist: {parent}."
                            " Retry with create_parents set to true to"
                            " create it"
                        ),
                    }
                parent.mkdir(parents=True, exist_ok=True)

            if mode == "append":
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(content)
            else:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(content)

            result = {
                "success": True,
                "path": str(path),
                "mode": mode,
                "bytes_written": len(payload),
                "existed_before": existed_before,
            }
            if mode == "append" and existed_before:
                result["previous_bytes"] = path.stat().st_size - len(payload)
            return result
        except Exception as e:
            return {"success": False, "error": str(e)}
