# Registro Civil Watch

Watch Uruguay's public Registro Civil appointment calendar for holders of foreign birth certificates. The default v4 configuration reports availability changes to the console.

## Run from source

Install Python 3.11 or later and [uv](https://docs.astral.sh/uv/), then run from the checkout.

```sh
uv sync --locked --no-dev
uv run --locked --no-dev registro-civil-watch check-config config.example.yaml
```

The configuration check runs offline and returns exit status 2 for an unreadable file or invalid setting. Use `check-once` to make one public GET, or `run` to watch continuously.

```sh
uv run --locked --no-dev registro-civil-watch check-once config.example.yaml
uv run --locked --no-dev registro-civil-watch run config.example.yaml
```

The watcher distinguishes `OPEN`, `CLOSED`, and `UNKNOWN`. Verified observations update the SQLite snapshot. An uncertain response preserves the previous slot list. The continuous watcher waits 60 seconds after each successful check by default and backs off after errors while respecting `Retry-After`. Stop it with Ctrl-C.

## Run in a container

```sh
docker compose build
docker compose run --rm watcher
```

Compose mounts the sample YAML read-only. The default command checks the sample configuration offline as an unprivileged user. Before starting continuous monitoring on a Docker host, make `data` writable by the container user. Use your regular local user ID to share state and queue coordination between the CLI and Compose.

```sh
mkdir -p data
WATCHER_UID="$(id -u)" WATCHER_GID="$(id -g)" docker compose run --rm watcher run /config/config.yaml
```

Keep the same coordination directory for any configurations that read the same queue on this host, even when their snapshot databases differ. By default it is `data/coordination` beside the YAML and includes the last `Retry-After` deadline.

## Configuration

Copy `config.example.yaml` to `config.yaml` before editing. The v4 YAML uses the following sections.

| Section | Settings |
| --- | --- |
| `version`, `timezone` | Schema version 4 and appointment time zone `America/Montevideo` |
| `calendar` | Public HTTPS calendar, expected title and office, public entry point to the booking inbox |
| `schedule`, `http` | Positive integer intervals, response limits, and optional TLS chain file |
| `state` | SQLite snapshot path, queue coordination directory, and history retention in days |
| `booking`, `session`, `recovery` | Monitor mode, optional dedicated browser access, and disabled model recovery |
| `notifications` | Console channel, change flags, and error threshold |

Relative database and TLS paths resolve against the directory of the YAML file. If the server omits intermediate certificates, set `http.tls_intermediates` to a PEM file of intermediates obtained from the issuing CA. The watcher still validates the hostname and requires a chain to a system-trusted root. In Compose, mount the PEM and your configuration read-only. The check rejects unknown or duplicate keys, explicit YAML tags, and values of the wrong type.

Store integration credentials and the application identifier in environment variables when using integrations that require them. The blank `.env.example` lists their names. Keep filled env files, browser profiles, state, and documents outside version control and container build contexts. Public monitoring requires no credentials and reads only the public calendar.

## Optional browser

The public watcher requires only the regular install. To use the browser commands, install the browser extra.

```sh
uv sync --locked --extra browser
uv run --locked --extra browser playwright install chromium
```

Use this session section in the private configuration for local Chromium. Keep the profile directory private and outside tracked files.

```yaml
session:
  enabled: true
  connection: local_chromium
  profile_path: ./data/chrome
```

Run `uv run --locked --extra browser registro-civil-watch browser-check config.yaml` to check JavaScript on a neutral page. Local Chromium runs with sandboxing enabled.

For a dedicated external Chrome instance, set `connection: external_cdp` and e.g. `cdp_url: http://127.0.0.1:9222`. Start Chrome with its own user-data directory and bind its debugging port to loopback. The external mode uses the installed Chrome and needs only the browser extra. All watcher commands using that instance should share the same `profile_path` for control state.

Run `registro-civil-watch browser-handoff config.yaml` on the watcher host to reserve the dedicated tab for the owner. Forward the debugging port over an authenticated SSH connection and inspect the **Registro Civil Watch** tab in Chrome DevTools. When finished, close the inspector and run `registro-civil-watch browser-resume config.yaml` on the watcher host. Public calendar checks continue during manual control.

### Read-only MEC session checks

Use the dedicated external Chrome configuration above and set `MEC_APPLICATION_ID` in the environment to the existing MEC stage identifier. Use `session-check config.yaml` for one inbox check, or `session-watch config.yaml` to check periodically while the browser is idle. The default session interval is 600 seconds. A detected login requirement pauses inbox requests until the owner completes a manual handoff and resumes the watcher. The commands report status without printing the application identifier or inbox contents.

When the selected stage is verified after handoff, the session command rechecks the public calendar. If the shared queue is busy or its response is uncertain, the next session poll retries. A verified public reading taken after recovery also satisfies the check.

## Secret checks

Install Gitleaks 8.30.1 and enable the staged-file check once per clone. If a pre-commit hook already exists, merge the check into it.

```sh
install -m 755 .githooks/pre-commit "$(git rev-parse --git-path hooks)/pre-commit"
```

CI scans incoming commits before running tests and Docker checks. Keep real credentials and private state out of Git even when the scanner reports no findings.

## Test

```sh
uv sync --locked
uv run --locked pytest -q
docker compose config --quiet
```

## License

[MIT](LICENSE).
