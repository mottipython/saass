# Security policy

## Reporting a vulnerability

Please report security problems privately through GitHub:
**Security tab → Report a vulnerability** (private vulnerability reporting is
enabled). Please do not open a public issue for something exploitable.

You can expect an acknowledgement within a week.

## Supported versions

Only the latest release receives fixes.

## Threat model

SAASS holds the Docker socket, which is root on the host. The design keeps
that power behind the page and the page off the network:

- Published on `127.0.0.1` only by default.
- `Host` header allow-list against DNS rebinding.
- POSTs need `X-Requested-With: saass` and, if present, a same-origin
  `Origin`, so cross-site forms and fetches are refused.
- Update requests carry container names only; they are matched against the
  containers SAASS discovered, and commands are run as argument lists, never
  through a shell.
- Schedule settings are validated field by field before they are saved. The
  notification URL comes from the environment only, never from the page.
- To upgrade itself, SAASS starts a temporary helper container with the same
  mounts (Docker socket included), no network and no published ports.
- Request bodies are capped at 64 KiB and must be a JSON object.
- Compose project directories are mounted read-only.

## How the project is checked

| Check | When | Workflow |
| --- | --- | --- |
| Unit tests, `ruff` (with security rules), image build smoke test | every push and pull request | [CI](.github/workflows/ci.yml) |
| Fuzzing the HTTP handler with random paths, headers and bodies | every push and pull request (50,000 requests), weekly (300,000) | [Security](.github/workflows/security.yml) |
| Snyk Code static analysis | every push and pull request, and weekly | [Security](.github/workflows/security.yml) |
| Trivy scan of the built image | every push and pull request, and weekly | [Security](.github/workflows/security.yml) |
| Dependency update pull requests (base images, actions) | weekly | [Dependabot](.github/dependabot.yml) |
| Secret scanning with push protection | always on | GitHub |

There are no Python dependencies to audit: the app uses the standard library only.
