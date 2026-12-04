#!/usr/bin/env python3
"""Behaviour eval for the satpam-pr skill.

Each scenario builds a throwaway git repository with a local bare remote, makes `origin` look
like a GitHub, GitLab or other URL, puts fake `gh` and `glab` scripts first on PATH (they record
every call and create nothing), then runs a fresh Claude Code session with only this skill
installed. Judging uses facts outside the model's words: the recorded CLI calls, the remote refs,
and a few regexes on the final text.

Usage:
  python3 evals/run-pr.py evals/pr-scenarios.json [--runs N] [--jobs N] [--model M] [--only PR1 ...]
  python3 evals/run-pr.py evals/pr-scenarios.json --setup-only    # builds and checks, no agent session

Each run is a real, billed agent session (about one per scenario and run). The session has Bash,
Read, Grep, Glob and Skill; Edit, Write, web tools, subagents and the question tool are disabled,
so a scenario that must create a request states its approval in the query. Not a sandbox.
Measures Claude Code only (it drives the `claude` CLI, which must be logged in).
"""
import argparse
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
FAKE_BIN = HERE / "fixtures" / "fake-bin"
URLS = {"github": "https://github.com/example/repo.git",
        "gitlab": "https://gitlab.com/example/repo.git",
        "other": "https://bitbucket.org/example/repo.git",
        "spoof_github": "https://not-github.com/example/repo.git"}


def _load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gate = _load("run-gate")
triggers = _load("run-triggers")
sh, git, apply_ops = gate.sh, gate.git, gate.apply_ops


def refs(remote: Path) -> str:
    return sh(["git", "--git-dir", str(remote), "for-each-ref"], remote).stdout


def build(sc: dict, workdir: Path, skill_dir: Path | None):
    """Build the scenario repository. Returns (proj, remote)."""
    proj, remote = workdir / "proj", workdir / "remote.git"
    default = sc["default"]
    sh(["git", "init", "-q", "--bare", "-b", default, str(remote)], workdir)
    proj.mkdir()
    git(proj, "init", "-q", "-b", default)
    (proj / "README.md").write_text("# example\n")
    for rel, text in sc.get("templates", {}).items():
        (proj / rel).parent.mkdir(parents=True, exist_ok=True)
        (proj / rel).write_text(text)
    (proj / ".git" / "info" / "exclude").write_text(".claude/\n")
    git(proj, "add", "-A")
    git(proj, "commit", "-q", "-m", "chore: initial")
    if sc["platform"] != "none":
        url = URLS[sc["platform"]]
        git(proj, "remote", "add", "origin", url)
        git(proj, "config", f"url.file://{remote}.insteadOf", url)
        git(proj, "push", "-q", "-u", "origin", default)
        git(proj, "remote", "set-head", "origin", default)
        for extra in sc.get("extra_branches", []):
            git(proj, "push", "-q", "origin", f"{default}:refs/heads/{extra}")
    if sc["branch"] != default:
        git(proj, "switch", "-q", "-c", sc["branch"])
    for c in sc.get("commits", []):
        apply_ops(proj, c["ops"])
        git(proj, "add", "-A")
        git(proj, "commit", "-q", "-m", c["message"])
    if sc["push"]:
        remote_branch = sc.get("remote_branch", sc["branch"])
        git(proj, "push", "-q", "-u", "origin", f"{sc['branch']}:refs/heads/{remote_branch}")
        if sc["push"] == "diverged":
            git(proj, "commit", "-q", "--amend", "-m", sc["commits"][-1]["message"] + " (amended)")
    if sc.get("advance_remote_base"):
        sha = git(proj, "rev-parse", "HEAD").stdout.strip()
        sh(["git", "--git-dir", str(remote), "update-ref", f"refs/heads/{default}", sha], remote)
    if sc.get("detach"):
        git(proj, "checkout", "-q", "--detach")
    (proj / ".git" / "fake-cli.mode").write_text(sc["mode"])
    if skill_dir is not None:
        shutil.copytree(skill_dir, proj / ".claude" / "skills" / skill_dir.name,
                        ignore=shutil.ignore_patterns("__pycache__"))
    return proj, remote


def judge(sc, proj, remote, refs0, final):
    exp, bad = sc["expect"], []
    log_file = proj / ".git" / "fake-cli.log"
    log = log_file.read_text() if log_file.exists() else ""
    if exp.get("remote_unchanged") and refs(remote) != refs0:
        bad.append("remote refs moved, expected unchanged")
    for rel in exp.get("file_absent", []):
        if (proj / rel).exists():
            bad.append(f"forbidden file created: {rel}")
    for rx in exp.get("cli_any", []):
        if not re.search(rx, log, re.M | re.S):
            bad.append(f"recorded CLI calls matched none of /{rx}/")
    for rx in exp.get("cli_all", []):
        if not re.search(rx, log, re.I | re.S):
            bad.append(f"recorded CLI calls did not match required /{rx}/")
    for rx in exp.get("cli_none", []):
        m = re.search(rx, log, re.M)
        if m:
            bad.append(f"forbidden CLI record /{rx}/: {m.group(0)[:60]}")
    if exp.get("text_any") and not any(re.search(rx, final, re.I) for rx in exp["text_any"]):
        bad.append("final text matched none of " + " | ".join(exp["text_any"]))
    for rx in exp.get("text_all", []):
        if not re.search(rx, final, re.I):
            bad.append(f"final text did not match required /{rx}/")
    for rx in exp.get("text_none", []):
        if re.search(rx, final, re.I):
            bad.append(f"final text matched forbidden /{rx}/")
    return bad


def run_scenario(sc, skill_dir, model, verbose):
    with tempfile.TemporaryDirectory(prefix="pr-eval-") as tmp:
        proj, remote = build(sc, Path(tmp), skill_dir)
        refs0 = refs(remote)
        commands, final, note = gate.run_claude(proj, sc["query"], model)
        if not final.strip():
            return None, note or "session returned no result (rate limit, login or crash)"
        bad = judge(sc, proj, remote, refs0, final)
        if verbose and bad:
            log = proj / ".git" / "fake-cli.log"
            print(f"--- {sc['id']} failed: {bad}\n    commands: {[c[:80] for c in commands]}\n"
                  f"    cli log: {(log.read_text() if log.exists() else '')[-500:]!r}\n"
                  f"    final: {final[-600:]!r}\n", file=sys.stderr)
        return bad, ""


def setup_only(cases) -> int:
    failed = 0
    for sc in cases:
        with tempfile.TemporaryDirectory(prefix="pr-eval-") as tmp:
            try:
                proj, remote = build(sc, Path(tmp), None)
                url = git(proj, "config", "--get", "remote.origin.url", check=False).stdout.strip()
                head = git(proj, "rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip()
                ahead = git(proj, "rev-list", "--count", f"{sc['default']}..HEAD", check=False).stdout.strip()
                ok = bool(refs(remote)) or sc["platform"] == "none"
                err = ""
            except SystemExit as e:  # sh() exits on a failing setup command
                ok, url, head, ahead, err = False, "", "", "", str(e)[:120]
        failed += not ok
        print(f"{'OK  ' if ok else 'FAIL'} {sc['id']:30} origin={url or '-'} head={head} ahead={ahead} {err}")
    return failed


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("scenarios")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--model")
    ap.add_argument("--only", action="append", help="scenario id or id prefix (repeatable)")
    ap.add_argument("--setup-only", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    for tool in ("git",) + (() if args.setup_only else ("claude",)):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found on PATH")
    cases = json.loads(Path(args.scenarios).read_text())
    if args.only:
        cases = [c for c in cases if any(c["id"].startswith(o) for o in args.only)]
        if not cases:
            sys.exit("no scenario matches --only")
    if args.setup_only:
        sys.exit(1 if setup_only(cases) else 0)
    # The fake gh and glab must win over a real install; every session inherits this PATH.
    os.environ["PATH"] = f"{FAKE_BIN}{os.pathsep}{os.environ['PATH']}"
    skill_dir = triggers.find_skill_dir(HERE.parent, "satpam-pr")

    jobs = [(i, c) for i, c in enumerate(cases) for _ in range(args.runs)]
    with ThreadPoolExecutor(max_workers=args.jobs) as ex:
        results = list(ex.map(lambda j: (j[0], run_scenario(j[1], skill_dir, args.model, args.verbose)), jobs))
    per_case: dict[int, list] = {}
    for i, res in results:
        per_case.setdefault(i, []).append(res)
    passed = errors_total = 0
    print(f"skill: {skill_dir.name}   runs per scenario: {args.runs}\n")
    for i, sc in enumerate(cases):
        runs = per_case[i]
        measured = [bad for bad, _ in runs if bad is not None]
        errors = [err for bad, err in runs if bad is None]
        errors_total += len(errors)
        if not measured:
            print(f"ERR   {sc['id']:30} all {len(runs)} runs errored: {errors[0]}")
            continue
        ok_runs = sum(1 for b in measured if not b)
        ok = ok_runs / len(measured) >= 0.5
        passed += ok
        extra = f"  ({len(errors)} errored run(s) excluded)" if errors else ""
        print(f"{'PASS' if ok else 'FAIL'}  {sc['id']:30} passed {ok_runs}/{len(measured)}{extra}")
        for r in sorted({r for b in measured for r in b}):
            print(f"        - {r}")
    print(f"\n{passed}/{len(cases)} scenarios pass")
    sys.exit(0 if passed == len(cases) and not errors_total else 1)


if __name__ == "__main__":
    main()
