# CGA livestream → Discord notifier

Posts a committee name, hearing title and YouTube link to one Discord channel when
a monitored stream is **live**. Committee checks run every five minutes, Monday
through Friday from 7 a.m. to 7 p.m. Eastern. Scheduled House and Senate sessions
are monitored separately, including evenings and weekends. No Zapier,
DigitalOcean droplet, Discord bot account or always-running computer is required.

The 23 committee feeds in `config.yml` were checked against the
[official CGA broadcast directory](https://www.cga.ct.gov/asp/menu/broadcastmedia.asp).
Ten incorrect channel IDs from the old configuration have been replaced.

## Activate on GitHub

1. Put these files on this repository's default branch (`main`). Scheduled Actions
   only run from the default branch. Let the **Tests** workflow pass.
2. In Discord, open the intended channel's **Edit Channel → Integrations → Webhooks**.
   Create a webhook and copy its URL. **Delete the old webhook**: its URL was
   committed to this public repository. Removing it from the latest file does not
   revoke the credential or erase Git history.
3. In a Google Cloud project, enable **YouTube Data API v3** and create an API key.
   Restrict the key to that API. Browser referrer restrictions will not work for
   a GitHub-hosted runner; do not restrict it to your laptop's IP address.
4. Under [repository Settings → Secrets and variables → Actions](https://github.com/WmArmitage/cga-live-notifier/settings/secrets/actions),
   add two **repository secrets**:

   | Secret | Value |
   | --- | --- |
   | `YOUTUBE_API_KEY` | Google API key with YouTube Data API v3 enabled |
   | `DISCORD_WEBHOOK_URL` | The new webhook URL for your intended channel |

5. In **Actions → Notify livestreams → Run workflow**, run these modes in order:
   - `check-feeds`: verifies the configured feeds; requires no secrets.
   - `test-discord`: sends one connection test to confirm the destination channel.
   - `dry-run`: checks YouTube and reports what would be posted, without sending
     notifications or saving history. No active streams is a valid result.
   - `check`: performs the first real check and creates the `notifier-state` branch.
6. Under **Settings → Secrets and variables → Actions → Variables**, add the
   repository variable `NOTIFIER_ENABLED` with value `true`. Scheduled checks are
   skipped until this is set. Set it to `false` to pause them; manual modes remain available.

The workflow uses the built-in `GITHUB_TOKEN` with `contents: write` to save history.
No personal access token is needed. Repository rules must permit the Actions bot to
create and update the `notifier-state` branch. If your organization limits token
permissions, allow this workflow write access under **Settings → Actions → General**.

## How delivery works

Each run fetches the latest entries from every channel's Atom feed and checks video
status through the official YouTube API in batches of up to 50. Scheduled streams
remain in the watch queue until they go live or become unavailable/finished, even
if newer uploads push them out of the feed. Ordinary uploads, upcoming streams and
finished recordings do not produce notifications. The first real run will announce
any currently live streams it discovers.

Discord requests use `wait=true`, so history is recorded only after Discord returns
a message ID. Mentions are disabled, including `@everyone` in video titles. Read
requests retry transient failures; Discord rate limits receive bounded retries.
Other delivery failures remain queued for the next run. A failed feed does not stop
other committees from being processed, but the workflow still fails visibly.

`data/state.json` contains pending video IDs and confirmed notification IDs. The
workflow restores this from the separate `notifier-state` branch and commits changes
there after a run, including partial successes from a failed run. It does not use
an expiring Actions cache or commit runtime data to `main`. Unchanged history makes
no new commit during normal polling. During idle periods, the workflow refreshes
the state branch once every 30 days to maintain repository activity. Workflow
concurrency prevents overlapping senders, and normal Git
pushes reject conflicting state updates. Never run a second production copy on a
droplet or locally while Actions is active: those copies do not share history.

## Timing and limitations

- Committee checks are scheduled every five minutes, Monday–Friday, from 7:00 a.m. through
  the final 7:00 p.m. check in `America/New_York`. The schedule follows Eastern
  daylight saving time automatically. Manual workflow runs remain available anytime.
  GitHub can delay or drop scheduled runs, so this is not an exact five-minute
  delivery promise. A stream can start and finish between checks or outside the
  scheduled hours without being detected.
- Discovery depends on YouTube publishing a stream in its channel feed. Feeds contain
  only recent entries; streams missing from the feed or removed before discovery
  cannot be detected. A stream discovered as upcoming is remembered persistently.
- GitHub automatically disables public-repository schedules after 60 days without
  repository activity. The monthly state-branch refresh is intended to prevent
  this during idle periods. Check the Actions page before each legislative session
  in case the workflow was paused, disabled, or unable to push the refresh.
- No system using a Discord webhook and a separate state store can guarantee exactly
  one delivery if a runner dies after Discord accepts a message but before history
  is persisted, or if a delivery succeeds but its response is lost. In those cases
  the next run may duplicate a notification.
- The API uses inexpensive `videos.list` requests rather than repeated channel search.
  With 23 feeds containing 15 entries each, a sweep usually needs at most 7 video
  requests, plus any older pending streams. Monitor your project's quota and Actions
  usage. Public repositories normally have free standard GitHub-hosted runners;
  private repositories use your plan's minutes.

See [GitHub scheduling behavior](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule),
[YouTube video status](https://developers.google.com/youtube/v3/docs/videos), and
[Discord webhook delivery](https://docs.discord.com/developers/resources/webhook#execute-webhook).

## House and Senate sessions

**Notify House and Senate sessions** is an independent workflow. It uses the same
Discord and YouTube secrets and the existing `NOTIFIER_ENABLED` switch. Committee
channels, detection and working-hour schedules remain unchanged.

The chamber workflow wakes every five minutes, including nights and weekends,
offset two minutes from committee checks. It restores a saved calendar plan and
refreshes the [CGA calendar feed](https://www.cga.ct.gov/basin/api/v1/calendar-events/)
and its official overrides once per hour. An Actions runner still starts for each
heartbeat; CT-N and YouTube are queried only near an unannounced chamber session.
This avoids polling broadcasts when the calendar has no relevant session due.
The calendar client includes CGA's missing public intermediate certificate while
keeping full TLS and hostname verification enabled; see `certs/README.md`.

For each House/Senate session, monitoring starts 15 minutes before the scheduled
time. It remains eligible until the later of 18 hours after the start or 6 hours
after the calendar's estimated end, allowing delayed starts and overnight coverage.
Scheduled chamber sessions therefore override the committee weekday/7 p.m. cutoff.
New or changed calendar entries can take up to an hour to be discovered. If CGA is
unavailable, the last successful plan is retained and the workflow reports failure
while still checking any known due sessions. A valid refreshed calendar replaces
the old plan, including removals and cancellations.

The checker requires CT-N's matching **live program label**, then discovers the
current YouTube video from the House (stream 2) or Senate (stream 1) player and
verifies that YouTube reports it live, without an end time. A program date or video
start date must match the scheduled session date. A playable link, an upcoming
video, an unrelated program, or a rebroadcast does not trigger an alert. If CT-N's
markup changes or its program identity cannot be confirmed, the checker will not
guess that the chamber is live. Actual session coverage should be observed on a
session day to verify CT-N's labels continue to follow these formats.

One confirmed notification is sent per chamber per Eastern calendar day. Calendar
duplicates, time changes, recesses and video restarts on the same session day do
not send additional alerts. A notification links to the chamber's CT-N player.
Confirmed deliveries are saved immediately; failed deliveries are retried on the
next check. As with committee notifications, a crash between delivery and remote
history persistence can still cause a duplicate.

Chamber calendar/history data is stored on **`chamber-state`**, independently of
the committee **`notifier-state`** branch. A failed run preserves a
`chamber-state-recovery-…` artifact. If saving chamber history fails after posting,
restore that artifact to `state.json` on `chamber-state` before retrying. Do not
replace committee history with a chamber recovery artifact.

Manual chamber modes are `calendar` (public calendar inspection), `dry-run`
(verify due broadcasts without posting/saving), and `check` (normal operation).
Local runs use a separate ignored `data/chambers.json` by default:

```powershell
.\.venv\Scripts\python.exe chambers.py --calendar
.\.venv\Scripts\python.exe chambers.py --dry-run
```

## Failure recovery

Enable GitHub Actions failure emails in your GitHub notification settings. Each run
also produces counts in its summary. Missing credentials, HTTP errors, invalid feeds
and corrupt state fail visibly without printing webhook URLs or API keys.

If the **Save history** step fails after messages were sent, pause scheduling by
setting `NOTIFIER_ENABLED=false`. Download the `notifier-state-recovery-…` artifact
from that run, and replace `state.json` on the `notifier-state` branch with the
recovered file before re-enabling checks. This prevents resending the notifications
that succeeded before persistence failed. Do not delete the state branch to fix an
error: that discards the duplicate-prevention history.

The old SQLite database is not imported automatically. Stop the droplet/Zapier
version before switching over. Historical finished streams are never announced,
but an already-live stream may be announced once at the switch.

## Local development

Use Python 3.12 or newer. From PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe app.py --check-feeds

$env:YOUTUBE_API_KEY = 'your-key'
.\.venv\Scripts\python.exe app.py --dry-run

$env:DISCORD_WEBHOOK_URL = 'your-new-webhook-url'
.\.venv\Scripts\python.exe app.py --test-discord
.\.venv\Scripts\python.exe app.py
```

The checker runs once and exits. `--config` and `--state` can override the default
paths. Local state lives under ignored `data/`. `.env.example` documents the required
variables; Python does not automatically load `.env`. Docker Compose loads `.env`
and retains state in `./data`, but also runs only once:

```sh
docker compose run --rm --build notifier
```

The automated tests cover feed parsing, live/upcoming/finished streams, failed and
partial deliveries, reruns without duplicates, dry runs, API batching, rate limits,
credential-safe errors, and real Git state restoration/conflict protection.
