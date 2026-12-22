# Polish news in Hebrew

The bot collects Polish RSS reporting, filters for relevance to residents of Poland,
and translates accepted stories into short Hebrew summaries for Telegram.
National developments and significant regional health, education, transport,
housing and public-safety news are eligible. Sports, lifestyle, routine minor
incidents and opinion polls remain excluded.

## Delivery and repeat prevention

- Delivery is daily-only by default, while ingestion continues on its existing
  schedule. Set `NEWS_TELEGRAM_ALERTS_ENABLED=1` only to opt into separate immediate
  alerts; these use `NEWS_TELEGRAM_MIN_SCORE` (default 40). Routine local crime
  receives no city bonus. Optional immediate alerts are separate from the digest's
  daily story budget.
- For Telegram-only operation set `NEWS_SELECT_BEFORE_TRANSLATE=1`,
  `EMAIL_DIGEST_ENABLED=false` and `NEWS_TELEGRAM_ALERTS_ENABLED=0`. Collection
  stores Polish headlines and excerpts without model calls. Sources include GUS,
  URE, UOKiK and the RCB bulletin index. The editor sees Warsaw publication and
  digest times and prioritizes the last 24 hours. Major ongoing developments can
  qualify for up to 48 hours. The digest excludes transient air alerts and
  filters weather warnings older than six hours. Date-only RCB bulletins are
  restricted to the current Warsaw date and reviewed for continued validity.
- Pools over 200 candidates are screened in batches of up to 60 by the classifier
  model. Final selection uses `NEWS_FINAL_SELECTION_MODEL` (defaults
  to the summary model), so the cheapest screener does not make the final
  editorial decision. Verified Hebrew finalists are checked for editorial relevance
  again before delivery; rejected filler can be replaced from the bounded reserve
  pool. Delivered stories from the preceding seven days inform selection;
  material new developments remain eligible. Only the strongest candidates fetch
  full sources and receive Hebrew summaries and verification. Shortlisted
  articles bypass redundant classification. When using GPT-5.4 mini, final selection
  and Hebrew verification use a bounded low reasoning allowance. The final
  selector compares up to 200 screening survivors together, avoiding another
  cheap elimination round for a slightly larger combined shortlist.
- `NEWS_DAILY_TRANSLATION_LIMIT=16` limits new translation candidates per Warsaw
  day, including failures and reserves (configurable 10–20). Successful drafts
  are cached before sending; a failed send can reuse them. The allowance is
  persisted before model calls, so restarting the process does not reset it.
  Each candidate can still require internal translation retries. Unverified
  technical failures may be tried again the next day while within 48 hours;
  intentional editorial skips are rejected separately. Preview mode neither
  claims the allowance nor caches drafts. Enabling email or immediate alerts, or
  setting `NEWS_SELECT_BEFORE_TRANSLATE=0`, translates stories during collection.
  The evening Telegram digest reuses those drafts and applies the same seven-day
  delivery history, source verification, and reserve selection in every mode.
- The daily brief uses up to `NEWS_DIGEST_MAX_ITEMS` verified Hebrew summaries
  (default 8, maximum 10), each with its own source. Concrete decisions, reports,
  emergency warnings and other observable developments rank above commentary
  and political reactions. Pending stories are re-ranked at delivery time.
  A separate editorial selection pass may choose fewer than eight rather than
  fill slots with routine local incidents or recycled reactions. It requires a
  substantive Polish stake for foreign reporting and prioritizes national policy,
  appointments and oversight. `NEWS_EDITORIAL_MODEL` defaults to the classifier
  model, with one retry if the returned selection is invalid. Large candidate
  pools require multiple screening calls; they are not truncated by rule score.
- A Hebrew copy editor checks only the stories about to be sent (a batch call
  for the brief, additional batches if reserves are needed, or one call per
  immediate alert). It checks sentence subjects,
  grammar, names, units and institutional terminology against retained original
  Polish source text. Older queued items fetch their source before editing.
  Verified edits must include quotations that actually occur in the source, and
  output numbers must be supported by it. Failed validation gets one targeted
  repair attempt; stories that still fail stay pending.
  Unknown names can retain their original Latin spelling.
  `NEWS_HEBREW_EDIT_MODEL` defaults to the summary model. This is a model-based
  quality safeguard, not a guarantee of factual accuracy.
- Only one completed daily brief can be sent per Warsaw calendar day, even if
  cron invokes it twice. Partial-send retries count stories already delivered
  against that day's configured limit. A long brief may still span several
  consecutive Telegram messages because of the platform's length limit.
- Only successfully delivered entries are marked sent. Omitted entries remain
  pending for up to 48 hours after ingestion/publication; older entries expire separately
  and are never labelled delivered. Successful message chunks are committed
  before sending the next chunk.
- Normal eight-story briefs use short linked outlet names and count rendered text
  (UTF-16 units), excluding hidden URLs and HTML tags. They stay in one message
  whenever they fit; splitting occurs only above a conservative 4,000-unit limit.
- In legacy ingestion mode, translation/formatting/geography failures are queued separately from deliberate
  editorial skips. They get up to three total attempts, with backoff, while still
  within 48 hours of publication. Exhaustion is reported to the administrator.
  Valid Hebrew prefixes such as ה־NIK no longer trigger a non-Hebrew rejection.
- Legacy story memory covers queued stories, alerts and daily digests from the
  preceding seven days. The newest 2,000 records are searched locally; up to 40
  candidates ranked by vocabulary overlap are compared with the incoming summary.
  The model rejects repeated facts and preserves material updates or uncertain
  matches. This is bounded, probabilistic duplicate detection, not a guarantee.
- `NEWS_NOVELTY_ENABLED=1` enables this comparison by default. Deferred translation
  checks only translated finalists against delivered history and other finalists in
  the same brief; legacy ingestion
  checks each accepted article. `NEWS_NOVELTY_MODEL` defaults to
  the classifier model. Set `NEWS_NOVELTY_ENABLED=0` to disable semantic checks;
  identical-copy checks still run. API or parsing failures retain the article.
- Existing database history is reused. No database reset is needed. As with any
  remote send, a crash after Telegram accepts a message but before the database
  commit can cause a retry; Telegram sending and SQLite cannot be atomic.
- Every completed model response with provider usage records an `API usage:` log
  line containing stage, model, input, cached-input and output token counts.
  It contains no article text or credentials. SDK retries without a usable
  response may not appear; these logs are not a replacement for provider billing.

## Setup and scheduling

Run `setup.sh <repository-ssh-url>`, configure `/opt/polish_news/.env`, and make
`run.sh` executable. Both ingestion and the daily brief need cron entries:

```cron
CRON_TZ=Europe/Warsaw
0 * * * * /opt/polish_news/run.sh
0 20 * * * /opt/polish_news/run.sh send-telegram-digest
```

This example sends the brief at 20:00 Warsaw time. Verify that your cron daemon
supports `CRON_TZ`, or configure the scheduler's timezone explicitly. The wrapper's
`TZ` setting controls application time, not a cron daemon that ignores `CRON_TZ`.
The shared lock prevents ingestion and digest jobs from updating state together.
Updating the repository does not install or change the VM's crontab.

Before merging onto `main`, review the PR and back up `seen.db` using SQLite's
backup facility. The deployment workflow installs dependencies and deploys only
after the tests pass. The new status column is added automatically on first run.

## Tests

```sh
pip install -r requirements-dev.txt
python -m pytest -q
```

Tests use temporary databases and mocked model/Telegram calls. They do not send
messages or measure live-model duplicate accuracy. New regression cases cover
queued/sent history, material-update handling, delivery failures, chunking,
expiry, category breadth and national-policy alert scores.

To inspect a live preview without sending Telegram messages or marking stories
delivered, run with the bot's environment loaded:

```sh
python main.py --preview-telegram-digest
```

The preview uses model calls and fetches sources; database initialization may run
normal migrations/expiry. Use a SQLite backup copy and a temporary `DB_PATH` for
strictly isolated testing. It does not override the once-per-day guard for actual
delivery.
