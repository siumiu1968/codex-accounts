"""Native smoke test. Run with a compatible desktop CLI, using temporary homes only."""
import json
import os
from contextlib import closing
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def exercise(base, scripts, cli):
    os.environ.clear()
    os.environ.update(HOME=str(base), PATH="/usr/bin:/bin:/usr/sbin:/sbin",
                      CODEX_SIDEBAR_CLI=str(cli), CODEX_INJECT_PROXY_ENV="0")
    os.chdir(base)
    sys.path.insert(0, str(scripts))
    import sidebar_sync as sync

    def run(*args):
        return subprocess.check_output([str(scripts / "codex_multi_account.zsh"), *args],
                                       text=True, timeout=120)

    def reconcile():
        result = json.loads(run("sync-sidebar").splitlines()[-1])
        assert not result["errors"] and result["sharedProfiles"] == 3, result
        return result

    a = base / ".codex"
    b, c, private = [base / ".codex-accounts" / n for n in ("second", "third", "private")]
    run("init-account", "second", "--shared")
    run("init-account", "third", "--shared")
    run("init-account", "private")
    for home in (a, b, c):
        assert sync.shared(home)
        (home / "config.toml").write_text("""model_provider = "fixture"
model = "gpt-test"
[model_providers.fixture]
name = "fixture"
base_url = "http://127.0.0.1:1/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
""")
        with closing(sync.Client(home)) as client:
            client.sections()

    (b / "AGENTS.md").write_text("Example")
    (c / "memories").mkdir(exist_ok=True)
    (c / "memories/example.md").write_text("Shared memory")
    with closing(sync.Client(b)) as client:
        tid = client.call("thread/start", {"cwd": str(base), "historyMode": "paginated",
                          "ephemeral": False, "sandbox": "read-only", "threadSource": "user"})["thread"]["id"]
        turn = client.call("turn/start", {"threadId": tid, "input": [{"type": "text", "text": "Example"}]})
        time.sleep(0.5)
        try:
            client.call("turn/interrupt", {"threadId": tid, "turnId": turn["turn"]["id"]})
        except RuntimeError:
            assert sync.turn_heads(b)[tid][2] == "failed"
        client.call("thread/name/set", {"threadId": tid, "name": "Example"})
    time.sleep(31)  # New or active rollouts must settle before importing.
    # Exercise the bounded prelaunch path for just one destination.
    subprocess.run([sys.executable, "-B", str(scripts / "sidebar_sync.py"), str(a),
                    str(a), str(b), str(c), str(private)], check=True, timeout=20)
    assert tid in sync.rows(a) and tid not in sync.rows(c)
    reconcile()
    assert all(sync.turn_heads(p)[tid][:3] == sync.turn_heads(b)[tid][:3] for p in (a, c))
    assert (a / "AGENTS.md").read_text() == "Example"
    assert (b / "memories/example.md").read_text() == "Shared memory"
    assert not sync.shared(private)
    assert not (private / "AGENTS.md").exists() and not (private / "memories/example.md").exists()
    assert not any((private / "sessions").rglob("*"))
    for home, label in [(b, "Pinned"), (c, "Group"), (a, None)]:
        with closing(sync.Client(home)) as client:
            sid = client.sections().get(label)
            if label and not sid:
                sid = client.call("threadSection/create", {"name": label})["section"]["id"]
            client.call("thread/section/move", {"threadId": tid, "sectionId": sid})
        reconcile()
        assert all(sync.rows(p)[tid]["label"] == label for p in (a, b, c))
    with closing(sync.Client(c)) as client:
        client.call("thread/name/set", {"threadId": tid, "name": "Renamed"})
    reconcile()
    reconcile()
    assert all(sync.rows(p)[tid]["name"] == "Renamed" for p in (a, b, c))
    # Loss of a file alone, or an archive, is never a deletion. Simulate
    # incomplete views in memory without changing any session files.
    def partial(archived):
        scans = {sync.digest(x): sync.capture(x) for x in (a, b, c)}
        state = json.loads((sync.STATE / "mesh.json").read_text())
        for scan in scans.values():
            scan["files"].pop(tid)
            scan["view"]["live"].pop(tid)
            row = dict(scan["rows"][tid])
            row["archived"] = int(archived)
            scan["rows"][tid] = row
        sync.merge(state, scans)
        assert tid not in state["pending"] and tid not in state["deleted"]
    partial(False)
    partial(True)
    with closing(sync.Client(b)) as client:
        client.call("thread/delete", {"threadId": tid})
    first = reconcile()
    if first["pendingConfirmation"]:
        assert tid in sync.rows(a) and tid in sync.rows(c)
        time.sleep(3)
        reconcile()
    assert all(tid not in sync.rows(p) for p in (a, b, c))
    assert not reconcile()["plannedProfiles"]
    print("Shared sidebar smoke test passed")


if __name__ == "__main__":
    resources = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / "scripts"
    cli = next((Path("/Applications") / name / "Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
                for name in ("Codex.app", "ChatGPT.app")
                if (Path("/Applications") / name / "Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex").is_file()), None)
    if not cli:
        raise SystemExit("A compatible desktop CLI is required.")
    with tempfile.TemporaryDirectory(prefix="shared sidebar ") as folder:
        exercise(Path(folder).resolve(), resources, cli)
