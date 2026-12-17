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

The public watcher runs independently of Chrome and MEC login. In `data/state.sqlite3`, `slot_history` records each observed addition and removal alongside the latest snapshot. The first observation counts all visible slots as additions. The watcher prunes events older than `state.history_days` (default 30) on each poll. Inspect recent changes with

```sh
sqlite3 data/state.sqlite3 "SELECT datetime(observed_at, 'unixepoch') AS observed_utc, event, slot FROM slot_history ORDER BY id DESC LIMIT 20"
```

## Telegram alerts

Set `notifications.channels` to `[console, telegram]` or `[telegram]` in your private YAML. Export `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`, plus `TELEGRAM_MESSAGE_THREAD_ID` for a forum topic. The CLI does not load `.env` automatically. For Compose, mount your private YAML and pass these variables into the container.

`run` sends new slots in Montevideo time with a link to the MEC inbox. The first snapshot, a transition from empty to open, and additions to an open calendar use `notify_on_first_open`, `notify_on_reopen`, and `notify_on_new_slots` respectively. Failed deliveries retry on the next verified poll while the slots remain available. A lost acknowledgement can cause a duplicate. `check-once` updates the snapshot and queues eligible changes for `run` without sending messages.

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
| `notifications` | Console and optional Telegram channels, change flags, and error threshold |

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

### Optional foreign-document login

For Usuario Gub.uy with a foreign document, set `session.auto_login: true` in the private YAML for an enabled external Chrome session. This is off by default. Run the following as the same Linux user that runs the watcher.

```sh
registro-civil-watch login-save config.yaml
```

Enter the two-letter country code, the exact Spanish document type (default `Pasaporte`), document number and password. Both number and password are hidden during entry. Saving again replaces the single login for this OS user. The file `~/.config/registro-civil-watch/login.json` is **plaintext** with mode `0600` in a private directory. Keep it out of backups and never enable browser tracing or verbose Playwright logging with real credentials. Delete the file and disable `auto_login` to remove access to saved credentials. Existing Chrome cookies are separate.

On redirect to the ID Uruguay login page, the watcher selects Usuario Gub.uy and the foreign-document flow. It verifies the application again on return to MEC. Failed sign-in or a second factor leaves `LOGIN_REQUIRED`. The running watcher allows one attempt until Agenda is verified again. Restarting or running a one-shot command permits another attempt. Confirmed reservations still take precedence over sign-in.

### MEC session checks

Use the dedicated external Chrome configuration above and set `MEC_APPLICATION_ID` in the environment to the existing MEC stage identifier. Use `session-check config.yaml` for one inbox check, or `session-watch config.yaml` to check periodically while the browser is idle. The default session interval is 600 seconds. When login is required, the next check runs in one hour. A successful login is detected automatically. Manual handoff still pauses browser checks until `browser-resume`. With Telegram enabled, `session-watch` reports a required login once per episode and confirms restored Agenda access if `notify_on_recovery` is enabled. Restarting the process resets this in-memory notification state. The commands report status without printing the application identifier or inbox contents.

`session-open config.yaml` performs the same pinned-application verification and then opens the verified Agenda stage page once; it does not submit the form or pass any challenge, and it requires manual control to be released first. Session commands never trigger a public calendar request. Run `run` and `session-watch` as separate processes.

## Test

```sh
uv sync --locked
uv run --locked pytest -q
docker compose config --quiet
```

## License

[MIT](LICENSE).

### Existing MEC reservation

Before navigating to the inbox, session commands inspect the managed tab for the selected application's MEC confirmation at `/etapas/ejecutar/<id>/1`. A matching procedure title, visible pending-payment success message, valid Montevideo appointment time and reservation series/number are required. An incomplete or mismatched receipt leaves the tab untouched. The private profile's `watcher-booking.sqlite3` records the confirmation in `booking_attempt`. Keep the same profile across restarts.

Once confirmed, session commands return `PENDING_PAYMENT` and stop without opening Chrome. This is the saved result, not a fresh payment or expiry check. The booking loop rejects further submissions for that application. The public calendar continues independently. No payment or cancellation action is performed.
