# Homebody design system

Homebody is a remote control for a robot in the room. Primary reference: Material 3 (windows, navigation,
targets). Secondary: Apple's Human Interface Guidelines (type, buttons, settings). The warm paper, serif
titles and Reachy drawings are Homebody's own and stay. Everything below lives in
`homebody/static/design.css`, which loads last.

| Topic | Rule |
| --- | --- |
| Windows | compact < 600, medium 600-839, expanded 840-1199, large >= 1200. No other layout breakpoints. |
| Navigation | Compact: bottom bar with four destinations, Settings as the gear. Medium and expanded: icon rail. Large: rail with labels beside the icons. |
| Margins | 16, 24, 32, 48 px for the four windows. Spacing is a multiple of 4 px. |
| Type | `--text-xs` 12 to `--text-3xl` 36. Nothing below 12 px. Serif from 22 px up. |
| Targets | 48 px high controls, 8 px apart (4 px inside a segmented control or d-pad). |
| Contrast | 4.5:1 for text, in light, dark and Kids. |
| Colour | Orange is the one main action of a page. Selection, switches and navigation use ink. Red is Stop or destructive. |
| On/off | A setting that applies at once is a switch on the right (`role="switch"`). Consent in a form is a checkbox. |
| Modes | One choice out of a few is a segmented control, for example Awake, Standby, Meeting and Sleep. |
| Settings | Compact and medium: a list, then a page with Back. From 840 px: list and page side by side. The list shows the current value, not a description. `#settings/voice` opens a page directly. |
| Stop | Stop movement sits under the d-pad. While Reachy listens, thinks or speaks, Stop speaking floats above the navigation on every adult page except Everyday, where the main button is Stop. |
| Text | No explanations of what is on screen. One line beside the control it concerns, faults when they happen. |

Sources: [M3 layout](https://m3.material.io/foundations/layout/layout-overview/overview),
[Android window size classes](https://developer.android.com/develop/ui/compose/layouts/adaptive/use-window-size-classes),
[Apple layout](https://developer.apple.com/design/human-interface-guidelines/layout).
