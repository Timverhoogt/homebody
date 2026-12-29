# Settings structure

Homebody is a control surface for Reachy, not a manual. A page shows controls and current state.
Explanations are one line beside the control they concern, faults appear only when they happen, and
technical readouts live on one Diagnostics page. Do not put text behind a `<details>` fold.

The markup lives in `homebody/static/index.html` (`#panel-settings`), the navigation controller in
`homebody/static/settings-layout.js`, the styling in
`homebody/static/fable.css` and `homebody/static/design.css` (see [design-system.md](design-system.md)).

## Categories and sub-pages

One `[data-settings-category]` is visible at a time. Sub-pages also carry `data-settings-parent`; a
`[data-settings-open]` row opens them and their Back button returns to the parent.

| Category | Holds | Sub-pages |
| --- | --- | --- |
| `everyday` | Conversation, motion, presence, suggestion level | `suggestions` |
| `voice` | Speaker, language, voice engine | `voice-advanced` |
| `privacy` | Movement, camera, household approval, what Everyday can use | |
| `accessories` | Gamepad, physical buttons; hidden when the host supports neither | |
| `connections` | Agent status and bridge | `agent-setup`, `local-vision`, `mcp`, `home-assistant`, `household-tools` |
| `system` | Updates, devices, home-screen shortcut, app and host | `diagnostics` |

Below 840 px Settings is a list, then one page with a Back button (`.settings-shell[data-view]`); wider
windows show both. `#settings/voice` addresses a page. The last category is remembered in `localStorage`;
restoring never writes a setting. Every interactive control from
`tests/fixtures/settings-controls.json` exists exactly once.

## Save semantics

- Fields of `#settings-form` save on `change`, one request at a time and in order, sending only the
  changed field. `home_assistant_enabled`, `stt_provider` and `tts_provider` also send the fields they reset.
- A refused save restores the value Reachy reported, unless the owner has already changed it again.
- Fields marked `data-manual` (bridge, keys, local vision server, hosted-agent sign-in) wait for
  **Save connection**, which sends only those fields. Enter in a preference commits that field only.
- `#form-message` stays outside the Save bar so a failure is visible on every category.
- Speaker volume is set when the slider is released; a drag in progress is never shown as confirmed.
- Household approval, tokens, sources and accessories keep their own buttons.

## Navigation API

`window.HomebodySettings`:

- `reveal(controlOrId, {focus = true})`: selects the containing category, opens the page that holds it, scrolls the control into view and focuses it (or its first focusable child). Returns
  the element or `null` when it is not inside Settings. No writes.
- `select(key, {userInitiated = false})`: shows one category; user-initiated switches scroll to the
  top of the page.
- `current()`: the active category key.

Callers wired through it: `goToControl()` in main.js (presentation readiness links,
`data-everyday-setting` buttons from the Everyday and Settings pages), the camera controls link in
camera.js, the onboarding "Open settings" button (`bridge_url`), and the agent connection badge
(`agent-connection-details`). Each still activates the Settings tab through the existing tab button.

## Removed versus moved

Removed (presentation only, verified duplicates):
- The seven-link settings index and the four `<details>` task groups built by the old
  settings-layout.js (replaced by the category navigation).
- `<p class="label">` eyebrows inside Settings sections (already hidden by CSS).
- Duplicate headings: "Agent connection and voice" card heading and its bridge paragraph (now the
  Agent bridge block), "Everyday permissions" heading above "What Everyday can use", the second
  "Allowed does not mean active" note, the separate "Updates Homebody and this dashboard" line (folded
  into the update requirements disclosure).
- Nested `.card` styling inside Settings (advanced presence sub-cards, Everyday connection card are
  plain subsections now).

Moved, not removed: everything listed under control ownership above. Status readouts
(`companion-grid`, `companion-why`, Everyday connection status, selected voice engine) moved into
secondary disclosures.

## Deferred

- The MCP pending-approval list stays inside the closed "Agent access (MCP)" disclosure as it did
  before. Auto-opening it when a request is pending would need a main.js change beyond navigation glue.
- The "Speech recognition and spoken voices" disclosure is open by default so Pipeline-engine fields
  are never hidden; it does not react to engine changes.
- Visual verification (phone 320/390, desktop 1440, link paths, Save fixture) is owned by the parent.
