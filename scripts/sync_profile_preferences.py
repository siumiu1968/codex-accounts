#!/usr/bin/env python3
"""Synchronize profile instructions and shared memories using the launcher hub."""
import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path

ROOT = Path.home()
SUPPORT = Path(os.environ.get("APP_DATA_ROOT", ROOT / "Library/Application Support/Codex Accounts"))
STATE = SUPPORT / "Profile Preferences Sync"
HUB = Path(os.environ.get("SHARED_MEMORY_DIR", ROOT / ".codex-shared-memory"))
SYNC_LOCK = Path(os.environ.get("SYNC_LOCK_DIR", SUPPORT / ".sync.lock"))


def regular(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def write(path, data, stamp=None):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".sync-", delete=False) as out:
        temp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            if stamp is not None:
                os.utime(temp, ns=(stamp, stamp))
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def backup(data):
    key = hashlib.sha256(data).hexdigest()
    target = STATE / "versions" / key
    if not target.exists():
        write(target, data)


def inventory(base):
    found = {}
    if not base.is_dir() or base.is_symlink():
        return found
    for current, directories, files in os.walk(base, followlinks=False):
        parent = Path(current)
        directories[:] = [name for name in directories if not name.startswith(".")
                          and not (parent / name).is_symlink()]
        for name in files:
            if name.startswith("."):
                continue
            path = parent / name
            if info := regular(path):
                found[path.relative_to(base)] = (path, info)
    return found


def safe_path(root, relative):
    path = root
    for part in relative.parts:
        path = path / part
        if path.is_symlink():
            raise RuntimeError("Unexpected symlink")
    return path


def signature(info):
    return (info.st_ino, info.st_mtime_ns, info.st_size) if info else None


def replicate(destinations, versions):
    winner, winner_info = max(versions, key=lambda entry: (entry[1].st_mtime_ns, str(entry[0])))
    data = winner.read_bytes()
    if signature(regular(winner)) != signature(winner_info):
        return 0
    copies = 0
    for path in destinations:
        if path == winner or path.is_symlink() or SYNC_LOCK.exists():
            continue
        info = regular(path)
        if info and info.st_mtime_ns > winner_info.st_mtime_ns:
            continue
        previous = path.read_bytes() if info else None
        if signature(regular(path)) != signature(info):
            continue
        if previous == data and info.st_mtime_ns == winner_info.st_mtime_ns:
            continue
        if previous is not None and previous != data:
            backup(previous)
        if signature(regular(path)) != signature(info):
            continue
        write(path, data, winner_info.st_mtime_ns)
        copies += 1
    return copies


def sync(homes, shared):
    if HUB.is_symlink() or SYNC_LOCK.exists():
        return
    homes = [home for home in homes if shared(home)]
    instructions = [root / "AGENTS.md" for root in [HUB, *homes]]
    directive_versions = [(p, info) for p in instructions if (info := regular(p))]
    updated_instructions = replicate(instructions, directive_versions) if directive_versions else 0
    memory_roots = [root / "memories" for root in [HUB, *(p for p in homes if shared(p))]
                    if not (root / "memories").is_symlink()]
    files = {}
    for root in memory_roots:
        for key, value in inventory(root).items():
            files.setdefault(key, []).append(value)
    updated_memories = 0
    for relative, versions in files.items():
        if SYNC_LOCK.exists():
            break
        destinations = []
        for root in memory_roots:
            if root.parent == HUB or shared(root.parent):
                try:
                    destinations.append(safe_path(root, relative))
                except RuntimeError:
                    continue
        # Skip the common case without reading all memory files again.
        stamps = {info.st_mtime_ns for _, info in versions}
        if len(versions) == len(destinations) and len(stamps) == 1 and len({i.st_size for _, i in versions}) == 1:
            continue
        updated_memories += replicate(destinations, versions)
    return {"profiles": len(homes), "sharedMemoryProfiles": len(memory_roots) - 1,
            "memoryFiles": len(files), "agentsWrites": updated_instructions,
            "memoryWrites": updated_memories, "deferred": SYNC_LOCK.exists()}
