"""The per-repo update pipeline: scan, run openwiki, land the PR, merge, close.

All external effects go through subprocesses (git, gh, openwiki, ffc-bd) so the
worker needs no API clients beyond hatchet itself. Reliability posture comes
from the measured openwiki failure modes: fresh conversation thread per run,
expected-output verification, one retry, leftover-junk cleanup.
"""

import json
import logging
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("openwiki-worker")

WORKROOT = Path.home() / "openwiki-runner"
OPENWIKI_STATE = Path.home() / ".openwiki"
OPENWIKI_TIMEOUT_S = 45 * 60
MERGE_WAIT_S = 30 * 60

# Signatures of a failed (vs legitimately no-op) openwiki run.
ERROR_SIGNATURES = (
    "did not match expected schema",
    "Error invoking tool",
    "is required to run OpenWiki",
    "is required for non-interactive",
)


def sh(
    cmd: list[str],
    cwd: Path | None = None,
    env: dict | None = None,
    timeout: int = 300,
    check: bool = True,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        timeout=timeout,
        check=check,
        capture_output=True,
        text=True,
    )


def repo_dir(slug: str) -> Path:
    return WORKROOT / slug.replace("/", "--")


def ensure_clone(slug: str) -> Path:
    d = repo_dir(slug)
    if not (d / ".git").exists():
        WORKROOT.mkdir(parents=True, exist_ok=True)
        sh(["gh", "repo", "clone", slug, str(d), "--", "--quiet"], timeout=600)
    return d


def scan(slug: str) -> dict | None:
    """Return {'head': sha} when main has moved past the wiki's recorded
    gitHead and no openwiki PR is already open; None when nothing to do."""
    d = ensure_clone(slug)
    sh(["git", "fetch", "--quiet", "origin", "main"], cwd=d, timeout=600)
    head = sh(["git", "rev-parse", "origin/main"], cwd=d).stdout.strip()

    try:
        meta_raw = sh(
            ["git", "show", "origin/main:openwiki/.last-update.json"], cwd=d
        ).stdout
        last = json.loads(meta_raw).get("gitHead", "")
    except (subprocess.CalledProcessError, json.JSONDecodeError):
        log.warning("%s: no readable openwiki/.last-update.json on main — "
                    "repo not onboarded (run --init manually first); skipping", slug)
        return None

    if head == last:
        return None

    # A no-op run doesn't advance .last-update.json (openwiki's snapshot
    # gate), so without this memo a docs-only window would re-fire a full
    # model run every cron tick until the next real change.
    if head == _read_noop_memo(slug):
        return None

    prs = json.loads(
        sh(["gh", "pr", "list", "--repo", slug, "--state", "open",
            "--json", "headRefName"]).stdout
    )
    if any(p["headRefName"].startswith("openwiki/") for p in prs):
        log.info("%s: openwiki PR already open; skipping", slug)
        return None

    return {"head": head}


def _noop_memo_path(slug: str) -> Path:
    return repo_dir(slug).with_suffix(".noop-head")


def _read_noop_memo(slug: str) -> str:
    try:
        return _noop_memo_path(slug).read_text().strip()
    except FileNotFoundError:
        return ""


def record_noop(slug: str, head: str) -> None:
    _noop_memo_path(slug).write_text(head + "\n")


def _fresh_thread() -> None:
    for f in ("openwiki.sqlite", "openwiki.sqlite-shm", "openwiki.sqlite-wal"):
        (OPENWIKI_STATE / f).unlink(missing_ok=True)


def run_update(slug: str, model: str) -> dict:
    """Run openwiki --update with the wrapper discipline. Returns
    {'changed': bool, 'failed': bool, 'log': str}."""
    d = ensure_clone(slug)
    sh(["git", "checkout", "--quiet", "-B", "openwiki-work", "origin/main"], cwd=d)
    sh(["git", "clean", "-fdq"], cwd=d)

    env = {
        **os.environ,
        "OPENWIKI_PROVIDER": "ollama",
        "OLLAMA_BASE_URL": os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434"),
        "OPENWIKI_MODEL_ID": model,
    }

    out = ""
    for attempt in (1, 2):
        _fresh_thread()
        p = sh(["openwiki", "--update", "--print"], cwd=d, env=env,
               timeout=OPENWIKI_TIMEOUT_S, check=False)
        out = (p.stdout or "") + (p.stderr or "")
        (d / "openwiki" / "_plan.md").unlink(missing_ok=True)

        changed = sh(["git", "status", "--porcelain", "--", "openwiki"],
                     cwd=d).stdout.strip()
        if changed:
            return {"changed": True, "failed": False, "log": out[-2000:]}
        if p.returncode == 0 and not any(s in out for s in ERROR_SIGNATURES):
            # clean run, no doc changes needed
            return {"changed": False, "failed": False, "log": out[-2000:]}
        log.warning("%s: openwiki run attempt %d failed; %s", slug, attempt,
                    out[-300:])

    return {"changed": False, "failed": True, "log": out[-2000:]}


def land(slug: str, project_label: str, head: str) -> dict:
    """Create the per-update bead, commit, push, open the PR."""
    d = repo_dir(slug)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    repo_name = slug.split("/")[1]

    bead_raw = sh([
        "ffc-bd", "create",
        "--title", f"{repo_name}: openwiki update {stamp}",
        "--description",
        f"Automated wiki update by openwiki-worker (owning bead ffc-hz2b). "
        f"Source window ends {head[:8]}.",
        "--type", "task", "--priority", "3",
        f"--label={project_label}", "--json",
    ]).stdout
    m = re.search(r'"id":\s*"([a-z0-9]+-[a-z0-9.]+)"', bead_raw)
    if not m:
        raise RuntimeError(f"could not parse bead id from ffc-bd output: {bead_raw[-300:]}")
    bead = m.group(1)

    branch = f"openwiki/update-{stamp}"
    sh(["git", "checkout", "--quiet", "-B", branch], cwd=d)
    sh(["git", "add", "-A", "--", "openwiki"], cwd=d)
    sh(["git", "commit", "--quiet", "-m", f"docs: openwiki update {stamp}"], cwd=d)
    sh(["git", "push", "--quiet", "-fu", "origin", branch], cwd=d, timeout=600)

    pr_raw = sh([
        "gh", "pr", "create", "--repo", slug,
        "--title", f"docs: openwiki update {stamp}",
        "--body",
        f"Automated wiki update from openwiki-worker. The run diffed main since "
        f"the wiki's recorded gitHead and edited only the affected pages.\n\n"
        f"Closes {bead}.",
    ], cwd=d).stdout
    pr_url = pr_raw.strip().splitlines()[-1]
    pr_num = pr_url.rstrip("/").split("/")[-1]
    return {"bead": bead, "pr_url": pr_url, "pr_num": pr_num}


def wait_and_merge(slug: str, pr_num: str, bead: str) -> bool:
    """Poll until required checks are green, merge, close the bead."""
    deadline = time.time() + MERGE_WAIT_S
    while time.time() < deadline:
        j = json.loads(
            sh(["gh", "pr", "view", pr_num, "--repo", slug,
                "--json", "state,mergeStateStatus"]).stdout
        )
        if j["state"] == "MERGED":
            break
        if j["state"] != "OPEN":  # closed without merge
            return False
        if j["mergeStateStatus"] == "CLEAN":
            sh(["gh", "pr", "merge", pr_num, "--repo", slug,
                "--merge", "--delete-branch"], check=False)
        time.sleep(60)

    j = json.loads(
        sh(["gh", "pr", "view", pr_num, "--repo", slug, "--json", "state"]).stdout
    )
    if j["state"] == "MERGED":
        sh(["ffc-bd", "close", bead,
            "--reason", f"Merged {slug}#{pr_num} (openwiki-worker)"], check=False)
        return True
    log.warning("%s#%s: not merged within window; PR and bead %s left open "
                "(next scan skips while the PR is open)", slug, pr_num, bead)
    return False
