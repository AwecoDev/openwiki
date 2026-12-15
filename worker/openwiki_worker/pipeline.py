"""The per-repo update pipeline: scan, run openwiki, land the PR, merge, close.

All external effects go through subprocesses (git, gh, openwiki, ffc-bd) so the
worker needs no API clients beyond hatchet itself. Reliability posture comes
from the measured openwiki failure modes: fresh conversation thread per run,
expected-output verification, one retry, leftover-junk cleanup.
"""

import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("openwiki-worker")

WORKROOT = Path(
    os.environ.get("OPENWIKI_WORKROOT", str(Path.home() / "openwiki-runner"))
)
OPENWIKI_STATE = Path(
    os.environ.get("OPENWIKI_STATE_DIR", str(Path.home() / ".openwiki"))
)
OPENWIKI_TIMEOUT_S = int(os.environ.get("OPENWIKI_TIMEOUT_S", str(20 * 60)))
MERGE_WAIT_S = int(os.environ.get("OPENWIKI_MERGE_WAIT_S", str(30 * 60)))

DEFAULT_PROVIDER = "openai"
DEFAULT_OPENAI_BASE_URL = "http://litellm.internal.ffcem.com:4000/v1"
DEFAULT_MODEL = "openwiki"
DEFAULT_ERP_META_SLUG = "flowers-for-cemeteries-erp/erp-meta"

# Signatures of a failed (vs legitimately no-op) openwiki run.
ERROR_SIGNATURES = (
    "did not match expected schema",
    "Error invoking tool",
    "is required to run OpenWiki",
    "is required for non-interactive",
    "400 ",
    "BadRequestError",
    "APIConnectionError",
    "APITimeoutError",
)

DEFAULT_IGNORED_PREFIXES = ("openwiki/",)
DEFAULT_IGNORED_FILENAMES = frozenset(
    {
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "uv.lock",
        "Cargo.lock",
        "go.sum",
        "poetry.lock",
        "Gemfile.lock",
        "composer.lock",
        "LICENSE",
        "LICENSE.md",
        ".gitignore",
        ".prettierignore",
    }
)
DEFAULT_IGNORED_SUFFIXES = (".md", ".mdx", ".rst", ".txt")

ERP_META_SYNTH_WATCH_PATHS = [
    "erp-app.yaml",
    "*/erp-app.yaml",
    "*/*/erp-app.yaml",
    "openapi.yaml",
    "*/openapi.yaml",
    "*/*/openapi.yaml",
    "docs/apps/*",
    "decisions/*",
]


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


def _match_pattern(path: str, pattern: str) -> bool:
    norm = pattern.rstrip("/")
    if fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(path, norm):
        return True
    if path == norm or path.startswith(norm + "/"):
        return True
    return False


def _is_default_ignored(path: str) -> bool:
    if any(path.startswith(prefix) for prefix in DEFAULT_IGNORED_PREFIXES):
        return True
    name = path.rsplit("/", 1)[-1]
    if name in DEFAULT_IGNORED_FILENAMES:
        return True
    lower = path.lower()
    if any(lower.endswith(suffix) for suffix in DEFAULT_IGNORED_SUFFIXES):
        return True
    return False


def paths_match(
    changed_files: list[str], watch_paths: list[str] | None = None
) -> bool:
    """Return True when at least one changed file warrants an openwiki run."""
    if not changed_files:
        return False
    if watch_paths:
        return any(
            _match_pattern(f, pat)
            for f in changed_files
            for pat in watch_paths
        )
    return any(not _is_default_ignored(f) for f in changed_files)


def scan(slug: str, watch_paths: list[str] | None = None) -> dict | None:
    """Return {'head': sha} when main has moved past the wiki's recorded
    gitHead, relevant paths changed, and no openwiki PR is already open;
    None when nothing to do."""
    d = ensure_clone(slug)
    sh(["git", "fetch", "--quiet", "origin", "main"], cwd=d, timeout=600)
    head = sh(["git", "rev-parse", "origin/main"], cwd=d).stdout.strip()

    try:
        meta_raw = sh(
            ["git", "show", "origin/main:openwiki/.last-update.json"], cwd=d
        ).stdout
        last = json.loads(meta_raw).get("gitHead", "")
    except (subprocess.CalledProcessError, json.JSONDecodeError):
        log.warning(
            "%s: no readable openwiki/.last-update.json on main — "
            "repo not onboarded (run --init manually first); skipping",
            slug,
        )
        return None

    if head == last:
        return None

    # A no-op run doesn't advance .last-update.json (openwiki's snapshot
    # gate), so without this memo a docs-only window would re-fire a full
    # model run every cron tick until the next real change. Scope the memo
    # to the effective watch_paths so a narrow on-demand filter cannot
    # suppress a broader scan at the same HEAD.
    if head == _read_noop_memo(slug, watch_paths):
        return None

    if last:
        diff_proc = sh(
            ["git", "diff", "--no-renames", "--name-only", f"{last}..{head}"],
            cwd=d,
            check=False,
        )
        if diff_proc.returncode == 0:
            changed_files = [
                line.strip()
                for line in diff_proc.stdout.splitlines()
                if line.strip()
            ]
            if not paths_match(changed_files, watch_paths):
                log.info(
                    "%s: %d changed file(s) filtered out (watch_paths=%s); recording noop",
                    slug,
                    len(changed_files),
                    watch_paths,
                )
                record_noop(slug, head, watch_paths)
                return None

    prs = json.loads(
        sh(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                slug,
                "--state",
                "open",
                "--json",
                "headRefName",
            ]
        ).stdout
    )
    if any(p["headRefName"].startswith("openwiki/") for p in prs):
        log.info("%s: openwiki PR already open; skipping", slug)
        return None

    return {"head": head}


def _noop_memo_path(slug: str, watch_paths: list[str] | None = None) -> Path:
    base = repo_dir(slug).with_suffix(".noop-head")
    if not watch_paths:
        return base
    key = "\n".join(sorted(set(watch_paths))).encode("utf-8")
    digest = hashlib.sha256(key).hexdigest()[:12]
    return base.with_name(f"{base.name}.{digest}")


def _read_noop_memo(slug: str, watch_paths: list[str] | None = None) -> str:
    try:
        return _noop_memo_path(slug, watch_paths).read_text().strip()
    except FileNotFoundError:
        return ""


def record_noop(
    slug: str, head: str, watch_paths: list[str] | None = None
) -> None:
    memo_path = _noop_memo_path(slug, watch_paths)
    memo_path.parent.mkdir(parents=True, exist_ok=True)
    memo_path.write_text(head + "\n")


def _fresh_thread() -> None:
    for f in ("openwiki.sqlite", "openwiki.sqlite-shm", "openwiki.sqlite-wal"):
        (OPENWIKI_STATE / f).unlink(missing_ok=True)


def build_openwiki_env(
    model: str = DEFAULT_MODEL, base_env: dict[str, str] | None = None
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    provider = env.get("OPENWIKI_PROVIDER") or DEFAULT_PROVIDER
    env["OPENWIKI_PROVIDER"] = provider
    env["OPENWIKI_MODEL_ID"] = (
        model or env.get("OPENWIKI_MODEL_ID") or DEFAULT_MODEL
    )

    if provider == "openai":
        env.setdefault("OPENAI_BASE_URL", DEFAULT_OPENAI_BASE_URL)
        if not env.get("OPENAI_API_KEY") and env.get(
            "OPENWIKI_WORKER_LITELLM_API_KEY"
        ):
            env["OPENAI_API_KEY"] = env["OPENWIKI_WORKER_LITELLM_API_KEY"]
    elif provider == "ollama":
        env.setdefault("OLLAMA_BASE_URL", "http://localhost:11434")

    return env


def run_update(
    slug: str,
    model: str = DEFAULT_MODEL,
    check_paths: list[str] | None = None,
) -> dict:
    """Run openwiki --update with the wrapper discipline. Returns
    {'changed': bool, 'failed': bool, 'log': str}."""
    d = ensure_clone(slug)
    sh(["git", "checkout", "--quiet", "-B", "openwiki-work", "origin/main"], cwd=d)
    sh(["git", "clean", "-fdq"], cwd=d)

    env = build_openwiki_env(model=model)
    status_paths = check_paths or ["openwiki"]

    out = ""
    for attempt in (1, 2):
        _fresh_thread()
        p = sh(
            ["openwiki", "--update", "--print"],
            cwd=d,
            env=env,
            timeout=OPENWIKI_TIMEOUT_S,
            check=False,
        )
        out = (p.stdout or "") + (p.stderr or "")
        (d / "openwiki" / "_plan.md").unlink(missing_ok=True)

        changed = sh(
            ["git", "status", "--porcelain", "--", *status_paths], cwd=d
        ).stdout.strip()
        if changed:
            return {"changed": True, "failed": False, "log": out[-2000:]}
        if p.returncode == 0 and not any(s in out for s in ERROR_SIGNATURES):
            # clean run, no doc changes needed
            return {"changed": False, "failed": False, "log": out[-2000:]}
        log.warning(
            "%s: openwiki run attempt %d failed; %s", slug, attempt, out[-300:]
        )

    return {"changed": False, "failed": True, "log": out[-2000:]}


def beads_enabled() -> bool:
    if os.environ.get("OPENWIKI_SKIP_BEADS", "") == "1":
        return False
    return shutil.which("ffc-bd") is not None


def land(
    slug: str,
    project_label: str,
    head: str,
    paths: list[str] | None = None,
    branch_prefix: str = "openwiki/update",
    title_prefix: str = "docs: openwiki update",
) -> dict:
    """Create the per-update bead (when ffc-bd is enabled), commit, push, open the PR."""
    d = repo_dir(slug)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    repo_name = slug.split("/")[1]

    bead: str | None = None
    if beads_enabled() and project_label:
        bead_raw = sh(
            [
                "ffc-bd",
                "create",
                "--title",
                f"{repo_name}: openwiki update {stamp}",
                "--description",
                f"Automated wiki update by openwiki-worker (owning bead ffc-hz2b). "
                f"Source window ends {head[:8]}.",
                "--type",
                "task",
                "--priority",
                "3",
                f"--label={project_label}",
                "--json",
            ]
        ).stdout
        m = re.search(r'"id":\s*"([a-z0-9]+-[a-z0-9.]+)"', bead_raw)
        if not m:
            raise RuntimeError(
                f"could not parse bead id from ffc-bd output: {bead_raw[-300:]}"
            )
        bead = m.group(1)

    branch = f"{branch_prefix}-{stamp}"
    add_paths = paths or ["openwiki"]
    git_name = os.environ.get("OPENWIKI_GIT_NAME", "openwiki-worker")
    git_email = os.environ.get("OPENWIKI_GIT_EMAIL", "openwiki-worker@ffcem.com")

    sh(["git", "checkout", "--quiet", "-B", branch], cwd=d)
    sh(["git", "add", "-A", "--", *add_paths], cwd=d)
    sh(
        [
            "git",
            "-c",
            f"user.name={git_name}",
            "-c",
            f"user.email={git_email}",
            "commit",
            "--quiet",
            "-m",
            f"{title_prefix} {stamp}",
        ],
        cwd=d,
    )
    sh(["git", "push", "--quiet", "-fu", "origin", branch], cwd=d, timeout=600)

    body = (
        "Automated wiki update from openwiki-worker. The run diffed main since "
        "the wiki's recorded gitHead and edited only the affected pages."
    )
    if bead:
        body += f"\n\nCloses {bead}."

    pr_raw = sh(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            slug,
            "--title",
            f"{title_prefix} {stamp}",
            "--body",
            body,
        ],
        cwd=d,
    ).stdout
    pr_url = pr_raw.strip().splitlines()[-1]
    pr_num = pr_url.rstrip("/").split("/")[-1]
    return {"bead": bead, "pr_url": pr_url, "pr_num": pr_num}


def wait_and_merge(
    slug: str, pr_num: str, bead: str | None = None
) -> bool:
    """Poll until required checks are green, merge, close the bead if created."""
    deadline = time.time() + MERGE_WAIT_S
    while time.time() < deadline:
        j = json.loads(
            sh(
                [
                    "gh",
                    "pr",
                    "view",
                    pr_num,
                    "--repo",
                    slug,
                    "--json",
                    "state,mergeStateStatus",
                ]
            ).stdout
        )
        if j["state"] == "MERGED":
            break
        if j["state"] != "OPEN":  # closed without merge
            return False
        if j["mergeStateStatus"] == "CLEAN":
            sh(
                [
                    "gh",
                    "pr",
                    "merge",
                    pr_num,
                    "--repo",
                    slug,
                    "--merge",
                    "--delete-branch",
                ],
                check=False,
            )
        time.sleep(60)

    j = json.loads(
        sh(
            ["gh", "pr", "view", pr_num, "--repo", slug, "--json", "state"]
        ).stdout
    )
    if j["state"] == "MERGED":
        if bead and beads_enabled():
            sh(
                [
                    "ffc-bd",
                    "close",
                    bead,
                    "--reason",
                    f"Merged {slug}#{pr_num} (openwiki-worker)",
                ],
                check=False,
            )
        return True
    log.warning(
        "%s#%s: not merged within window; PR and bead %s left open "
        "(next scan skips while the PR is open)",
        slug,
        pr_num,
        bead or "none",
    )
    return False


def _synth_watermark_path(slug: str) -> Path:
    return repo_dir(slug).with_suffix(".synth-head")


def _read_synth_watermark(slug: str) -> str:
    try:
        return _synth_watermark_path(slug).read_text().strip()
    except FileNotFoundError:
        return ""


def _write_synth_watermark(slug: str, head: str) -> None:
    p = _synth_watermark_path(slug)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(head + "\n")


def synthesize_erp_meta(
    slug: str = DEFAULT_ERP_META_SLUG,
    model: str = DEFAULT_MODEL,
    project_label: str = "project:erp",
    dry_run: bool = False,
) -> dict:
    """Check erp-meta for changed erp-app.yaml/openapi.yaml specs and open a PR
    updating affected docs/domains/* and docs/workflows/* when changes exist."""
    d = ensure_clone(slug)
    sh(["git", "fetch", "--quiet", "origin", "main"], cwd=d, timeout=600)
    head = sh(["git", "rev-parse", "origin/main"], cwd=d).stdout.strip()

    last = _read_synth_watermark(slug)
    if not last:
        try:
            meta_raw = sh(
                ["git", "show", "origin/main:openwiki/.last-update.json"], cwd=d
            ).stdout
            last = json.loads(meta_raw).get("gitHead", "")
        except (subprocess.CalledProcessError, json.JSONDecodeError):
            last = ""

    if head == last:
        return {"slug": slug, "status": "current", "head": head}

    if last:
        diff_proc = sh(
            ["git", "diff", "--no-renames", "--name-only", f"{last}..{head}"],
            cwd=d,
            check=False,
        )
        if diff_proc.returncode == 0:
            changed_files = [
                line.strip()
                for line in diff_proc.stdout.splitlines()
                if line.strip()
            ]
            if not paths_match(changed_files, ERP_META_SYNTH_WATCH_PATHS):
                _write_synth_watermark(slug, head)
                return {
                    "slug": slug,
                    "status": "no-manifest-changes",
                    "head": head,
                }

    if dry_run:
        return {"slug": slug, "status": "would-synthesize", "head": head}

    prs = json.loads(
        sh(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                slug,
                "--state",
                "open",
                "--json",
                "headRefName",
            ]
        ).stdout
    )
    if any(p["headRefName"].startswith("openwiki/synth-") for p in prs):
        return {"slug": slug, "status": "pr-open", "head": head}

    target_paths = ["docs/domains", "docs/workflows", "openwiki"]
    existing_paths = [p for p in target_paths if (d / p).exists()] or ["openwiki"]
    run = run_update(slug, model=model, check_paths=existing_paths)
    if run["failed"]:
        return {
            "slug": slug,
            "status": "update-failed",
            "head": head,
            "log": run["log"][-200:],
        }
    if not run["changed"]:
        _write_synth_watermark(slug, head)
        return {"slug": slug, "status": "no-op", "head": head}

    landed = land(
        slug,
        project_label=project_label,
        head=head,
        paths=existing_paths,
        branch_prefix="openwiki/synth",
        title_prefix="docs: synthesize erp-meta domains and workflows",
    )
    _write_synth_watermark(slug, head)
    return {
        "slug": slug,
        "status": "pr-opened",
        "head": head,
        "pr_url": landed["pr_url"],
        "pr_num": landed["pr_num"],
        "bead": landed["bead"],
    }
