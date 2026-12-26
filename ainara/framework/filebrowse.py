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

"""Framework browse composer for the Polaris file browser surface.

Browsing is a UI activity, not a conversation activity: the payload
is composed mechanically here — framework-owned code — and consumed
two ways:

  - the static pybridge ``/framework/browse`` passthrough (UI clicks,
    and the ``/browser`` command's surface-open signal), and
  - the ``SystemFilescanner`` 'browse' action (conversational opens
    like "open my Documents", whose reserved ``_surface`` field makes
    the middleware emit the listing signal during the turn).

The split matters because skills are the ROUTING tier and can be
disabled at will in the wizard: framework machinery must never depend
on a user-configurable skill, or a wizard toggle would break a UI
surface. The composer therefore lives in a static module both
consumers share — a disabled filescanner only degrades the
conversational route; the file browser UI keeps working
(docs/architecture/polaris-windowing-model.md §file browser).
"""

import datetime
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List

# Directories never scanned, by name (applies at any depth). Shared
# scan convention: the filescanner skill's walk/list/search actions
# import this set too, so excluded-directory behavior cannot drift
# between the framework surface and the routed skill.
DEFAULT_EXCLUDED_DIRS = frozenset(
    [
        ".git", ".hg", ".svn", "__pycache__", ".mypy_cache",
        ".pytest_cache", ".ruff_cache", ".tox", ".idea", ".vscode",
        "node_modules", ".venv", "venv", "env", ".next", "dist",
        "build", "target", "coverage", "__macosx",
    ]
)

# Entries shown in one browse surface (file browser); the full count is
# always reported so narrowing is a mechanical fact, not a guess.
MAX_BROWSE_ENTRIES = 200
# Deep-match directory index shipped with the browse payload: capped
# recursive walk of SUBDIRECTORIES ONLY (files make it slow and noisy —
# the user picks a directory and the listing shows its files).
# Breadth-first, so directories reachable in a few clicks are collected
# before deep alphabetical subtrees can exhaust the budget. The count
# cap rides the node budget: the renderer scores the array directly
# (cheap prefilter) and only renders the top matches as rows.
MAX_BROWSE_SUBDIRS = 12000
# Node budget for the subdirectory walk (dirs visited, pruned tree), so
# even a huge home tree cannot stall a click.
MAX_BROWSE_WALK_NODES = 12000
# Depth cap for the subdirectory walk. Must cover real code layouts:
# e.g. lab/src/<repo>/<package>/<subpkg>/<dir> is already depth 6.
MAX_BROWSE_WALK_DEPTH = 7
# Hard wall-clock budget for the whole walk: mounts (network shares,
# encrypted containers) make per-stat costs unbounded, and a slow
# branch must never stall a click.
MAX_BROWSE_WALK_SECONDS = 2.0
# A directory whose enumeration took longer than this is treated as
# slow storage: its children are indexed (names are already known) but
# never enqueued — the cost would recurse otherwise.
MAX_BROWSE_SLOW_DIR_SECONDS = 0.1

# Remote/network filesystem types: walking into these mounts costs
# unbounded per-stat latency (and can hang entirely when the share is
# asleep), so their subtrees are excluded from the deep index by path.
# Local mounts (tmpfs, veracrypt's fuse, ...) walk fine and stay.
REMOTE_FS_TYPES = frozenset({
    "nfs", "nfs4", "smbfs", "cifs", "smb2", "sshfs", "fuse.sshfs",
    "fuse.gvfsd-fuse", "fuse.rclone", "davfs2", "davfs", "ceph",
    "cephfs", "glusterfs", "beegfs", "lustre", "9p", "afs", "ncpfs",
    "mfs", "ocfs2", "webdav",
})


def _read_remote_mounts() -> set:
    """Mountpoint paths of remote/network filesystems from /proc/mounts
    (Linux only; empty elsewhere).

    Prefix checks against this set skip network/FUSE mounts without a
    single stat — a slow or dead sshfs mount can otherwise stall (or
    hang) the walk with per-stat costs. Octal escapes (\040 = space)
    are decoded the way the kernel writes them.
    """
    mounts = set()
    try:
        with open("/proc/mounts", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 3 and parts[2] in REMOTE_FS_TYPES:
                    mp = (
                        parts[1]
                        .replace("\\040", " ")
                        .replace("\\011", "\t")
                        .replace("\\012", "\n")
                        .replace("\\134", "\\")
                    )
                    if mp.startswith("/"):
                        mounts.add(mp)
    except OSError:
        pass
    return mounts


def browse_directory(root: Path) -> Dict[str, Any]:
    """UI-ready listing of one directory for the file browser surface.

    The entry facts (names, sizes, dates, counts) are framework-computed
    so no model ever states them itself. The reserved '_surface' field
    is what the middleware reacts to on the conversational route; on the
    static pybridge passthrough it is simply inert payload.
    """
    try:
        children = sorted(
            root.iterdir(),
            key=lambda p: (p.is_file(), p.name.lower()),
        )
    except OSError as e:
        return {"success": False, "error": str(e)}

    entries: List[Dict[str, Any]] = []
    total = 0
    truncated = False
    for child in children:
        name = child.name
        if name.startswith(".") or (
            child.is_dir() and name in DEFAULT_EXCLUDED_DIRS
        ):
            continue
        total += 1
        if len(entries) >= MAX_BROWSE_ENTRIES:
            truncated = True
            continue
        is_dir = child.is_dir()
        entry: Dict[str, Any] = {
            "name": name,
            "path": str(child),
            "is_dir": is_dir,
        }
        try:
            st = child.stat()
            if not is_dir:
                entry["size"] = st.st_size
            entry["mtime"] = datetime.datetime.fromtimestamp(
                st.st_mtime, tz=datetime.timezone.utc
            ).isoformat(timespec="seconds")
        except OSError:
            if not is_dir:
                entry["size"] = 0
        if is_dir:
            try:
                entry["n_children"] = sum(
                    1 for c in child.iterdir()
                    if not c.name.startswith(".")
                )
            except OSError:
                entry["n_children"] = 0
        entries.append(entry)

    parent = root.parent

    # Deep-match index (relative POSIX dir paths, at least one level
    # below the listing: immediate children are already entries).
    # Same pruning conventions as the scan actions; BOUNDED BFS so
    # shallow directories — the ones reachable in few clicks — are
    # indexed before deep subtrees can exhaust the budget.
    #
    # Cost-awareness: mount points are skipped entirely (network
    # shares, encrypted containers — per-stat costs are unbounded),
    # directories whose enumeration is slow are indexed but not
    # descended into, and a wall-clock budget backstops everything.
    subdirs: List[str] = []
    subdirs_truncated = False
    visited = 0
    walk_started = time.monotonic()
    mount_points = _read_remote_mounts()

    def _under_mount(path: str) -> bool:
        return any(
            path == mp or path.startswith(mp + "/")
            for mp in mount_points
        )

    queue: deque = deque([(root, "")])
    while queue:
        current, rel = queue.popleft()
        visited += 1
        if visited > MAX_BROWSE_WALK_NODES:
            subdirs_truncated = True
            break
        if (
            current != root
            and time.monotonic() - walk_started
            > MAX_BROWSE_WALK_SECONDS
        ):
            subdirs_truncated = True
            break
        if current != root and _under_mount(str(current)):
            continue
        try:
            t_iter = time.monotonic()
            children = sorted(current.iterdir())
            slow = (
                current != root
                and time.monotonic() - t_iter
                > MAX_BROWSE_SLOW_DIR_SECONDS
            )
        except OSError:
            continue
        for child in children:
            name = child.name
            if name.startswith(".") or name in DEFAULT_EXCLUDED_DIRS:
                continue
            child_rel = f"{rel}/{name}" if rel else name
            child_path = str(child)
            if _under_mount(child_path):
                continue
            try:
                # Symlinks are never followed by the walk: a link
                # into a mount drags the traversal back into slow
                # storage (bypassing the mount-prefix guard, which
                # sees the link's literal path), a link to an
                # ancestor re-indexes entire subtrees under a
                # second path, and cycles burn the budget. The
                # listing still shows symlinked dirs — entering one
                # is an explicit user action with its own guards.
                if child.is_symlink() or not child.is_dir():
                    continue
            except OSError:
                continue
            if "/" in child_rel:
                subdirs.append(child_rel)
                if len(subdirs) >= MAX_BROWSE_SUBDIRS:
                    subdirs_truncated = True
                    queue.clear()
                    break
            if (
                not slow
                and child_rel.count("/") + 1 < MAX_BROWSE_WALK_DEPTH
            ):
                queue.append((child, child_rel))

    result = {
        "success": True,
        "cwd": str(root),
        "parent": str(parent) if parent != root else None,
        # Home anchor for the browser surface's quick hop: the
        # renderer never recomputes it (facts are framework-owned);
        # it only compares cwd against it and shows the hop button.
        "home": str(Path.home()),
        "entries": entries,
        "count": len(entries),
        "total_entries": total,
        "truncated": truncated,
        "subdirs": subdirs,
        "subdirs_truncated": subdirs_truncated,
        # Reserved fields: '_surface' tells the middleware to emit the
        # file_listing signal on the conversational route; 'instance_key'
        # makes re-invocations update the same surface instead of
        # stacking a new one.
        "_surface": "file_listing",
        "instance_key": "filebrowser",
    }
    notes = []
    if truncated:
        notes.append(
            "Listing capped at" f" {MAX_BROWSE_ENTRIES} entries"
            " (directories first, then by name); the full directory"
            " holds more items."
        )
    if subdirs_truncated:
        notes.append(
            "The subdirectory index is capped; very deep or very wide"
            " trees may not all be reachable by fuzzy filter — descend"
            " level by level instead."
        )
    if notes:
        result["notes"] = notes
    return result
