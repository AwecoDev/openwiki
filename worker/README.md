# openwiki-worker

Hatchet worker that keeps `openwiki/` wikis current across onboarded repos.
Cron scan every 10 minutes: for each repo in `repos.yml`, compare origin/main
HEAD against the wiki's recorded `gitHead`; if main moved, run
`openwiki --update` (fresh thread, verify, one retry), land the diff as a PR
with a per-update bd bead (`Closes ffc-<id>` satisfies the flora gate), merge
on green, close the bead.

Deployed on macmini (10.0.0.158) as a launchd agent. Tenant: `ffc-openwiki`
on cosmos Hatchet (ubuntu-admin `runtime.yml` roster; creds at
`secrets/cosmos/hatchet/ffc-openwiki/worker.env` on the control host).
Owning bead: ffc-hz2b. Likely future owner: zagcode.

## Host requirements

- ollama daemon signed in (cloud models proxy on the subscription)
- `openwiki` (this fork) on PATH — node via fnm, `npm link` from the repo root
- `gh` authenticated (file-based token), `git` identity configured
- `ffc-bd` installed and routed
- `uv` (worker runs via `uv run`)

## Deploy (launchd)

```sh
# env file (0600): HATCHET_CLIENT_* from the tenant worker.env + PATH that
# includes fnm's node bin, /opt/homebrew/bin, and ~/.local/bin
mkdir -p ~/.config/openwiki-worker
$EDITOR ~/.config/openwiki-worker/worker.env

cp worker/com.awecodev.openwiki-worker.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.awecodev.openwiki-worker.plist
launchctl kickstart -k gui/$(id -u)/com.awecodev.openwiki-worker
```

Logs: `~/Library/Logs/openwiki-worker.log`. Run history: cosmos Hatchet
dashboard, tenant FFC OpenWiki.

## Onboarding a repo

1. Run `openwiki --init` against it manually (supervised; section-scoped runs
   for big repos — see the awecodev skill `openwiki-zagdb-wiki-updates`).
2. Merge the wiki PR.
3. Add the repo to `repos.yml` with its bd project label. Push; the worker
   picks it up on the next restart.
