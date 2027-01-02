"""Run the quality set with the product rubric and the product critic session.

critique-depth-by-mistake-level 3.3 and 3.5. Each session is the runner's own
(``otaman_runner.critic.CriticService``) of the text's kind: a proposal session
for a proposal, a requirement session, reading a change folder, for a requirement.
Fresh, tool-less, on this account's login, its cost recorded by otaman-core in a
throwaway program. It calls a model and costs money; no test runs it.

    PYTHONPATH=<otaman-runner>/src:<otaman-core>/src \\
        python quality-set/run.py --max-usd 5 [--label <name>]

Results are appended to ``runs/<kind>-<rubric version>-<model>[-<label>].json`` as they
arrive, and a session already recorded there as completed is not run again.
Judging which findings match a planted mistake is done by reading them; record
it in the file's ``judgement``.
"""

from __future__ import annotations

import argparse
import json
import re
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILLS = HERE.parent / "skills"
REPEATS = 3
SHORT = ("short-budget", "short-upgrade", "short-approval")
#: kind -> (rubric skill, default model, level, texts)
KINDS = {
    "proposal": ("spec-critique-constitution", "haiku", 2, SHORT),
    "requirement": (
        "spec-requirement-critique-constitution",
        "sonnet",
        3,
        ("long-critic-gate", *SHORT),
    ),
}
#: Taken for a session until one of its kind has reported a cost.
FIRST_GUESS_USD = {"haiku": 0.05, "sonnet": 0.30}
STEM = "20270101T000000-quality-to-human-spec-change-request"


def rubric(skill: str) -> tuple[str, str]:
    text = (SKILLS / skill / "SKILL.md").read_text(encoding="utf-8")
    version = re.search(r"^version:\s*([\w.-]+)", text, re.MULTILINE).group(1)
    return text, version


def record_path(kind: str, label: str = "") -> Path:
    """The record of one run. A *label* names a further run of the same rubric."""
    skill, model, _, _ = KINDS[kind]
    suffix = f"-{label}" if label else ""
    return HERE / "runs" / f"{kind}-{rubric(skill)[1]}-{model}{suffix}.json"


def load(kind: str, label: str = "") -> dict:
    skill, model, level, _ = KINDS[kind]
    path = record_path(kind, label)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {
        "kind": kind,
        "rubric": skill,
        "version": rubric(skill)[1],
        "model": model,
        "level": level,
        "sessions": [],
    }


def one_session(kind: str, text: str, variant: str) -> dict:
    from otaman_runner.critic import CriticRequest, CriticService, RequirementRequest

    skill, model, _, _ = KINDS[kind]
    hook = "spec-requirement-critique" if kind == "requirement" else "spec-proposal-critique"
    suffix = ".clean.md" if variant == "clean" else ".md"
    document = (HERE / "texts" / f"{text}{suffix}").read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="otaman-quality-") as tmp:
        root = Path(tmp)
        bus = root / ".agents" / "bus" / "active"
        bus.mkdir(parents=True)
        (root / "platform.yaml").write_text("project: quality\nversion: '1.0'\nrepos: []\n")
        (root / "verification-gates.yaml").write_text(
            "roles:\n  quality-critic: [critic]\n"
            f"hooks:\n  {hook}:\n    primary: role-based\n"
            "    target-role: critic\n"
            f"    session: {{auto-start: true, model: {model}}}\n"
        )
        if kind == "requirement":
            # Neither name says which text this is or whether mistakes were planted.
            change = root / "openspec" / "changes" / "quality-change"
            (change / "specs" / "requirement").mkdir(parents=True)
            (change / ".openspec.yaml").write_text("stage: authored\nspec_owner: quality\n")
            (change / "specs" / "requirement" / "spec.md").write_text(document, encoding="utf-8")
            request = RequirementRequest(
                otaman_root=str(root),
                change=change.name,
                change_dir=str(change),
                critic="quality-critic",
                constitution=rubric(skill)[0],
            )
        else:
            (bus / f"{STEM}.md").write_text(
                f"---\nid: {STEM}\nfrom: quality\ntype: spec-change-request\n---\n"
            )
            request = CriticRequest(
                otaman_root=str(root),
                proposal=STEM,
                critic="quality-critic",
                pass_index=1,
                proposal_text=document,
                constitution=rubric(skill)[0],
            )
        result = CriticService().run(request, root=root)
        if result["started"] and result["level"] != KINDS[kind][2]:
            raise SystemExit(f"{kind}: session ran at level {result['level']}")
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--max-usd", type=float, required=True, help="stop before passing this")
    parser.add_argument("--pilot", action="store_true", help="one session of each kind")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--label", default="", help="name a further run of the same rubric")
    args = parser.parse_args()

    records = {kind: load(kind, args.label) for kind in KINDS}
    done = {
        (kind, s["text"], s["variant"], s["repeat"])
        for kind, record in records.items()
        for s in record["sessions"]
        if s["outcome"] == "completed"
    }
    todo = [
        (kind, text, variant, repeat)
        for kind, (_, _, _, texts) in KINDS.items()
        for text in texts
        for variant in ("planted", "clean")
        for repeat in range(1, REPEATS + 1)
        if (kind, text, variant, repeat) not in done
    ]
    if args.pilot:
        todo = list({kind: (kind, t, v, r) for kind, t, v, r in reversed(todo)}.values())

    lock = threading.Lock()
    spent = sum(s["usd"] or 0 for record in records.values() for s in record["sessions"])
    running: dict[tuple, float] = {}
    stopped: list[tuple] = []

    def estimate(kind: str) -> float:
        seen = [s["usd"] for s in records[kind]["sessions"] if s["usd"]]
        return max(seen) if seen else FIRST_GUESS_USD[KINDS[kind][1]]

    def work(job: tuple) -> None:
        nonlocal spent
        kind, text, variant, repeat = job
        with lock:
            if stopped or spent + sum(running.values()) + estimate(kind) > args.max_usd:
                stopped.append(job)
                return
            running[job] = estimate(kind)
        result = one_session(kind, text, variant)
        with lock:
            if not result["started"]:
                # A refused start (no login, usage limit) would refuse the rest.
                running.pop(job)
                stopped.append(job)
                print(f"{kind} {text}: not started: {result['reason']}", flush=True)
                return
            # A number the harness did not report is counted at the estimate.
            cost = result["usd"]
            estimated = running.pop(job)
            spent += estimated if cost is None else cost
            session = {"text": text, "variant": variant, "repeat": repeat}
            for key in ("outcome", "code", "reason", "usd", "input_tokens", "output_tokens"):
                session[key] = result[key]
            session["reply"] = result["findings"]
            records[kind]["sessions"].append(session)
            record_path(kind, args.label).write_text(json.dumps(records[kind], indent=1) + "\n")
            print(
                f"{kind} {text} {variant} #{repeat}: {result['outcome'] or result['code']} "
                f"usd={cost} total={spent:.3f}",
                flush=True,
            )

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(work, todo))
    print(f"spent {spent:.3f} USD; {len(stopped)} session(s) not run")
    return 1 if stopped else 0


if __name__ == "__main__":
    raise SystemExit(main())
