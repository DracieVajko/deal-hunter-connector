# Ready-to-paste automation prompts

Each block is a complete prompt. Paste it into a Cindy automation prompt field, or hand it to an
agent with `schedule_create`. They assume the plugin `deal-hunter` is installed and enabled on the
computer that runs the task.

Rules they all follow: read before you scrape, cap the scrape, never invent a price, never write
without being told to.

---

## 1. Morning price drops (daily 08:00)

```
Zavolaj deal-hunter deals_alerts s days 1, threshold_pct 5 a low_days 7.

Ak sa objavil pokles ceny, nové minimum alebo podozrivá akcia:
vymenuj ich ako zoznam — názov, cena v EUR, obchod, o koľko percent, odkaz.
Ak nie je nič, odpovedz jednou vetou "Bez zmien." a nič ďalšie nerob.

Nespúšťaj deals_search, nič nekupuj a do watchlistu nič nepridávaj.
```

## 2. Watchlist target check (daily 18:00)

```
Zavolaj deal-hunter deals_watchlist s action list.

Ak je zoznam prázdny, odpovedz jednou vetou že watchlist je prázdny a skonči.
Inak pre každú položku zavolaj deal-hunter deals_alerts s below_price rovnajúcim sa jej
target_price_eur.

Vymenuj iba položky, ktoré sú na cieľovej cene alebo pod ňou, s cenou a odkazom.
Ak nič nie je pod cieľom, odpovedz jednou vetou. Nič nezapisuj a nič nekupuj.
```

## 3. Weekly report recap (Sunday 17:00)

```
Zavolaj deal-hunter deals_reports s read true, limit 3 a max_chars 12000.

Zhrň najnovší report v piatich bodoch: čo sa hľadalo, koľko ponúk prešlo,
traja najlepší kandidáti s cenou a odkazom, čo engine odfiltroval a prečo,
a čo by stálo za nový search.

Ak report neexistuje, povedz to jednou vetou a skonči. Nespúšťaj nový search.
```

## 4. Weekly fresh scan, capped (Monday 09:00)

```
Zavolaj deal-hunter deals_status a zisti, ktoré obchody sú zapnuté.

Potom zavolaj deal-hunter deals_search s promptom z môjho zadania v mojich slovách,
ale obmedz ho: max_sites 2, winners 3, limit 8.

Zhrň výsledok: najlepšie tri ponuky s cenou, stavom a odkazom; koľko bolo odfiltrovaných
a prečo. Ak sa nič nenašlo, povedz to a navrhni konkrétnejší prompt alebo iné obchody.

Nič nekupuj a do watchlistu nič nepridávaj.
```

## 5. Watch one thing until it drops (every 6 hours)

```
Zavolaj deal-hunter deals_watchlist s action trend, url <SEM VLOŽ URL> a days 14.

Ak je aktuálna cena nižšia ako target_price_eur, alebo ak trend ukazuje pokles o viac
ako 10 %, vymenuj to s cenou, cieľom a odkazom — to je moment, kedy ma to zaujíma.
Inak odpovedz jednou vetou "Zatiaľ bez zmeny." a nič nerob.

Nič nezapisuj, nič nekupuj.
```

---

## Scheduling hints

- Timezone in every schedule: `Europe/Bratislava`.
- Model: any model the user picks for the automation; that model is the judge. The plugin
  configures no model and the engine calls none.
- `silentWhenIdle: true` for 1, 2, 3 and 5 — they are only interesting when they find something.
- If the plugin lives on another computer, pass that computer's `device` id when creating the
  schedule; a task cannot call a plugin that is not installed where it runs.
- A search in an automation: always cap `max_sites`; `deals_configure` can set the caps once
  (`max_sites`, `pages_per_site`, `max_rounds: 1`) so every later call inherits them.
