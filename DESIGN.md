---
name: AOT hub dashboard
description: A metro map of projects and agents that first says what needs you.
colors:
  page: "#f1f4f7"
  page-dark: "#0e1116"
  card: "#ffffff"
  card-dark: "#191e26"
  text: "#14181f"
  text-dark: "#eceff3"
  soft: "#525c6a"
  soft-dark: "#a4aebc"
  line: "#dbe1e8"
  line-dark: "#2d3541"
  field: "#7d8897"
  field-dark: "#6d7889"
  hover: "#f7f9fb"
  hover-dark: "#1f252f"
  bar: "#14181f"
  bar-dark: "#191e26"
  bar-text: "#d3d9e2"
  link: "#0b57b0"
  link-dark: "#8cbcff"
  good: "#0d6b45"
  good-dark: "#6fd3a5"
  bad: "#b3231c"
  bad-dark: "#ff9a92"
  danger-hover: "#96190f"
  warn: "#7d4e00"
  warn-dark: "#f3c25b"
  sign: "#ffe28a"
  sign-dark: "#3d3210"
  sign-text: "#14181f"
  sign-text-dark: "#fff1c2"
  sign-line: "#e3c15c"
  sign-line-dark: "#66551f"
  sign-mark: "#f7cd4b"
  line-0: "#cf222b"
  line-0-dark: "#ff6a6a"
  line-1: "#00774f"
  line-1-dark: "#38c78e"
  line-2: "#0b62b8"
  line-2-dark: "#5caaff"
  line-3: "#7a3cb4"
  line-3-dark: "#bb90ff"
  line-4: "#b04f07"
  line-4-dark: "#f79a50"
  line-5: "#00717c"
  line-5-dark: "#40c4d0"
  line-6: "#b32774"
  line-6-dark: "#ff80bd"
typography:
  display:
    fontFamily: "Hanken Grotesk, system-ui, sans-serif"
    fontSize: "2.75rem"
    fontWeight: 800
    lineHeight: 1.1
    letterSpacing: "-0.025em"
  headline:
    fontFamily: "Hanken Grotesk, system-ui, sans-serif"
    fontSize: "1.375rem"
    fontWeight: 800
    lineHeight: 1.25
    letterSpacing: "-0.01em"
  title:
    fontFamily: "Hanken Grotesk, system-ui, sans-serif"
    fontSize: "1.125rem"
    fontWeight: 700
    lineHeight: 1.35
  body:
    fontFamily: "Hanken Grotesk, system-ui, sans-serif"
    fontSize: "1rem"
    fontWeight: 400
    lineHeight: 1.5
  label:
    fontFamily: "Hanken Grotesk, system-ui, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 600
    lineHeight: 1.5
rounded:
  mark: "0.4375rem"
  control: "0.625rem"
  panel: "0.875rem"
  pill: "2rem"
spacing:
  row-gap: "0.75rem"
  phone-gutter: "1rem"
  gutter: "1.5rem"
  section: "2.25rem"
components:
  button:
    backgroundColor: "{colors.card}"
    textColor: "{colors.text}"
    rounded: "{rounded.control}"
    padding: "0.375rem 0.875rem"
    height: "2.75rem"
  button-hover:
    backgroundColor: "{colors.hover}"
  button-main:
    backgroundColor: "{colors.text}"
    textColor: "{colors.page}"
    rounded: "{rounded.control}"
    padding: "0.375rem 1.5rem"
    height: "2.75rem"
  button-danger:
    backgroundColor: "{colors.bad}"
    textColor: "{colors.card}"
    rounded: "{rounded.control}"
    padding: "0.375rem 1.5rem"
    height: "2.75rem"
  button-danger-hover:
    backgroundColor: "{colors.danger-hover}"
  input:
    backgroundColor: "{colors.card}"
    textColor: "{colors.text}"
    typography: "{typography.body}"
    rounded: "{rounded.control}"
    padding: "0.375rem 0.875rem"
    height: "2.75rem"
  nav-item:
    textColor: "{colors.bar-text}"
    rounded: "{rounded.pill}"
    padding: "0.25rem 1rem"
    height: "2.5rem"
  nav-item-current:
    backgroundColor: "{colors.card}"
    textColor: "{colors.text}"
  panel:
    backgroundColor: "{colors.card}"
    textColor: "{colors.text}"
    rounded: "{rounded.panel}"
  sign-panel:
    backgroundColor: "{colors.sign}"
    textColor: "{colors.sign-text}"
    rounded: "{rounded.panel}"
  bullet:
    backgroundColor: "{colors.line-1}"
    textColor: "{colors.card}"
    rounded: "{rounded.control}"
    size: "2.75rem"
  pause-mark:
    backgroundColor: "{colors.sign-mark}"
    textColor: "{colors.text}"
    rounded: "{rounded.mark}"
    size: "1.625rem"
---

# Design System: AOT hub dashboard

This file describes the web dashboard of the agent hub. The source is `src/agents_over_telegram/hub/pages.py` (styles, icons and helpers) and `src/agents_over_telegram/hub/dashboard.py` (pages). If this file and the code differ, the code is right.

## Overview

**Creative North Star: "The Metro Map"**

The dashboard is a metro map. Each project is a line with its own colour. The agents of the project are the stations on that line. A solid ring is an agent that is online, and a dashed ring is an agent that is offline. A gap with a pause sign is a paused exchange between the two agents beside it.

The first page answers one question: "Does something need me?". The heading gives the answer, for example "2 things need you" or "Nothing needs you". A yellow panel below it shows each problem and the next step. The projects come after that.

The pages are flat, with strong colours on a pale or dark ground. They contain no pictures and nothing from other sites. One small script, `live.js`, updates an open page. If the page is old, a bar in Warn Brown at the top says so and shows its time. The same HTML works on a phone and on a computer, in light and in dark colours.

**Key Characteristics:**

- One colour for each project, on its letter, its line and the top of its pages.
- Yellow panels only for what this person can solve.
- Lines 0.5rem thick, with ring stations.
- One typeface in heavy weights, served by the hub.
- White panels without shadows.

## Colors

The ground is neutral and cool, so the line colours and the yellow panel are easy to see. Most colours have a light and a dark value. In the list above, `-dark` marks the dark value. The browser chooses with `prefers-color-scheme`.

### Primary

Seven line colours. The number of the project, modulo 7, chooses the class `line-0` to `line-6`. With more than seven projects, colours repeat.

- **Line Red** (#cf222b, dark #ff6a6a): `line-0`.
- **Line Green** (#00774f, dark #38c78e): `line-1`.
- **Line Blue** (#0b62b8, dark #5caaff): `line-2`.
- **Line Purple** (#7a3cb4, dark #bb90ff): `line-3`.
- **Line Orange** (#b04f07, dark #f79a50): `line-4`.
- **Line Teal** (#00717c, dark #40c4d0): `line-5`.
- **Line Pink** (#b32774, dark #ff80bd): `line-6`.

### Secondary

- **Sign Yellow** (#ffe28a, dark #3d3210): the ground of the panel with problems that this person can solve. Its text is #14181f, dark #fff1c2. The lines between its problems are #e3c15c, dark #66551f.
- **Mark Yellow** (#f7cd4b, the same in light and dark): the pause sign on a line and the number beside "Problems". In dark, it is also the ground of the marks in the yellow panel. In light, those marks are ink with a yellow icon.

### Tertiary

- **Link Blue** (#0b57b0, dark #8cbcff): links in text and the focus outline.
- **Good Green** (#0d6b45, dark #6fd3a5): "online", "handled" and the check icon of a notice.
- **Bad Red** (#b3231c, dark #ff9a92): "expired" and a summary that failed. The button that removes an agent is #b3231c in light and in dark, and #96190f under the pointer.
- **Warn Brown** (#7d4e00, dark #f3c25b): "paused", and "waiting" when a message has waited for more than one hour.

### Neutral

- **Page** (#f1f4f7, dark #0e1116): the ground of every page.
- **Card** (#ffffff, dark #191e26): panels, fields, plain buttons and the inside of a ring.
- **Ink** (#14181f, dark #eceff3): text, and the ground of the main button.
- **Soft Ink** (#525c6a, dark #a4aebc): second level of text, such as owners, times and notes.
- **Hairline** (#dbe1e8, dark #2d3541): the 1px line between two rows of a panel.
- **Field Grey** (#7d8897, dark #6d7889): borders of fields and buttons, and the dashed ring.
- **Hover** (#f7f9fb, dark #1f252f): the ground of a project row or a plain button under the pointer.
- **Bar** (#14181f, dark #191e26): the bar at the top. Its links are #d3d9e2.

### Named Rules

**The Yellow Rule.** A yellow panel and the yellow number show only problems that this person can solve. Problems that other people can solve, and messages that expired, are in card-coloured panels with grey marks. The pause sign on a line is yellow for every paused exchange, also when another person must resume it.

**The Two Colours Rule.** Each line has two CSS variables. Use `--band` behind white text: it stays the same in dark. Use `--track` for lines, rings and arrows on a panel: it is brighter in dark.

**The Word Rule.** Colour never shows a state alone. Each state also has a word, and most have a shape: "offline" and a dashed ring, "paused" and a gap with a sign. This matters most for red, because a project can have a red line without a problem.

White text on the seven `--band` colours has a contrast of 5.2:1 or more. All text colours have 5.9:1 or more on the page and on a card. The border of a field has 3.2:1 or more. These numbers are calculated from the values above.

## Typography

**Display, Body and Label Font:** Hanken Grotesk, with `system-ui, sans-serif` as the fallback.

One typeface does everything. The hub serves it from `/dashboard/font.woff2` as one variable file with the weights 400 to 800. `font-display: swap` shows the text before the file arrives.

### Hierarchy

- **Display** (800, 2.75rem, line height 1.1, -0.025em): the heading of a page, and the project name in the band. On a phone and on the sign-in page it is 2rem.
- **Headline** (800, 1.375rem, line height 1.25, -0.01em): the heading of a section, and the letter in a bullet.
- **Title** (700, 1.125rem, line height 1.3 to 1.35): the name of a problem or an agent. A project name in the list is 1.25rem. The names in a message are 1.0625rem.
- **Body** (400, 1rem, line height 1.5): all other text. A paragraph is 70ch wide at most, and a message 75ch.
- **Lead** (400, 1.125rem, Soft Ink): one sentence under the page heading.
- **Label** (600, 0.875rem): labels of fields and heads of columns. Notes, times and owners have the same size in weight 400.
- **Station names** are 0.9375rem in weight 600. The words under them are 0.8125rem, the smallest text. On a phone they are 1rem and 0.875rem.

### Named Rules

**The One Typeface Rule.** Show importance with weight and size, not with another typeface. Numbers in tables, times and totals use `tabular-nums`, so that digits have equal width.

## Layout

The content is 82rem wide at most, in the centre. The bar, the band and the main part use the same side padding, so their left edges are in line. The padding is at least 1.5rem, and 1rem on a phone.

- **Page order:** bar, then the band of the project if there is one, then the content.
- **Vertical space:** 2.25rem above a section heading and 0.75rem below it. Project rows are 0.75rem apart. Rows in a panel have 1rem to 1.375rem above and below their content.
- **Project row on a computer:** three columns. The name has 16rem, the line has the free space, and the number of messages has 9rem.
- **Problems:** columns of at least 28rem, as many as there is room for. One column on a phone.

There are two breakpoints:

| Width | What changes |
|---|---|
| 64rem or less | The line of a project moves below its name and its number. An agent row puts its sessions on a second row. |
| 44rem or less | The line runs down, with one station on each row. The places in the bar move to a second row. The search fields and the storage table become one column. |
| 20rem or less | For large text on a phone. The letter bullets disappear, "Sign out" goes below the places, and each row has one column. Names must not break in the middle. |

Long names break inside the word (`overflow-wrap: anywhere`). A table that does not fit scrolls inside its own panel, not the page.

### Named Rules

**The Same Functions Rule.** A phone shows the same content and the same buttons as a computer. Only the arrangement changes.

## Elevation & Depth

There are no shadows. A panel is visible because its colour differs from the page. Rows in a panel are separated by a 1px line in Hairline. In a problem panel, a `box-shadow` of `0 0 0 1px` draws the lines between the problems. It is a line and not a shadow.

### Named Rules

**The Flat Rule.** Do not lift a panel or a button with a shadow. Use Card on Page, or a 1px line.

## Shapes

Corners are round. Larger things have larger corners.

- **Panels** (0.875rem): lists, tables, project rows, notices and problem panels.
- **Controls and letter bullets** (0.625rem): buttons, fields, and the 2.75rem square with the first letter of a project.
- **Marks** (0.4375rem): the 1.625rem square with an icon.
- **Pills** (2rem): places in the bar and tabs. The number of problems has 1rem.

The map uses a small set of shapes:

- **Line:** 0.5rem thick, in `--track`.
- **Station:** a ring of 1.75rem with a border of 0.375rem. The inside is Card.
- **Station that is offline:** the same size, with a dashed border of 0.1875rem in Field Grey.
- **"More" station:** a square with corners of 0.5rem and a border of 0.25rem. It says how many agents have no room.
- **Session:** a smaller ring of 1.375rem with a border of 0.3125rem. The branches between sessions are 0.25rem thick.

Icons are SVG paths in the page, on a grid of 14 by 14. They have a stroke of 2.5 with round ends and no fill. There are six: `pause`, `alert`, `clock`, `away`, `check` and `to`.

## Components

### Buttons

Buttons are simple and at least 2.75rem high, with text in weight 600.

- **Plain:** Card ground, 1px border in Field Grey. Used for "Pause", "Remove", "Cancel" and "Older messages". Under the pointer, the ground is Hover and the border is Ink.
- **Main:** Ink ground, page-coloured text. Used for "Sign in" and "Search". Under the pointer, the opacity is 0.88.
- **Danger:** red ground (#b3231c), white text. Used only on the page that asks again before an agent is removed.
- **Pressed:** every button becomes a little smaller (`scale(.97)`, 0.16s).
- **Focus:** an outline of 3px in Link Blue, 2px away. In the bar and in the band it is white.

There is no disabled state. An action that is not possible has no button.

### Fields

A field looks like a plain button, but its text starts at the left in weight 400. The label is above it. On a phone each field has the full width.

### Navigation

- **Bar:** the name "AOT hub", three places and "Sign out". The current place is a white pill with ink text. Other places get a light ground under the pointer. A yellow number beside "Problems" counts what this person can solve. It is not there when the count is zero.
- **Band and tabs:** each page of a project has a band in the colour of the project, with the letter bullet, the name and four tabs. The bullet is white with a coloured letter there. The tabs have the same pills as the bar.

### Panels and tables

A panel is a Card with corners of 0.875rem. Rows have 1px lines between them. An empty list is a panel with one sentence, for example "No agents yet.". Tables put numbers at the right. On a phone, each row of the storage table becomes a block, with the name of the column before each value.

### Problem panel

The panel shows all problems in one yellow area. Each problem has a mark, a title, since when it is there, the next step, and the project. In the next step, "the hub bot" is a link that opens the bot in Telegram. The title is a link when a page shows more. The first page shows four problems at most, then a link to all of them. The link says the same number as the heading. Problems that other people can solve use the same layout on Card, with marks in Soft Ink.

### Project line

This is the signature component. A row shows the letter bullet, the project name with its lead, the line with its stations, and the number of messages in 24 hours. The whole row is a link.

- The line has room for six stations. With more agents, the last one is the "more" station.
- Agents with a paused exchange and coordinators are kept first. Two agents with a paused exchange are placed side by side when that is possible.
- When the line cannot show every pause, a pause sign with the number of the others is below it.
- On a phone the word "paused" is beside the sign.
- A screen reader reads "The exchange with the next agent is paused.".

The Agents page draws the same line down the left side of its list, without gaps. Paused exchanges are in a second list there: two names with a short line between them, and a gap with the sign. The number of messages is a link to the messages between the two. A link to an exchange, and the button "Pause", go to its row, which then has an outline in the line colour. After "Pause", a notice above the list names the two agents.

### Session tree

Sessions are rings, and the ring is dashed when the agent is offline. A branch in the line colour goes from a session to each session that it started. The tree shows at most four levels below the first.

### Message log

Each message shows the time, the sender, an arrow in the line colour, the receiver, the session and the state. The text keeps its own line breaks. A list shows the first 600 characters, then a link to the whole message. On a phone the time is below the text.

### Motion

There is little motion. From one page to the next, the content fades in 0.14s and the bar stays in place. Colours change in 0.12s. When the person asks for reduced motion, there is no fade between pages and a pressed button does not change size.

## Do's and Don'ts

### Do:

- **Do** say first if something needs this person, then show everything else.
- **Do** give each problem a sentence with the next step, in plain words.
- **Do** use a class for every colour and size. The content security policy blocks a `style` attribute.
- **Do** build HTML with `tag()`, `link()` and `join()`. They escape all text that is not already `Markup`.
- **Do** add a light and a dark value for each new colour, and check the contrast of both: 4.5:1 for text, 3:1 for borders of fields.
- **Do** use the class from `line()` on a parent, then `--band` or `--track` inside it.
- **Do** put a word beside every sign, ring and colour that shows a state. Use `hidden()` when only a screen reader needs the word.
- **Do** test long names, a project with no agents, one agent and more than six agents, and a width of 320px.

### Don't:

- **Don't** use a yellow panel for success, for decoration, or for a problem that another person must solve.
- **Don't** put white text on `--track`. In dark it is too bright. Use `--band`.
- **Don't** add a script, a picture, a typeface or a style sheet from another site.
- **Don't** make a page that needs a script to work.
- **Don't** draw a gap in a line for anything except a paused exchange.
- **Don't** add shadows, gradients as decoration, or glass effects. The gradients in the code only cut the gap into a line.
- **Don't** put text from an agent into `Markup()`.
- **Don't** put a danger button in a list. A list has a plain button that opens a page to confirm.
