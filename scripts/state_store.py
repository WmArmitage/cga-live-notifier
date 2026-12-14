"""Persist notifier state on a separate Git branch without checking it out."""

import argparse
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import NotifierError, empty_state, load_state, save_state

BRANCH = "refs/heads/notifier-state"
STATE = Path("data/state.json")
MARKER = Path("data/state-head")


def git(*args, input=None, check=True):
    # Binary stdin prevents Windows translating mktree's newline into a CRLF
    # (which Git interprets as a filename containing a carriage return).
    result = subprocess.run(["git", *args], input=input.encode("utf-8") if input is not None else None,
                            capture_output=True, check=check)
    result.stdout = result.stdout.decode("utf-8")
    result.stderr = result.stderr.decode("utf-8", errors="replace")
    return result


def restore(branch=BRANCH):
    # Exit 2 means no matching branch. Authentication/network failures must not
    # be mistaken for a fresh install, which would resend existing notifications.
    result = git("ls-remote", "--exit-code", "origin", branch, check=False)
    if result.returncode == 2:
        save_state(STATE, empty_state())
        MARKER.write_text("", encoding="utf-8")
        print("Starting a new notification history.")
        return
    if result.returncode:
        raise NotifierError("Cannot read remote state branch; refusing to start with empty history.")
    git("fetch", "--no-tags", "--depth=1", "origin", branch)
    head = git("rev-parse", "FETCH_HEAD").stdout.strip()
    content = git("show", f"{head}:state.json").stdout
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(content, encoding="utf-8")
    load_state(STATE)  # Fail closed on a corrupt or unsupported state file.
    MARKER.write_text(head, encoding="utf-8")
    print("Restored notification history.")


def persist(branch=BRANCH):
    if not MARKER.exists() or not STATE.exists():
        raise NotifierError("State was not restored; refusing to overwrite remote history.")
    load_state(STATE)
    head = MARKER.read_text(encoding="utf-8").strip()
    content = STATE.read_text(encoding="utf-8")
    if head and git("show", f"{head}:state.json").stdout == content:
        last_commit = int(git("show", "-s", "--format=%ct", head).stdout.strip())
        # Public-repository schedules stop after 60 days with no activity.
        # Refresh monthly even outside the legislative session.
        if time.time() - last_commit < 30 * 86400:
            print("Notification history unchanged.")
            return
    blob = git("hash-object", "-w", "--stdin", input=content).stdout.strip()
    tree = git("mktree", input=f"100644 blob {blob}\tstate.json\n").stdout.strip()
    git("config", "user.name", "github-actions[bot]")
    git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    parent = ["-p", head] if head else []
    commit = git("commit-tree", tree, *parent, input="Update livestream notification history\n").stdout.strip()
    # A normal fast-forward push rejects concurrent changes instead of losing them.
    git("push", "origin", f"{commit}:{branch}")
    MARKER.write_text(commit, encoding="utf-8")
    print(f"Saved notification history to {branch.rsplit('/', 1)[-1]}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("restore", "save"))
    parser.add_argument("--branch", choices=("notifier-state", "chamber-state"), default="notifier-state")
    args = parser.parse_args()
    try:
        (restore if args.action == "restore" else persist)(f"refs/heads/{args.branch}")
        return 0
    except (NotifierError, OSError, subprocess.CalledProcessError):
        # Git diagnostics may contain authenticated remote URLs. Keep them private.
        print("State operation failed. Check branch access and restore a valid state before retrying.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
