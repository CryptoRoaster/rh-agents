# Master cockpit (RH-MASTER-COCKPIT-INTEGRATION-01)

RobinHood Agents is the product; Solana Intelligence is one domain inside it.
This change folds the Solana cockpit back into the original console frame
instead of running it as a separate dark application. Nothing was started,
called, signed or traded for it; agent workers stay off.

## Frame and navigation

Every page uses the original console: light surfaces, Avenir, the `rh/` brand
and the left sidebar (`frontend/components/console/sidebar.tsx`). The sidebar
is the one navigation for all areas:

| Entry | Target |
| --- | --- |
| Dashboard | `/` (anchor `#dashboard`) |
| Discovery | `/scout` |
| Solana | `/solana` (six areas as tabs) |
| Agents | `/agents` |
| Handel, Analysen, Positionen, Strategien, Protokoll, Einstellungen | dashboard sections (`/#trades`, …) |

The sidebar holds links only; no button, no form. `/solana/*` keeps its six
areas as a tab bar under a white header with the run picker (`?lauf=`), the
breadcrumb back to `rh/agents`, and the read-only note. The `.ck` tokens now
map to the console variables (`app/solana/cockpit.css`), so evidence colours,
tables and panels look like the rest of the console; base size is 14 px.

Readability: secondary text uses a darker shade of the original grey
(`--text-secondary` #71829d → #5b6b86), and text in the status colours uses
darker shades of the same hues (`--info-text`, `--success-text`,
`--danger-text`, `--warning-text`), so text reaches at least 4.5 : 1 on the
console surfaces; fills, charts and brand colours are unchanged.

The dashboard keeps all its panels, sortable tiles and demo data. Visible text
is German; demo values are labelled `DEMO` and real values `ECHTE DATEN`.

## The ten agents

`frontend/lib/agent-status.ts` is a static registry of COMMANDER, SENTINEL,
ORBIT, VECTOR, PULSE, SIGNAL, ATLAS, ANCHOR, FUSE and LEDGER, bound to commit
781cb41 and taken from `backend/src` and `docs/technical-handover.md`. Per role
it states the responsibility, the implemented capabilities with their code
paths, evidence and data, interfaces, operation (flags, defaults, whether it
ever ran on real data) and what is missing. It is not telemetry: the console
reads no agent state, so it never shows an agent as running.

Stages:

- `SERVICE` "Deterministischer Dienst · im Paper-Pfad": SENTINEL, LEDGER.
- `BUILT_RUNNER` "Implementiert · nur im Paper-Runner": COMMANDER
  (`PAPER_RUNNER_ENABLED=false`, `--once` only).
- `BUILT_DISABLED` "Implementiert · standardmäßig aus": the other seven; every
  worker flag defaults to false and the trading mode is OBSERVE.

The dashboard's Agent Overview shows this stage on each card next to the
clearly named demo figures, with a link to `/agents#<name>`. The Agent Network
diagram is unchanged and also heads `/agents`. The extra role EARLY is named on
`/agents` but is not one of the ten.

Solana links to agents only where documentation says so:

- ATLAS: wallet and funding analysis is documented as ATLAS's future scope
  (`docs/technical-handover.md` §13); it is not produced by ATLAS today. ATLAS
  and the wallet graph share the daily Helius budget (`docs/solana-wallet-graph.md`).
- SENTINEL: the Solana rug signals are context only; SENTINEL's
  `LP_CONTROL_UNKNOWN` rejection is the boundary, nothing feeds it.

Every other agent says "Keine dokumentierte Zuordnung".

## Solana on the dashboard

`frontend/components/console/solana-panel.tsx` reads `GET
/api/solana/overview` once and shows the latest recorded run: launches, launches
for review (derived, no fraud verdict), measured outcome windows and billed
versus approved credits, plus links to the six areas. A failed read shows the
error and no substitute values.

## Wallet coverage and API notes

`GET /api/solana/wallets` rows now carry `history_coverage` (the wallet's
analysis checkpoint, `null` when never analysed) and
`history_coverage_fixture`. The list column "Funding-Abdeckung" shows them;
`null` reads "Unbekannt: noch nicht analysiert".

`apiNote` (`frontend/lib/cockpit.ts`) translates known notes. A coded note
(`CODE: text`) shows the German label of its code and the English rest as the
original; a bare unknown code is shown as "Code der Schnittstelle"; any other
untranslated note is prefixed "Hinweis der Schnittstelle (englisch, nicht
übersetzt)". All stay bounded plain text.

The app ships a favicon (`app/icon.svg`).

## Not changed

`backend/src/agents/registry.py` and the table in `ARCHITECTURE.md` still list
several agents as planned; they were left as they are. The `/scout` page stays
English. API routes, evidence classes, run selection, filters and the offline
policy simulation are unchanged.
