"""Hatchet worker entry point.

Registers three tasks on the `openwiki-worker` worker (slots=1):
1. `openwiki-update-scan` (cron 0 7 * * * = 2:00 AM ET): nightly scan over
   worker/repos.yml with path filtering.
2. `openwiki-update-repo` (on-demand): single-repo update accepting
   {slug, model?, watch_paths?, project_label?, dry_run?}.
3. `openwiki-synthesize-erp-meta` (cron 0 8 * * 0 + on-demand): weekly
   cross-cutting synthesis of flowers-for-cemeteries-erp/erp-meta /domains/*
   and /workflows/* when erp-app.yaml/openapi.yaml specs change.
"""

import logging
from datetime import timedelta

from hatchet_sdk import Context, Hatchet
from pydantic import BaseModel

from . import pipeline
from .config import DEFAULT_MODEL, load_repos

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("openwiki-worker")


class UpdateRepoInput(BaseModel):
    slug: str
    model: str | None = None
    watch_paths: list[str] | None = None
    project_label: str = ""
    dry_run: bool = False


class SynthesizeErpMetaInput(BaseModel):
    slug: str = pipeline.DEFAULT_ERP_META_SLUG
    model: str = DEFAULT_MODEL
    project_label: str = "project:erp"
    dry_run: bool = False


def run_repo_pipeline(
    slug: str,
    *,
    model: str = DEFAULT_MODEL,
    watch_paths: list[str] | None = None,
    project_label: str = "",
    dry_run: bool = False,
) -> dict:
    need = pipeline.scan(slug, watch_paths=watch_paths)
    if need is None:
        return {"slug": slug, "status": "current", "dry_run": dry_run}
    if dry_run:
        return {
            "slug": slug,
            "status": "would-update",
            "head": need["head"],
            "dry_run": True,
        }

    run = pipeline.run_update(slug, model or DEFAULT_MODEL)
    if run["failed"]:
        return {
            "slug": slug,
            "status": "update-failed",
            "head": need["head"],
            "log": run["log"][-200:],
        }
    if not run["changed"]:
        pipeline.record_noop(slug, need["head"], watch_paths=watch_paths)
        return {
            "slug": slug,
            "status": "no-op",
            "head": need["head"],
        }

    landed = pipeline.land(slug, project_label, need["head"])
    merged = pipeline.wait_and_merge(slug, landed["pr_num"], landed["bead"])
    return {
        "slug": slug,
        "status": "merged" if merged else "pr-opened",
        "head": need["head"],
        "pr_url": landed["pr_url"],
        "pr_num": landed["pr_num"],
        "bead": landed["bead"],
        "merged": merged,
    }


def register_workflows(hatchet: Hatchet) -> list:
    @hatchet.task(
        name="openwiki-update-scan",
        on_crons=["0 7 * * *"],
        execution_timeout=timedelta(hours=2),
        schedule_timeout=timedelta(hours=1),
    )
    def openwiki_update_scan(input: None, ctx: Context) -> dict:
        results: dict[str, str] = {}
        for repo in load_repos():
            slug = repo["slug"]
            try:
                outcome = run_repo_pipeline(
                    slug,
                    model=repo.get("model", DEFAULT_MODEL),
                    watch_paths=repo.get("watch_paths"),
                    project_label=repo.get("project_label", ""),
                )
                status = outcome["status"]
                if status == "update-failed":
                    results[slug] = f"update-failed: {outcome.get('log', '')}"
                elif status in ("merged", "pr-opened"):
                    results[slug] = (
                        f"{outcome['pr_url']} merged={outcome.get('merged', False)}"
                    )
                else:
                    results[slug] = status
            except Exception as e:  # noqa: BLE001 — one repo must not sink the rest
                log.exception("%s: pipeline error", slug)
                results[slug] = f"error: {e}"
        log.info("scan results: %s", results)
        return results

    @hatchet.task(
        name="openwiki-update-repo",
        input_validator=UpdateRepoInput,
        execution_timeout=timedelta(hours=1),
        schedule_timeout=timedelta(minutes=30),
    )
    def openwiki_update_repo(input: UpdateRepoInput, ctx: Context) -> dict:
        outcome = run_repo_pipeline(
            input.slug,
            model=input.model or DEFAULT_MODEL,
            watch_paths=input.watch_paths,
            project_label=input.project_label,
            dry_run=input.dry_run,
        )
        log.info("update-repo result: %s", outcome)
        return outcome

    @hatchet.task(
        name="openwiki-synthesize-erp-meta",
        input_validator=SynthesizeErpMetaInput,
        on_crons=["0 8 * * 0"],
        execution_timeout=timedelta(hours=1),
        schedule_timeout=timedelta(minutes=30),
    )
    def openwiki_synthesize_erp_meta(
        input: SynthesizeErpMetaInput, ctx: Context
    ) -> dict:
        outcome = pipeline.synthesize_erp_meta(
            slug=input.slug,
            model=input.model or DEFAULT_MODEL,
            project_label=input.project_label,
            dry_run=input.dry_run,
        )
        log.info("synthesize-erp-meta result: %s", outcome)
        return outcome

    return [
        openwiki_update_scan,
        openwiki_update_repo,
        openwiki_synthesize_erp_meta,
    ]


def main() -> None:
    hatchet = Hatchet()
    workflows = register_workflows(hatchet)
    worker = hatchet.worker("openwiki-worker", slots=1, workflows=workflows)
    worker.start()


if __name__ == "__main__":
    main()
