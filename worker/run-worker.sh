#!/bin/zsh
# launchd entry point: load env, run the worker under uv.
set -e
set -a
source "$HOME/.config/openwiki-worker/worker.env"
set +a
cd "$HOME/projects/openwiki/worker"
exec /opt/homebrew/bin/uv run python -m openwiki_worker.main
