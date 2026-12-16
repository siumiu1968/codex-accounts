#!/usr/bin/env python3
"""Synchronize native sidebar edits among opted-in Codex Accounts homes.

Keep only placement metadata and hashes. Mutate conversations exclusively via
the bundled app-server. Historical deletion flags are a baseline, never jobs.
"""
import fcntl
import hashlib
import json
import os
import re
import selectors
import sqlite3
import subprocess
import tempfile
import time
import sys

import sync_profile_preferences as preferences
from contextlib import closing
from pathlib import Path

ROOT = Path.home()
SUPPORT = Path(os.environ.get("APP_DATA_ROOT", ROOT / "Library/Application Support/Codex Accounts"))
SESSIONS = Path(os.environ.get("SHARED_SESSIONS_DIR", ROOT / ".codex-shared-history/sessions"))
ANCHOR = Path(os.environ.get("CODEX_HISTORY_ANCHOR_HOME", ROOT / ".codex"))
MARKER = os.environ.get("CODEX_HISTORY_MODE_MARKER_NAME", ".codex-accounts-history-mode")
CLI = os.environ.get("CODEX_SIDEBAR_CLI")
DEADLINE = None
STATE = SUPPORT / "Shared Sidebar"
PINNED = "Pinned"
SYNC_LOCK = Path(os.environ.get("SYNC_LOCK_DIR", SUPPORT / ".sync.lock"))


class Client:
    def __init__(self, home):
        if DEADLINE and time.monotonic() >= DEADLINE:
            raise TimeoutError("Prelaunch budget")
        self.seq = 0
        self.proc = subprocess.Popen(
            [CLI, "app-server", *(["--stdio"] if CLI.endswith("/CodexCLI.app/Contents/MacOS/codex")
                                  else ["--listen", "stdio://"])], cwd=ROOT,
            env={**os.environ, "CODEX_HOME": str(home), "CODEX_SQLITE_HOME": str(home)},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.proc.stdout, selectors.EVENT_READ)
        self.buffer = b""
        try:
            self.call("initialize", {
                "clientInfo": {"name": "shared_sidebar", "version": "1.0"},
                "capabilities": {"experimentalApi": True},
            })
            self.send({"method": "initialized"})
        except Exception:
            self.close()
            raise

    def close(self):
        self.selector.close()
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=1 if DEADLINE else 5)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        self.proc.stdout.close()

    def send(self, msg):
        self.proc.stdin.write(json.dumps(msg).encode() + b"\n")

    def call(self, method, params):
        if DEADLINE and time.monotonic() >= DEADLINE:
            raise TimeoutError("Prelaunch budget")
        self.seq += 1
        self.send({"method": method, "id": self.seq, "params": params})
        end = time.monotonic() + (180 if method == "thread/resume" else 60)
        if DEADLINE:
            end = min(end, DEADLINE)
        while time.monotonic() < end:
            if b"\n" not in self.buffer:
                if not self.selector.select(max(0, end - time.monotonic())):
                    break
                data = os.read(self.proc.stdout.fileno(), 65536)
                if not data:
                    raise RuntimeError(method + " disconnected")
                self.buffer += data
                continue
            line, self.buffer = self.buffer.split(b"\n", 1)
            reply = json.loads(line)
            if "method" in reply or reply.get("id") != self.seq:
                continue
            if "error" in reply:
                raise RuntimeError(method + " failed")
            return reply["result"]
        raise TimeoutError(method)

    def sections(self):
        sections = {}
        cursor = None
        while True:
            page = self.call("threadSection/list", {"limit": 100, "cursor": cursor})
            for section in page["data"]:
                name = section["name"]
                if name in sections:
                    raise ValueError("Ambiguous section name")
                sections[name] = section["id"]
            cursor = page.get("nextCursor")
            if not cursor:
                return sections


def shared(home):
    # Launcher supplied the shared homes. Recheck mode and the actual store
    # before applying changes in case of a concurrent privacy transition.
    if home.is_symlink() or not (home / "sessions").is_dir() or not SESSIONS.is_dir():
        return False
    if not (home / "sessions").samefile(SESSIONS):
        return False
    marker = home / MARKER
    if marker.is_symlink():
        return False
    if marker.is_file():
        return marker.read_text().strip() == "shared"
    if home == ANCHOR:
        return True
    return all((home / name).is_symlink() and (home / name).resolve() == (SESSIONS.parent / name).resolve()
               for name in ("session_index.jsonl", "shell_snapshots"))


def confirmed(home):
    db = home / "state_5.sqlite"
    return shared(home) and db.is_file() and not db.is_symlink()


def readonly(path):
    if path.is_symlink():
        raise RuntimeError("Unexpected database link")
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3))


def rows(home):
    with readonly(home / "state_5.sqlite") as db:
        db.row_factory = sqlite3.Row
        return {r["id"]: r for r in db.execute("""
            SELECT t.id, t.archived, t.rollout_path, t.name, s.name AS label,
                   t.section_position AS pos, t.section_entered_at_ms AS entered
            FROM threads t LEFT JOIN thread_sections s ON s.id=t.thread_section_id
            WHERE t.source IN ('cli','vscode') AND t.agent_role IS NULL
              AND t.attached_thread_parent_id IS NULL
            ORDER BY s.rowid, t.section_position, t.id
        """)}


def deleted(home):
    path = home / ".codex-global-state.sqlite"
    if not path.exists():
        return set()
    with readonly(path) as db:
        return {key.rsplit(":", 1)[1] for (key,) in db.execute("""
            SELECT key FROM settings
            WHERE (scope = 'electron' OR scope LIKE 'electron-owner-atoms:%')
              AND key LIKE 'codex-writing-block-deleted-thread-v1:%' AND value='true'
        """)}


def location(home, row, *, archive=False):
    file = Path(row["rollout_path"] or "")
    if not file.is_absolute() or not re.search(
        re.escape(row["id"]) + r"(?:_[0-9a-f-]{36})?\.jsonl(?:\.zst)?$", file.name
    ):
        return None
    file = Path(str(file).removesuffix(".zst"))
    if archive and row["archived"] and file.resolve().parent == (home / "archived_sessions").resolve():
        return file
    if not file.resolve().is_relative_to((home / "sessions").resolve()):
        return None
    return file


def rollout(home, row):
    file = location(home, row)
    if file:
        for candidate in (file, Path(str(file) + ".zst")):
            if candidate.is_file() and candidate.resolve().is_relative_to((home / "sessions").resolve()):
                return candidate
    return None


def ensure_available(client, tid, file):
    # Load a missing session through the app-server, without starting a turn.
    params = {"threadId": tid, "excludeTurns": True}
    # Let Codex resolve compressed histories against the local thread ID.
    if file.suffix != ".zst":
        params["path"] = str(file)
    reply = client.call("thread/resume", params)
    if reply["thread"]["id"] != tid:
        raise RuntimeError("Unexpected session")
    try:
        if not client.call("thread/turns/list", {"threadId": tid, "limit": 1, "itemsView": "notLoaded"})["data"]:
            raise RuntimeError("No saved turns yet")
    finally:
        client.call("thread/unsubscribe", {"threadId": tid})


def flatten(groups):
    return {tid: (label, digest) for label, group in groups.items() for tid, digest in group}


def save(path, state):
    with tempfile.NamedTemporaryFile("w", dir=STATE, delete=False) as f:
        json.dump(state, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def digest(text):
    return hashlib.sha256(str(text or "").encode()).hexdigest()


def capture(home):
    db = home / "state_5.sqlite"
    inode = db.stat().st_ino
    stamp = max(f.stat().st_mtime_ns for f in (db, Path(str(db) + "-wal")) if f.exists())
    data = rows(home)
    marks = deleted(home)
    if db.stat().st_ino != inode or not confirmed(home):
        raise RuntimeError("Profile temporarily unavailable")
    live, files = {}, {}
    for tid, row in data.items():
        if row["archived"] or tid in marks:
            continue
        path = rollout(home, row)
        if path:
            files[tid] = path
            live[tid] = [row["label"], row["pos"], digest(row["name"]),
                         digest(path.name.removesuffix(".zst"))]
    return {"home": home, "rows": data, "files": files, "time": stamp // 1000000,
            "view": {"inode": inode, "live": live, "marks": sorted(marks)}}


def no_file(tid, homes):
    # A live or archived rollout must never be removed by propagation.
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", tid):
        return False
    roots = {SESSIONS.resolve(strict=True)}
    for home in homes:
        archive = home / "archived_sessions"
        if archive.is_dir():
            roots.add(archive.resolve(strict=True))
    def fail(error):
        raise error
    for root in roots:
        for _, _, names in os.walk(root, onerror=fail):
            if any(tid in n and n.endswith((".jsonl", ".jsonl.zst")) for n in names):
                return False
    return True


def absent(home, tid):
    # A thread reclassified as a child/project may vanish from the sidebar query.
    with readonly(home / "state_5.sqlite") as db:
        return db.execute("SELECT 1 FROM threads WHERE id=?", (tid,)).fetchone() is None


def authorized(state, tid, key, view):
    return (tid in view["marks"] or
            state.get("nativeDeletes", {}).get(tid) == [key, view["inode"]])


def merge(state, scans):
    groups = state["groups"]
    old = state["profiles"]
    pending = state["pending"]
    removed = state["deleted"]
    native = state.setdefault("nativeDeletes", {})
    renamed = state.setdefault("titles", {})
    clear = set(state["unfiled"])
    prior = flatten(groups)
    placements, titles = {}, {}
    for key, scan in scans.items():
        view = scan["view"]
        last = old.get(key)
        if not last or last["inode"] != view["inode"]:
            state["recent"].pop(key, None)
            # Merge unique pins/sections from joining homes. An old placement
            # must never override a subsequent move, unpin or confirmed deletion.
            for tid, (label, _, title, _) in view["live"].items():
                if label and tid not in prior and tid not in clear and tid not in removed:
                    groups.setdefault(label, []).append([tid, title])
                    prior[tid] = (label, title)
            continue
        live, baseline = view["live"], last["live"]
        # The UI flag and the shared file may disappear in different ticks.
        # A missing file alone never authorizes removal, even after timeout.
        recent = state["recent"].setdefault(key, {})
        now = int(time.time())
        for tid in baseline.keys() - live.keys():
            recent[tid] = [baseline[tid][3], now]
        for tid in list(recent):
            if tid in live or now - recent[tid][1] > 86400:
                del recent[tid]
        markers = set(view["marks"]) - set(state["seen"].get(key, last["marks"]))
        # Native thread/delete can remove both the record and its shared
        # rollout without an Electron flag. Require another previously synced
        # profile with the same file identity, then confirm on a later pass.
        for tid, (origin, disappeared) in recent.items():
            if (tid in removed or tid in pending or tid in view["marks"] or tid in scan["rows"]
                    or any(tid in peer["files"] for peer in scans.values())
                    or not any(k != key and tid in peer["rows"] and not peer["rows"][tid]["archived"]
                               and k in old and old[k]["inode"] == peer["view"]["inode"]
                               and old[k]["live"].get(tid, [None]*4)[3] == origin
                               for k, peer in scans.items())):
                continue
            if absent(scan["home"], tid):
                pending[tid] = [key, origin, view["inode"], now]
                native[tid] = [key, view["inode"]]
        for tid in markers:
            if tid in removed:
                continue
            origins = {old[k]["live"][tid][3] for k in scans if k in old and tid in old[k]["live"]}
            if tid in recent:
                origins.add(recent[tid][0])
            if len(origins) == 1:
                native.pop(tid, None)
                pending[tid] = [key, origins.pop(), view["inode"], now]
        for tid, (label, pos, title, _) in live.items():
            if tid in removed:
                continue
            prev = baseline.get(tid)
            if (prev and prev[:2] != [label, pos]) or (not prev and label and tid not in prior):
                when = scan["rows"][tid]["entered"] if label and (not prev or label != prev[0]) else None
                event = (when or scan["time"], key, label)
                if tid not in placements or event[:2] > placements[tid][:2]:
                    placements[tid] = event
            if prev and title != prev[2] and scan["rows"][tid]["name"]:
                event = (scan["time"], key, title)
                if tid not in titles or event[:2] > titles[tid][:2]:
                    titles[tid] = event
    for tid, (key, origin, inode, seen) in list(pending.items()):
        source = scans.get(key)
        if not source:
            continue
        view = source["view"]
        archived = any(tid in s["rows"] and s["rows"][tid]["archived"] for s in scans.values())
        has_file = any(tid in s["files"] for s in scans.values())
        if (view["inode"] != inode or not authorized(state, tid, key, view) or archived
                or time.time() - seen > 86400
                or (tid in native and (has_file or tid in source["rows"]))):
            del pending[tid]
            native.pop(tid, None)
        elif (not has_file and (tid not in native or time.time() - seen >= 2)
              and absent(source["home"], tid) and no_file(tid, (s["home"] for s in scans.values()))):
            removed[tid] = [key, origin]
            del pending[tid]
    # A source may be offline during a retry. Keep the accepted changes until
    # every eligible destination has been checked, including future reopenings.
    for label, group in list(groups.items()):
        groups[label] = [pair for pair in group if pair[0] not in placements and pair[0] not in removed]
    for tid, (when, key, label) in sorted(placements.items(), key=lambda entry: entry[1][:2]):
        if tid in removed:
            continue
        if not label:
            clear.add(tid)
            continue
        clear.discard(tid)
        live = scans[key]["view"]["live"]
        sequence = [k for k, v in live.items() if v[0] == label]
        group = groups.setdefault(label, [])
        order = [pair[0] for pair in group]
        # Anchor each changed thread to its own neighbours; independent edits
        # in different profiles in the same period are combined, not overwritten.
        after = sequence[sequence.index(tid) + 1:]
        index = next((order.index(k) for k in after if k in order), len(order))
        group.insert(index, [tid, prior.get(tid, (None, live[tid][2]))[1]])
    renamed.update({tid: event[2] for tid, event in titles.items()})
    for tid in removed:
        renamed.pop(tid, None)
    for group in groups.values():
        for pair in group:
            if pair[0] in titles:
                pair[1] = titles[pair[0]][2]
    state["groups"] = {label: group for label, group in groups.items() if group}
    state["unfiled"] = sorted(clear - removed.keys())
    for key, scan in scans.items():
        state["seen"][key] = sorted(set(state["seen"].get(key, [])) | set(scan["view"]["marks"]))
        state["profiles"][key] = scan["view"]


def plan(key, scan, state, scans):
    data, live = scan["rows"], scan["view"]["live"]
    blocked = blocked_ids(scans, state)
    clear = [k for k in state["unfiled"] if k in live and live[k][0]]
    delete = []
    waiting = set()
    for tid, (owner, origin) in state["deleted"].items():
        if tid not in data:
            continue
        file = location(scan["home"], data[tid], archive=True)
        if (key == owner or data[tid]["archived"] or not file or digest(file.name) != origin or tid in scan["files"]
                or owner not in scans or not authorized(state, tid, owner, scans[owner]["view"])
                or tid in scans[owner]["rows"]):
            waiting.add(tid)
        else:
            delete.append(tid)
    todo, names, load = {}, {}, {}
    for label, group in state["groups"].items():
        ids = []
        for tid, title in group:
            if tid in blocked or (tid in data and data[tid]["archived"]):
                continue
            if tid in data and tid not in live:
                waiting.add(tid)
                continue
            if tid not in live or live[tid][2] != title:
                source = next((s for s in scans.values() if tid in s["files"]
                               and s["view"]["live"][tid][2] == title), None)
                if not source:
                    waiting.add(tid)
                    if tid not in live:
                        continue
                else:
                    if tid not in live:
                        load[tid] = source["files"][tid]
                    name = source["rows"][tid]["name"]
                    if name:
                        names[tid] = name
            ids.append(tid)
        if [t for t, v in live.items() if v[0] == label and t in ids] != ids:
            todo[label] = ids
    for tid, title in state.get("titles", {}).items():
        if tid in blocked or tid not in live or live[tid][2] == title:
            continue
        for src in scans.values():
            prev = src["view"]["live"].get(tid)
            if prev and prev[2:] == [title, live[tid][3]] and src["rows"][tid]["name"]:
                names[tid] = src["rows"][tid]["name"]
                break
    return clear, delete, todo, names, load, waiting


def apply(key, scan, state, scans, actions):
    clear, delete, todo, names, load, waiting = actions
    home = scan["home"]
    if not (clear or delete or todo or names or load):
        return 0, waiting
    if SYNC_LOCK.exists() or not confirmed(home):
        raise RuntimeError("Sharing changed")
    count = 0
    with closing(Client(home)) as client:
        # Changes made since this pass began get merged in the next pass.
        if capture(home)["view"] != scan["view"] or SYNC_LOCK.exists():
            raise RuntimeError("Concurrent change")
        for tid in delete:
            owner, origin = state["deleted"][tid]
            source = scans[owner]["home"]
            if (not confirmed(source) or not absent(source, tid)
                    or not authorized(state, tid, owner, {"inode": (source / "state_5.sqlite").stat().st_ino,
                                                          "marks": deleted(source)})
                    or not no_file(tid, (s["home"] for s in scans.values())) or not shared(home) or SYNC_LOCK.exists()):
                waiting.add(tid)
                continue
            target = rows(home).get(tid)
            if not target:
                continue
            path = location(home, target, archive=True)
            if (target["archived"] or not path or digest(path.name) != origin or path.exists()
                    or Path(str(path) + ".zst").exists()):
                waiting.add(tid)
                continue
            client.call("thread/delete", {"threadId": tid})
            count += 1
        for tid in clear:
            client.call("thread/section/move", {"threadId": tid, "sectionId": None})
            count += 1
        for tid, file in load.items():
            try:
                if not file.exists() or tid in scan["active"] or SYNC_LOCK.exists() or not confirmed(home):
                    raise RuntimeError("Waiting for shared session")
                ensure_available(client, tid, file)
            except RuntimeError:
                waiting.add(tid)
                names.pop(tid, None)
        for tid, name in names.items():
            client.call("thread/name/set", {"threadId": tid, "name": name})
            count += 1
        sections = client.sections() if todo else {}
        records = rows(home) if load else scan["rows"]
        for label, ids in todo.items():
            ids = [t for t in ids if not (t in waiting and t in load)]
            if not ids:
                continue
            if label not in sections:
                if label == PINNED:
                    raise RuntimeError("Missing native pinned section")
                sections[label] = client.call("threadSection/create", {"name": label})["section"]["id"]
            current = [k for k, r in records.items() if r["label"] == label and k in ids]
            before = None
            for tid in reversed(ids):
                pos = current.index(tid) if tid in current else -1
                following = current[pos + 1] if pos + 1 < len(current) else None
                if pos < 0 or following != before:
                    client.call("thread/section/move", {
                        "threadId": tid, "sectionId": sections[label], "beforeThreadId": before,
                    })
                    if pos >= 0:
                        current.remove(tid)
                    current.insert(current.index(before) if before else len(current), tid)
                    count += 1
                before = tid
    result = capture(home)
    # Only acknowledge our writes. An unrelated edit made mid-pass must be
    # visible to the next merge, including a deletion on this destination.
    baseline = state["profiles"][key]["live"]
    changed = set(clear + delete) | names.keys() | load.keys()
    for ids in todo.values():
        changed.update(ids)
    for tid in changed:
        if tid in result["view"]["live"]:
            baseline[tid] = result["view"]["live"][tid]
        elif tid in delete and tid not in result["rows"]:
            baseline.pop(tid, None)
    remaining = plan(key, result, state, scans)
    if any(remaining[:5]) and not waiting:
        # Some app-server versions rebuild the title from the rollout after
        # opening the profile. Unapplied updates remain in the next plan.
        if not (remaining[3] and not any((remaining[0], remaining[1], remaining[2], remaining[4]))):
            raise RuntimeError("Verification failed")
        waiting.update(remaining[3])
    return count, waiting


def turn_heads(home):
    # A title in state_5 is not evidence that paginated history is available.
    path = home / "thread_history_1.sqlite"
    if path.is_symlink():
        raise RuntimeError("Unexpected history location")
    if not path.is_file():
        return {}
    with readonly(path) as db:
        return {tid: (ordinal, turn, status, user) for tid, ordinal, turn, status, user
                in db.execute("""
                    SELECT t.thread_id,t.rollout_ordinal,t.turn_id,t.status,h.has_user
                    FROM thread_turns t JOIN (
                      SELECT thread_id,MAX(rollout_ordinal) AS last,
                             MAX(first_user_item_id IS NOT NULL) AS has_user
                      FROM thread_turns GROUP BY thread_id
                    ) h ON h.thread_id=t.thread_id AND t.rollout_ordinal=h.last
                """)}


def blocked_ids(scans, state):
    blocked = set(state["deleted"]) | set(state["pending"])
    catalog = SUPPORT / "shared-thread-sync-state-v1.json"
    if catalog.exists():
        blocked.update(json.loads(catalog.read_text())["tombstones"])
    for scan in scans.values():
        blocked.update(scan["view"]["marks"])
        blocked.update(tid for tid, row in scan["rows"].items() if row["archived"])
    return blocked


def recent_jobs(scans, state):
    # Only sync a saved, user-initiated history on the common sessions volume.
    # Never treat a missing row as a deletion, or a draft as a conversation.
    blocked = blocked_ids(scans, state)
    newest = {}
    for scan in scans.values():
        scan["heads"] = turn_heads(scan["home"])
        with readonly(scan["home"] / "state_5.sqlite") as db:
            blocked.update(r[0] for r in db.execute("""
                SELECT id FROM threads WHERE attached_thread_parent_id IS NOT NULL
                OR agent_role IS NOT NULL OR project_id IS NOT NULL OR archived=1
                OR source NOT IN ('cli','vscode') OR history_mode!='paginated'
                OR COALESCE(thread_source,'user')!='user'
            """))
        for tid, file in scan["files"].items():
            head = scan["heads"].get(tid)
            if not head or not head[3] or tid in blocked:
                continue
            if tid in newest:
                old, previous = newest[tid]
                if not previous["files"][tid].samefile(file) or (old[0] == head[0] and old[1] != head[1]):
                    blocked.add(tid)
                    continue
                if (head[0], head[2] != "inProgress") <= (old[0], old[2] != "inProgress"):
                    continue
            newest[tid] = head, scan
    jobs = {}
    for tid, (head, src) in newest.items():
        if tid in blocked or head[2] not in ("completed", "failed", "interrupted"):
            continue
        for key, dest in scans.items():
            dst = dest["heads"].get(tid)
            live = tid in dest["files"]
            if dest is src or (tid in dest["rows"] and not live):
                continue
            if src["rows"][tid]["label"] and not live:
                # The placement pass imports missing grouped threads.
                continue
            if live and dst and (dst[0] > head[0] or
                    (dst[0] == head[0] and (dst[1] != head[1] or dst[2] != "inProgress"))):
                continue
            jobs.setdefault(key, {})[tid] = (src, head)
    return jobs


def maintain(scans, state, preview, problem, target):
    jobs = recent_jobs(scans, state)
    planned = restored = deferred = 0
    for key, dest in scans.items():
        home = dest["home"]
        if target and home != target:
            continue
        todo = jobs.get(key, {})
        planned += len(todo)
        if preview or not todo:
            continue
        try:
            if SYNC_LOCK.exists() or not confirmed(home):
                deferred += len(todo)
                continue
            with closing(Client(home)) as client:
                for tid, (src, head) in todo.items():
                    file = src["files"][tid]
                    if (SYNC_LOCK.exists() or not shared(home) or not shared(src["home"])
                            or not file.is_file() or time.time() - file.stat().st_mtime < 30
                            or tid in deleted(home) or tid in deleted(src["home"])):
                        deferred += 1
                        continue
                    row = rows(home).get(tid)
                    source = rows(src["home"]).get(tid)
                    if (not source or source["archived"] or rollout(src["home"], source) != file
                            or (row and (row["archived"] or not rollout(home, row)
                                         or not rollout(home, row).samefile(file)))
                            or turn_heads(home).get(tid) != dest["heads"].get(tid)
                            or turn_heads(src["home"]).get(tid) != head):
                        deferred += 1
                        continue
                    try:
                        ensure_available(client, tid, file)
                        row = rows(home).get(tid)
                        if not row or row["archived"] or turn_heads(home).get(tid, ())[:3] != head[:3]:
                            raise RuntimeError("History not yet available")
                        if not row["name"] and source["name"]:
                            client.call("thread/name/set", {"threadId": tid, "name": source["name"]})
                        restored += 1
                    except RuntimeError as exc:
                        problem(exc)
        except Exception as exc:
            problem(exc)
    return dict(historyTargets=planned, historiesLoaded=restored,
                historyDeferred=deferred)


def run(homes, path, preview=False, target=None):
    scans, problems = {}, {}
    def problem(exc):
        kind = str(exc)[:60] if isinstance(exc, RuntimeError) else type(exc).__name__
        problems[kind] = problems.get(kind, 0) + 1
    for home in sorted(homes):
        try:
            if confirmed(home):
                scans[digest(home)] = capture(home)
        except Exception as exc:
            problem(exc)
    if not scans:
        raise RuntimeError("No eligible profiles")
    active = {tid for s in scans.values() for tid, file in s["files"].items()
              if time.time() - file.stat().st_mtime < 30}
    for s in scans.values():
        s["active"] = active
    if path.exists():
        state = json.loads(path.read_text())
        if state.get("version") != 2:
            raise RuntimeError("Unknown checkpoint format")
    else:
        # Baseline historical deletion marks without replaying them.
        groups = {}
        state = {"version": 2, "profiles": {}, "groups": groups, "unfiled": [],
                 "pending": {}, "deleted": {}, "recent": {}, "seen": {}}
    old_state = json.dumps(state, ensure_ascii=False)
    merge(state, scans)
    if not preview and (not path.exists() or old_state != json.dumps(state, ensure_ascii=False)):
        save(path, state)
    changes = deferred = planned = removals = 0
    for key, scan in scans.items():
        try:
            if target and scan["home"] != target:
                continue
            actions = plan(key, scan, state, scans)
            planned += int(any(actions[:5]))
            removals += len(actions[1])
            if preview:
                deferred += len(actions[5])
                continue
            count, waiting = apply(key, scan, state, scans, actions)
            changes += count
            deferred += len(waiting)
            if any(actions[:5]):
                save(path, state)
        except Exception as exc:
            problem(exc)
    status = {"checked": int(time.time()), "sharedProfiles": len(scans),
              "plannedProfiles": planned, "changes": changes, "deleteTargets": removals,
              "pinned": len(state["groups"].get(PINNED, [])), "grouped": len(flatten(state["groups"])),
              "pendingConfirmation": len(state["pending"]), "deferred": deferred, "errors": problems}
    try:
        status.update(maintain(scans, state, preview, problem, target))
    except Exception as exc:
        problem(exc)
    if not preview:
        save(STATE / "status.json", status)
    return status


def sync(homes, target):
    eligible = [p for p in homes if shared(p)]
    if target and target not in eligible:
        return 0
    if len(eligible) < 2:
        return 0
    if SYNC_LOCK.exists():
        return 75
    if not DEADLINE:
        preferences.STATE.mkdir(exist_ok=True, mode=0o700, parents=True)
        with (preferences.STATE / "lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                preferences.sync(eligible, shared)
            except BlockingIOError:
                pass
            except OSError:
                print("Preferences unavailable, retrying on next sync.", file=sys.stderr)
    if not CLI or not any(confirmed(p) for p in eligible):
        return 0
    status = run(eligible, STATE / "mesh.json", target=target)
    print(json.dumps(status))
    if status["errors"]:
        return 1
    if target and (not confirmed(target) or status["deferred"] or status["historyDeferred"]):
        return 75
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    STATE.mkdir(exist_ok=True, mode=0o700, parents=True)
    target = Path(sys.argv[1]) if sys.argv[1] else None
    if target:
        DEADLINE = time.monotonic() + 6
    with (STATE / "sync.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(75)
        raise SystemExit(sync([Path(item) for item in sys.argv[2:]], target))
