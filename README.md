# Registro Civil Watch

Portable setup for watching Uruguay's public Registro Civil appointment calendar for holders of foreign birth certificates. The current CLI validates the monitor configuration and exits. Its configuration check operates offline.

## Run from source

Install Python 3.11 or later and [uv](https://docs.astral.sh/uv/), then run from the checkout.

```sh
uv sync --locked --no-dev
uv run --locked --no-dev registro-civil-watch check-config config.example.yaml
```

The command prints `Configuration OK (notify_only, console).` and returns exit status 0. An unreadable file or invalid setting returns exit status 2 and prints a diagnostic to stderr.

## Run in a container

```sh
docker compose build
docker compose run --rm watcher
```

Compose mounts the sample YAML read-only and keeps the state directory on a named volume. The check runs with the image's unprivileged user and with networking disabled.

## Configuration

Copy `config.example.yaml` to `config.yaml` before editing. The v4 YAML uses the following sections.

| Section | Settings |
| --- | --- |
| `version`, `timezone` | Schema version 4 and appointment time zone `America/Montevideo` |
| `calendar` | Public HTTPS calendar, expected title and office, public entry point to the booking inbox |
| `schedule`, `http` | Positive integer intervals, response limits, and optional TLS chain file |
| `state` | SQLite path and history retention in days |
| `booking`, `session`, `recovery` | Monitor mode with booking, session work, and model recovery disabled |
| `notifications` | Console channel, change flags, and error threshold |

Relative database and TLS paths resolve against the directory of the YAML file. The check rejects unknown or duplicate keys, explicit YAML tags, and values of the wrong type.

Store integration credentials and the application identifier in environment variables when using integrations that require them. The blank `.env.example` lists their names. Keep filled env files, browser profiles, state, and documents outside version control and container build contexts. The configuration check requires no credentials and never opens the calendar or the inbox.

## Test

```sh
uv sync --locked
uv run --locked pytest -q
docker compose config --quiet
```

## License

[MIT](LICENSE).
