# Automations (scheduled tasks) with this plugin

Short answer: **yes, and it already works the way Cindy is built** — an automation is an ordinary
Cindy agent task with a prompt and a cron. When this plugin is installed and enabled on the computer
where that task runs, the agent in that run can call the `deals_*` tools like any other tool. The
plugin is the *target* of the automation, not the scheduler.

## What was actually verified (2026-11-22, this machine)

| Check | Result |
|---|---|
| Cindy scheduler exists and is reachable from an agent | `cindy_scheduler` exposes `schedule_create`, `schedule_update`, `schedule_list`, `schedule_get`, `schedule_list_runs`, `schedule_pause`, `schedule_resume`, `schedule_run_now`, `schedule_delete`, webhook and pre-run-hook tools |
| Automations are real agent runs with a prompt + cron | `schedule_list` returned five active schedules on **Randall**, e.g. `"0 2 * * *"`, `"0 */6 * * *"`, each `executionMode: agent`, `agentKind: pi`, running a local LM Studio model |
| A prompt can call plugin tools | yes in principle: an automation prompt is a normal agent turn, and installed plugins' tools are available to it. This is exactly how the existing "Email and tasks automation" calls the Gmail/DS Note/TickTick plugins |
| This machine | one schedule created and fired on 2026-11-23 (see below) |
| An automation that actually ran | **verified** — see the receipt below |

### The verified run (2026-11-23)

A real schedule was created and fired on this computer:

| Field | Value |
|---|---|
| id | `08d952ef-eb4f-49d0-af7a-fc94fc829352` |
| name | Deal Hunter — test behu (ranná kontrola) |
| cron | `0 8 * * *`, `Europe/Bratislava`, recurring |
| agent / model | `pi` / `anthropic/claude-haiku-5-5` via provider `xd` |
| run id | `b28259be-b74d-4deb-bf5d-4e2996bd9dbe` |
| outcome | `success`, 54 s, **$0.0070** actual cost, 130 792 tokens |
| what it did | tried the plugin tool, found it not installed, fell back to `python bridge/deal_hunter_bridge.py status` + `alerts`, reported 274 deals, 7 enabled shops, 0 alerts, and the run time |

### The verified run, on the right model route (2026-11-23, 22:59)

| Field | Value |
|---|---|
| id | `39e35f56-f79a-40bf-bb5c-03c2ce6b8937` |
| name | Deal Hunter — ranná kontrola |
| cron | `0 8 * * *`, `Europe/Bratislava`, recurring, active |
| model | **`gemini-3.6-flash` via `google-gemini-api`** (its own connection, not the managed budget) |
| run | `596e7153-001c-4047-897f-79f2d5546688` |
| outcome | `success`, 78 s, **$0 actual cost**, 152 243 tokens |
| report quality | correct: cited `price_history: 0`, `price_tracking_ready: false`, said "0 drops = no data, not no changes" and quoted `price_tracking_note` |

Re-run after the price-tracking fix (same schedule, gemini): run `039ec9e8-…`, success, ~2 min,
$0 actual, and this is the report it produced:

```
História cien: price_history.rows 274, unikátnych URL 274, ready true, len jeden baseline záznam
Alerty: price_drops 0, new_lows 0, new_lows_withheld_no_history 274
note: "274 listing(s) were withheld from new_lows because they have only one price observation.
       A new low needs at least two sightings to mean anything."
```

That is the honest version of the earlier "0/0/0": the data now exists, and the answer explains why
a "new low" cannot be claimed from a single measurement.

**Model route is the part to get right.** Providers are separate connections with separate billing:

| Provider | What it is | Use it when |
|---|---|---|
| `google-gemini-api` | your own Gemini API key | **default choice for automations** — verified above, $0 on the account budget |
| `opencode-zen` / `opencode-go` | OpenCode subscription | also fine, many models, its own quota |
| `xd` (Cindy AI · Personal) | managed Cindy credits | only when you mean to spend that budget; it has a hard cap and fails with `429 ExceededBudget` once reached |
| `openrouter` | your own OpenRouter key | only if the key is alive; a dead key fails with `401 User not found.` |
| `cindy-local-lmstudio` | LM Studio on the machine running the task | free, but that machine must have LM Studio up (this is what Randall's schedules use) |

A first test on this machine used `xd` and burned $0.0115 of the managed budget before hitting
`429 ExceededBudget: Spend=3.0029, Budget=3.0`; a second attempt on `openrouter` hit
`401 User not found.` (dead key). Both are recorded so the same route is not tried twice.

That receipt is the answer to "can Cindy run a scheduled task that uses this plugin": yes, and the
prompt survives the plugin being absent because the fallback is written into it. Once `deal-hunter`
is installed and enabled, step 1 of the same prompt resolves to the real tool and the fallback never
runs — no edit needed.

A scheduled run cannot answer a permission prompt, so a prompt that only uses plugin tools is the
safer target: keep the CLI fallback for the transition period, then drop it.

## The three ways to get one

### 1. Plugin recommendations (no permission needed)

`ghost.json` ships five `recommendations`. Cindy shows them on the home screen as ready-made tasks.
Clicking one sends its prompt as a normal user message, and the agent then calls the tools itself.
Nothing new is granted, nothing runs on a timer, and the list can be replaced at runtime.

| id | What it does |
|---|---|
| `find-best-offer` | asks what you want, then `deals_status` + `deals_search` with `max_sites 3` |
| `morning-price-check` | `deals_alerts` over the last 3 days, no new scrape |
| `check-my-limit` | `deals_watchlist list`, then `deals_alerts` at your target price |
| `read-last-report` | `deals_reports read` and a summary of the newest report |
| `set-up-shops` | `deals_status` + `deals_health`, then `deals_configure` to switch shops |

### 2. Ask an agent to create a schedule

The agent has `schedule_create`, so this works today for any prompt that names the tools:

> Vytvor mi automatizáciu každý deň o 8:00 na tomto počítači. Prompt: „Zavolaj deal-hunter
> `deals_alerts` s `days` 1 a `threshold_pct` 5. Ak sa objavil pokles alebo nové minimum,
> vymenuj ich s cenou a odkazom; inak odpovedz jednou vetou a nič nerob. Nový search nespúšťaj.“

What the agent passes, and why it matters:

```json
{
  "name": "Deal Hunter — ranné poklesy",
  "prompt": "...",
  "cronExpr": "0 8 * * *",
  "timezone": "Europe/Bratislava",
  "recurring": true,
  "silentWhenIdle": true,
  "device": "<deviceId of the computer that has the plugin>"
}
```

- `device` is required when the plugin lives on another computer; omit it for this one.
- `silentWhenIdle: true` keeps a quiet morning quiet; the prompt decides when to call
  `schedule_notify_current_run`.
- Model choice is the user's: `schedule_list_models` shows what each computer can run. That
  model *is* the judge — the automation reads the listings the engine returns and ranks them.
  The engine itself calls no model, so there is nothing else to configure.

### 3. Manually, in Cindy's own UI

Automations → new → paste a prompt from `docs/AUTOMATION-PROMPTS.md`. Same result, no agent needed.

## After the plugin is installed: the exact call

Everything is prepared; nothing is created yet (deliberate — an automation that cannot reach the
plugin tools just fails at 08:00). Once `deal-hunter` shows as installed and enabled on this
computer, create the first one with these arguments:

```json
{
  "name": "Deal Hunter — ranné poklesy",
  "prompt": "Zavolaj deal-hunter deals_alerts s days 1, threshold_pct 5 a low_days 7. Ak sa objavil pokles ceny, nové minimum alebo podozrivá akcia, vymenuj ich s cenou v EUR, obchodom, percentom a odkazom. Ak nie je nič, odpovedz jednou vetou \"Bez zmien.\" a nič ďalšie nerob. Nespúšťaj deals_search, nič nekupuj a do watchlistu nič nepridávaj.",
  "cronExpr": "0 8 * * *",
  "timezone": "Europe/Bratislava",
  "recurring": true,
  "silentWhenIdle": true
}
```

Omit `device` when the schedule runs on the same computer as the plugin. From another computer pass
`"device": "29ca842d466b17b11297b33945423b588166eea5e77cafd5c85cc9989a729259"` (DracieVajko).

Verification after the first fire: `schedule_list_runs` on that schedule should show one run whose
summary names deal counts, and `deals_alerts` history in `state/deals.db` should not have
grown. If the run reports `UNKNOWN_TOOL`, the plugin is not enabled where the task ran — check
`device` and the plugin's enabled state, not the prompt.

## Prompts that fit this plugin's limits

An automation-run agent has a limited turn budget and a web of its own. Keep the prompt narrow:

- **Prefer read-only tools** (`deals_alerts`, `deals_history`, `deals_report`s, `deals_watchlist list`).
  They answer in milliseconds from `state/deals.db`.
- **A search inside an automation should be capped**: `max_sites: 2`, `pages_per_site: 1`,
  `max_rounds: 1` via `deals_configure`, or pass them per call. An uncapped search can take longer
  than the automation's own patience.
- **Do not let an automation buy, delete or rewrite** anything. The only write the tools offer is
  the watchlist, and it should require an explicit prompt instruction.
- **State what "nothing to report" means**, or the run will pad its summary.

Ready-to-paste prompts: `docs/AUTOMATION-PROMPTS.md`.

## What the plugin itself cannot do

It cannot create a schedule on its own. Cindy only lets a plugin **open a prefilled automation form**
(`cindy.agent.requestSchedule`), and only when the manifest declares `agent.schedule`, `badge` and a
`panel`. This plugin declares none of those: a badge needs a panel to land on, and a panel is not
built yet. Recommendations plus the agent's `schedule_create` cover the same need without that
plumbing.
