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

The dashboard keeps all its panels and sortable tiles. Since
RH-OPERATIONAL-DASHBOARD-01 it has no demo data: every operational figure is a
paper pilot's own (see `docs/paper-trading-cockpit.md`). Visible text is
German.

## The ten agents

Since the agent intelligence foundation the cockpit has no agent registry of
its own. `/agents` and the dashboard's Agent Overview read the backend registry
(`GET /api/agents`, `backend/src/agents/registry.py`) through the GET-only
proxy `app/api/agents/[[...path]]` (`AGENT_API_BASE_URL`, default
`http://127.0.0.1:8120`). States, capabilities, gaps and the Solana relation
come from there; the figures come from a verified offline replay run and are
labelled `OFFLINE-REPLAY`. Nothing is telemetry: no agent is ever shown as
running. See [agent-intelligence-foundation.md](agent-intelligence-foundation.md).

The Agent Network diagram is unchanged and also heads `/agents`. The extra role
EARLY is named on `/agents` but is not one of the ten.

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

The `/scout` page stays English. API routes, evidence classes, run selection, filters and the offline
policy simulation are unchanged.
