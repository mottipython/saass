# SAASS

**SAASS As A Stupid Service.** It's recursive. Keep up.

[![CI](https://github.com/mottipython/saass/actions/workflows/ci.yml/badge.svg)](https://github.com/mottipython/saass/actions/workflows/ci.yml)
[![Security](https://github.com/mottipython/saass/actions/workflows/security.yml/badge.svg)](https://github.com/mottipython/saass/actions/workflows/security.yml)

A small web page that checks every Docker container on the machine for a newer
image and, when you tell it to, updates them. It is a little rude about it.

![SAASS inspection docket](docs/screenshot.jpg)

## What it does

- Every 6 hours (or when you press **Go snoop the registries**) it asks each
  image's registry for the current digest and compares it with what is running.
  Stale containers get a red stamp.
- It also spots images that were pulled but whose container was never
  recreated.
- **Fix all of it** / **Fix the ones I picked** runs `docker compose pull` and
  `docker compose up -d --no-deps` for those services only, in each project's
  own directory, with its own compose files and `.env`. The log prints on the
  receipt.
- **Standing orders** updates on a schedule: pick the days and the time, and
  untick **Auto** on any container you would rather do by hand. Off until you
  turn it on. Stopped containers stay stopped. If the machine was off or
  offline at the set time, the update runs once it is back.
- After an update it waits up to 3 minutes for the containers to be running
  and healthy, and reports a failure if they aren't. It does not roll back.
- **Take out the trash** runs `docker image prune -f`.
- Containers built locally are shown but not touched. Containers that weren't
  started by compose are flagged for you to update by hand. Anything in
  `IGNORE` is left alone.
- SAASS upgrades itself the same way, always last. A short-lived helper
  container swaps it for the new version and puts the old one back if the new
  one isn't healthy within 3 minutes. Untick its **Auto** box to keep it out of
  the schedule. This needs the published image, not a local build.

## Install

```sh
git clone https://github.com/mottipython/saass && cd saass
cp docker-compose.override.example.yml docker-compose.override.yml
# edit: mount each compose project directory at its host path, read-only
docker compose up -d
```

Then open <http://localhost:8099>.

Compose inside the container needs to see your compose files at the same paths
the containers were started from (Docker labels record those paths). So mount
every project directory at the **same path**, read-only:

```yaml
volumes:
  - /home/me/media-stack:/home/me/media-stack:ro
```

To build the image yourself instead of pulling it, add `build: .` to your
override.

### Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `CHECK_HOURS` | `6` | How often to check registries, until you save another value on the page |
| `TZ` | UTC | Time zone of the update schedule |
| `NTFY_URL` | (empty) | [ntfy](https://ntfy.sh) topic URL told about each scheduled update, self-upgrade and failure |
| `DATA_DIR` | `/data` | Where the schedule is saved. Keep it on a volume |
| `IGNORE` | (empty) | Comma-separated container names never touched |
| `PORT` | `8099` | Port inside the container |
| `ALLOWED_HOSTS` | `localhost:8099,127.0.0.1:8099` | `Host` headers the page answers to. Add yours if you put it behind a proxy |

## Security

The Docker socket gives this container root-equivalent control of the host.
That is the job, so treat the page like a root shell:

- The compose file binds it to `127.0.0.1` only. Don't publish it to your LAN
  or the internet without an authenticating proxy in front.
- Requests with an unknown `Host` header are refused (DNS rebinding), and every
  action needs a custom header and a same-origin `Origin` (CSRF), so other web
  pages you visit can't trigger updates.
- Only container names it already found can be updated; nothing you send ends
  up in a shell.

See [SECURITY.md](SECURITY.md) for how to report problems and what runs in CI.

## Development

Python standard library only, no dependencies.

```sh
python -m unittest discover -s tests -v
FUZZ_ROUNDS=50000 python -m unittest tests.test_app.HttpTests.test_fuzz
```

## Credits

Fonts, all under the SIL Open Font License (see `fonts/licenses`):
Big Shoulders Display, Courier Prime, Reenie Beanie.

MIT licensed.
