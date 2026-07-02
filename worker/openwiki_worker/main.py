"""Hatchet worker entry point.

One cron task scans every onboarded repo (worker/repos.yml) and runs the full
update pipeline for any repo whose main has moved past the wiki's recorded
gitHead. slots=1 serializes runs; an overlapping cron firing queues instead of
racing the checkout.
"""

import logging
from datetime import timedelta

from hatchet_sdk import Context, EmptyModel, Hatchet

from . import pipeline
from .config import load_repos

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("openwiki-worker")

hatchet = Hatchet()


@hatchet.task(
    name="openwiki-update-scan",
    on_crons=["*/10 * * * *"],
    execution_timeout=timedelta(hours=2),
    schedule_timeout=timedelta(hours=1),
)
def openwiki_update_scan(input: EmptyModel, ctx: Context) -> dict:
    results: dict[str, str] = {}
    for repo in load_repos():
        slug = repo["slug"]
        try:
            need = pipeline.scan(slug)
            if need is None:
                results[slug] = "current"
                continue
            run = pipeline.run_update(slug, repo.get("model", "glm-5.2:cloud"))
            if run["failed"]:
                results[slug] = f"update-failed: {run['log'][-200:]}"
                continue
            if not run["changed"]:
                pipeline.record_noop(slug, need["head"])
                results[slug] = "no-op (wiki already accurate)"
                continue
            landed = pipeline.land(slug, repo["project_label"], need["head"])
            merged = pipeline.wait_and_merge(
                slug, landed["pr_num"], landed["bead"]
            )
            results[slug] = f"{landed['pr_url']} merged={merged}"
        except Exception as e:  # noqa: BLE001 — one repo must not sink the rest
            log.exception("%s: pipeline error", slug)
            results[slug] = f"error: {e}"
    log.info("scan results: %s", results)
    return results


def main() -> None:
    worker = hatchet.worker(
        "openwiki-worker", slots=1, workflows=[openwiki_update_scan]
    )
    worker.start()


if __name__ == "__main__":
    main()
