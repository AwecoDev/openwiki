from pathlib import Path

import yaml

REPOS_FILE = Path(__file__).resolve().parent.parent / "repos.yml"


def load_repos() -> list[dict]:
    with open(REPOS_FILE) as f:
        data = yaml.safe_load(f)
    return data["repos"]
