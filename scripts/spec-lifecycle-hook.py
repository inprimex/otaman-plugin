#!/usr/bin/env python3
"""Run the spec lifecycle gate on the git act itself, in a specs repo.

spec-lifecycle-enforcement: merge and archive must be enforced with no CI and no
git-host integration. ``otaman spec gate`` already decides; nothing called it
when the act happened. This is the caller, run from four hooks:

===================  ====================================================
``pre-merge-commit``  merge commit on the default branch; archive moves
``pre-commit``        archive move in any commit; a merge or squash merge
                      finished by ``git commit`` on the default branch
``pre-push``          anything pushed to the default branch, which is how a
                      fast-forward (no commit, so no gate above) is caught
``post-merge``        says so after a fast-forward; git cannot refuse there
===================  ====================================================

The gate is run on a snapshot of each change's ``.openspec.yaml`` taken from
what is being committed or pushed, not from the working tree, so the verdict is
about the content that lands.

Exit 0 lets git proceed, exit 1 refuses. When the gate cannot be run at all the
hook says so and refuses only if the enforcement mode is ``block``.

Standalone on purpose: a git hook has whatever ``python3`` it has.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - reported as "not checked" at run time
    yaml = None

TAG = "[otaman spec gate]"
CHANGES = "openspec/changes"
_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}-")
_ZERO = re.compile(r"^0+$")


class NotChecked(Exception):
    """The gate could not be run; the enforcement mode decides what follows."""


def say(message: str) -> None:
    print(f"{TAG} {message}", file=sys.stderr)


def git(*args: str) -> str:
    result = subprocess.run(["git", *args], capture_output=True, text=True, errors="replace")
    if result.returncode != 0:
        raise NotChecked(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def has_ref(ref: str) -> bool:
    return (
        subprocess.run(
            ["git", "rev-parse", "-q", "--verify", ref], capture_output=True, text=True
        ).returncode
        == 0
    )


def enforcement_mode(root: Path, action: str) -> str:
    """The configured mode for *action*, read here only for when otaman cannot run."""
    try:
        text = (root / "platform.yaml").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return "unknown"
    if yaml is None:
        found = re.search(rf"(?:enforcement|{action}):\s*['\"]?(block|warn|self-waive)", text)
        return found.group(1) if found else "warn"
    try:
        raw = ((yaml.safe_load(text) or {}).get("spec_policy") or {}).get("enforcement")
    except (yaml.YAMLError, AttributeError):
        return "unknown"
    if isinstance(raw, dict):
        raw = raw.get(action)
    return raw if raw in ("block", "warn", "self-waive") else "warn"


def not_checked(root: Path, action: str, change: str, why: str) -> bool:
    """Report an unperformed check. True when the act must be refused."""
    mode = enforcement_mode(root, action)
    say(f"NOT CHECKED: the {action} gate for {change!r} could not run: {why}")
    if mode == "block":
        say("REFUSED, because spec_policy.enforcement is 'block'.")
        return True
    say(f"proceeding unchecked (enforcement mode: {mode}).")
    return False


def default_branch() -> str | None:
    head = subprocess.run(
        ["git", "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    if head:
        return head.split("/", 1)[1]
    for name in ("main", "master"):
        if has_ref(f"refs/heads/{name}"):
            return name
    return None


def current_branch() -> str:
    return subprocess.run(
        ["git", "symbolic-ref", "-q", "--short", "HEAD"], capture_output=True, text=True
    ).stdout.strip()


# -- what changed --------------------------------------------------------
#
# A "state" is a commit id, or None for the index (what is about to be committed).


def files_in(state: str | None, prefix: str) -> list[str]:
    if state is None:
        out = git("ls-files", "-z", "--", prefix)
    else:
        out = git("ls-tree", "-r", "-z", "--name-only", state, "--", prefix)
    return [p for p in out.split("\0") if p]


def changed_paths(old: str, new: str | None) -> list[str]:
    spec = ["--cached", old] if new is None else [old, new]
    out = git("diff", "--name-only", "--no-renames", "-z", *spec, "--", CHANGES)
    return [p for p in out.split("\0") if p]


def targets(old: str, new: str | None, *, merge: bool) -> list[tuple[str, str, str]]:
    """``(gate, change name, change dir)`` for everything *old* -> *new* lands."""
    active: set[str] = set()
    archived: set[str] = set()
    for path in changed_paths(old, new):
        parts = path.split("/")
        if len(parts) < 4:
            continue
        if parts[2] != "archive":
            active.add(parts[2])
        elif len(parts) >= 5:
            archived.add(parts[3])

    found: list[tuple[str, str, str]] = []
    if merge:
        for name in sorted(active):
            directory = f"{CHANGES}/{name}"
            if files_in(new, directory):
                found.append(("merge", name, directory))
    for entry in sorted(archived):
        directory = f"{CHANGES}/archive/{entry}"
        # Only a change that arrives in the archive now; an edit to an old entry
        # is not an archive act.
        if files_in(new, directory) and not files_in(old, directory):
            found.append(("archive", _DATE_PREFIX.sub("", entry), directory))
    return found


# -- the gate ------------------------------------------------------------


def find_otaman(baked: str | None) -> str | None:
    for candidate in (
        os.environ.get("OTAMAN_BIN"),
        shutil.which("otaman"),
        baked,
        str(Path.home() / ".local" / "bin" / "otaman"),
    ):
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def snapshot(tmp: Path, root: Path, state: str | None, name: str, directory: str) -> None:
    """A minimal program holding this one change exactly as *state* has it."""
    if yaml is None:
        raise NotChecked("PyYAML is not available to this python")
    try:
        config = yaml.safe_load((root / "platform.yaml").read_text(encoding="utf-8")) or {}
        config["specs"] = {**(config.get("specs") or {}), "path": "../specs"}
        # The outcome register stays where it is: a path relative to the copy
        # would find none, and no unknown outcome id could be refused.
        register = ((config.get("program") or {}).get("registries") or {}).get("strategy_repo")
        for repo in config.get("repos") or []:
            if register and repo.get("name") == register and repo.get("path"):
                repo["path"] = str((root / repo["path"]).resolve())
    except (OSError, UnicodeDecodeError, yaml.YAMLError, TypeError, AttributeError) as exc:
        raise NotChecked(f"{root / 'platform.yaml'} could not be read ({exc})") from exc
    (tmp / "meta").mkdir()
    (tmp / "meta" / "platform.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    change = tmp / "specs" / CHANGES / name
    change.mkdir(parents=True)
    path = f"{directory}/.openspec.yaml"
    if files_in(state, path):
        spec = f":{path}" if state is None else f"{state}:{path}"
        (change / ".openspec.yaml").write_text(git("show", spec), encoding="utf-8")


def run_gate(
    otaman: str, root: Path, state: str | None, gate: str, name: str, directory: str
) -> bool:
    """True when the act must be refused for this change."""
    has_delta = bool(files_in(state, f"{directory}/specs"))
    with tempfile.TemporaryDirectory(prefix="otaman-gate-") as tmp_name:
        tmp = Path(tmp_name)
        snapshot(tmp, root, state, name, directory)
        # git exports GIT_DIR and friends to hooks; otaman must not inherit them.
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "MAESTRO_"))}
        env["OTAMAN_ROOT"] = str(tmp / "meta")
        # The copy is not the program: a waiver is recorded in the real one.
        env["OTAMAN_GATE_AUDIT_ROOT"] = str(root.resolve())
        command = [otaman, "spec", "gate", name, "--at", gate, "--json"]
        if not has_delta:
            command.append("--no-delta")
        try:
            result = subprocess.run(
                command,
                cwd=tmp / "specs",
                env=env,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=90,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise NotChecked(f"could not run otaman ({exc})") from exc

    output = result.stdout + result.stderr
    if result.returncode == 2 and "does not parse" in output:
        say(f"REFUSED: {name!r}: .openspec.yaml does not parse, so nothing can be verified.")
        return True
    try:
        verdict = json.loads(result.stdout[result.stdout.index("{") :])
        allowed = verdict["allowed"]
        violations = list(verdict.get("violations") or [])
    except (ValueError, KeyError, TypeError) as exc:
        tail = output.strip().splitlines()
        raise NotChecked(
            f"otaman spec gate failed (exit {result.returncode}): "
            f"{tail[-1] if tail else 'no output'}"
        ) from exc

    if allowed is not True:
        say(f"BLOCKED at {gate}: {name!r}")
        for violation in violations:
            say(f"  - {violation}")
        return True
    if verdict.get("waived"):
        say(f"VIOLATION at {gate} (waived by enforcement={verdict.get('mode')}): {name!r}")
        for violation in violations:
            say(f"  - proceeding despite: {violation}")
    for note in verdict.get("notices") or []:
        if not any(str(note).endswith(str(v)) for v in violations):
            say(f"NOTE at {gate}: {name!r}: {note}")
    return False


def check(
    args: argparse.Namespace, old: str, new: str | None, *, merge: bool
) -> list[tuple[str, str]]:
    """Gate everything between two states; the ``(gate, change)`` pairs refused."""
    try:
        found = targets(old, new, merge=merge)
    except NotChecked as exc:
        action = "merge" if merge else "archive"
        return [(action, "*")] if not_checked(args.root, action, "*", str(exc)) else []

    otaman = find_otaman(args.otaman)
    refused: list[tuple[str, str]] = []
    for gate, name, directory in found:
        try:
            if otaman is None:
                raise NotChecked("the otaman command was not found on PATH or in ~/.local/bin")
            blocked = run_gate(otaman, args.root, new, gate, name, directory)
        except NotChecked as exc:
            blocked = not_checked(args.root, gate, name, str(exc))
        if blocked:
            refused.append((gate, name))
    return refused


# -- events --------------------------------------------------------------


def pre_merge_commit(args: argparse.Namespace) -> int:
    on_default = current_branch() == default_branch()
    return 1 if check(args, "HEAD", None, merge=on_default) else 0


def pre_commit(args: argparse.Namespace) -> int:
    if not has_ref("HEAD"):
        return 0
    git_dir = Path(git("rev-parse", "--git-dir").strip())
    merging = (git_dir / "MERGE_HEAD").exists() or (git_dir / "SQUASH_MSG").exists()
    merge = merging and current_branch() == default_branch()
    return 1 if check(args, "HEAD", None, merge=merge) else 0


def pre_push(args: argparse.Namespace) -> int:
    default = default_branch()
    refused: list[tuple[str, str]] = []
    for line in sys.stdin.read().splitlines():
        fields = line.split()
        if len(fields) != 4:
            continue
        _local_ref, local, remote_ref, remote = fields
        if _ZERO.match(local) or remote_ref not in (
            f"refs/heads/{default}",
            *(() if default else ("refs/heads/main", "refs/heads/master")),
        ):
            continue
        # A branch the remote does not have yet: everything in it is arriving.
        old = (
            git("hash-object", "-t", "tree", os.devnull).strip() if _ZERO.match(remote) else remote
        )
        refused += check(args, old, local, merge=True)
    return 1 if refused else 0


def post_merge(args: argparse.Namespace) -> int:
    """After a fast-forward onto the default branch: report, never refuse."""
    if args.rest[:1] == ["1"] or current_branch() != default_branch() or not has_ref("ORIG_HEAD"):
        return 0
    old = git("rev-parse", "ORIG_HEAD").strip()
    parents = git("rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    if len(parents) > 1 and parents[0] == old:
        return 0  # a merge commit was made, so pre-merge-commit already ran
    if check(args, old, "HEAD", merge=True):
        say("This fast-forward is ALREADY on the branch: git has no hook that can refuse it.")
        say("pre-push will refuse to publish it. To undo: git reset --keep ORIG_HEAD")
    return 0


EVENTS = {
    "pre-merge-commit": pre_merge_commit,
    "pre-commit": pre_commit,
    "pre-push": pre_push,
    "post-merge": post_merge,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("event", choices=sorted(EVENTS))
    parser.add_argument("--root", type=Path, required=True, help="the program's otaman folder")
    parser.add_argument("--otaman", help="otaman command to use when PATH has none")
    # What git passes to the hook follows "--".
    args, extra = parser.parse_known_args()
    args.rest = [a for a in extra if a != "--"]
    try:
        return EVENTS[args.event](args)
    except Exception as exc:  # noqa: BLE001 - a crash is an unperformed check, not a verdict
        action = "archive" if args.event == "pre-commit" else "merge"
        refused = not_checked(args.root, action, "*", f"{type(exc).__name__}: {exc}")
        return 1 if refused and args.event != "post-merge" else 0


if __name__ == "__main__":
    sys.exit(main())
