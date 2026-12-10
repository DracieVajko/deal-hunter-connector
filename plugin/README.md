# Deal Hunter

Find out what a product actually costs right now across Slovak, Czech, German and Dutch
shops — and keep the answer, so next week you can see what moved.

A real browser opens real listings on Alza, Bazos, Nay, Amazon.de, NKON, Ecoprodukt and
eBay. Prices are converted to EUR and adjusted for shipping, then a model you run locally
(LM Studio / Ollama) — or a cloud key, if you prefer — judges every listing against what
you asked for. You get a ranked shortlist, a Markdown comparison and a JSON file you can
diff later.

## What you can ask for

- *"Mini PC 32 GB RAM pod 500 eur"* — a fresh search across the enabled shops.
- *"What did we find last week under 200 eur?"* — instant, from the stored database.
- *"Did the price of this listing move?"* — one saved deal, its price history and trend.
- *"Anything that dropped more than 10 %?"* — price drops, new lows and suspected fake
  promotions.
- *"Watch this one, tell me if it goes under 150"* — a watchlist entry with a target price.
- *"Show me the full report"* — the Markdown comparison that the last search wrote.

## What ships inside

The plugin carries the engine it runs: a Python project with Playwright browser
automation, a SQLite deal database, price tracking and report generation. The plugin is
the adapter — settings, tools and a skill — not a reimplementation.

Nothing is sent to Cindy or to any vendor. Search results stay on this computer, in the
install folder next to the plugin: `state/deals.db`, `state/reports/` and
`browser_profile/`. They survive a plugin update, because the engine inside the package is
code only — the database, reports and browser profile are written one folder above it.

## What you need

1. **Python 3.11–3.13** with the engine's packages. The requirements file ships with the
   plugin: run `pip install -r <plugin>/engine/requirements.txt` against that interpreter,
   then press **Check engine** in the settings and point `python_exe` at it if it is not on
   the PATH.
2. **One browser** — Chrome or Brave is detected automatically; the engine launches its
   own profile, it does not take over yours.
3. **A model**, for judging listings. LM Studio or Ollama locally (start the server first),
   or a cloud key in the engine's `.env`. Without one, searches still collect listings but
   cannot rank them.

Both paths are set in this plugin's settings. **Check engine** there tells you at a glance
what is ready.

## Signing in

Shops that need an account (eBay, Facebook Marketplace) ask you once. Either let the engine open a
visible browser for you (`deals_login` with `action: "open"`), or point it at the browser you already
use — start Chrome/Brave with `--remote-debugging-port=9222` and its logins are used automatically.

## Honest limits

- SK, CZ, DE and NL markets only; the engine has no adapters elsewhere.
- Login-gated shops (eBay, Facebook Marketplace) need a one-time sign-in in the engine's
  own browser profile. A fresh install is signed out.
- Price drops and alerts only know what earlier runs recorded. An empty result usually
  means no history yet.
- A search with several shops and a cold local model can take minutes. The time limit is
  yours to raise, up to 15 minutes per search.
- The engine is a separate program with its own configuration (`engine/config.yaml`) —
  that file decides which shops are enabled, not this plugin.
