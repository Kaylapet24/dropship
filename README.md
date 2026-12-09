# Dropship Control: eBay → AliExpress

A small web server that runs an eBay store by dropshipping from AliExpress. It is built from
**modules** that you can extend or add to over time.

| Module | What it does |
|---|---|
| **Orders** | Pulls eBay orders on a schedule. It maps each line to AliExpress through its Custom SKU (`AENWD…`), waits until the order is at least 6 hours old, and then places the AliExpress order (auto or manual). It stores the AliExpress order number, fetches tracking, and lets you upload tracking to eBay. |
| **Agents** | AEWD orders are bought by hand by agents. Agents reserve orders from a pool (12h, max 3 each), enter the AliExpress order # and tracking, and you approve. Agents you trust can be set to auto-approve. A ledger records the fixed price owed per order. |
| **AliExpress Map** | Keeps the Custom SKU → AliExpress product/variant mapping. It re-checks every link (daily by default) and flags dead or out-of-stock links as **Needs remap** so you can paste a new one. |

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # then edit it
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open http://localhost:8000 and log in with `ADMIN_USERNAME` / `ADMIN_PASSWORD` from `.env`.
Also set `SECRET_KEY` (a long random value), which signs login cookies.

**Try it without any credentials:** set `MOCK_APIS=true` in `.env`. You get fake eBay orders and fake
AliExpress products, so you can click through the whole flow.

**Run the tests:** `pytest -q`

## Going live (recommended order)

1. **eBay.** On developer.ebay.com → Application Keys, copy the **Production** App ID into
   `EBAY_CLIENT_ID` and the **Cert ID** into `EBAY_CLIENT_SECRET`. Don't use the Dev ID; this app doesn't need it.
   Under User Tokens, add or pick a RuName. Put it in `EBAY_RUNAME`, and set its **auth accepted URL**
   to `PUBLIC_BASE_URL/connections/ebay/callback`. Restart, then go to **Connections → Connect eBay**
   and sign in with your seller account. The server saves the refresh token itself.
   The Connections page tells you exactly which key is wrong if eBay refuses them.
2. **AliExpress.** On openservice.aliexpress.com, create a Dropshipping app. Set its callback URL to
   `PUBLIC_BASE_URL/connections/aliexpress/callback` and put the app key and secret in `.env`.
   Then go to **Connections → Authorize AliExpress**. Tokens are stored in the database and refreshed
   automatically.
3. Use **Connections → Test connections**.
4. Add your mappings in **AliExpress Map**, one at a time or by CSV import.
5. Keep `DRY_RUN=true` and **manual** mode for a few days. Watch orders move to *Ready to order*.
   A click on *Place order* in dry run records a fake `DRYRUN-…` number.
6. Set `DRY_RUN=false`, restart, and place a real order manually. Check it on AliExpress.
7. When you trust it, switch **Orders → Auto**.

> ⚠️ **Payment:** depending on your AliExpress account, orders placed through the API may land in
> *Awaiting payment* until you pay them in AliExpress (or set up auto-pay there). Check your first real order.

## How an order line moves

```
eBay line ─ SKU matches AENWD\d+? ── no ──► No AENWD SKU
              │ yes
              ├─ mapping exists? ───── no ──► Not mapped      (button: Map SKU)
              ├─ link active? ──────── no ──► Link inactive   (button: Fix link)
              ├─ ≥ 6h since purchase? ─ no ──► Holding
              ▼
          Ready to order ── auto: next sync  /  manual: "Place order"
              ▼   (link is re-checked right before ordering)
          Ordered on AliExpress  (AliExpress order # stored)
              ▼   tracking fetched from AliExpress every 6h, or typed in
          Tracking uploaded (eBay marked shipped)  ← manual by default
```

Lines are re-evaluated on every sync. When you remap a dead link, the orders waiting on it continue
automatically. Cancelled, unpaid and already-shipped eBay orders are never ordered.

**Double-order protection:** a line is saved as *Placing…* before AliExpress is called. If AliExpress
rejects the order, the line becomes *Error* and you can retry it. If the result is unknown (for example,
a network timeout), the line is marked **UNKNOWN RESULT** and is not retried automatically. Check
AliExpress first. Then either *Retry*, or enter the AliExpress order number you find there.

## eBay Marketplace Account Deletion (required for production keys)

eBay won't fully activate a production keyset until the app handles account-deletion notifications.
The server has a public endpoint for this at `/ebay/account-deletion`. It is the only page that
doesn't need the admin login.

1. Run the server on a **public HTTPS URL** and set `PUBLIC_BASE_URL` to that URL.
2. Generate a token with `python -c "import secrets; print(secrets.token_urlsafe(48))"` and put it in
   `.env` as `EBAY_DELETION_VERIFICATION_TOKEN`. Restart the server.
3. Go to developer.ebay.com → **Alerts & Notifications** → Marketplace account deletion. Enter an
   alert email, the endpoint URL shown on **Connections**, and the same token, then click **Save**.
   eBay sends a challenge, and the server answers it automatically.
4. Click **Send Test Notification** in the portal. A line appears in **Activity**.

When a real notice arrives, the server checks eBay's signature and erases that buyer's personal data
(name, address, phone, username and the raw order payload). Order numbers, SKUs, AliExpress order
numbers and tracking are kept. Unfulfilled lines for that buyer are skipped. Later syncs won't
re-import the erased data. Only a hash of the user is kept, as an audit trail. A new module that
stores eBay user data must provide `delete_ebay_user` on its `Module`.

## Agents

* **SKU routing:** `AENWD…` lines are ordered through the AliExpress API, and `AEWD…` lines go to agents.
  The patterns can be changed in Settings → Orders.
* **Pool:** an AEWD line enters the pool once its AliExpress link is **active** and the hold time has
  passed. Lines with dead or unmapped links stay on the Orders page for you to fix (agents can't remap).
  The pool shows the eBay item name, the AliExpress link, the quantity and the price, but no buyer details.
* **Reserving:** an agent can hold at most 3 orders without an AliExpress order # (Settings → Agents).
  The buyer's address appears only while the agent holds the reservation. If no order # is entered
  within 12 hours, the order goes back to the pool. Agents can also release an order themselves.
* **Agent submits:** the AliExpress order # (the eBay note becomes `Ordered with webapp: <#> by agent <name>`),
  then the tracking number and carrier. Duplicate order or tracking numbers are refused.
* **You review** under Agents: **Approve** uploads the tracking to eBay and adds the price to the
  agent's ledger. **Send back** asks the agent to fix the tracking. **Return to pool** is only for
  orders that weren't really bought. Under **People**, turn on **auto-approve** for trusted agents:
  their tracking is then approved and uploaded straight away.
* **Price:** a fixed amount per order, set as the "Agent price" on the SKU's mapping, or the default in
  Settings → Agents. **Ledger** shows the unpaid amount per agent. After paying them outside the app,
  click **Mark paid**.
* **Accounts:** create agents under Agents → People. Agents log in at `/login`, see only their pages,
  and can change their password. Disabling an agent or resetting their password logs them out at once.
* **Cancellations:** if the buyer cancels on eBay while an order is reserved, the reservation ends.
  If the agent already ordered, you and the agent both get an alert.

## eBay notes: protection against double orders

Each sold line on eBay carries a My eBay note (visible in Seller Hub → Orders), written by the app:

| When | Note |
|---|---|
| Just before the AliExpress order is placed | `Ordering from Aliexpress with webapp` |
| After AliExpress confirms the order | `Ordered with webapp: <AliExpress order #>` |

* **Before ordering, the app reads the note from eBay.** A line whose note starts with either text is
  never ordered again. This works even if the server's database was wiped, as happens on a Render restart.
  On the next sync, those lines show as *Ordered on AliExpress*, with the order # taken from the note.
  A line stuck on *Ordering…* shows as **UNKNOWN RESULT**, because the app can't know whether that
  order went through. Check AliExpress, then enter the order # or click Retry.
* After writing the *Ordering…* note, the app reads it back from eBay. If it can't see the note, it
  doesn't order. If eBay's notes can't be read at all, nothing is ordered that round.
* Any note you wrote yourself is kept after ` | `. eBay limits notes to 255 characters.
* If AliExpress rejects an order (nothing was created), the *Ordering…* note is removed, so a retry is safe.
* In `DRY_RUN`, notes are only read, never written. A fake "Ordered" note on a real sale would
  block it once you go live.
* **Mark as ordered**: lines the app won't order itself (no AENWD SKU, not mapped, dead link…) can
  be marked as ordered with an optional order # or reference. This writes the "Ordered" note on eBay,
  and then you can upload tracking as usual.
* The note texts and the on/off switch are under Settings → Orders.

The notes use eBay's Trading API, which needs the base OAuth scope. The app now asks for it
automatically. If syncing reports `invalid_scope`, click **Connections → Connect eBay** once more.

## Settings

Credentials live in `.env`. Everything else can be changed in the UI under **Settings**: fulfillment
mode, poll interval, hold hours (6), SKU pattern, link check interval in days, the error threshold
before a link is flagged, the default shipping method, the seller memo, tracking auto-upload, and
the default carrier. **Dashboard → Pause automation** is a master kill switch.

## Project layout

```
app/
  main.py               loads modules from ENABLED_MODULES, builds the app, starts the scheduler
  config.py             .env settings
  core/                 module contract, settings store, scheduler, auth, activity log, core pages
  integrations/         ebay.py, aliexpress.py (signed IOP client), addresses.py, fakes.py, clients.py
  modules/
    orders/             models.py · service.py (logic) · routes.py · templates/ · __init__.py (Module)
    aliexpress_map/     same shape
  templates/ static/    shared layout and CSS
tests/                  end-to-end flow test (mock APIs)
```

## Adding a module later

1. Create `app/modules/<slug>/` with `models.py`, `service.py`, `routes.py` and `templates/<slug>/`.
2. In its `__init__.py`, expose `module = Module(slug=..., name=..., url_prefix=..., router=...,
   templates_dir=..., settings=[SettingDef(...)], jobs=[JobDef(...)], dashboard=fn)`.
3. Add the slug to `ENABLED_MODULES` and restart. Tables, nav entry, settings section, scheduled jobs and
   dashboard card all appear automatically.

Modules talk to each other only through each other's `service.py` public functions. For example,
Orders calls `aliexpress_map.service.resolve()` and `check_mapping()`.

New tables are created automatically on startup. If you later **change columns** on an existing table,
add Alembic (or delete the SQLite file while still testing).

## API notes and things to verify with your app

* eBay: Sell Fulfillment API `getOrders` (filtered by creation date over a lookback window) and
  `createShippingFulfillment` for tracking. Carrier codes must be ones eBay accepts (e.g. `USPS`, `UPS`, `FedEx`).
* AliExpress: `aliexpress.ds.product.get` (link health and variant stock), `aliexpress.trade.buy.placeorder`
  (configurable via `ALI_PLACE_ORDER_METHOD`, e.g. `aliexpress.ds.order.create`), and
  `aliexpress.trade.ds.order.get` (status and tracking). AliExpress response shapes vary a little
  between app types, so the parser searches the response for the fields it needs. If your first
  real calls show unexpected errors, check `app/integrations/aliexpress.py`.
* The variant to order is the AliExpress `sku_attr` (e.g. `14:193#Black;5:100014064`). Leave it blank for
  single-variant products.

## Deploying on Render

1. Put this folder in a **private** GitHub repository. `.env` and `data/` are git-ignored, so keep it that way.
2. In Render, choose **New → Blueprint**, then pick the repository. `render.yaml` creates the web
   service and a Postgres database, and asks for each secret (admin login, eBay and AliExpress keys,
   deletion token). Leave `EBAY_REFRESH_TOKEN` and `PUBLIC_BASE_URL` out: the token comes from
   Connect eBay, and Render's own address is used automatically.
3. Once it's live at `https://<name>.onrender.com`, update eBay and AliExpress with that address
   (callback URLs, account-deletion endpoint), then use **Connections → Connect eBay** and **Authorize AliExpress**.
4. Point an uptime pinger at `/health` every 10 minutes so the free service doesn't sleep.

The free Postgres database expires after 30 days, so upgrade it (or use another Postgres) before then.
The database address Render provides (`postgres://…`) works as is.

## Deploying on PythonAnywhere

FastAPI is an ASGI app, so it must be deployed with PythonAnywhere's ASGI (beta) system,
not the usual "Web" tab (WSGI). In a PythonAnywhere Bash console:

```bash
mkvirtualenv dropship --python=python3.12
pip install -r ~/dropship/requirements.txt
pa website create --domain YOURUSERNAME.pythonanywhere.com \
  --command '/home/YOURUSERNAME/.virtualenvs/dropship/bin/uvicorn --app-dir /home/YOURUSERNAME/dropship --uds ${DOMAIN_SOCKET} app.main:app'
```

* `.env` goes in `/home/YOURUSERNAME/dropship/` next to `requirements.txt`. Reload after editing it:
  `pa website reload --domain YOURUSERNAME.pythonanywhere.com`
* Don't turn on PythonAnywhere's own "password protection" for the site. It uses the same browser
  login box, so the app never sees your admin password.
* Check the server log for the line `.env file: ... (found)`. It confirms which file was loaded.

## Deploying

Run it on any small VPS behind HTTPS (e.g. Caddy or nginx), because basic auth must not travel over
plain HTTP. Run one process only (`uvicorn` without `--workers`), so the scheduler doesn't run twice.
SQLite is fine at this scale. To use Postgres instead, set `DATABASE_URL=postgresql+psycopg://…`
and `pip install psycopg[binary]`.
