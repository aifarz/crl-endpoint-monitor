# Uptime Monitor

A lightweight, headless HTTP/CRL uptime monitor. It periodically checks a list
of URLs, confirms failures before alerting (to avoid noise from transient
blips), and sends **Telegram** alerts when a target goes **down** and again when
it **recovers**. It is built to run 24/7 as a `systemd` service on Linux.

- **Python 3.11+**, `asyncio`, `httpx`. Two dependencies total.
- Fixed 5-minute cadence with no clock drift; all targets checked concurrently.
- Failure confirmation (re-check after 60s) before any alert.
- Per-target alert state machine that prevents alert spam.
- Secrets come from environment variables and are never logged.

---

## How it works

1. Every `check_interval_seconds` (default **300s**), all targets are checked
   **concurrently** with a hard **60s** total timeout each (connect + read).
   The cadence is anchored to a monotonic clock so it never drifts, and cycles
   never overlap.
2. A check **fails** if it times out, hits a connection/DNS/TLS error, or
   returns a status outside the target's accepted set (default `200–299`).
3. On failure, an **independent confirmation task** waits
   `confirm_delay_seconds` (default **60s**) and re-checks just that target:
   - re-check **succeeds** → transient blip, logged, no alert;
   - re-check **fails** → target is **confirmed down**, alert logic runs.
4. Alert state machine per target (initial state `UP`):
   - confirmed down while `UP` → become `DOWN`, send **🔴 DOWN**;
   - confirmed down while `DOWN` → suppressed, unless `repeat_alert_minutes`
     has elapsed since the last alert (then one reminder);
   - any success while `DOWN` → become `UP`, send **🟢 RECOVERED** with the
     total downtime.

`type: http` and `type: crl` are checked identically today — the `type` field
is there so CRL-specific validation can be added later.

---

## 1. Install (virtualenv + pip)

```bash
# Pick an install location and put the code there (uptime_monitor/, config, etc.)
sudo mkdir -p /opt/uptime-monitor
sudo chown "$USER" /opt/uptime-monitor
# copy the project files into /opt/uptime-monitor, then:
cd /opt/uptime-monitor

python3.11 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

Create your config from the example and edit it:

```bash
cp config.yaml.example config.yaml
$EDITOR config.yaml
```

---

## 2. Create the Telegram bot and get your chat id

### a) Create the bot (BotFather)

1. In Telegram, open a chat with **@BotFather**.
2. Send `/newbot` and follow the prompts (choose a name and a username ending in
   `bot`).
3. BotFather replies with a **token** like
   `123456789:AAExxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx`. Keep it secret — this is
   your `TELEGRAM_BOT_TOKEN`.

### b) Get your chat id (the getUpdates trick)

The bot can only message a chat that has first messaged it.

1. Open a chat with your new bot and send it any message (e.g. `hello`).
   *(For a group: add the bot to the group and send a message there.)*
2. Fetch recent updates — replace `<TOKEN>` with your bot token:

   ```bash
   curl -s "https://api.telegram.org/bot<TOKEN>/getUpdates" | python3 -m json.tool
   ```

3. In the JSON, find `result[].message.chat.id`. That number is your
   `TELEGRAM_CHAT_ID`. For private chats it's positive; for groups it's negative
   (often starting `-100`).

   ```json
   { "result": [ { "message": { "chat": { "id": 987654321, "type": "private" } } } ] }
   ```

If `result` is empty, send the bot another message and re-run the command.

### c) (Optional) Test it from the shell

```bash
curl -s "https://api.telegram.org/bot<TOKEN>/sendMessage" \
     -d chat_id=<CHAT_ID> -d text="uptime monitor test"
```

You should receive the message in Telegram.

---

## 3. Configure the secrets (EnvironmentFile)

Secrets stay out of `config.yaml`. Put them in a root-only env file that
`systemd` reads:

```bash
sudo mkdir -p /etc/uptime-monitor
sudo tee /etc/uptime-monitor/secrets.env >/dev/null <<'EOF'
TELEGRAM_BOT_TOKEN=123456789:AAExxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TELEGRAM_CHAT_ID=987654321
EOF
sudo chmod 600 /etc/uptime-monitor/secrets.env
```

> The file is a plain `KEY=value` list (no `export`, no quotes needed).

### Run it by hand first (recommended)

```bash
cd /opt/uptime-monitor
source .venv/bin/activate
set -a; source /etc/uptime-monitor/secrets.env; set +a
python -m uptime_monitor          # or: python -m uptime_monitor config.yaml
```

You should see a startup summary and a "Cycle start" line. `Ctrl+C` stops it
cleanly.

---

## 4. Install the systemd service

1. Create the service account and confirm paths:

   ```bash
   sudo useradd --system --no-create-home --shell /usr/sbin/nologin monitor
   sudo chown -R monitor:monitor /opt/uptime-monitor
   ```

2. Edit `monitor.service` if your paths/user differ (`WorkingDirectory`,
   `ExecStart`, `EnvironmentFile`, `User`/`Group`), then install it:

   ```bash
   sudo cp monitor.service /etc/systemd/system/monitor.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now monitor.service
   ```

3. Check status:

   ```bash
   systemctl status monitor.service
   ```

`Restart=always` / `RestartSec=10` mean the monitor is restarted 10s after any
exit. On stop, `systemd` sends `SIGTERM` and the app shuts down gracefully
(cancels pending tasks, closes the HTTP client, logs a clean exit).

---

## 5. View logs (journalctl)

```bash
# Follow live:
journalctl -u monitor.service -f

# Last 200 lines:
journalctl -u monitor.service -n 200 --no-pager

# Since a time:
journalctl -u monitor.service --since "1 hour ago"
```

Logs use ISO-8601 timestamps and standard levels. The bot token is never
logged.

---

## Configuration reference

See [`config.yaml.example`](config.yaml.example) for a commented template.

| Key | Default | Meaning |
| --- | --- | --- |
| `check_interval_seconds` | `300` | Seconds between full check cycles (fixed cadence). |
| `request_timeout_seconds` | `60` | Hard total timeout per GET (connect + read). |
| `confirm_delay_seconds` | `60` | Delay before the single confirmation re-check. |
| `repeat_alert_minutes` | `0` | Reminder interval for a still-down target; `0` = off. |
| `targets[].name` | — | Unique label shown in logs/alerts. **Required.** |
| `targets[].url` | — | `http://` or `https://` URL. **Required.** |
| `targets[].type` | `http` | `http` or `crl` (checked identically today). |
| `targets[].accepted_status` | `200–299` | List of healthy status codes. |

Secrets (environment variables, **not** in the YAML):

| Variable | Meaning |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Bot token from BotFather. |
| `TELEGRAM_CHAT_ID` | Destination chat id (from `getUpdates`). |

The config is validated on startup; any missing/malformed value logs a clear
error and exits non-zero (so `systemd` will report the failure).

---

## Project layout

```
uptime_monitor/
  __main__.py    # entry point: config + secrets + signals, python -m uptime_monitor
  config.py      # YAML loading and validation
  checker.py     # one HTTP GET -> CheckResult (with the hard 60s total timeout)
  notifier.py    # Telegram sendMessage with retry/backoff; redacts the token
  monitor.py     # scheduler, confirmation tasks, alert state machine
  util.py        # duration / status-set formatting helpers
config.yaml.example
requirements.txt
monitor.service
```
