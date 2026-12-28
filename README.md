<p align="center">
  <img src="assets/readme/logo.svg" alt="Registro Civil Watch calendar with a sun clock set to 09:30" width="140">
</p>

# Registro Civil Watch — Appointment alerts for Uruguay

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-6942D5.svg)](pyproject.toml)
[![GitHub stars](https://img.shields.io/github/stars/Zundar/registro-civil-watch?style=social)](https://github.com/Zundar/registro-civil-watch/stargazers)

Registering your own foreign birth certificate in Montevideo? **Registro Civil Watch** checks the [public appointment calendar](https://sae.mec.gub.uy/sae/agendarReserva/Paso1.xhtml?e=9&a=82) and shows new times in your terminal. Enable [**Telegram alerts**](#-telegram-alerts) to get a message with the times and a link to your [MEC inbox](https://bpmgob.mec.gub.uy/etapas/inbox).

The [sample configuration](config.example.yaml) watches *Inscripción Extranjeros Exclusiva para Titulares* at **Av. Uruguay 933** (office 213). Public monitoring needs no account, browser or API key.

> ## 🪄 Let AI set it up
>
> Paste this into a coding assistant with terminal access.
>
> > Clone https://github.com/Zundar/registro-civil-watch into a new directory. Run the offline configuration check in the README and show me the result. Stop before contacting the calendar.
>
> [Skip to manual setup](#-quick-start)

## 📅 What will I see?

In this [test run](tests/test_monitor.py#L293-L318), the first check finds a 09:15 slot. A minute later, the watcher prints just the new 09:30 slot. When the third check fails, both times stay on record.

```text
OPEN
  2026-12-31T09:15-03:00
OPEN
  2026-12-31T09:30-03:00
UNKNOWN
```

| Result | What it means |
| --- | --- |
| `OPEN` | The calendar lists appointments. Times are local to Montevideo. |
| `CLOSED` | The office reports no available slots. |
| `UNKNOWN` | The check was inconclusive. The watcher keeps the last verified list. |

## ❓ FAQ

**Will an alert book an appointment?**
No. The default `notify_only` mode leaves booking to you. An opening can disappear before you reach MEC. [Automatic booking](#-automatic-booking) requires separate setup.

**How often does it check?**
By default, the watcher waits 60 seconds after a successful poll. It backs off after errors and respects the server’s `Retry-After` deadline.

**Why did I get `UNKNOWN (queue cooldown)`?**
The next poll is due later. Watchers on the same host share the queue’s waiting period by default. The `run` command retries automatically.

## 🚀 Quick start

Install **Python 3.11+** and [uv](https://docs.astral.sh/uv/). Run this from the repository root. On first use, uv installs the locked dependencies. The configuration check itself runs offline.

```sh
uv run --locked --no-dev \
  registro-civil-watch \
  check-config config.example.yaml
```

You should see `Configuration OK (notify_only, console).` An unreadable or invalid configuration returns exit code 2.

**Start watching** and press Ctrl+C to stop.

```sh
uv run --locked --no-dev \
  registro-civil-watch \
  run config.example.yaml
```

**For a single check**, use `check-once` instead. It prints all visible times, updates the snapshot and exits with code 1 on `UNKNOWN`. With Telegram enabled, it queues eligible alerts for `run` without sending them.

```sh
uv run --locked --no-dev \
  registro-civil-watch \
  check-once config.example.yaml
```

<details>
<summary><strong>Run with Docker Compose</strong></summary>

[Compose](compose.yaml) mounts the sample read-only. The default command checks it offline as an unprivileged user.

```sh
docker compose build
docker compose run --rm watcher
```

For continuous monitoring, make `data/` writable by the container user. On Linux, use your own UID and GID to share state with the CLI.

```sh
mkdir -p data
WATCHER_UID="$(id -u)" \
WATCHER_GID="$(id -g)" \
  docker compose run --rm watcher \
  run /config/config.yaml
```

For Telegram, mount your private YAML read-only in place of the sample and pass the Telegram variables into the container.

</details>

## 🔔 Telegram alerts

1. Copy [`config.example.yaml`](config.example.yaml) to `config.yaml`. Under `notifications`, set `channels: [console, telegram]` or `channels: [telegram]`.
2. Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. For a forum topic, also set `TELEGRAM_MESSAGE_THREAD_ID`. Export them or use a private `.env` beside the YAML.
3. Check the settings and start the watcher with your private configuration.

```sh
uv run --locked --no-dev \
  registro-civil-watch \
  check-config config.yaml
uv run --locked --no-dev \
  registro-civil-watch \
  run config.yaml
```

The bot sends new slots in Montevideo time with a link to MEC. By default, it also reports three consecutive failed checks and subsequent recovery.

<details>
<summary><strong>Which openings trigger an alert?</strong></summary>

| When a slot appears | Setting under `notifications` |
| --- | --- |
| On the first snapshot | `notify_on_first_open` |
| After an empty calendar | `notify_on_reopen` |
| While other slots are available | `notify_on_new_slots` |

All three default to `true`. Failed deliveries retry on the next verified poll while the slot remains available. A lost acknowledgement can cause a duplicate. The watcher uses the Bot API directly. Avoid running a second Telegram updates consumer.

</details>

## ⚙️ Configuration and history

Start with the [v4 YAML](config.example.yaml). Relative paths resolve from the YAML directory. The validator rejects unknown or duplicate keys, explicit YAML tags and incorrect types.

**Keep private data local.** [`.env.example`](.env.example) lists the variable names. The watcher user must own `.env` (mode `0600`). Write one literal `KEY=value` per line without quotes, expansion or inline comments. Exported values take precedence. Never source the file. Keep credentials, application IDs, state and documents out of Git, build contexts, logs and shared backups.

<details>
<summary><strong>SQLite history and shared polling limits</strong></summary>

The first verified snapshot counts every visible slot as an addition. Each poll prunes events older than `state.history_days` (default 30). To see the latest changes, run this from the sample configuration directory.

```sh
sqlite3 data/state.sqlite3 "
  SELECT datetime(observed_at,
           'unixepoch') AS observed_utc,
         event, slot
  FROM slot_history
  ORDER BY id DESC LIMIT 20"
```

Keep the same `state.coordination_directory` (default `data/coordination`) for every watcher reading the same queue on a host, even with different `state.database` paths. It stores the next allowed poll time across restarts.

</details>

<details>
<summary><strong>TLS certificate troubleshooting</strong></summary>

If `sae.mec.gub.uy` omits its issuer, the watcher fetches the intermediate from Certum over HTTPS without redirects. It verifies the issuer’s signature on the server certificate, keeps the intermediate in memory and retries once. Discovery repeats after a restart if needed.

An unsupported issuer or failed verification yields `UNKNOWN`. For another issuer, set `http.tls_intermediates` to a PEM file of intermediates from the issuing CA. Mount it read-only in Compose. Hostname verification and a chain to a system-trusted root remain mandatory.

</details>

<details>
<summary><strong>Optional logs and traces</strong></summary>

Set the relevant variables from [`.env.example`](.env.example) using HTTPS base endpoints without the signal path.

- **Grafana Cloud Loki** receives state changes and agent events. Set `GRAFANA_CLOUD_OTLP_ENDPOINT` (including `/otlp`), `GRAFANA_CLOUD_OTLP_INSTANCE_ID` and `GRAFANA_CLOUD_OTLP_API_KEY`.
- **Better Stack** receives spans for polls, Agenda, agent runs and tools. Set `BETTERSTACK_OTLP_ENDPOINT` and `BETTERSTACK_OTLP_SOURCE_TOKEN`.

The service name is `registro-civil-watch`. Exporters send operational names, status codes, timestamps and correlation IDs. Unchanged polls emit a timing span without a duplicate log. Delivery uses a bounded in-memory queue. Monitoring continues during outages.

</details>

## 🔐 Personal MEC access

Skip this section for public alerts. The browser commands work with one existing application in your MEC inbox.

> ⚠️ **`session-open` can change your application even in `notify_only` mode.** It clicks **Siguiente** once on the verified question form, selects the office and reads available dates. It stops before choosing a date, booking or paying.

<details>
<summary><strong>Install Chromium and configure an existing application</strong></summary>

```sh
uv sync --locked --extra browser
uv run --locked --extra browser \
  playwright install chromium
```

Replace the `session` section in your private `config.yaml`. Remove legacy `connection` and `cdp_url` fields. Preserve your existing `profile_path` so the booking journal stays available.

```yaml
session:
  enabled: true
  auto_login: false
  document_country: null
  document_type: Pasaporte
  openai_model: null
  profile_path: ./data/chrome
```

```sh
uv run --locked --extra browser \
  registro-civil-watch \
  browser-check config.yaml
```

This checks JavaScript on a neutral page. Each session command opens fresh sandboxed Chromium as needed and closes it on exit. The private profile directory holds application state. Chromium never uses it as a browser profile.

Set `MEC_APPLICATION_ID` to the numeric **stage ID** in your private `.env`. Restart to switch applications.

For automatic sign-in, set `auto_login: true`, use the issuing country’s lowercase two-letter code (e.g. `ar`) for `document_country` and match the exact Spanish `document_type`. Set `MEC_USERNAME` to the document number and `MEC_PASSWORD` to the password in `.env`.

On redirect to ID Uruguay, the watcher uses **Usuario Gub.uy** and the foreign-document flow, then verifies the application again. Failed sign-in or a second factor leaves `LOGIN_REQUIRED`. The running session watcher tries once until it verifies Agenda again. Restarting or running a one-shot command permits another attempt.

</details>

<details>
<summary><strong>Check the inbox and read personal dates</strong></summary>

```sh
uv run --locked --extra browser \
  registro-civil-watch \
  session-check config.yaml
```

- `session-check` verifies the selected stage in the inbox once.
- `session-watch` reuses one page and its cookies. It checks every 600 seconds by default and waits an hour after `LOGIN_REQUIRED`. Telegram can report expiry and recovery.
- Use `session-open` only if you intend to advance the application. It requires one certificate and previously accepted terms. The private `.agenda.txt` file beside the profile records questions and any filled answers.

`CALENDAR_DATES` lists dates in ascending order (`YYYY-MM-DD`) without times. `CALENDAR_EMPTY` means the office returned an empty list. A missing or inconsistent calendar returns `UNAVAILABLE`. A failed question step leaves future visits possible.

</details>

<details>
<summary><strong>Optional OpenAI processing and costs</strong></summary>

`session-open` handles simple integer arithmetic locally. With `openai_model: null` or a missing or blank key, unresolved questions return `QUESTION_UNRESOLVED` without a model call.

The sample YAML defaults to `session.openai_model: gpt-4.1-mini`. With a model and `OPENAI_API_KEY` configured, unresolved question text goes to the OpenAI Responses API with `store: false`. **Questions can contain private data. Each request may incur charges.** Only a single numeric answer is accepted.

Temporary failures, timeouts and invalid answers can trigger two retries after 1 and 2 seconds, with a 20-second socket timeout per attempt. A longer `Retry-After` takes precedence up to 20 seconds. Beyond that the watcher stops retrying. Model retries never submit the form.

</details>

## 🎫 Automatic booking

**Setting `booking.mode: auto_reserve` authorizes a real reservation** for the stage in `MEC_APPLICATION_ID`. Only the single-certificate procedure at office 213 is supported. Payment stays manual. The [local test](tests/test_booking_stand.py) covers a successful reservation. Booking a live opening remains unverified.

<details>
<summary><strong>Enable one reservation and protect against duplicate submissions</strong></summary>

Set up the browser, automatic login and OpenAI access above. Use one persistent private `session.profile_path` per deployment and keep `auto_payment: false`. The agent may send visible form text and images of the filtered page to OpenAI.

```sh
uv run --locked --extra browser \
  registro-civil-watch \
  run config.yaml
```

An opening at startup or a newly available time triggers one background worker while public monitoring continues. Neither `check-once` nor `session-open` starts this worker.

The agent has up to 16 turns. Playwright interactions use the live tab. Inspections, JavaScript and screenshots use a filtered offline copy whose layout may differ. Before submitting, the watcher verifies the Agenda form, date and earliest observed future time in Montevideo.

**Keep `watcher-booking.sqlite3` inside `session.profile_path` across restarts.** The watcher records intent immediately before the final click.

- `BOOKING_UNCONFIRMED` blocks resubmission. The watcher can check the receipt through the inbox. A new question alone cannot rule out a prior booking.
- `PENDING_PAYMENT` can come from a saved confirmation before Chromium starts. It blocks another booking for that stage. Check MEC for current payment or expiry status.

The watcher checks the current page for a receipt before leaving it. A new process cannot recover an old tab. The private `agent.jsonl` records timestamps, events, calendar status, dates, times, methods and outcomes. Telegram can report agent starts, stops, uncertain results and confirmed times with a payment reminder.

</details>

## 🧪 Development

Run the offline tests and validate Compose.

```sh
uv sync --locked
uv run --locked pytest -q
docker compose config --quiet
```

[CI](.github/workflows/ci.yml) scans incoming commits before testing and building the container. For staged-file checks, install Gitleaks 8.30.1 and enable the [pre-commit hook](.githooks/pre-commit) once per clone. If you already have a hook, merge the check into it instead of overwriting it.

```sh
hooks=$(git rev-parse --git-path hooks)
install -m 755 .githooks/pre-commit \
  "$hooks/pre-commit"
```

## 📄 License

[MIT](LICENSE)
