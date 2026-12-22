# Running Locally — Step by Step

> **Status of the repo:** this is a **scaffold**. The connector layer and configuration are
> implemented and testable *today*. The web server (`app/web/main.py`), database migrations
> (Alembic), and the collector/pipeline bodies are **not built yet** — steps that depend on them
> are marked **[needs implementation]** with what to build.

---

## 0. Prerequisites (install once on your Mac)

- **Python 3.12+** — the project requires it (`pyproject.toml`: `requires-python >=3.12`).
  Check: `python3 --version`. If older, install via [pyenv](https://github.com/pyenv/pyenv)
  (`brew install pyenv && pyenv install 3.12.5`) or python.org.
- **Docker Desktop** — to run Postgres locally. Check: `docker --version`.
  (Alternative: a native Postgres 16 via `brew install postgresql@16` — then skip the compose step
  and point `DATABASE_URL` at it.)
- **Node.js + pm2** — only needed to run everything as background services.
  `brew install node && npm install -g pm2`. Not required for dev.
- **git** — the repo is already cloned at `~/Documents/projects/cex_option_reporting`.

---

## 1. Open the project

```bash
cd ~/Documents/projects/cex_option_reporting
```

## 2. Create and activate a virtual environment

```bash
python3.12 -m venv .venv
source .venv/bin/activate        # (.venv) should appear in your prompt
python --version                 # confirm 3.12.x
```

## 3. Install dependencies

```bash
pip install --upgrade pip
make install                     # == pip install -e ".[dev]"
```

This installs runtime deps (FastAPI, SQLAlchemy, pandas, python-okx, …) and dev tools
(ruff, black, mypy, pytest). Takes a minute or two the first time.

## 4. Create your `.env`

```bash
cp .env.example .env
```

Generate the two secrets and paste them into `.env`:

```bash
# Fernet key (encrypts CEX API credentials at rest)
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# App secret (signs web sessions / JWTs)
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Set `CREDENTIALS_FERNET_KEY=` and `APP_SECRET_KEY=` to those values. Leave the default
`DATABASE_URL` as-is if you use the Docker Postgres below.

## 5. Start Postgres

```bash
make db-up                       # docker compose up -d  (Postgres 16 + Adminer)
docker compose ps                # both containers 'running'/'healthy'
```

- Postgres → `localhost:5432` (user `cex`, password `cex`, db `cex_option_reporting`).
- Adminer (web DB browser) → http://localhost:8080 (System: PostgreSQL, Server: `db`).

Stop later with `make db-down`.

## 6. Verify the parts that work today ✅

**Connector smoke test** (no DB, no network, no exchange keys needed):

```bash
python scripts/smoke_connector.py
```

Expected: it prints a normalized balance row, a position row, the parsed underlying, and `SMOKE OK`.
This proves the CEX abstraction, factory registration, and OKX mappers work.

**Run the test suite / linters:**

```bash
make test        # pytest
make lint        # ruff
make typecheck   # mypy
```

---

## 7. Create the bronze tables ✅

Two ways; pick one:

```bash
make migrate      # alembic upgrade head — applies migrations/0001_bronze (recommended)
# or, quick dev bootstrap straight from the ORM models:
make init-db      # python -m app.cli init-db  (creates schemas + tables, no migration history)
```

Verify the tables exist:

```bash
docker exec -it cex_pg psql -U cex -d cex_option_reporting -c "\dt bronze.*"
```

You should see `bronze.ingest_run` and `bronze.raw_balance/position/margin/opt_summary/trade_fill`.

## 8. Collect data → bronze ✅

Collects every account in `core.cex_account`. Each one needs its own block in `.env`, named
after its `label`: `<LABEL>_API_KEY` / `_API_SECRET` / `_PASSPHRASE` / `_FLAG` (label `OKX_M_BOX`
→ `OKX_M_BOX_API_KEY`). An account without a block is skipped with a warning in the collector log.
Collection is split into two schedules plus a one-off backfill:

```bash
# Snapshot — point-in-time balance/positions/margin/greeks. Scheduler fires at each SNAPSHOT_TIMES_UTC
# entry (default "*:00" = every hour on the hour, UTC). Runs in the foreground:
make collect-snapshot-loop       # == python -m app.cli snapshot --loop

# History — fills/closed-positions/bills over a limited window (today + INGEST_DAILY_LOOKBACK_DAYS).
# Scheduler fires at each INGEST_TIME_UTC entry (default "*:00" = every hour; "10:00" = once a day):
make collect-loop                # == python -m app.cli history --loop

# Backfill — one-off, full available history depth (also snapshots current state), then the
# BTC-USD 1-minute index candles from the day of the earliest open/closed position:
make backfill                    # == python -m app.cli backfill   (--no-candles to skip candles)
```

For a quick manual pass without the scheduler: `python -m app.cli snapshot` or `python -m app.cli history`.

**BTC-USD index candles** (`bronze.raw_index_candle`, OKX public `history-index-candles`, no API key):
both loops (and the one-shot `snapshot` / `history`) top them up after the accounts at their usual
times; `make backfill` fills them from the earliest position. Only missing minutes are fetched
(≤100 per request, ~9 requests / 2 s), so the first backfill of ~3 months takes a few minutes.
Re-run or extend just the candles with `python -m app.cli index-candles [--since 2026-01-01]`.
Instruments: `INDEX_CANDLE_INST_IDS` (default `BTC-USD`; empty = off).

Check what landed (note the `mode` column: snapshot | history | backfill | candles | candles_backfill):

```bash
docker exec -it cex_pg psql -U cex -d cex_option_reporting \
  -c "select mode,status,row_count,started_at from bronze.ingest_run order by started_at desc limit 5;"
docker exec -it cex_pg psql -U cex -d cex_option_reporting \
  -c "select count(*) from bronze.raw_position;"
```

Run as background services with pm2 (two collector processes):

```bash
pm2 start ecosystem.config.js --only collector-snapshot,collector-history
pm2 logs
```

> pm2 tip: the ecosystem file runs `python -m app.cli ...`. Either activate the venv before
> `pm2 start`, or point it at the venv explicitly: `CEX_PYTHON=$(pwd)/.venv/bin/python pm2 start ecosystem.config.js`.

## 9. Run pipelines bronze→silver→gold ✅

```bash
make pipeline            # both stages: bronze->silver then silver->gold
make pipeline-silver     # only bronze->silver
make pipeline-gold       # only silver->gold
```

> With the pm2 `pipeline` loop running, a manual run waits (silently) for the loop's current run —
> both take the same pipeline lock. Stop the loop first and don't suspend the command with Ctrl-Z
> (a suspended run keeps the lock): `pm2 stop pipeline && make pipeline-gold; pm2 start pipeline`.

## 10. Start the web dashboard ✅

```bash
# one-time: give your seeded user a login password (seed created the user without one)
python -m app.cli set-password you@example.com     # prompts for password

make web                 # uvicorn app.web.main:app --reload  →  http://localhost:8000
```

Open http://localhost:8000, sign in, and you'll see the **Dashboard** (graphs ①–⑥: ① price with
strategy boxes, ② equity & daily P&L (②b in-kind), ③ payoff, ④ strike×expiry map, ⑤ greeks term
structure, ⑥ maturity ladder) and — for admins — the **Analyze** tab (Ⓐ, build 26: a what-if on
graph ① with virtual boxes / positions, see 10u). The Underlying / Account selectors open on the values the graphs use (the
underlying with the most legs; your only account, or all accounts). A `client` user sees only their
own subaccounts; an `admin` sees all.

> The dashboard reads the **gold** tables, so run `make pipeline` first (and keep the collectors
> running) so there's data to show.

An **admin** also gets a third tab, **Box builder** (http://localhost:8000/box-builder): pick the
account in the page header ("Box builder for account: …"), then move position legs — one by one or
as a multi-selection — between **boxes** (the GUI's name for the account's strategies) by drag & drop,
review the P&L impact, and apply. The leg filters in the Legs panel narrow the legs list only; each
box always shows all its legs. The ✎ next to a box name renames / recolors it, or deletes it: its legs
move to `unassigned` and the box is soft-deleted (Undo in *History* brings it back). Each apply writes manual pins to `core.strategy_link` (they beat every `strategy_rule`) and
recomputes silver + gold in the background.

## 10b. Upgrading an existing database to the Box builder (migrations 0016 + 0017)

```bash
pm2 stop all                      # old pipeline code can't run against the new schema
git pull                          # (or apply the patch) — then, in the venv:
make migrate                      # 0016 fill dedupe fix · 0017 position legs + strategy_link
python -m app.cli backfill        # re-collect history: recovers fills that the old
                                  # (cex_code, trade_id) key dropped — OKX keeps ~3 months of fills
make pipeline                     # builds silver.position_leg / gold.position_leg, links rows
pm2 start ecosystem.config.js
```

- **0016** — fills were deduped on `(cex_code, trade_id)`, but OKX `tradeId` is per instrument, so
  a fill sharing a tradeId with an older fill on another instrument was silently skipped. Key is
  now `(cex_code, inst_id, trade_id)` in bronze and silver.
- **0017** — the **position leg** (OKX `posId` + `cTime`) becomes the unit of strategy tagging;
  `core.strategy_link` holds manual pins; `silver.trade_fill.strategy_id` is removed (fills link
  to their leg via `position_leg_id`); closed positions are keyed on `posId + cTime`.

### 10c. Edit / delete boxes (migration 0018)

```bash
make migrate                      # 0018: core.strategy.deleted_at / deleted_by / deleted_changeset_id
pm2 restart pipeline web          # new code ignores rules of deleted boxes; ✎ edit / delete in the UI
```

### 10d. BTC-USD index candles (migration 0019)

```bash
make migrate                      # 0019: bronze.raw_index_candle
python -m app.cli index-candles   # first fill: from the day of the earliest position (or: make backfill)
pm2 restart collector-snapshot collector-history   # loops now top up the candles at their times
```

```bash
docker exec -it cex_pg psql -U cex -d cex_option_reporting \
  -c "select inst_id, count(*), min(ts), max(ts) from bronze.raw_index_candle group by 1;"
```

### 10e. Price with strategy boxes + contract size in core (migrations 0020 + 0021)

```bash
make migrate                      # 0020: core.contract_size (+ OKX BTC/ETH/SOL option rows)
                                  # 0021: silver/gold.index_candle, gold.box_shape, gold.position_leg cols
make pipeline                     # first run types all candles + builds the 1h/4h/1d bars (seconds)
pm2 restart pipeline web          # new pipeline steps + Dashboard graph ① "Price with strategy boxes"
```

Collectors: both schedules now default to **every hour on the hour** (`*:00`). If
your `.env` sets `SNAPSHOT_TIMES_UTC` / `INGEST_TIME_UTC`, it overrides the default — set them to `*:00`
(or delete the lines) and `pm2 restart collector-snapshot collector-history`.

Contract sizes now live in `core.contract_size` (one row per exchange / instrument type / underlying).
To change or add one, edit `seed/common/contract_size.csv` (build 11: was `seed/contract_size.csv`) and
run `python -m app.cli seed --table contract_size`, then `make pipeline`.

```bash
docker exec -it cex_pg psql -U cex -d cex_option_reporting \
  -c "select bar, count(*), max(ts) from gold.index_candle group by 1;" \
  -c "select subaccount_id, strategy_id, n_legs, size_coin, coin from gold.box_shape;"
```

### 10f. Telegram alerts for graph ① boxes (migration 0022, pm2 `worker`)

The `worker` process sends a Telegram message when a box on graph ① "Price with strategy boxes"
(a) reaches its top strike, (b) its bottom strike, (c) gets within X % of the top, (d) within Y % of
the bottom, (e) reaches its last expiry, or (f) is N days before it. (Build 7: a, b, e take a
threshold too — e.g. a at 0.5 % fires 0.5 % below the top strike; e at 0.25 fires 6 h before.) Only boxes with at least one
open leg are watched; each message goes out once per crossing. Critical ones (a, b, e by default)
start with 🔴 **CRITICAL** (Telegram can't color text), the others with 🟡.

```bash
pip install -e ".[dev]"           # new dependency: python-telegram-bot
make migrate                      # 0022: core.notification_setting (+ 6 BTC-USD rows), core.notification_state
```

Add the bot to `.env` — the same token and chat id your existing monitor uses work:

```bash
TELEGRAM_BOT_TOKEN=123456:ABC...  # from @BotFather
TELEGRAM_CHAT_ID=123456789        # your chat (a group id starts with -)
# optional, defaults shown:
# ALERTS_INTERVAL_SECONDS=60  ALERTS_REARM_MINUTES=60  ALERTS_EXPIRY_GRACE_HOURS=12
# ALERTS_MAX_PRICE_AGE_MINUTES=90
```

(Chat id unknown? Send your bot any message, then open
`https://api.telegram.org/bot<TOKEN>/getUpdates` — it is `result[].message.chat.id`.)

```bash
make alerts-test                  # one "alerts are set up" message in the chat
make alerts-dry-run               # what would be sent right now (sends and stores nothing)
pm2 start ecosystem.config.js --only worker    # or: pm2 restart worker
pm2 logs worker
```

Settings (per asset — every account and box of BTC-USD shares them) are in `core.notification_setting`
and are read on every check, e.g.:

```bash
docker exec -it cex_pg psql -U cex -d cex_option_reporting \
  -c "select id, asset, code, threshold, is_enabled, is_critical from core.notification_setting order by id;" \
  -c "update core.notification_setting set threshold = 3 where asset = 'BTC-USD' and code = 'near_top_pct';" \
  -c "update core.notification_setting set is_enabled = false where asset = 'BTC-USD' and code = 'last_expiry_days';" \
  -c "select * from core.notification_state order by last_sent_at desc nulls last limit 20;"
```

Keep `seed/common/notification_setting.csv` (build 11: was `seed/notification_setting.csv`) in step if
you change values in the DB — `make seed` writes the CSV values back.

### 10g. Per-box switch + Settings tab (migration 0023)

```bash
make migrate                      # 0023: core.strategy.send_notifications (default true — nothing changes)
pm2 restart web worker            # new Settings tab; worker skips boxes switched off
```

- **Per box:** Box builder → ✎ on a box (or **+ New box**) → **Send notifications** next to Color.
  Off = the worker ignores the box (no message, no state written; earlier state is kept). A box that is
  off shows 🔕 next to its name.
- **What to send:** the admin **Settings** tab → **Telegram notifications** — add, edit and delete
  rows (asset, notification a–f, threshold 0–100 for every code: % from the strike for a–d, days
  before the last expiry for e/f — 🆕 build 7: a, b, e use it too, so the critical tier can fire
  before the strike / expiry; on/off; critical; note). One row per asset + notification; the asset list is the same as the Dashboard's
  Underlying list (underlyings with positions in the accounts).

### 10h. Graph ① navigation like TradingView (build 9, no migration)

```bash
pm2 restart web                   # new static/chartnav.js + GET /api/price-candles
```

Then reload the Dashboard.

- **Move:** drag the chart. Dragging up / down also moves the prices (the **A** button under the price
  scale goes dark = prices no longer fit themselves).
- **Zoom:** click into the chart first (blue outline), then the wheel zooms **time** at the cursor and
  the prices fit. Before that click the wheel scrolls the page; Esc or a click outside releases it.
  On the price scale (right) the wheel or a drag up / down zooms **prices**; on the date scale (bottom)
  a drag left / right zooms **time**.
- **Mac trackpad:** two fingers left / right = move, up / down = zoom, pinch = zoom.
- **Back:** double-click the chart or **⟲** = the reporting period; double-click the price scale or
  **A** = prices fit again. **?** lists all gestures.
- **More data:** candles before / after the reporting period load as you move. Boxes stay those of the
  reporting period.
- **Candles:** 1H / 4H / 1D (calendar) / 1D (option) (default 1D (option); the Auto option was
  removed). The text next to the combobox shows the UTC window of each candle — fixed UTC boundaries:
  1H = HH:00–HH:59, 4H = 00:00–03:59 … 20:00–23:59, 1D (calendar) = 00:00–23:59, 1D (option) =
  08:00–07:59 next day (the option day: OKX options expire at 08:00 UTC). The 1D (option) bars are
  built by the pipeline (`gold.index_candle`, bar `1do`); the first run after the update builds them
  for the whole history.
- **Rev 2:** the date axis has twice as many ticks (e.g. every 3 days for a month), re-picked as you
  zoom. The dotted vertical line is **now** — hover it for the date and time (UTC and your local time);
  it moves on every minute.
- **Build 10 — graphs ② and ②b** work the same way on both of their charts (value scale on the
  left). With **Sync timelines** on (default) the two charts move together; one click gives the wheel
  to both. Days outside the reporting period load as you move. The **A ⟲ ?** buttons appear in the
  corner under the value scale while the mouse is over the chart. Both graphs now show times in UTC.

### 10i. Seeds per environment, matched on keys (build 11, migration 0024)

```bash
make migrate          # 0024: strategy.key + unique keys for the seeded core tables
make seed             # seed/common + seed/dev (APP_ENV, default dev) — matched on keys, no ids
pm2 restart web       # the Box builder shows each box's seed key
```

- **Folders:** `seed/common/` (contract sizes, Telegram notification settings — every environment),
  `seed/dev/`, `seed/test/`, `seed/prod/` (users, accounts, sub-accounts, boxes, rules). `APP_ENV` in
  `.env` picks the environment (`dev` | `test` | `prod`, default `dev`); `make seed ENV=test` for
  another one once. `seed/prod/` is empty for now. `seed/examples/` holds templates (not loaded).
- **No ids in the CSVs:** rows are matched on their keys — user e-mail, account `cex_code` + `label`,
  sub-account (account + `subacct_name`), box (sub-account + `key`), rule (sub-account + box +
  `match_json`), contract size, notification (asset + code). Parents are named by key
  (`user_email`, `cex_code` + `account_label` + `subacct_name`, `strategy_key`). The database assigns
  ids, so boxes made in the Box builder and rows added in Settings never clash with the seed.
- **First seed after the upgrade:** every existing row is matched — the output should say
  `0 new` for each table. Rows only in the database (e.g. boxes from the Box builder) stay as they are.
- If `make migrate` stops with *"these rows would break the new unique keys"*, merge or delete the
  listed duplicates (same account label twice, same sub-account twice, same rule twice) and run it
  again — nothing was changed.
- Full format and rules: `seed/README.md`.

### 10j. Faster bronze → silver (build 15, no migration)

```bash
pm2 restart pipeline   # nothing else — same tables, same results
```

- **Each bronze table is read once**, and only the JSON fields silver uses come from Postgres
  (`payload->>'…'`); greeks are loaded only for snapshot runs that have positions.
- **Bulk writes:** per table, all rows go in one `COPY` into a temporary staging table and one
  `INSERT … SELECT … ON CONFLICT` merges them — instead of one statement per row.
- **Unchanged rows are not rewritten** (`… DO UPDATE … WHERE (…) IS DISTINCT FROM (…)`), so a run
  leaves no dead rows behind. `silver.position_leg` (a few hundred rows) is still refreshed every
  run — its `updated_at` is the Box builder's "as of" time.
- **The pm2 loop skips silver** when no bronze row was added and none of the core rows silver
  reads (accounts, sub-accounts, boxes, rules, Box builder pins) changed since its last silver run.
  Gold still runs. A manual `make pipeline*` and the Box builder's recompute always run in full.
- Duplicate keys inside one run (two bronze rows for the same silver row): the newest bronze row
  wins. Before, the row that came last in the table's physical order won — the same in practice.
- **Log:** `silver <table>: N written (C new or changed), …` per table and `silver done in X s`
  (or `silver: skipped — no new bronze rows …`). Measured on 67k positions / 160k bronze rows:
  **158 s → 3–4 s**, silver identical row for row, and a second run changes 0 rows.

### 10k. Settings → Position hedged (build 16, migration 0025)

> **Build 22: replaced** — Q is set per box in the Box builder now and this table / Settings item
> are gone (§10q). Kept for the history of older databases.

```bash
make migrate          # 0025: core.hedged_position (empty)
pm2 restart web       # Settings shows "Position hedged" above Telegram notifications
```

- **What it is:** the hedged amount **Q** per account and asset — how much of the asset (e.g. BTC)
  the account's options hedge. It is for the future-PnL profile planned next to graph ① (Q hedged by
  the options vs. the same Q without them); nothing draws it yet.
- **Where:** admin **Settings → Position hedged**. One row per account × asset — the assets the
  account has (or had) a balance in, the same list as graph ②b's asset selector. Type Q, then
  **Save** (or Enter); **Clear** (two clicks) removes it. Empty = not set; 0 is a value.
- **Balance now** is the account's latest balance snapshot of the asset, shown for reference only:
  OKX's balance (`eq`) on an options account includes the options' own PnL, so it is not the amount
  held — that is why Q is typed in.
- **Seeding (optional):** `seed/<env>/hedged_position.csv` (columns `cex_code, account_label,
  subacct_name, ccy, qty, note`; template in `seed/examples/`). `make seed` writes the CSV values
  over values typed in Settings for the same account + asset, and `seed --replace` empties the table
  (it references `core.subaccount`) — keep values you want to survive a replace in the CSV.
- Check: `psql "$DATABASE_URL" -c "select * from core.hedged_position order by subaccount_id, ccy;"`;
  changes are in `core.audit_log` (`settings.hedged.*`).

### 10l. Alerts can't be missed silently (build 17, migration 0026)

```bash
make migrate                          # 0026: codes g / h + core.notification_feed_state
pm2 restart pipeline worker web
python -m app.cli worker --dry-run    # optional: what would be sent now
```

- **Silver ignores a snapshot run that is still being written** (`bronze.ingest_run` status
  `RUNNING`, started < 10 min ago). Before, a pipeline run that fell between the collector's
  positions write and its balances write saw every leg as "stale": the box looked closed to the
  worker for one pipeline cycle — its price alerts were not checked, then re-armed and sent again
  (e.g. "BTC-USD reached the bottom strike" every ~1–2 h while the price stayed below). The run is
  picked up by the next pipeline run once it has finished. A run still `RUNNING` after 10 min
  (crashed collector) counts as finished, and a run that ended in `ERROR` counts as before — so
  this can never hide legs. Silver reads its sources in one consistent snapshot (REPEATABLE READ).
  The alert rules themselves are unchanged.
- **New notifications** in **Settings → Telegram notifications**, per asset, threshold in
  **minutes** (1–1440):
  - `g · no_data_warning` (default 10 min) — 🟡 `⚠ alerts can't check BTC-USD: no price for 12 min`
  - `h · no_data_error` (default 30 min, critical) — 🔴 `CRITICAL · ⚠ alerts can't check …`

  "No price" = the newest price the worker has — the live OKX index, else the newest stored
  1-minute candle — is older than the threshold (no price at all = at once). The message says what
  the worker has and whether the box price alerts run on that old price or are not checked at all.
  Each is sent once per outage (h alone if both are due at once); when a fresh price is back,
  one `✅ alerts can check BTC-USD again` follows. Checked for every exchange × asset that has
  alive boxes with alerts on. The migration adds g and h, switched on, for every asset that already
  has notification settings; `seed/common/notification_setting.csv` has them for BTC-USD.
- Not covered by g / h: the worker process itself being down (it can't report that) — keep an eye on
  `pm2 status`, or add an external uptime check.

### 10m. One account at a time + graph ① future-PnL panel (build 18, no migration)

```bash
pm2 restart web
```

- **Account selector** (Dashboard, Analyze): no *All* any more — accounts sorted by name, the first
  is the default. The Underlying / ②b asset (Dashboard) and Symbol / Strategy (Analyze) lists show
  what that account has.
- **Graph ①, right of the chart:** *PnL at expiry* if BTC ends at that price — the Q
  (Position hedged of the boxes, Box builder — §10q; was Settings, §10k) with the open options of the boxes **in the legend and
  switched on** (a grey box drops out; the panel updates on every legend click), from the current
  price, no premiums. Green / red = profit / loss with options; the band out to "BTC only" is dark green where
  the options save, brown where they cost. White lines = open strikes. Hover = values in USD and
  BTC; click = pin (click again or Esc to unpin). Drag / wheel inside the panel move / zoom the
  prices only. Q not set → the panel shows the options alone ("Q not set").
- Check: `select * from core.notification_feed_state;` (armed / sent per exchange × asset × code)
  and `scripts/check_alert.sql` for a box alert.

### 10n. Auto-refresh + exact last-price time (build 19, no migration)

```bash
pm2 restart web
```

- **The Dashboard and the Analyze tab redraw themselves** every `PIPELINE_INTERVAL_SECONDS` (new data
  can't arrive faster than the pipeline writes it); the subtitle shows "Updates every 5 min · last
  HH:MM". Not while the browser tab is in the background (it catches up when you come back) and not
  in the middle of a drag. Your zoom, the values scale, boxes switched off in graph ①'s legend, a
  pinned PnL read-out, the payoff expiry and an open deals list all stay. Change the cadence with
  `PIPELINE_INTERVAL_SECONDS` and restart `pipeline` and `web`.
- **Last price** (label on graph ①, start of the PnL panel): the close of the newest stored
  1-minute index candle, timed at the END of that minute (the time the price is from). With
  snapshots every minute it is at most ~1 minute + one pipeline interval old.

### 10o. Gold rebuild without off-time (build 20, no migration)

```bash
pm2 restart pipeline   # web / worker need nothing
```

- Gold is still rebuilt in full on every run, in one transaction — but the old rows are now removed
  with `DELETE` instead of `TRUNCATE`. Pages, API calls and the alerts worker no longer wait for the
  rebuild: until it commits they read the previous gold in full, then the new gold appears all at
  once (never empty, never half-built). A slow report query no longer holds the rebuild up either.
- Gold `id`s keep counting up instead of restarting at 1 each run (nothing uses them).
- The old rows become dead rows that autovacuum removes; gold tables settle at about twice their
  live size. Check: `select relname, n_live_tup, n_dead_tup, last_autovacuum from
  pg_stat_user_tables where schemaname = 'gold' order by n_dead_tup desc;`
- To confirm nothing waits on gold any more, run this during a gold run — it should return no rows:
  `select pid, now() - query_start, wait_event, left(query, 60) from pg_stat_activity
  where wait_event_type = 'Lock' and query ilike '%gold.%';`

### 10p. Premiums, fees and realized PnL in the PnL panel (build 21, migration 0027)

**Nothing to re-collect.** The collectors store OKX's whole message in bronze, so the fields this
build needs are already there for all history: positions `pnl` / `realizedPnl` (every snapshot) and
fills `fillIdxPx`. Bronze is not touched; the pipeline reads them into new silver columns.

1. Check what bronze holds (optional):

   ```bash
   docker exec -it cex_pg psql -U cex -d cex_option_reporting -c "
   select count(*) rows, count(payload->>'realizedPnl') realized, count(payload->>'pnl') pnl
     from bronze.raw_position;" -c "
   select count(*) fills, count(payload->>'fillIdxPx') idx_px from bronze.raw_trade_fill;"
   ```

   Fills without `fillIdxPx` (if any) are priced from the 1-minute index candles instead.

2. Upgrade:

   ```bash
   pm2 stop pipeline
   make migrate          # 0027: 2 columns on silver.position_snapshot, 1 on silver.trade_fill,
                         #       4 on gold.position_leg — adds columns, deletes nothing
   make pipeline         # one-off: silver rewrites its existing snapshot / fill rows once to fill
                         # the new columns (longer than a normal run), then gold computes the cash
   pm2 restart pipeline web
   ```

3. Check the result:

   ```bash
   docker exec -it cex_pg psql -U cex -d cex_option_reporting -c "
   select status, cash_source, count(*), round(sum(open_cash_usd)) open_usd,
          round(sum(realized_cash_usd)) realized_usd, sum(cash_missing_px) unpriced
     from gold.position_leg group by 1, 2 order by 1, 2;"
   ```

   `cash_source`: `fills` = from the trades (exact), `snapshots` = open legs replayed from position
   snapshots (trades not all collected, e.g. opened before collection started, or the newest trade
   not in yet — switches to `fills` after the next history run), `summary` = closed legs from
   positions-history (whole fee at the closing price). `unpriced` should be 0.

**On graph ①:** *Premiums & fees (open)* (on by default) and *Realized (closed)* (off by default) above the chart. Premiums
on = open options counted from their entry with the premium received / paid and fees (so the V
need not meet at today's price); Realized on = + realized PnL of options closed in the period. All
in USD at the index price of each trade. The hover splits *Options* into *at expiry*, *premiums &
fees (open)* and *realized in period*. Q (Position hedged of a box, §10q) must not include option cash.

### 10q. Position hedged per box (build 22, migration 0028)

```bash
make migrate          # 0028: + core.strategy.hedged_qty / hedged_ccy; DROPS core.hedged_position
pm2 restart web       # Box builder dialog + card, graph ① panel, Settings without Position hedged
```

- **Write down the old values first** — the account Q can't be split into boxes automatically, so
  0028 drops it. The migration prints every row it drops (`0028: core.hedged_position is dropped …
  account 4 (OKX_K · Straddle sell): 10 BTC`); or, before migrating:
  `psql "$DATABASE_URL" -c "select * from core.hedged_position order by subaccount_id, ccy;"`.
- **Where:** Box builder → **+ New box** or a box's **✎** → *Position hedged*: amount (≥ 0, empty =
  not set) + asset — what the account holds now: every asset with a non-zero amount in its latest
  balance snapshot (`gold.asset_balance_timeseries`, the same rule Settings used), shown with the
  balance (`BTC · 12.53`). A box keeps its saved asset when that balance is gone (*no balance now*);
  any other asset is refused. No balances at all → the field is disabled. Save. The box card shows
  **HEDGED 2.5 BTC** after OPEN when set and not 0. Every change is in `core.audit_log`
  (`box_builder.create_strategy` / `update_strategy`, `hedged=old->new`).
- **Graph ①:** Q = sum of the Position hedged of the boxes **in the legend and switched on**, in the
  underlying's coin; switching a box off removes its Q and its options. The panel header shows
  "Q 2.5 BTC", or "Q not set" when none of the shown boxes has one.
- **Seeding (optional):** `strategy.csv` columns `hedged_qty`, `hedged_ccy` (leave them out to keep
  what the dialog set). `seed/<env>/hedged_position.csv` files are no longer loaded — delete them.
- Check: `psql "$DATABASE_URL" -c "select subaccount_id, name, hedged_qty, hedged_ccy from core.strategy where hedged_qty is not null;"`.

### 10r. Premium per day in graph ①'s hovers (build 23, migration 0029)

```bash
make migrate                 # 0029: gold.position_leg + premium_net_coin, premium_net_usd
pm2 restart pipeline web     # the next pipeline run fills them for all history (gold is rebuilt)
```

- **Hover a leg** on graph ①: *premium − fees* in coin and USD, *duration* in days, *per day*.
  Premium = every trade's premium (sold +, bought −, opening and closing trades) plus all fees;
  USD at each trade's index price (as the PnL switches). The payout at expiry is not premium.
  Duration = opening → expiry (open) / close (closed).
- **Hover a box**: the sum over its legs in the reporting period; duration from the earliest
  opening to the latest end; per day = sum ÷ duration.
- Check: `psql "$DATABASE_URL" -c "select status, cash_source, count(*), count(premium_net_coin), round(sum(premium_net_usd)) from gold.position_leg group by 1, 2 order by 1, 2;"`
  — stale legs have none (no cash computed for them); open / closed legs all should.

### 10s. Expiry by time + P&L split in the hovers (build 24, migration 0030)

```bash
make migrate                 # 0030: gold.position_leg + close_net_coin, close_net_usd
pm2 restart pipeline web     # the next run recomputes all history (close types, cash, splits)
```

- **Expiry** = a position closed within ±5 minutes of 08:00 UTC on its expiry date (OKX's `type`
  has no expiry code; 3 is liquidation). Legs closed at expiry now say *expired* (graph ① hover,
  Box builder).
- **Hover P&L** (leg and box), in coin and USD: *premium − fees* (opening trades and their fees, at
  the opening prices) + *settlement* / *closing* (closing trades, the expiry settlement and their
  fees, at the closing prices; expiry at the settlement price) — an open leg adds *value now* at the
  current price. A closed leg's coin P&L equals OKX realizedPnl.
- Checks after the run:
  ```sql
  select close_type, count(*) from gold.position_leg where status = 'closed' group by 1;   -- most 'expiry' now
  select inst_id, close_type, cash_source, premium_net_coin, close_net_coin,
         premium_net_coin + close_net_coin - realized_pnl as diff          -- ≈ 0
    from gold.position_leg where inst_id = 'BTC-USD-261119-65000-P';
  ```

### 10t. Graph ② / ②b / Analyze in USD as graph ① (build 25, migration 0031)

```bash
make migrate                 # 0031: gold.deal_ledger + fees_usd, usd_basis
pm2 restart pipeline web     # the next run recomputes deal_ledger, pnl_daily, asset_pnl_daily
```

- A closed position's USD = premium + opening fees at the opening prices + buy-backs / settlement
  and their fees at the closing prices (graph ①'s rule). Only positions without trade-price data
  keep the old rule (coin × the closing day's rate) — `usd_basis = 'day rate'`.
- **②**: hover equity in USD and coin, daily net P&L in USD and coin. **②b**: balance and daily
  P&L in coin and USD. **Analyze**: every amount in USD and coin; win rate / averages / profit
  factor on USD; the note under the KPIs says how many deals used the day rate.
- Check: `select usd_basis, count(*), round(sum(realized_pnl_usd), 2), round(sum(realized_pnl), 6) from gold.deal_ledger group by 1;`

### 10u. Analyze = admin what-if on graph ① (build 26, migration 0032)

```bash
make migrate                 # 0032: core.virtual_box, core.virtual_leg
pm2 restart web              # the pipeline, collectors and worker are unchanged
```

- **Admin only**: the Analyze link shows for admins; a client opening `/analyze` lands on the
  Dashboard, the API answers 403. The old KPI / deals tab and `/api/analyze`, `/api/deals` are gone.
- The page is graph ① of the Dashboard (same code — `static/pricebox.js`). **The legend selects the
  boxes** as on the Dashboard (click = on / off, double-click = only that box): the PnL panel, **Q**
  and the size cells add up the boxes switched on. **Editing needs exactly one box on** — then the
  bar's **Q** (Position hedged: real + virtual), ✎ / *Delete* (virtual boxes), *Clear virtual* and
  the size cells change that box. With several (or none) on, the panel is **view only**: the cells
  show the sums as plain text (no input to type into) under *VIEW ONLY* tags on the Put / Call
  heads, Q has a dashed outline, the buttons are greyed — and a click on any of them says why (an
  amber note in the bar). The legend
  also lists virtual boxes without legs and the account's real boxes with nothing in the period
  (those start switched off). *New virtual box* (name, colour, Q) shows the new box alone.
- **+** reads the OKX public option chain (no API key; the web server needs outbound HTTPS to
  `www.okx.com`): the expiries and strikes of the chart's current time / price range are drawn;
  zoom / move the chart for more. A click on an expiry label opens its strikes: Put / Call
  `bid [size] ask` per 1 BTC, in BTC and USD now. Type a size in BTC (+ buy / − sell, steps of
  0.01): the leg is drawn dotted from now to its expiry and added to the PnL panel (premium at the
  bid / ask now, no fees). On a real box the cell shows real + virtual — typing 0 closes a real
  position virtually. **Back** to all expiries: click the selected expiry's label, anywhere outside the
  panel (on the chart — not the legend / chart tools — or anywhere else on the page) or Esc; **+**
  again hides the lines.
- What-ifs are saved per account × underlying in `core.virtual_box` / `core.virtual_leg`; nothing
  else reads them (Dashboard, alerts, pipeline). They start "now" at every redraw.
- Check: `select b.id, b.strategy_id, b.name, b.hedged_qty, count(l.id) from core.virtual_box b
  left join core.virtual_leg l on l.virtual_box_id = b.id group by 1 order by 1;`
- OKX unreachable: the "+" panel shows *OKX option chain unavailable*; the graph still draws (virtual
  legs without a premium).

---

### 10v. A box's premium per day over the days left (build 27, no migration)

- **Hover a box** on graph ① (Dashboard or Analyze): *premium per day* = premium − fees ÷ the
  **days left** from now to the box's end (the latest expiry of its open legs), with
  *(N days left · deficit to cover)* or *(… · surplus to spend)*. A box that has ended shows
  *box ended, no days left*. Legs keep their per day over their own duration.
- **Analyze:** the box's premium includes its virtual legs, priced at today's bid (sold) / ask
  (bought): *premium − fees … (incl. virtual … now)*. A virtual box shows its own.
- 🆕 build 31: per day divides by **whole days, rounded up, at least 1** — a box with 0.68 days
  left divides by 1 (*1 day left*), a 2.998-day leg by 3 (*÷ 3 days*); the duration line stays exact.
- 🆕 build 32: the line reads ***(premium − fees) per day*** (legs and boxes) — what is divided is
  the premium minus the opening fees, not the *premium* line of the P&L (which is without fees).
- Upgrade: `pm2 restart web` (code only).

### 10w. Box hover reworked, fees on their own line (build 28, migration 0033)

- **Hover a box** on graph ① (Dashboard or Analyze):
  - *4 open (8 closed)* (+ *N gone from snapshots* if any) — no more *12 legs … · total 44.4 BTC*;
  - *open calls* / *open puts: long · short* = the open legs only;
  - no date row (the duration row has the dates) and no strikes row (the chart shows them);
  - the P&L in parts that add up to it: *· premium* (opening trades, without fees),
    🆕 build 29: *· settlement* / *· closing* / *· settlement + closing* (closed and partly closed
    legs, without fees) and *· value now* (open legs, price now) on **separate** lines — each only
    when the box has it —, ***· fees*** (coin and USD at the trade prices). 🆕 build 30: a **leg's**
    hover too shows *· premium* and *· fees* apart (its closing line then without fees; the rest
    unchanged). (builds 29 / 30 need only `pm2 restart web`.)
- Upgrade: `make migrate` (0033: 4 columns on `gold.position_leg`) → **`pm2 restart pipeline web`**.
  ⚠️ (corrected 3 Dec) The running `pipeline` process keeps the code it was started with: until it is
  restarted it rebuilds gold every 5 min **without** the new columns (they stay empty, and it
  overwrites a manual `make pipeline-gold` too). Restarted, it rebuilds gold at once. Until then the
  box shows *premium − fees … (opening prices; fees not split yet …)*.
- Check: `psql "$DATABASE_URL" -c "select count(*), count(premium_fee_coin), round(sum(premium_fee_usd + close_fee_usd)::numeric, 2) as fees_usd from gold.position_leg;"`
  — open / closed legs all have them; stale legs none.

### 10x. КСП panel on graph ① (build 33, no migration)

```bash
pm2 restart web
```

- **Where:** Dashboard and Analyze, graph ①, right of the *PnL at expiry* panel, on the same price rows.
- **What:** КСП = 1 − P / P0 at every price — P = *with options*, P0 = *coin only* (Q × move) of the
  PnL panel, so it follows the legend (boxes on / off), the two switches and, on Analyze, the
  virtual legs and Q. Above the current price: the share of the coin's profit the options give
  up; below it: the share of the loss they cover. Clipped to −100 … +100 %; green = the options
  help, brown = they cost; near the current price, where the move is smaller than the premiums,
  the read-out tags it *premium zone* (rev 1: filled normally, no longer faded). Without Q it
  says *needs Q*.
- **Read-out:** hover or click the PnL / КСП panels — the *КСП* row gives the real value in words.
- **Collapse:** *hide КСП ▸* above the panels; *◂ КСП* brings it back (remembered in this browser).

### 10y. Settings → Accounts (build 34, no migration)

```bash
pm2 restart web
```

- **Where:** Settings → **Accounts** (admins). One row per sub-account with its user and exchange account.
- **Editable:** the user's display name (shown top right) and the account's display name (the name
  in every account selector). Enter / ✓ saves a cell, Esc / ✕ undoes it. Everything else, the
  sub-account name included, is shown only.
- **Seed:** `make seed` writes display names back from `seed/<env>/user.csv` / `subaccount.csv` —
  change the CSVs too.
- Check: `select action, target, at from core.audit_log where action like 'settings.%.update' order by at desc limit 10;`

### 10z. Telegram alerts on a sub-account's equity (build 35, migration 0034)

```bash
make migrate                 # 0034: codes i / j + their two USD rows (on) + core.notification_account_state
pm2 restart web worker
```

- **What:** for every **active** sub-account, the worker compares its equity in USD — the newest
  point of Dashboard graph ② *Equity curve* for that account (`gold.balance_timeseries.equity_usd`)
  — with two thresholds: **i `equity_warning`** equity < **200 000 USD** (🟡) and **j
  `equity_critical`** equity < **50 000 USD** (🔴 CRITICAL).
- **Once per crossing**, per sub-account: sent, then quiet until the equity is back at or above the
  threshold (and at least `ALERTS_REARM_MINUTES` after the last message). When both are below at
  once, only j is sent.
- **Settings → Telegram notifications:** two rows with asset **USD · every sub-account** — change
  the threshold (USD), switch them on / off or critical there. One row per code for all
  sub-accounts; the API keeps their asset USD.
- **How fresh:** the equity changes with each balance snapshot (hourly by default) and gold
  rebuild; the message shows the snapshot time and its age.
- Try it without sending: `python -m app.cli worker --dry-run` (prints what would go out now — with
  the defaults, every active sub-account below 200 000 USD).
- Check:
  ```sql
  select asset, code, threshold, is_enabled, is_critical from core.notification_setting where asset = 'USD';
  -- the value each sub-account is checked against (= graph ②'s last point)
  select distinct on (subaccount_id) subaccount_id, captured_at, round(equity_usd, 2)
    from gold.balance_timeseries where equity_usd is not null order by subaccount_id, captured_at desc;
  select subaccount_id, code, armed, last_sent_at, round(last_value, 2) from core.notification_account_state;
  ```
  (psql: `docker exec -i cex_pg psql -U cex -d cex_option_reporting` when `$DATABASE_URL` isn't set.)

### 10aa. Faster silver → gold (build 36, no migration)

```bash
pm2 restart pipeline   # nothing else — same tables, same results
```

- **No more full loads:** the newest positions per sub-account, the day's coin → USD rates, the
  end-of-day unrealized PnL and the end-of-day equity come from SQL (`max(captured_at)` /
  `DISTINCT ON` per key and day). silver.position_snapshot and silver.balance_snapshot are never
  loaded whole.
- **Bulk writes:** the three minute-level tables by one `INSERT … SELECT` each, every other table by
  one `COPY`. Floats go into numeric columns as `%.15g`, exactly what the old ORM inserts stored.
- **Log:** `gold <table>: N rows in X s` per table, `gold inputs: …`, `gold done in X s`.
- **Now filled:** gold.client_pnl_daily and the equity metrics of the performance tables (the old
  code read them before writing its own rows). Nothing reads them yet.
- Measured on 20 days of minute snapshots (334k positions, 259k balances): **115 s → 7.7 s**, peak
  memory 3.2 GB → 265 MB, gold identical value for value.

### 10ab. Incremental silver + full rebuild after history (build 37, migration 0035)

```bash
make migrate                                   # 0035: silver.ingest_run_done, silver.pipeline_state,
                                               #       silver.position_leg.last_ingest_id / src
pm2 restart pipeline collector-history web     # web: the Box builder recompute is incremental too
```

- **The loop** (pm2 `pipeline`, every `PIPELINE_INTERVAL_SECONDS`): `PIPELINE_MODE=incremental`
  (default). bronze → silver reads only the bronze ingest runs it has not processed yet
  (`silver.ingest_run_done`); gold is still rebuilt in full on every tick. The first run after
  the migration is a full rebuild (there is no state yet).
- **After every history collection** (pm2 `collector-history`, at `INGEST_TIME_UTC`): a full
  rebuild of silver and gold — the daily reconciliation. `PIPELINE_FULL_AFTER_HISTORY=false` turns
  it off. The schedule is `INGEST_TIME_UTC`; an older `.env` may still say `INGEST_HOUR_UTC`,
  which is not read (the default, every hour, then applies).
- **By hand:** `make pipeline` (incremental), `make pipeline-full` or
  `python -m app.cli pipeline --mode full` (silver from all of bronze).
- **Switch back without a deploy:** `PIPELINE_MODE=full` + `pm2 restart pipeline`.
- **Rebuilds in full by itself** (and logs why) when there is no state yet, `SILVER_VERSION`
  changed, exchange accounts / sub-accounts changed, a leg has no `src`, or the incremental run
  raised (nothing of it was written).
- **Log:** `silver incremental done in 0.09 s: 25 ingest run(s) (0 again); boxes: …`,
  `silver: nothing new … skipped`, `silver: full rebuild instead of incremental — <reason>`, and a
  WARNING when rows were skipped (unresolved sub-account — the next full rebuild reads them again).
- **Look inside:** `SELECT key, value FROM silver.pipeline_state;` and
  `SELECT count(*), sum(skipped) FROM silver.ingest_run_done;`.

### 10ac. Unused core tables dropped (build 39, migration 0036)

```bash
make migrate                                   # 0036: drops core.instrument, core.pipeline_watermark
```

Both tables came with 0004 and were never read or written (silver parses `inst_id` per row; the
incremental state of build 37 is `silver.pipeline_state` / `silver.ingest_run_done`). The
migration prints a row count if one of them is unexpectedly not empty; `alembic downgrade -1`
recreates them empty. No restart needed. The worker's `--help` now lists all its alerts (a–j).

### 10ad. Option history from an OKX statement CSV (build 40, no migration)

For option positions older than the API returns (fills / positions-history ~3 months). Export the
statement in OKX (*Assets → Statement*, CSV) and import it into one account:

```bash
make import-okx-csv FILE=~/Downloads/statement.csv LABEL=OKX_K_BOX DRY=1   # report only, writes nothing
make import-okx-csv FILE=~/Downloads/statement.csv LABEL=OKX_K_BOX         # load + full silver/gold rebuild
make import-okx-csv FILE=… LABEL=… SUBACCT=<name>                          # a sub-account other than the main one
make import-okx-csv FILE=… LABEL=… FORCE=1                                 # load despite the account check (read it first)
python -m app.cli index-candles                                            # candles back to the oldest leg (graph ①, USD)
```

Options are **make variables**, not `--flags` (make would read `--force-account` as one of its
own options): `DRY=1` (`--dry-run`), `FORCE=1` (`--force-account`), `MIN_AGE=N`
(`--min-age-days N`, default 90), `NO_PIPELINE=1` (`--no-pipeline`). The flags in brackets are
for `python -m app.cli import-okx-csv FILE --label L …`.

- **Only option positions are loaded** — every other row (swaps, futures, margin, transfers …) is
  counted and skipped. Each closed position becomes the bronze rows the API would have written:
  one positions-history row, its fills, its bills (expiries included, with the settlement price).
- **Nothing the API has loaded is loaded again.** The report lists every position with its decision:

  | In the report | Meaning |
  |---|---|
  | `LOAD` | written |
  | still open at the end of the file | the API's snapshots own open positions |
  | the API already loaded this position | an API positions-history row overlaps it (±2 min) |
  | the API saw this position open | an API position snapshot inside its window |
  | the API already loaded trades of this position | an API fill with one of its bill / order ids — under **any** account (OKX ids are unique), shown as `(bill … under OKX_M_BOX/(main))` |
  | already imported from a statement | a re-run — nothing is written twice |
  | closed less than the minimum age ago | younger than `--min-age-days`: the API still returns it |
  | can't be rebuilt with certainty | opened before the file starts, a flip through zero, an expiry that doesn't match … — the whole instrument is left out |

- **Right account?** The statement names a UID, not a label. Before writing, its option bill ids
  are looked up in bronze: found under another account → `STOPPED`, exit code 1, nothing written;
  found under this one → OK; found nowhere → loads with a warning — compare the file's UID with
  the account first (a dry run shows it). On a STOP the report lists each bill found (time,
  instrument, action, which account, which collector run, whether its position would load) and,
  when they are all under one account, the label to try:

  ```
  Account check: STOP — 3 of the file's 56 option bills are already in bronze under OKX_M_BOX/(main) (3) — wrong account?
    the file's bills already in bronze under another account:
      2026-12-05 12:39  BTC-USD-270129-32000-P   Sell 2  bill 4159… → OKX_M_BOX/(main), API history  · its position: skip — still open at the end of the file
    → the statement is probably OKX_M_BOX/(main)'s — check with: make import-okx-csv FILE=… LABEL=OKX_M_BOX DRY=1
  ```

  OKX bill ids are unique per account, so a bill under another label nearly always means the file
  is that account's. `FORCE=1` loads it anyway (the report then says *STOP overridden*); trades
  the API stored under the other account are still skipped, but everything else is attributed to
  the label you gave.
- **Exit codes:** 0 loaded / nothing to load, 1 stopped by the account check, 2 bad file or
  unknown account (`import stopped: …`).
- **Boxes:** imported legs go to the account's `unassigned` box — one wide box on graph ①. Move
  them with a strategy rule (`{"opened_before": "2026-07-04"}` in `seed/<env>/strategy_rule.csv`, then `make seed`) or pins in the
  Box builder.
- **Find / undo an import:** rows have ids starting with `csv-` and a payload key `_import`; the
  load is one ingest run:
  `SELECT ingest_id, started_at, row_count FROM bronze.ingest_run WHERE mode = 'csv';`.
  To take one back, delete its rows from `bronze.raw_closed_position`, `raw_trade_fill` and
  `raw_bill` by `ingest_id`, then `make pipeline-full`.
- **Not in a statement**, so not imported: position snapshots (graph ② history, greeks) and the
  index price at each fill (USD comes from the candles — run `index-candles`).

## Running everything as services (pm2)

```bash
pm2 start ecosystem.config.js    # collector-snapshot + collector-history + pipeline + web + worker
                                 # (worker = Telegram alerts, needs TELEGRAM_* in .env — see 10f)
pm2 status
pm2 logs
pm2 stop all
```

> Tip: pm2 uses whatever `python3`/`uvicorn` is first on PATH. Either activate the venv before
> `pm2 start`, or set absolute interpreter paths (e.g. `.venv/bin/python`) in `ecosystem.config.js`.

---

## What to build next to reach a runnable web app (shortest path)

1. **Alembic + `0001_core` migration** — at least `core.user`, `cex_account`, `subaccount`, `strategy`.
2. **`app/db/`** — SQLAlchemy engine/session + models mirroring the migration.
3. **Minimal `app/web/main.py`** — FastAPI app with a health route, then login + one dashboard page.
4. **`app/ingestion/collector.py`** — wire the OKX connector to a `bronze_writer`.

That gives a vertical slice: OKX → bronze → (silver/gold) → one authenticated dashboard.
See `ARCHITECTURE.md` §8 for the full build order.
```
