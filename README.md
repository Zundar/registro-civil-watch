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

Set `notifications.channels` to `[console, telegram]` or `[telegram]` in your private YAML. Export `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`, plus `TELEGRAM_MESSAGE_THREAD_ID` for a forum topic. You may also set these values in the private `.env` beside the YAML. For Compose, mount your private YAML and pass these variables into the container.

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

Relative database and TLS paths resolve against the directory of the YAML file. When `sae.mec.gub.uy` omits its issuer, the watcher retrieves the intermediate certificate from the Certum repository over HTTPS without redirects. It checks that the intermediate signed the server certificate, keeps it in memory for this client, and retries the request once. A restart repeats discovery if needed. An unsupported issuer or failed verification produces `UNKNOWN`. For other issuers, set `http.tls_intermediates` to a PEM file of intermediates obtained from the issuing CA. The watcher still validates the hostname and requires a chain to a system-trusted root. In Compose, mount the PEM and your configuration read-only. The check rejects unknown or duplicate keys, explicit YAML tags, and values of the wrong type.

Store integration credentials and the application identifier in environment variables when using integrations that require them. The blank `.env.example` lists their names. Keep filled env files, browser profiles, state, and documents outside version control and container build contexts. Public monitoring requires no credentials and reads only the public calendar.

## Optional browser

The public watcher requires only the regular install. To use the browser commands, install the browser extra.

```sh
uv sync --locked --extra browser
uv run --locked --extra browser playwright install chromium
```

Use this section in your private configuration. Remove the legacy `connection` and `cdp_url` settings. Keep `profile_path` unchanged so the existing booking journal remains available. This private directory holds application state and is never passed to Chromium.

```yaml
session:
  enabled: true
  auto_login: true
  document_country: ar
  document_type: Pasaporte
  profile_path: ./data/chrome
```

Run `uv run --locked --extra browser registro-civil-watch browser-check config.yaml` to check JavaScript on a neutral page. Local Chromium runs with sandboxing enabled.

Each session command starts a fresh sandboxed Chromium on demand and closes it on exit. `session-watch` reuses one page and its cookies across polls within the process. No browser service, debugging port or previously opened tab is required.

### Optional OpenAI integration

`session-open` handles simple integer arithmetic locally. If `OPENAI_API_KEY` is set in the environment or in the private `.env` beside your YAML, unresolved questions automatically use `gpt-4.1-mini`. Set `openai_model: null` under `session` to disable this even with a key present. With a missing or blank key, unresolved questions return `QUESTION_UNRESOLVED` without a network call. No gateway or additional Python packages are required.

When enabled, each unresolved question's text goes to the OpenAI Responses API with `store: false`. It may contain private data. Only one numeric answer is accepted. A timeout, temporary API failure or invalid answer can trigger up to two retries (1 and 2 seconds of backoff, 20-second socket timeout per attempt). A longer Retry-After takes precedence up to 20 seconds, beyond which the command stops retrying. Each call may incur charges. Retries never submit the form.

### Optional foreign-document login

Set `session.document_country` to the foreign issuing country's two-letter lowercase code and `session.document_type` to the exact Spanish option. Automatic login is off by default.

Put the document number in `MEC_USERNAME`, the password in `MEC_PASSWORD`, and the selected stage in `MEC_APPLICATION_ID` in a private `.env` beside the YAML. Use mode `0600` and the account running the watcher. Exported values take precedence. Each line uses literal `KEY=value` syntax without quoting, shell expansion or inline comments. Never source the file in a shell. Keep this plaintext file out of Git, backups, logs and browser traces. Older installations should transfer the login values from their previous private file and remove that file after verifying access.

On redirect to the ID Uruguay login page, the watcher selects Usuario Gub.uy and the foreign-document flow. It verifies the application again on return to MEC. Failed sign-in or a second factor leaves `LOGIN_REQUIRED`. The running watcher allows one attempt until Agenda is verified again. Restarting or running a one-shot command permits another attempt. Confirmed reservations still take precedence over sign-in.

### MEC session checks

Put a single `MEC_APPLICATION_ID=123456` line with the numeric stage ID in `.env` next to the YAML. An exported `MEC_APPLICATION_ID` takes precedence. The watcher reads the ID once at startup. Restart it to switch applications.

- `session-check config.yaml` checks the exact application in the MEC inbox.
- `session-watch config.yaml` checks every 600 seconds by default. If login is required it waits an hour. Telegram can report login expiry and recovery.
- `session-open config.yaml` submits the verified question form once using **Siguiente**. Run it only when you intend to advance that application. The command requires one certificate and previously accepted terms. It selects the configured office, reads the personal calendar and stops before selecting a date, booking a slot or paying. This command can change server state even in `notify_only` mode.

`CALENDAR_EMPTY` means the office returned an empty availability list. `CALENDAR_DATES` prints the calendar dates in ascending order (YYYY-MM-DD). Times are not checked at this stage. A missing or inconsistent calendar returns `UNAVAILABLE`. A verified receipt returns `PENDING_PAYMENT`. An unsuccessful question step ends this run. It does not block future calendar visits. Only an uncertain final booking returns `BOOKING_UNCONFIRMED` and prevents another booking attempt. The local `.agenda.txt` snapshot beside the profile contains questions and any filled answers.

The public calendar runs independently with `run`.

### Optional single-reservation agent

The default `booking.mode: notify_only` never launches a booking agent. **Setting `booking.mode: auto_reserve` authorizes a real reservation** for the stage in `MEC_APPLICATION_ID`. Use the browser extra, enable the session and automatic login, and configure OpenAI as above. Use one persistent private profile directory per deployment. The agent currently supports only the verified single-certificate procedure at office 213. Keep `auto_payment: false`.

Run `uv run --locked --extra browser registro-civil-watch run config.yaml`. A public opening at startup or newly added times trigger one background worker. Public polling continues independently. Neither `check-once` nor `session-open` starts the slot agent. The agent uses the same authenticated page throughout a pass. The agent has one Playwright tool and up to 16 turns. It writes Python Playwright expressions with its own selectors, such as `page.get_by_role("button", name="10:15").click()`. Interactions run on the live tab. Inspection, JavaScript and screenshots use a filtered offline DOM copy, so layout may differ. Visible form text can be sent to OpenAI. The tool restricts browser profile access, files, navigation and outgoing requests. The application checks the earliest observed future time in Montevideo and submits only after verifying the date, time and Agenda form.

The agent writes a private `agent.jsonl` inside `session.profile_path` with timestamps, event types, calendar response status, dates, times, method names and outcomes. It excludes raw pages, response bodies and credentials. A booking intent is saved immediately before the final confirmation click. A confirmed receipt prevents further bookings for that stage. A pending submission allows a read-only check via the inbox link, never a blind resubmission. A newly displayed question alone cannot rule out an existing booking. There is no automatic payment. The positive availability flow has been exercised on a local stand and still needs verification against live available slots.

### Optional operational reporting

Telegram uses the Bot API directly. The continuous watcher reports new public slots, sustained calendar errors and recovery. With automatic booking it also reports an agent start, a stop or an unconfirmed result, and a confirmed appointment time with a payment reminder. Do not run a second Telegram updates consumer.

To enable cloud reporting, set the corresponding group of values from `.env.example` in the private environment. Use HTTPS base endpoints without the signal path.

- Grafana Cloud Loki receives state changes and agent events via `GRAFANA_CLOUD_OTLP_ENDPOINT` (including `/otlp`), `GRAFANA_CLOUD_OTLP_INSTANCE_ID` and `GRAFANA_CLOUD_OTLP_API_KEY`.
- Better Stack receives OTLP spans for polls, Agenda, agent runs and tools via `BETTERSTACK_OTLP_ENDPOINT` and `BETTERSTACK_OTLP_SOURCE_TOKEN`.

The service name is `registro-civil-watch`. Polls with the same state and slots emit a timing span without a duplicate log. Only operational names, status codes, timestamps and correlation IDs go to the exporters. Delivery is best effort with a bounded in-memory queue. Calendar monitoring continues if either destination is down.

### Existing MEC reservation

The first check consults `watcher-booking.sqlite3` in the configured state directory before starting Chromium. A saved confirmation for this ID returns `PENDING_PAYMENT` and prevents another submission. This is a historical result and does not verify current payment or expiry. During a run, a receipt on the current page is checked before navigating away. Keep the journal across restarts. A new process cannot recover a receipt from an old Chrome tab.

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
