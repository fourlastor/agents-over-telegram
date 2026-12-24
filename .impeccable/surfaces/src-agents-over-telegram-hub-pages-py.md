---
version: 1
slug: "src-agents-over-telegram-hub-pages-py"
primary_target: "src/agents_over_telegram/hub/pages.py"
related_targets: ["src/agents_over_telegram/hub/dashboard.py"]
---

## Scope
The web dashboard of the agent hub: every page under /dashboard. Mode: operate.

## Job
An owner opens it from Telegram, on a phone or a computer, to see if something needs them.

## Constraints
No scripts. Nothing from other sites. No inline style attributes. Everything written by agents is escaped. Pages work in light and dark.

## Direction contract
**THESIS:** Every project is a metro line and its agents are the stations, so a broken connection is visible as a gap. It refuses the grey admin table.

**OWN-WORLD:** Ink bar, pale cool ground, white panels, one saturated colour for each project, sign yellow only for what needs a person. Thick lines, ring stations, square letter bullets, Hanken Grotesk.

**STORY:** The owner reads one sentence, sees what to do and where, opens that project, and closes the page.

**FIRST VIEWPORT:** Ink bar with three places and the number of problems. A 44px sentence, "2 things need you". The yellow panel with each problem and its next step. Below, one row for each project: letter bullet and name, the line with its stations, the number of messages at the right. On a phone the line runs down the card.

**FORM:** Metro line map, position 3 of 7 in the ordered list. seed:ae99236fd78e1daa

**FINISH:** "unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance"

## Open decisions
None. Both owners agreed that a small script may update the pages later, in a separate change. Every page must still work without it.
