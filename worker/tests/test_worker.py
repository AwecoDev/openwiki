import json
import subprocess
from pathlib import Path
from unittest import mock

from openwiki_worker import config, main, pipeline


def test_load_repos_applies_defaults(tmp_path: Path) -> None:
    repos_file = tmp_path / "repos.yml"
    repos_file.write_text(
        "repos:\n"
        "  - slug: flowers-for-cemeteries-erp/erp-core\n"
        "    project_label: project:erp-core\n"
        "  - slug: flowers-for-cemeteries-erp/sku-desk\n"
        "    model: custom-model\n"
        "    cadence: weekly\n"
        "    watch_paths:\n"
        "      - src/\n"
        "      - '*.yaml'\n"
    )

    repos = config.load_repos(repos_file)
    assert repos == [
        {
            "slug": "flowers-for-cemeteries-erp/erp-core",
            "project_label": "project:erp-core",
            "model": "openwiki",
            "watch_paths": None,
            "cadence": "nightly",
        },
        {
            "slug": "flowers-for-cemeteries-erp/sku-desk",
            "project_label": "",
            "model": "custom-model",
            "watch_paths": ["src/", "*.yaml"],
            "cadence": "weekly",
        },
    ]


def test_paths_match_default_ignores_docs_lockfiles_and_openwiki() -> None:
    assert not pipeline.paths_match([])
    assert not pipeline.paths_match(
        ["README.md", "docs/notes.mdx", "pnpm-lock.yaml", "go.sum", "openwiki/index.md"]
    )
    assert pipeline.paths_match(["README.md", "src/server.go"])
    assert pipeline.paths_match(["erp-app.yaml"])
    assert pipeline.paths_match(["openapi.yaml"])


def test_paths_match_explicit_watch_paths() -> None:
    watch = ["cmd/", "internal/api/*", "erp-app.yaml"]
    assert not pipeline.paths_match(["docs/guide.md", "web/index.tsx"], watch)
    assert pipeline.paths_match(["cmd/server/main.go"], watch)
    assert pipeline.paths_match(["internal/api/routes.go"], watch)
    assert pipeline.paths_match(["erp-app.yaml"], watch)


def test_build_openwiki_env_defaults_to_cosmos_litellm() -> None:
    env = pipeline.build_openwiki_env(
        base_env={"OPENWIKI_WORKER_LITELLM_API_KEY": "sk-litellm-test"}
    )
    assert env["OPENWIKI_PROVIDER"] == "openai"
    assert env["OPENAI_BASE_URL"] == "http://litellm.internal.ffcem.com:4000/v1"
    assert env["OPENWIKI_MODEL_ID"] == "openwiki"
    assert env["OPENAI_API_KEY"] == "sk-litellm-test"


def test_error_signatures_and_default_timeout() -> None:
    for sig in ("400 ", "BadRequestError", "APIConnectionError", "APITimeoutError"):
        assert sig in pipeline.ERROR_SIGNATURES
    assert pipeline.OPENWIKI_TIMEOUT_S == 20 * 60


def test_beads_enabled_degrades_cleanly(monkeypatch) -> None:
    monkeypatch.setenv("OPENWIKI_SKIP_BEADS", "1")
    assert not pipeline.beads_enabled()

    monkeypatch.delenv("OPENWIKI_SKIP_BEADS", raising=False)
    monkeypatch.setattr(pipeline.shutil, "which", lambda _: None)
    assert not pipeline.beads_enabled()

    monkeypatch.setattr(pipeline.shutil, "which", lambda _: "/usr/local/bin/ffc-bd")
    assert pipeline.beads_enabled()


def test_scan_records_noop_when_diff_filtered_out(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pipeline, "WORKROOT", tmp_path)
    repo_path = tmp_path / "org--repo"
    (repo_path / ".git").mkdir(parents=True)

    def fake_sh(cmd, cwd=None, env=None, timeout=300, check=True):
        if cmd[:2] == ["git", "fetch"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="newhead123\n", stderr="")
        if cmd[:2] == ["git", "show"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"gitHead": "oldhead000"}), stderr=""
            )
        if cmd[:2] == ["git", "diff"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="README.md\npnpm-lock.yaml\n", stderr=""
            )
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(pipeline, "sh", fake_sh)
    result = pipeline.scan("org/repo")
    assert result is None
    assert pipeline._read_noop_memo("org/repo") == "newhead123"


def test_scan_scopes_noop_memo_per_watch_paths_and_disables_renames(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(pipeline, "WORKROOT", tmp_path)
    repo_path = tmp_path / "org--repo"
    (repo_path / ".git").mkdir(parents=True)
    diff_cmds: list[list[str]] = []

    def fake_sh(cmd, cwd=None, env=None, timeout=300, check=True):
        if cmd[:2] == ["git", "fetch"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="head456\n", stderr="")
        if cmd[:2] == ["git", "show"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"gitHead": "old000"}), stderr=""
            )
        if cmd[:2] == ["git", "diff"]:
            diff_cmds.append(cmd)
            return subprocess.CompletedProcess(
                cmd, 0, stdout="src/server.py\nlegacy/server.py\n", stderr=""
            )
        if cmd[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(pipeline, "sh", fake_sh)

    # Filtered out under docs/ watch_paths — records scoped noop only.
    assert pipeline.scan("org/repo", watch_paths=["docs/"]) is None
    assert pipeline._read_noop_memo("org/repo", watch_paths=["docs/"]) == "head456"
    assert pipeline._read_noop_memo("org/repo") == ""

    # Broader scan (src/ or default) is NOT suppressed by the docs/ noop memo.
    assert pipeline.scan("org/repo", watch_paths=["src/"]) == {"head": "head456"}
    assert all("--no-renames" in cmd for cmd in diff_cmds)


def test_run_repo_pipeline_dry_run_skips_llm_and_pr() -> None:
    with (
        mock.patch.object(pipeline, "scan", return_value={"head": "abc123"}),
        mock.patch.object(pipeline, "run_update") as run_mock,
        mock.patch.object(pipeline, "land") as land_mock,
    ):
        outcome = main.run_repo_pipeline("org/repo", dry_run=True)

    assert outcome == {
        "slug": "org/repo",
        "status": "would-update",
        "head": "abc123",
        "dry_run": True,
    }
    run_mock.assert_not_called()
    land_mock.assert_not_called()


def test_bundled_repos_yml_loads_cleanly() -> None:
    repos = config.load_repos()
    slugs = [r["slug"] for r in repos]
    assert len(repos) == 51
    assert len(set(slugs)) == 51
    assert "AwecoDev/zagdb" in slugs
    erp_repos = [r for r in repos if r["project_label"] == "project:erp"]
    assert len(erp_repos) == 50
    for repo in erp_repos:
        assert repo["model"] == "openwiki"
        assert repo["cadence"] == "nightly"
        assert repo["watch_paths"]

