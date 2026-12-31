# Handover notes

- `app.py`: stdlib HTTP server + checker. Checks use the Engine API over the
  socket (`/distribution/<ref>/json` for the registry digest, compared with the
  local image's `RepoDigests`, plus container image ID vs tag image ID).
  Updates shell out to `docker compose` per project, grouped by
  (project, working_dir, config_files) labels.
- Schedule: `tick()` runs every minute and does the periodic check or, when a
  slot has passed since `handled`, a check plus `run_scheduled()`. Settings
  and the last result live in `/data/settings.json`. A slot stays open while
  no registry answers, so a machine that boots offline catches up.
- Self-upgrade: `upgrade_self()` pulls the new image, then starts
  `saass-upgrade` from the *running* image (`app.py upgrade <row>`), which has
  the socket and `/data` through `--volumes-from`. It runs compose, rolls back
  on failure and writes `/data/upgrade.json`; whichever SAASS is alive then
  reads it in `finish_upgrade()`.
- `index.html`: the whole UI, no build step. Fonts are bundled in `fonts/` and
  served by `app.py` from an in-memory allow-list.
- `tests/test_app.py`: fake Engine API, HTTP guard tests, and the fuzz test
  (`FUZZ_ROUNDS`, `FUZZ_SEED` to reproduce).
- Releases: push a `vX.Y.Z` tag; `image.yml` builds amd64+arm64 to
  `ghcr.io/mottipython/saass` and makes the GitHub release.
- Local deploy on the author's PC uses a gitignored
  `docker-compose.override.yml` (builds locally, mounts the real stacks).
