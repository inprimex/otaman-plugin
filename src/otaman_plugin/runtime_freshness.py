"""Runtime freshness — is the thing actually RUNNING the thing on disk?

session-runtime-freshness 1.1 (checks 1-3). Check 4, installed-vs-source
skew, is 1.2 and lands alongside these under the same vocabulary.

Every doctor check before this one inspects files. That is why the fleet's
2026-09-17 incident was invisible: thirteen sessions booted at 15:5xZ, the
vendored plugin tree's `hooks.json` was rewritten five days later, and every
artifact on disk was correct the whole time. `otaman doctor` was green while
no running session had the heartbeat hook. Proving it required reading
process start times against file mtimes by hand.

This module is the SINGLE computation behind both the doctor section and
cli's console session view (task 1.3, single-home — there is deliberately no
second checker). It returns structured `Finding`s; the doctor wrapper maps
them to `DoctorWarning`s and the console renders the same verdicts.

DESIGN CONSTRAINTS, from the approved delta:

* **D1 — detection, never enforcement.** Restarting a stale session destroys
  conversation context and in-progress work. Every finding names a remedy;
  nothing here performs one.
* **D3 — the wiring-vs-script boundary is part of the truth.** Hook SCRIPT
  bodies are read by bash at invocation, so editing one never makes a session
  stale. Only inputs snapshotted at session start count: `hooks.json` wiring,
  argv, env, bootstrap config. A checker that flagged script edits would cry
  wolf within a day and teach operators to skip the section — the exact
  failure this change exists to remove.
* **D4 — argv comparison outranks timestamps.** A missing flag is definitive:
  no clock skew, no touch-without-change false positive, and it names what is
  absent. Timestamps are for inputs that never reach argv.
* **not-checked is loud** (nss clause 2). A subject the checker could not
  inspect never renders fresh and is never silently dropped.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from otaman_plugin import __version__

Verdict = Literal["fresh", "stale", "skewed", "halted", "quiet", "not-checked"]

#: Only these inputs are snapshotted when a session starts. Hook SCRIPT bodies
#: are deliberately absent — see D3; they are read at invocation and are live.
SESSION_SNAPSHOT_INPUTS = ("platform.yaml", "hooks/hooks.json")

_PLUGIN_DIR_RE = re.compile(r"--plugin-dir[=\s]+(\S+)")
_CLAUDE_RE = re.compile(r"(^|/)claude(\s|$)")

#: Runner /status is a local read surface; a hung daemon must not hang doctor.
_HTTP_TIMEOUT_S = 2.0


@dataclass(frozen=True)
class Finding:
    """One freshness verdict about one runtime subject.

    `evidence` carries the raw values the verdict was computed from, so the
    console and a gate record can show the same numbers without recomputing
    them — and so a disputed verdict can be checked rather than re-derived.
    """

    subject: str
    check: str
    verdict: Verdict
    reason: str
    remedy: str | None = None
    evidence: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.verdict == "fresh"


# ---------------------------------------------------------------------------
# process inspection (Linux /proc fast path, ps fallback — cli acting_guard's
# idiom, kept identical so the two cannot drift on what counts as a session)


def _proc_start_epoch(pid: int) -> float | None:
    """Wall-clock start time of `pid`, or None if it cannot be determined."""
    try:
        st = os.stat(f"/proc/{pid}")
        return float(st.st_ctime)
    except (OSError, ValueError):
        pass
    if not shutil.which("ps"):
        return None
    try:
        r = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        raw = r.stdout.strip()
        if not raw:
            return None
        return datetime.strptime(raw, "%a %b %d %H:%M:%S %Y").timestamp()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _proc_argv(pid: int) -> str | None:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return fh.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except OSError:
        pass
    if not shutil.which("ps"):
        return None
    try:
        r = subprocess.run(
            ["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, timeout=5
        )
        return r.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _proc_cwd(pid: int) -> Path | None:
    try:
        return Path(os.readlink(f"/proc/{pid}/cwd"))
    except OSError:
        return None


def _program_repo_dirs(otaman_root: Path) -> list[Path]:
    """Resolved on-disk paths of the repos this otaman root declares.

    Used to scope session discovery to THIS program. A host can run several
    programs' fleets at once, and a doctor run for one must not report the
    other's sessions — it would name subjects the operator cannot act on from
    here, and would make the check's output depend on who else is logged in.
    """
    from otaman_plugin.doctor_checks import _load_yaml

    cfg = _load_yaml(otaman_root / "platform.yaml")
    out: list[Path] = []
    for repo in (cfg.get("repos") or []) if isinstance(cfg, dict) else []:
        path = (repo or {}).get("path") if isinstance(repo, dict) else None
        if not path:
            continue
        try:
            out.append((otaman_root / str(path)).resolve())
        except OSError:
            continue
    return out


def _agent_pids() -> list[int] | None:
    """PIDs of running `claude` sessions launched with a plugin dir.

    Returns None — not [] — when the platform cannot be enumerated at all.
    The distinction is the whole point: "no sessions running" and "I could not
    look" must not render the same.
    """
    if not shutil.which("pgrep"):
        return None
    try:
        r = subprocess.run(
            ["pgrep", "-u", str(os.getuid()), "-f", "claude"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    pids: list[int] = []
    for line in r.stdout.split():
        try:
            pid = int(line)
        except ValueError:
            continue
        argv = _proc_argv(pid) or ""
        if _CLAUDE_RE.search(argv) and "--plugin-dir" in argv:
            pids.append(pid)
    return pids


def _not_checked(
    subject: str,
    check: str,
    reason: str,
    evidence: dict[str, Any] | None = None,
    remedy: str | None = None,
) -> Finding:
    """A `not-checked` finding, optionally carrying the values behind it.

    `evidence` is optional because most not-checked cases have nothing to
    report — the check could not run at all. Where there ARE numbers, pass
    them: this dataclass's own docstring says evidence exists "so the console
    and a gate record can show the same numbers without recomputing them", and
    a consumer left to parse the reason prose is the thing that promise exists
    to prevent (cli-agent offered to build the render and asked for the field
    shape, 20261227T020801).
    """
    return Finding(
        subject=subject,
        check=check,
        verdict="not-checked",
        reason=reason,
        # The default is a DISCLAIMER, not an action, and it is the right
        # default: most not-checked cases have no action beyond knowing the
        # check did not run. Where there IS one, pass it — core-agent's point
        # (20261226T022412) is that a not-checked row which invites nothing
        # becomes the new invisible, exactly as `[FAIL] plugin_doctor` sat
        # unread this morning while hiding two halted agents. cli renders this
        # field as `Fix:` (#393), so boilerplate there costs a real line.
        remedy=remedy or "This is 'could not check', not 'checked clean'.",
        evidence=evidence,
    )


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# check 1 — session vs the inputs snapshotted at its start


def _wiring_effective_mtime(plugin_tree: Path, otaman_root: Path) -> float | None:
    """When the vendored wiring last actually CHANGED, not when it was copied.

    A release roll re-vendors the plugin tree, rewriting `hooks.json`'s mtime
    even when its CONTENT is identical. Dating the wiring by mtime therefore
    flags every running session the moment a roll lands — measured on
    2026-09-26: the v0.5.16 roll rewrote hooks.json at 21:23 with byte-identical
    content, and all 16 fleet sessions rendered STALE. Sixteen of sixteen is
    the cry-wolf failure D3 exists to prevent, arriving through a different
    door: right rule, wrong clock.

    So when the installed wiring matches the plugin repo's current wiring
    byte-for-byte, its real age is the last COMMIT that changed that file.
    Otherwise the installed copy differs from anything we can date, and mtime
    is the only signal left.
    """
    installed = plugin_tree / "hooks" / "hooks.json"
    if not installed.is_file():
        return None
    try:
        installed_bytes = installed.read_bytes()
    except OSError:
        return None

    for repo in _program_repo_dirs(otaman_root):
        candidate = repo / "hooks" / "hooks.json"
        if not candidate.is_file():
            continue
        try:
            if candidate.read_bytes() != installed_bytes:
                continue
        except OSError:
            continue
        if not shutil.which("git"):
            break
        try:
            r = subprocess.run(
                ["git", "log", "-1", "--format=%ct", "--", "hooks/hooks.json"],
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=15,
            )
            stamp = r.stdout.strip()
            if stamp:
                return float(stamp)
        except (OSError, ValueError, subprocess.SubprocessError):
            break
        break
    return installed.stat().st_mtime


def _snapshot_inputs(otaman_root: Path, plugin_dir: str | None) -> list[tuple[str, float]]:
    """(label, mtime) for each input a session captures when it starts.

    Deliberately NOT hook script bodies (D3). `hooks.json` is the wiring, and
    wiring is what Claude Code reads once at startup.
    """
    out: list[tuple[str, float]] = []
    pf = otaman_root / "platform.yaml"
    if pf.is_file():
        out.append((str(pf), pf.stat().st_mtime))
    if plugin_dir:
        tree = Path(plugin_dir).expanduser()
        hooks = tree / "hooks" / "hooks.json"
        if hooks.is_file():
            when = _wiring_effective_mtime(tree, otaman_root)
            if when is not None:
                out.append((str(hooks), when))
    return out


def _sessions_for(otaman_root: Path) -> list[int] | None:
    """Agent sessions belonging to THIS program, or None if unenumerable."""
    pids = _agent_pids()
    if pids is None:
        return None
    repos = _program_repo_dirs(otaman_root)
    if not repos:
        return []
    scoped: list[int] = []
    for pid in pids:
        cwd = _proc_cwd(pid)
        if cwd is None:
            continue
        try:
            resolved = cwd.resolve()
        except OSError:
            continue
        if any(resolved == r or r in resolved.parents for r in repos):
            scoped.append(pid)
    return scoped


def check_sessions_vs_inputs(otaman_root: Path) -> list[Finding]:
    pids = _sessions_for(otaman_root)
    if pids is None:
        return [
            _not_checked(
                "agent sessions",
                "session-inputs",
                "cannot enumerate processes on this platform (no pgrep/ps)",
            )
        ]
    if not pids:
        return []

    out: list[Finding] = []
    for pid in sorted(pids):
        subject = f"session pid {pid}"
        started = _proc_start_epoch(pid)
        if started is None:
            out.append(
                _not_checked(subject, "session-inputs", f"could not read start time for pid {pid}")
            )
            continue
        argv = _proc_argv(pid) or ""
        m = _PLUGIN_DIR_RE.search(argv)
        inputs = _snapshot_inputs(otaman_root, m.group(1) if m else None)
        if not inputs:
            out.append(
                _not_checked(
                    subject, "session-inputs", "no snapshotted inputs found to compare against"
                )
            )
            continue

        newer = [(label, mt) for label, mt in inputs if mt > started]
        if not newer:
            out.append(
                Finding(
                    subject=subject,
                    check="session-inputs",
                    verdict="fresh",
                    reason="session started after every input it snapshotted",
                    evidence={"started_at": _iso(started)},
                )
            )
            continue
        label, mt = max(newer, key=lambda p: p[1])
        out.append(
            Finding(
                subject=subject,
                check="session-inputs",
                verdict="stale",
                reason=(
                    f"started {_iso(started)}, but {label} was modified {_iso(mt)} — "
                    f"this session is running a snapshot nobody can see"
                ),
                remedy="Relaunch the session (hook WIRING loads at start; script bodies are live).",
                evidence={
                    "started_at": _iso(started),
                    "input": label,
                    "input_mtime": _iso(mt),
                    "behind_seconds": int(mt - started),
                },
            )
        )
    return out


# ---------------------------------------------------------------------------
# check 2 — live argv vs what current config would produce (D4: outranks mtime)


def _expected_flags(otaman_root: Path) -> set[str]:
    """Flags today's launch config would put on a session's command line."""
    from otaman_plugin.doctor_checks import _load_yaml

    cfg = _load_yaml(otaman_root / "platform.yaml")
    boot = ((cfg.get("runner") or {}).get("agent_bootstrap") or {}) if isinstance(cfg, dict) else {}
    flags: set[str] = set()
    if boot.get("plugin_dir"):
        flags.add("--plugin-dir")
    for cmd in boot.get("launch_commands") or []:
        if "--continue" in str(cmd):
            flags.add("--continue")
        if "--mcp-config" in str(cmd):
            flags.add("--mcp-config")
    return flags


def check_session_argv(otaman_root: Path) -> list[Finding]:
    pids = _sessions_for(otaman_root)
    if pids is None:
        return [
            _not_checked(
                "agent sessions", "session-argv", "cannot enumerate processes (no pgrep/ps)"
            )
        ]
    if not pids:
        return []
    expected = _expected_flags(otaman_root)
    if not expected:
        return [
            _not_checked(
                "agent sessions",
                "session-argv",
                "platform.yaml declares no launch flags to compare argv against",
            )
        ]

    out: list[Finding] = []
    for pid in sorted(pids):
        subject = f"session pid {pid}"
        argv = _proc_argv(pid)
        if argv is None:
            out.append(_not_checked(subject, "session-argv", f"could not read argv for pid {pid}"))
            continue
        missing = sorted(f for f in expected if f not in argv)
        if not missing:
            out.append(
                Finding(
                    subject=subject,
                    check="session-argv",
                    verdict="fresh",
                    reason="live argv carries every flag current config would produce",
                )
            )
            continue
        out.append(
            Finding(
                subject=subject,
                check="session-argv",
                verdict="stale",
                reason=(
                    f"live argv is missing {', '.join(missing)} — current config would "
                    f"supply it, so this session predates that config"
                ),
                remedy="Relaunch the session to pick up the current launch flags.",
                evidence={"missing_flags": missing, "argv": argv[:400]},
            )
        )
    return out


# ---------------------------------------------------------------------------
# check 3 — daemon start time vs its config inputs (runner 1.4 read surface)


def _runner_endpoint() -> tuple[str, str] | None:
    path = Path.home() / ".otaman" / "runner.endpoint"
    try:
        fields = dict(
            line.split("=", 1)
            for line in path.read_text(encoding="utf-8").splitlines()
            if "=" in line
        )
    except OSError:
        return None
    host, port = fields.get("host"), fields.get("port")
    if not host or not port:
        return None
    return host.strip(), port.strip()


def check_daemon_vs_config(_otaman_root: Path) -> list[Finding]:
    """runner exposes `started_at` + `config_inputs[]` on GET /status (task 1.4)."""
    subject = "runner daemon"
    ep = _runner_endpoint()
    if ep is None:
        return [
            _not_checked(
                subject,
                "daemon-config",
                "no ~/.otaman/runner.endpoint — runner not configured here",
            )
        ]
    host, port = ep
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(  # noqa: S310 - fixed localhost scheme, not user input
            f"http://{host}:{port}/status", timeout=_HTTP_TIMEOUT_S
        ) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, ValueError, json.JSONDecodeError) as exc:
        return [_not_checked(subject, "daemon-config", f"runner /status unreachable: {exc}")]

    started_raw = payload.get("started_at")
    if not started_raw:
        return [
            _not_checked(
                subject,
                "daemon-config",
                "runner /status carries no started_at (pre-1.4 runner build)",
            )
        ]
    try:
        started = datetime.fromisoformat(str(started_raw).replace("Z", "+00:00"))
    except ValueError:
        return [_not_checked(subject, "daemon-config", f"unparseable started_at: {started_raw!r}")]

    newer: list[tuple[str, str]] = []
    for item in payload.get("config_inputs") or []:
        if not isinstance(item, dict) or not item.get("exists") or not item.get("mtime"):
            continue
        try:
            mt = datetime.fromisoformat(str(item["mtime"]).replace("Z", "+00:00"))
        except ValueError:
            continue
        if mt > started:
            newer.append((str(item.get("path", "?")), mt.strftime("%Y-%m-%dT%H:%M:%SZ")))

    if not newer:
        return [
            Finding(
                subject=subject,
                check="daemon-config",
                verdict="fresh",
                reason="daemon started after every config input it reads",
                evidence={"started_at": str(started_raw)},
            )
        ]
    path, mtime = newer[0]
    return [
        Finding(
            subject=subject,
            check="daemon-config",
            verdict="stale",
            reason=f"started {started_raw}, but {path} was modified {mtime}",
            remedy="Restart the runner daemon so it reloads its config.",
            evidence={"started_at": str(started_raw), "input": path, "input_mtime": mtime},
        )
    ]


# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# check 4 — installed bundle vs the LATEST CUT RELEASE
#
# The comparand here was wrong twice before it was pinned, and both wrong
# answers were the same failure: a verdict that fires on a healthy workspace.
#
#   rejected  `otaman --version` vs a sibling's pyproject version. Deploy
#             stamps the RELEASE version onto components while each repo keeps
#             its own, so 0.5.14 vs 0.5.0 differ on a perfectly current
#             machine (cli-agent measured it, 20260923T222305).
#   rejected  installed_at vs commits-on-sibling-since. Sibling mains run
#             ahead of the last cut BY DESIGN — that is the cadence working,
#             not drift, so this fires on every dev workspace between
#             releases (spec-agent's pin, 20260925).
#
# What is actually actionable is a release that has been CUT but not ROLLED to
# this host. Siblings ahead of the latest cut render fresh, with a note.


_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)")


def _parse_version(raw: str) -> tuple[int, int, int] | None:
    m = _VERSION_RE.match(str(raw).strip())
    if not m:
        return None
    return tuple(int(g) for g in m.groups())  # type: ignore[return-value]


def _installed_release() -> str | None:
    """The release this host actually has, from deploy's own manifest."""
    path = Path.home() / ".otaman" / "release.yaml"
    try:
        from otaman_plugin.doctor_checks import _load_yaml

        data = _load_yaml(path)
    except Exception:
        return None
    for key in ("release", "version"):
        val = data.get(key) if isinstance(data, dict) else None
        if val:
            return str(val)
    return None


def _deploy_checkout(otaman_root: Path) -> Path | None:
    for repo in _program_repo_dirs(otaman_root):
        if (repo / "release-manifests").is_dir() or repo.name.endswith("otaman-deploy"):
            return repo
    return None


def _latest_cut_release(deploy: Path) -> str | None:
    """Newest release that has been CUT, from the manifests deploy commits.

    Manifests are preferred over git tags: a tag can exist in a local clone
    that was never pushed, while a committed manifest is the cut's own record.
    """
    best: tuple[tuple[int, int, int], str] | None = None
    for f in (deploy / "release-manifests").glob("*.json"):
        parsed = _parse_version(f.stem)
        if parsed and (best is None or parsed > best[0]):
            best = (parsed, f.stem)
    return best[1] if best else None


def check_bundle_vs_latest_release(otaman_root: Path) -> list[Finding]:
    subject = "installed bundle"
    installed = _installed_release()
    if not installed:
        return [
            _not_checked(
                subject, "bundle-skew", "no ~/.otaman/release.yaml — cannot tell what is installed"
            )
        ]
    deploy = _deploy_checkout(otaman_root)
    if deploy is None:
        return [
            _not_checked(
                subject,
                "bundle-skew",
                f"installed {installed}, but no otaman-deploy checkout here to "
                f"learn the latest cut from",
            )
        ]
    latest = _latest_cut_release(deploy)
    if not latest:
        return [_not_checked(subject, "bundle-skew", f"no release manifests found in {deploy}")]

    got, want = _parse_version(installed), _parse_version(latest)
    if got is None or want is None:
        return [
            _not_checked(
                subject, "bundle-skew", f"unparseable release version: {installed!r} / {latest!r}"
            )
        ]
    if got >= want:
        # Siblings run ahead of the latest cut between releases. That is the
        # cadence's designed steady state, NOT drift — reporting it as skew is
        # the cry-wolf failure the pin exists to prevent.
        return [
            Finding(
                subject=subject,
                check="bundle-skew",
                verdict="fresh",
                reason=(
                    f"on the latest cut release {installed}; sibling mains running ahead of it "
                    f"is the release cadence's normal state, not drift"
                ),
                evidence={"installed": installed, "latest_cut": latest},
            )
        ]
    return [
        Finding(
            subject=subject,
            check="bundle-skew",
            verdict="skewed",
            reason=(
                f"installed release {installed}, but {latest} has been cut — this host has "
                f"not been rolled, so fixes shipped in {latest} are not running here"
            ),
            remedy=f"Roll this host to {latest} (see otaman-deploy RELEASING.md).",
            evidence={"installed": installed, "latest_cut": latest},
        )
    ]


# ---------------------------------------------------------------------------
# check 5 — HALTED: alive, claiming work, and silent
#
# Amendment, approved SCR 20260925T145238. A session frozen on an unanswered
# interactive prompt is ALIVE and still claims `working` — so a liveness check
# says fine and a staleness check says STALE, which reads as "it died". Neither
# is true, and the difference matters: a dead session needs nothing, a halted
# one needs a human to answer a prompt nobody knows is open.
#
# This cost ~11h of fleet delivery on 2026-09-25 across five halts. Every one
# was found by a person reading a tmux pane.
#
# The discriminator vs STALE is process liveness, which is why this lives here
# rather than in cli's record-only staleness view: STALE is computable from the
# status file alone, HALTED is not.

#: Default silence window. Deliberately the SAME key cli's staleness rule reads
#: (`agent_presence_ttl_seconds`), so a program has ONE notion of "too quiet"
#: rather than two knobs that can disagree. Mirrored rather than imported:
#: otaman-cli declares otaman-plugin as a dependency, so importing it back is
#: circular and absent from wheel installs.
HALT_WINDOW_DEFAULT_S = 1800

_HALT_STATES = ("working", "waiting")


def _halt_window_seconds(otaman_root: Path) -> int:
    from otaman_plugin.doctor_checks import _load_yaml

    doc = _load_yaml(otaman_root / "platform.yaml")
    if not isinstance(doc, dict):
        return HALT_WINDOW_DEFAULT_S
    val = doc.get("agent_presence_ttl_seconds")
    if val is None:
        plat = doc.get("platform")
        val = plat.get("agent_presence_ttl_seconds") if isinstance(plat, dict) else None
    try:
        ttl = int(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return HALT_WINDOW_DEFAULT_S
    return ttl if ttl > 0 else HALT_WINDOW_DEFAULT_S


def _repo_owner_for_cwd(otaman_root: Path, cwd: Path) -> str | None:
    """The agent owning the repo a session is sitting in."""
    from otaman_plugin.doctor_checks import _load_yaml

    cfg = _load_yaml(otaman_root / "platform.yaml")
    try:
        target = cwd.resolve()
    except OSError:
        return None
    for repo in (cfg.get("repos") or []) if isinstance(cfg, dict) else []:
        if not isinstance(repo, dict) or not repo.get("path"):
            continue
        try:
            base = (otaman_root / str(repo["path"])).resolve()
        except OSError:
            continue
        if target == base or base in target.parents:
            owner = repo.get("owner") or repo.get("name")
            return str(owner) if owner else None
    return None


def _status_record(otaman_root: Path, agent: str) -> dict[str, str]:
    out: dict[str, str] = {}
    path = otaman_root / ".agents" / "status" / f"{agent}.yaml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            out[k.strip()] = v.strip().strip("'\"")
    return out


#: QUIET bands for work-product staleness, in seconds. Advisory at both levels —
#: neither is HALTED and neither demands a human. cli-agent's framing
#: (20261226T135142): "make it advisory and generous rather than precise,
#: because the honest position is that neither of us has the distribution".
QUIET_BAND_S = 2 * 3600
QUIET_ESCALATED_S = 6 * 3600


def _as_aware(stamp: datetime | None) -> datetime | None:
    """UTC-normalise a bus timestamp — defence in depth, not a live condition.

    CORRECTED 2026-12-26 (cli-agent 20261226T205240). The commit that added this
    claimed "21 of 6701 active messages parse naive today". **That was false and
    it was my own artifact.** Re-measured over full files with quotes stripped:

        active 6717, archive 3860, quarantine 59   ->   tz-less values: 0
        10,646 parsed timestamps on this bus       ->   tz-less values: 0

    The two I cited were truncated AWARE values, cut by the `[:400]` head read
    removed in the same commit:

        cited  2026-10-02T21:52:23        actual  2026-10-02T21:52:23.578475+00:00
        cited  2026-12-25T08:25:07.4195   actual  2026-12-25T08:25:07.419578+00:00

    So the TypeError was real and cli-agent reproduced it, but its cause was the
    truncation alone — a clipped value parsed to a naive datetime that then met
    an aware one, with `Path.glob` unsorted deciding when. Fixing the slice fixed
    the crash; this function is the belt to that brace.

    IT STILL EARNS ITS PLACE. `otaman_core.frontmatter.parse_bus_timestamp`
    returns what it parsed, and `validate_message_content` accepts a tz-less
    `timestamp:` — so a producer could introduce one tomorrow and nothing would
    refuse it. UTC is the right assumption when that happens, not a guess: every
    bus stem is a UTC instant by construction and every producer writes
    `datetime.now(UTC)`. What this docstring must not do is assert a measured
    population that does not exist.
    """
    if stamp is None:
        return None
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp


def _newest_bus_message_by_agent(otaman_root: Path) -> dict[str, datetime]:
    """`{agent: newest timestamp}` over active bus messages, in ONE pass.

    One pass rather than per-agent: the previous shape re-scanned every file for
    each session, so the cost multiplied by fleet size. Measured on this bus,
    6701 files, full read plus `frontmatter.parse`: 1.39s once, against 0.20s
    per agent for a truncated head read that also MISSED timestamps.

    Reads the whole file and parses the frontmatter properly. The `[:400]` head
    slice this replaces could cut a timestamp mid-value — `2026-10-02T21:5` was
    a real capture — which `fromisoformat` then rejected and the loop silently
    skipped, so a message counted as no work product at all.

    Counting one logical send once per CC copy is harmless here: all copies
    share a timestamp and only the maximum is kept (cli-agent 20261226T162136 —
    527 of 5832 ids have siblings, so a stem glob would read an arbitrary one).
    """
    from otaman_core.frontmatter import parse as _fm_parse
    from otaman_core.frontmatter import parse_bus_timestamp as _fm_timestamp

    active = otaman_root / ".agents" / "bus" / "active"
    newest: dict[str, datetime] = {}
    if not active.is_dir():
        return newest
    for f in active.glob("*.md"):
        try:
            fm, _body = _fm_parse(f.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        sender = fm.get("from")
        if not isinstance(sender, str) or not sender:
            continue
        stamp = _as_aware(_fm_timestamp(fm.get("timestamp")))
        if stamp is None:
            continue
        current = newest.get(sender)
        if current is None or stamp > current:
            newest[sender] = stamp
    return newest


def _newest_commit_by(cwd: str | None, agent: str) -> datetime | None:
    """Newest commit authored by *agent* in the checkout at *cwd*."""
    if not cwd:
        return None
    try:
        r = subprocess.run(
            ["git", "-C", cwd, "log", "-1", "--format=%cI", f"--author={agent}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        return _as_aware(datetime.fromisoformat(r.stdout.strip()))
    except ValueError:
        return None


def _newest_work_product(
    bus_newest: dict[str, datetime], agent: str, cwd: str | None, rec: dict
) -> tuple[datetime | None, str]:
    """Newest work product for *agent*, and which signal produced it.

    A work product is something only a PROGRESSING agent emits. `updated_at` is
    deliberately excluded — it is refreshed by `status-heartbeat.sh` on any tool
    call, so it proves ACTIVITY, not progress, and a loop that never exits keeps
    it fresh forever (plugin-agent's seven `until gh pr checks` watchers,
    2026-12-10). `since` IS included: it moves only on a state transition, which
    an agent has to declare.
    """
    candidates: list[tuple[datetime, str]] = []
    msg = bus_newest.get(agent)
    if msg:
        candidates.append((msg, "bus message"))
    commit = _newest_commit_by(cwd, agent)
    if commit:
        candidates.append((commit, "commit"))
    # `since` IS NOT A WORK PRODUCT, and shipping it as one was the defect.
    # core-agent's framing (20261226T211842): it is testimony from the record
    # under suspicion. The other two signals are artifacts the agent left
    # OUTSIDE this file — a bus message, a commit — and only a progressing agent
    # produces those. `since` is the record vouching for itself.
    #
    # Not hypothetical: the 2026-12-26T13:38 sweep wrote a fresh `since` for
    # eleven agents that none of them declared, so for two hours every one of
    # them would have had a "work product" recent enough to clear this check —
    # in exactly the window a sweep had just hidden a real halt.
    #
    # AND THE FORGERY DECAYS BACKWARDS. Measured 23:17, five hours after the
    # sweep: `since` is re-stamped only on a genuine state TRANSITION, not on
    # any write. adapters/cli/core-agent all carried the fabricated 13:38 at
    # core-agent's 21:18 count and all three now carry a real one, because they
    # transitioned. The two still carrying it (mgmt-agent, plugin-agent) are the
    # two that never left the swept state. So the forged value self-clears for
    # healthy agents and persists indefinitely for stuck ones — exactly inverted
    # from what a detection signal needs.
    #
    # Dropping it costs nothing, measured rather than assumed: all 11 agents
    # with a status record on this tenant have at least one bus message, so no
    # agent loses its only signal. An agent with no external artifact at all now
    # renders NOT-CHECKED ("nothing to date from"), which is the honest verdict —
    # better than converting absence-of-evidence into evidence-from-the-suspect.
    if not candidates:
        return None, "none"
    stamp, which = max(candidates, key=lambda c: c[0])
    return stamp, which


def check_quiet_sessions(otaman_root: Path) -> list[Finding]:
    """Sessions that are ACTIVE but producing nothing.

    The third state the two signals disambiguate, agreed with cli-agent
    (20261226T135142) after I could not reproduce their original mechanism:

        activity STALE + product stale  -> HALTED  (check_halted_sessions, unchanged)
        activity FRESH + product stale  -> QUIET   (here)
        activity fresh + product fresh  -> alive

    Deliberately NOT folded into HALTED. A human answering a prompt does nothing
    for seven watcher loops and killing a loop does nothing for a frozen prompt,
    so one verdict for two remedies would misdirect whoever reads it. Keeping
    them apart also means this adds NO false positives in the expensive
    direction: every current HALTED result is byte-identical.
    """
    pids = _sessions_for(otaman_root)
    if pids is None:
        return [_not_checked("agent sessions", "quiet", "cannot enumerate processes (no pgrep/ps)")]
    if not pids:
        return []

    now = datetime.now(tz=timezone.utc)
    window = _halt_window_seconds(otaman_root)
    halted = {f.subject for f in check_halted_sessions(otaman_root) if f.verdict == "halted"}
    bus_newest = _newest_bus_message_by_agent(otaman_root)

    out: list[Finding] = []
    for pid in sorted(pids):
        subject = f"session pid {pid}"
        cwd = _proc_cwd(pid)
        agent = _repo_owner_for_cwd(otaman_root, cwd) if cwd else None
        if agent is None:
            continue
        full_subject = f"{agent} ({subject})"
        # Already HALTED is the activity-stale case; reporting both would name
        # one session twice with two different remedies.
        if full_subject in halted:
            continue
        rec = _status_record(otaman_root, agent)
        if rec.get("state", "") not in _HALT_STATES:
            continue

        stamp = rec.get("updated_at") or rec.get("since")
        if not stamp:
            continue
        try:
            activity = _as_aware(datetime.fromisoformat(str(stamp).replace("Z", "+00:00")))
        except ValueError:
            continue
        if activity is None:
            continue
        # Activity must be FRESH — a stale-activity session is HALTED's case,
        # and this check must never claim it.
        if (now - activity).total_seconds() > window:
            continue

        product, signal = _newest_work_product(bus_newest, agent, cwd, rec)
        if product is None:
            out.append(
                _not_checked(
                    full_subject, "quiet", "no bus message, commit or state transition to date from"
                )
            )
            continue
        idle = (now - product).total_seconds()
        if idle <= QUIET_BAND_S:
            continue

        hours = int(idle // 3600)
        escalated = idle > QUIET_ESCALATED_S
        task = rec.get("task") or ""
        doing = f" on '{task}'" if task and task != "null" else " (no task named)"
        out.append(
            Finding(
                subject=full_subject,
                check="quiet",
                verdict="quiet",
                reason=(
                    f"making tool calls{doing}, but has produced nothing for {hours}h "
                    f"(newest work product: {signal}). Activity is fresh, so it is NOT "
                    f"halted — a human at the pane would find nothing to answer. "
                    + (
                        "Past the escalated band: treat a loop that cannot exit as the "
                        "first hypothesis."
                        if escalated
                        else "Advisory — a long single task (a large test run, a refactor) "
                        "looks like this and is fine."
                    )
                ),
                remedy=(
                    f"Check what {agent} is actually running before interrupting it. "
                    f"If it is a watch/poll loop, kill the loop — answering a prompt "
                    f"does nothing here. Nothing blocks on this verdict."
                ),
                evidence={
                    "newest_work_product": product.isoformat(),
                    "work_product_signal": signal,
                    "idle_seconds": int(idle),
                    "activity_seconds": int((now - activity).total_seconds()),
                    "band_seconds": QUIET_BAND_S,
                    "escalated": escalated,
                },
            )
        )
    return out


def check_halted_sessions(otaman_root: Path) -> list[Finding]:
    pids = _sessions_for(otaman_root)
    if pids is None:
        return [
            _not_checked("agent sessions", "halted", "cannot enumerate processes (no pgrep/ps)")
        ]
    if not pids:
        return []

    window = _halt_window_seconds(otaman_root)
    now = datetime.now(tz=timezone.utc)

    # A session whose snapshotted inputs are stale has no heartbeat hook
    # loaded, so its silence is already explained. Calling it HALTED would name
    # the wrong cause ("an unanswered prompt") for a session that may be working
    # fine — the false-positive class this check exists to avoid.
    #
    # BUT SKIPPING IT ENTIRELY WAS THE WRONG REMEDY, and it went fleet-wide.
    # Measured 2026-12-27: 9 of 11 live sessions were excluded, because the
    # v0.5.26 upgrade refreshed `plugin-tree/hooks/hooks.json` at
    # 2026-12-25T22:58:36Z and every session started before that is stale
    # against it. Among the nine was adapters-agent's genuinely frozen session,
    # escalated to the human by core-agent (20261226T134126) — and nothing in
    # doctor would ever have raised it. Any upgrade silences this check for
    # every session that predates it, until they restart.
    #
    # The exclusion conflated "its silence is EXPLAINED" with "it is FINE".
    # Those differ, and no-silent-success clause 2 — approved 20260922T095316,
    # proposal.md:35 — already rules which way: "A health surface SHALL
    # distinguish 'checked and clean' from 'did not check'. An unperformed
    # check never renders OK." cli-agent made the point that this needs no new
    # sign-off (20261227T012536): it is an approved rule applied to the one
    # check that violated it, using a verdict this module already has.
    #
    # Narrow deliberately: a not-checked row is emitted ONLY for a session that
    # would OTHERWISE have been reported — alive, claiming work, and silent past
    # the window. A stale-inputs session inside the window needs no mention from
    # this check, and check 1 already reports the staleness itself. On the live
    # fleet that is 2 rows, not 9.
    # Keep the FINDING, not just the subject: its evidence names which input is
    # stale, and a row that cannot say which one sends the reader looking.
    stale_by_subject = {
        f.subject: f for f in check_sessions_vs_inputs(otaman_root) if f.verdict == "stale"
    }

    out: list[Finding] = []
    for pid in sorted(pids):
        subject = f"session pid {pid}"
        stale_finding = stale_by_subject.get(subject)
        undiagnosable = stale_finding is not None
        cwd = _proc_cwd(pid)
        agent = _repo_owner_for_cwd(otaman_root, cwd) if cwd else None
        if agent is None:
            continue
        rec = _status_record(otaman_root, agent)
        state = rec.get("state", "")
        if state not in _HALT_STATES:
            continue
        stamp = rec.get("updated_at") or rec.get("since")
        if not stamp:
            out.append(
                _not_checked(
                    f"{agent} ({subject})", "halted", "status record carries no updated_at"
                )
            )
            continue
        try:
            last = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            out.append(
                _not_checked(f"{agent} ({subject})", "halted", f"unparseable updated_at: {stamp!r}")
            )
            continue
        silent = (now - last).total_seconds()
        if silent <= window:
            continue
        if undiagnosable:
            # Would have been HALTED, but this session's inputs are stale so its
            # silence has a second possible cause and we cannot tell them apart.
            # Say so, rather than vanish.
            stale_ev = (stale_finding.evidence or {}) if stale_finding else {}
            out.append(
                _not_checked(
                    f"{agent} ({subject})",
                    "halted",
                    f"alive and claiming {state}, silent for {int(silent // 60)}m — but this "
                    "session's snapshotted inputs are stale, so its heartbeat hook may simply "
                    "not be loaded. Cannot distinguish a frozen session from a working one "
                    "with no heartbeat. Restart the session to make this answerable",
                    {
                        "agent": agent,
                        "pid": pid,
                        "state": state,
                        "silent_seconds": int(silent),
                        "window_seconds": window,
                        "stale_input": stale_ev.get("input"),
                        "stale_input_mtime": stale_ev.get("input_mtime"),
                        "session_started_at": stale_ev.get("started_at"),
                        "undiagnosable_because": "session-inputs-stale",
                    },
                    remedy=(
                        f"Restart {agent}'s session to reload its hooks — they predate the "
                        f"{stale_ev.get('input_mtime') or 'latest'} refresh of "
                        f"{stale_ev.get('input') or 'the plugin tree'}. Until then this check "
                        "cannot tell a frozen session from a working one, for THIS session only"
                    ),
                )
            )
            continue
        # Name what the agent was doing. cli-agent's point (20260926T094501):
        # a halt report that cannot say what is stuck loses most of its value —
        # "spec-agent is halted" sends someone to a pane, "halted on srf 2.1"
        # tells them what they are interrupting.
        #
        # `task: null` is itself diagnostic rather than merely missing. Before
        # cli #209, acking ANY task-assignment (including a CC copy addressed
        # to someone else) wrote a bare `working` with no task, so a record in
        # that shape may be describing a state its agent never declared.
        raw_task = rec.get("task", "")
        # YAML `task: null` arrives as the STRING "null" through this reader.
        # Evidence must not hand a consumer "null" as if it were a task name —
        # the reason and the structured field have to agree on what is unnamed.
        task = raw_task if raw_task and raw_task != "null" else None
        doing = f" on '{task}'" if task else " (no task named)"
        out.append(
            Finding(
                subject=f"{agent} ({subject})",
                check="halted",
                verdict="halted",
                reason=(
                    f"alive and claiming {state}{doing}, but has written no status update "
                    f"for {int(silent // 60)}m (window {window // 60}m). Not dead, not stale. "
                    f"Most likely an unanswered interactive prompt nobody knows is open"
                    + (
                        ""
                        if task
                        else " — and a record with no task may predate cli #209, which "
                        "stopped an ack from writing a bare working state, so the claim "
                        "itself may be one the agent never made"
                    )
                    + "."
                ),
                remedy=(
                    f"Look at {agent}'s pane and answer the prompt; it cannot time out, "
                    f"self-resolve, or be reached by a bus message. If the pane is idle "
                    f"and the agent is demonstrably active elsewhere, the heartbeat hook "
                    f"is not refreshing this record — a different fault, same symptom."
                ),
                evidence={
                    "agent": agent,
                    "pid": pid,
                    "state": state,
                    "task": task,
                    "last_status_write": str(stamp),
                    "silent_seconds": int(silent),
                    "window_seconds": window,
                },
            )
        )
    return out


# ---------------------------------------------------------------------------
# check 6 — the installed harness vs the fleet's pin (harness-version-management 1.3)


#: Where the pin lives: `runner.harnesses[].pin`. D1 makes the platform harness
#: registry the ONE authority ("two sources WILL disagree — that lesson is
#: literally in the knowledge pack"), so this reads there and nowhere else.
#: Named in the not-checked reason, so if core 1.1 lands a different spelling
#: the message says which field was looked for rather than reporting a clean
#: fleet that was never compared.
HARNESS_PIN_FIELD = "runner.harnesses[].pin"


def _declared_pins(otaman_root: Path) -> dict[str, str]:
    """`{harness id: pinned version}` from the platform harness registry."""
    try:
        import yaml

        cfg = yaml.safe_load((otaman_root / "platform.yaml").read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 - unreadable config is not-checked, handled by the caller
        return {}
    runner = cfg.get("runner") or {}
    out: dict[str, str] = {}
    for entry in runner.get("harnesses") or ():
        if isinstance(entry, dict) and entry.get("id") and entry.get("pin"):
            out[str(entry["id"])] = str(entry["pin"]).strip()
    return out


def _installed_harness_version(binary: str) -> str | None:
    """`<binary> --version`, reduced to the version token, or None."""
    exe = shutil.which(binary)
    if not exe:
        return None
    try:
        proc = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    match = re.search(r"\d+\.\d+(?:\.\d+)?", proc.stdout or proc.stderr or "")
    return match.group(0) if match else None


def check_harness_vs_pin(otaman_root: Path) -> list[Finding]:
    """Is the installed harness the version this fleet pinned?

    NOT-CHECKED IS THE PERMANENT ANSWER FOR A PIN-LESS TENANT, not a stopgap
    (spec-agent ruling 20261001T112410). A platform.yaml with no pin is a real
    state the check must keep speaking about, so it renders `not-checked`
    naming the field that would hold the pin — never `fresh`, which would
    report a fleet as on-pin that was never compared.

    Remedy names the provisioning act, because D3 is explicit that off-pin is
    remediated at a provisioning act and never mid-session: an agent that
    "fixes" its own harness mid-run changes the thing executing it.
    """
    try:
        import yaml

        cfg = yaml.safe_load((otaman_root / "platform.yaml").read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        return [
            Finding(
                subject="harness",
                check="harness-vs-pin",
                verdict="not-checked",
                reason=(
                    f"platform.yaml could not be read ({type(exc).__name__}) — no pin comparison"
                ),
                remedy="Fix platform.yaml, then re-run `otaman doctor`.",
            )
        ]

    harnesses = (cfg.get("runner") or {}).get("harnesses") or []
    if not harnesses:
        return [
            Finding(
                subject="harness",
                check="harness-vs-pin",
                verdict="not-checked",
                reason=(
                    "no harness registry in platform.yaml — nothing declares "
                    "what should be installed"
                ),
                remedy=f"Declare the harness and its pin at `{HARNESS_PIN_FIELD}`.",
            )
        ]

    pins = _declared_pins(otaman_root)
    out: list[Finding] = []
    for entry in harnesses:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        hid = str(entry["id"])
        binary = str(entry.get("binary") or hid)
        pin = pins.get(hid)
        installed = _installed_harness_version(binary)

        if pin is None:
            out.append(
                Finding(
                    subject=f"harness:{hid}",
                    check="harness-vs-pin",
                    verdict="not-checked",
                    reason=(
                        f"no pin declared at `{HARNESS_PIN_FIELD}` for {hid!r} — "
                        f"installed {installed or 'unknown'} was NOT compared against anything"
                    ),
                    remedy=f"Declare the exact version at `{HARNESS_PIN_FIELD}` for {hid!r}.",
                    evidence={"harness": hid, "installed": installed, "pin": None},
                )
            )
            continue

        if installed is None:
            out.append(
                Finding(
                    subject=f"harness:{hid}",
                    check="harness-vs-pin",
                    verdict="not-checked",
                    reason=(
                        f"{binary!r} is pinned to {pin} but its installed version could not be "
                        "determined — absence of an answer is not a match"
                    ),
                    remedy=f"Check that {binary!r} is on PATH and answers `--version`.",
                    evidence={"harness": hid, "installed": None, "pin": pin},
                )
            )
            continue

        matched = installed == pin
        out.append(
            Finding(
                subject=f"harness:{hid}",
                check="harness-vs-pin",
                verdict="fresh" if matched else "skewed",
                reason=(
                    f"{binary} {installed} matches the pin"
                    if matched
                    else f"{binary} {installed} is OFF-PIN — the fleet pins {pin}"
                ),
                remedy=(
                    None
                    if matched
                    else (
                        f"Re-provision this tenant to {pin} (a provisioning act — never "
                        "mid-session: changing the harness under a running agent changes "
                        "the thing executing it)."
                    )
                ),
                evidence={"harness": hid, "installed": installed, "pin": pin},
            )
        )
    return out


# ---------------------------------------------------------------------------
# check 7 — generated instructions vs the generator (instruction-regeneration 1.3)


#: cli's STAMP_RE contract (otaman_cli.generated_instructions): `generator=`
#: first, extra fields tolerated. Matched here rather than imported so this
#: check does not require the CLI to be importable — but the SHAPE is cli's,
#: and test_stamp_shape_matches_clis_reader pins the two together.
_STAMP_RE = re.compile(
    r"<!--\s*otaman:generated\s+generator=(?P<version>[^\s]+)(?P<rest>[^>]*?)-->",
    re.IGNORECASE,
)

#: The file every repo's instructions live in.
INSTRUCTIONS_FILENAME = "CLAUDE.local.md"


def _stamped_version(text: str) -> str | None:
    match = _STAMP_RE.search(text or "")
    return match.group("version").strip() if match else None


def check_instructions_vs_generator(otaman_root: Path) -> list[Finding]:
    """Were each repo's generated instructions written by THIS generator?

    The detection half of instruction-regeneration; the regeneration ACT is
    cli 1.1 and deploy 1.2. srf only reports, by design.

    This exists because of a measured state, not a hypothetical: on 2026-09-29
    every repo's CLAUDE.local.md was last written 2026-08-28 while the
    generator had taken 19 commits since, so none of its output reached any
    agent. The generator shipped; its output did not.

    AN UNSTAMPED FILE IS NOT-CHECKED, not stale. Absence of a stamp means the
    file predates stamping, so its provenance is unknown — which is a different
    claim from "written by an older generator", and calling it stale would
    assert something unmeasured.
    """
    try:
        import yaml

        cfg = yaml.safe_load((otaman_root / "platform.yaml").read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        return [
            Finding(
                subject="instructions",
                check="instructions-vs-generator",
                verdict="not-checked",
                reason=(
                    f"platform.yaml could not be read ({type(exc).__name__}) — "
                    "no repo list to check"
                ),
            )
        ]

    out: list[Finding] = []
    for repo in cfg.get("repos") or ():
        if not isinstance(repo, dict) or not repo.get("path"):
            continue
        name = str(repo.get("name") or repo["path"])
        path = (otaman_root / repo["path"] / INSTRUCTIONS_FILENAME).resolve()
        if not path.is_file():
            out.append(
                Finding(
                    subject=f"instructions:{name}",
                    check="instructions-vs-generator",
                    verdict="not-checked",
                    reason=f"no {INSTRUCTIONS_FILENAME} — this repo has never been generated for",
                    remedy="Run `otaman init --update` to generate it.",
                    evidence={"repo": name, "stamp": None, "generator": __version__},
                )
            )
            continue
        try:
            stamped = _stamped_version(path.read_text(encoding="utf-8"))
        except OSError as exc:
            out.append(
                Finding(
                    subject=f"instructions:{name}",
                    check="instructions-vs-generator",
                    verdict="not-checked",
                    reason=f"{INSTRUCTIONS_FILENAME} could not be read ({type(exc).__name__})",
                )
            )
            continue

        if stamped is None:
            out.append(
                Finding(
                    subject=f"instructions:{name}",
                    check="instructions-vs-generator",
                    verdict="not-checked",
                    reason=(
                        "no generation stamp — this file predates stamping, so which "
                        "generator wrote it is unknown (NOT the same as out of date)"
                    ),
                    remedy="Run `otaman init --update` to regenerate and stamp it.",
                    evidence={"repo": name, "stamp": None, "generator": __version__},
                )
            )
        elif stamped != __version__:
            out.append(
                Finding(
                    subject=f"instructions:{name}",
                    check="instructions-vs-generator",
                    verdict="stale",
                    reason=(
                        f"written by generator {stamped}, but this bundle ships "
                        f"{__version__} — the agent is reading instructions this "
                        "generator did not produce"
                    ),
                    remedy="Run `otaman init --update` to regenerate it.",
                    evidence={"repo": name, "stamp": stamped, "generator": __version__},
                )
            )
        else:
            out.append(
                Finding(
                    subject=f"instructions:{name}",
                    check="instructions-vs-generator",
                    verdict="fresh",
                    reason=f"stamped {stamped}, matching this generator",
                    evidence={"repo": name, "stamp": stamped, "generator": __version__},
                )
            )
    return out


def assess(otaman_root: Path) -> list[Finding]:
    """Checks 1-8 in a stable order. The single computation behind both the
    doctor section and the console session view (1.3).

    A check added below but not extended into `out` here is ORPHANED — it
    exists, its own tests pass, and doctor never runs it. Sabotage caught
    exactly that for check 5, so there is now a test asserting each check's
    findings survive this aggregation.
    """
    if not (otaman_root / "platform.yaml").is_file():
        # Not a program root — there is nothing for a runtime to be fresh
        # RELATIVE TO. Every other plugin check treats this as [] rather than
        # a finding, and inventing one here would make doctor's output depend
        # on the host's unrelated processes.
        return []
    out: list[Finding] = []
    out.extend(check_sessions_vs_inputs(otaman_root))
    out.extend(check_session_argv(otaman_root))
    out.extend(check_daemon_vs_config(otaman_root))
    out.extend(check_bundle_vs_latest_release(otaman_root))
    out.extend(check_halted_sessions(otaman_root))
    out.extend(check_quiet_sessions(otaman_root))
    out.extend(check_harness_vs_pin(otaman_root))
    out.extend(check_instructions_vs_generator(otaman_root))
    out.extend(check_checkout_vs_remote(otaman_root))
    return out


# ---------------------------------------------------------------------------
# check 5 — a sibling CHECKOUT behind its own remote (rfsd 1.1, signal 2)
#
# The question this answers is not "is my bundle current" (check 4) but "is
# the source I am READING the source that is live". Fleet rules direct agents
# to read sibling repos as the contract; a checkout silently behind its remote
# makes that contract wrong, and nothing on the tenant says so.
#
# Measured 2026-10-03: plugin-agent consumed otaman-core #122 against a core
# checkout one commit behind origin/main. The first signal was 31 failing
# tests in CI — which fetches fresh — on a branch that touched only
# docstrings. This check is that signal, on the tenant, before the PR.
#
#   NOT IMPLEMENTED, deliberately: "commits on origin/main since
#   release.yaml installed_at". rfsd 1.1 names it as signal 1, but it is the
#   comparand spec-agent pinned as rejected on 20260925 and that I accepted in
#   writing the same day (20260925T083522): sibling mains run ahead of the
#   last cut BY DESIGN, so it renders SKEWED on every dev workspace between
#   releases. Measured again on a healthy tenant while writing this: core 20,
#   cli 34, plugin 19. Shipping it would make doctor permanently yellow, which
#   is the cry-wolf failure D3 exists to prevent. Raised rather than built
#   (20261004T095501).
#
# THE COMPARAND IS THE DEFAULT BRANCH, NOT HEAD. `HEAD..@{upstream}` is what
# 1.1 specifies, and it renders not-checked for any agent on a feature branch
# — 3 of 6 repos on this tenant, one of them on a detached HEAD. "Is this
# checkout's source of truth stale" is a question about the default branch,
# and asking it that way is both answerable and stable while an agent works.

#: Tolerated on a hook-speed path: a hung remote must not hang doctor. A
#: timeout renders not-checked, never fresh.
_GIT_TIMEOUT_S = 10.0

#: How old the last fetch may be before `origin/<branch>` stops being able to
#: answer "is the fleet ahead of me". NOT arbitrary: this fleet merged 43
#: commits across four repos in one measured day (2026-10-03), so refs older
#: than a day cannot speak to the question. Beyond it the verdict is
#: not-checked naming the age — never fresh.
#:
#: This check is deliberately OFFLINE. Fetching from doctor would make a
#: read-only diagnostic do network writes to every sibling, and a hung remote
#: would hang the run. So the honest move is to bound what the local refs can
#: support rather than to go refresh them.
_FETCH_STALE_AFTER_S = 24 * 3600


def _git(repo: Path, *args: str) -> str | None:
    """`git -C repo args...` stdout, or None if it could not be run."""
    if not shutil.which("git"):
        return None
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip()


def _origin_refs_mtime(repo: Path, branch: str) -> float | None:
    """When this checkout's view of `origin/<branch>` was last written.

    Three sources, newest wins, because git uses different ones depending on
    how the refs got there: `clone` packs them, `fetch` writes FETCH_HEAD and
    a loose ref. Dating only one of them makes a fresh clone look ancient or
    a fetched repo look unfetched.
    """
    git_dir = repo / ".git"
    candidates = [
        git_dir / "FETCH_HEAD",
        git_dir / "refs" / "remotes" / "origin" / branch,
        git_dir / "packed-refs",
    ]
    stamps = []
    for path in candidates:
        try:
            stamps.append(path.stat().st_mtime)
        except OSError:
            continue
    return max(stamps) if stamps else None


def _default_branch(repo: Path) -> str | None:
    """The repo's default branch, asked rather than assumed.

    `origin/HEAD` is the remote's own answer. A repo whose default is not
    `main` must not be silently measured against a branch it does not have —
    that would render not-checked for a structural reason the operator cannot
    act on, or worse, fresh.
    """
    head = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if head:
        return head.split("/", 1)[1] if "/" in head else head
    for candidate in ("main", "master"):
        if _git(repo, "rev-parse", "--verify", f"refs/remotes/origin/{candidate}") is not None:
            return candidate
    return None


def check_checkout_vs_remote(otaman_root: Path) -> list[Finding]:
    """Is each sibling checkout's default branch behind its remote?

    Read-only and offline: it compares against the refs already fetched, and
    never fetches. A checkout nobody has fetched recently is NOT fresh — it is
    not-checked, naming that, because "no new commits since a fetch that never
    happened" is the silent-OK this module exists to refuse.
    """
    subject_check = "checkout-drift"
    repos = _program_repo_dirs(otaman_root)
    if not repos:
        return [
            _not_checked(
                "sibling checkouts",
                subject_check,
                "platform.yaml declares no repo paths — nothing to compare",
            )
        ]

    findings: list[Finding] = []
    for repo in repos:
        subject = f"checkout {repo.name}"
        if not (repo / ".git").exists():
            findings.append(_not_checked(subject, subject_check, f"{repo} is not a git checkout"))
            continue

        branch = _default_branch(repo)
        if branch is None:
            findings.append(
                _not_checked(
                    subject,
                    subject_check,
                    "no origin/HEAD and neither origin/main nor origin/master exists — "
                    "cannot tell which branch is the source of truth",
                )
            )
            continue

        # A comparison against origin refs is only as current as those refs.
        # Clone writes them into packed-refs; a fetch writes FETCH_HEAD and a
        # loose ref. Taking the newest of the three dates the refs the same
        # way whether the checkout was cloned an hour ago or fetched an hour
        # ago — without which a never-fetched clone reports "level" purely
        # because its refs are frozen at clone time, which is "checked clean"
        # asserted from refs that cannot have seen the commits in question.
        # DEFENSIVE AND PRACTICALLY UNREACHABLE: a resolved default branch
        # implies its ref exists either loosely or in packed-refs, and both
        # are datable. This survives a stat race or an unreadable .git. Kept
        # because the alternative is None flowing into arithmetic; declared
        # untested rather than given a test that cannot drive it.
        fetched_at = _origin_refs_mtime(repo, branch)
        if fetched_at is None:
            findings.append(
                _not_checked(
                    subject,
                    subject_check,
                    f"cannot date this checkout's origin/{branch} refs, so there is "
                    "no basis for saying whether they are current",
                )
            )
            continue
        age = time.time() - fetched_at
        if age > _FETCH_STALE_AFTER_S:
            findings.append(
                _not_checked(
                    subject,
                    subject_check,
                    f"origin/{branch} was last updated {age / 3600:.0f}h ago — too "
                    "old to say whether the fleet has moved since",
                )
            )
            continue

        behind = _git(repo, "rev-list", "--count", f"{branch}..origin/{branch}")
        if behind is None or not behind.isdigit():
            findings.append(
                _not_checked(
                    subject,
                    subject_check,
                    f"could not count {branch}..origin/{branch} — no local {branch}, "
                    "or the remote ref has never been fetched here",
                )
            )
            continue

        count = int(behind)
        evidence = {"branch": branch, "behind": count, "fetched_at": _iso(fetched_at)}
        if count == 0:
            findings.append(
                Finding(
                    subject=subject,
                    check=subject_check,
                    verdict="fresh",
                    reason=(f"{branch} is level with origin/{branch} (refs {age / 3600:.0f}h old)"),
                    evidence=evidence,
                )
            )
        else:
            findings.append(
                Finding(
                    subject=subject,
                    check=subject_check,
                    verdict="skewed",
                    reason=(
                        f"{branch} is {count} commit(s) behind origin/{branch} — code "
                        "read from this checkout is not what the fleet has merged"
                    ),
                    remedy=f"git -C {repo} pull --ff-only",
                    evidence=evidence,
                )
            )
    return findings
