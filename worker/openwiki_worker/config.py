import os
from pathlib import Path

import yaml

DEFAULT_MODEL = "openwiki"
DEFAULT_CADENCE = "nightly"
REPOS_FILE = Path(
    os.environ.get(
        "OPENWIKI_REPOS_FILE",
        str(Path(__file__).resolve().parent.parent / "repos.yml"),
    )
)


def load_repos(path: Path | None = None) -> list[dict]:
    repos_path = path or REPOS_FILE
    with open(repos_path) as f:
        data = yaml.safe_load(f) or {}

    repos: list[dict] = []
    for entry in data.get("repos", []):
        watch_paths = entry.get("watch_paths")
        repos.append(
            {
                "slug": entry["slug"],
                "project_label": entry.get("project_label", ""),
                "model": entry.get("model") or DEFAULT_MODEL,
                "watch_paths": list(watch_paths) if watch_paths else None,
                "cadence": entry.get("cadence") or DEFAULT_CADENCE,
            }
        )
    return repos
