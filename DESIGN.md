# Design
## Source of truth
Active · 2026-12-12. The authenticated operator dashboard at / and the interactive desktop at /console share the existing login. Evidence includes README.md, bot/bot_daemon.py, ctl/wechat_ctl.py and tests/test_safety.py at f1aaa99. There was no separate design file or screenshot baseline.

## Brand
A calm Chinese-language operations console for a personal WeChat assistant. Use clear measurements, timestamps and plain state labels. Avoid synthetic activity, decorative gauges and public contact details.

## Product goals
Locate a stalled reply, inspect real model use, change routing and manage stored context or reminders. A working server alone cannot establish receipt of a message. Preserve every existing desktop control.

## Personas and jobs
The owner checks progress from a phone and manages configuration from a desktop. The authenticated operator can configure keys, schedules, prices and retention. Chat participants may manage their own preferences.

## Information architecture
Overview first, followed by model usage, credentials, memory and files, reminders, and the desktop console. Show the selected period, update time and current release. Open the desktop explicitly to avoid continuous private screenshots on the overview.

## Design principles
Separate observation from control. Use explicit actions, confirmations for irreversible changes, masked identifiers and no secret echoes. Distinguish no samples, waiting, failed and confirmed.

## Visual language
Follow the existing console's dark navy background, fine slate borders, restrained blue, mint for healthy states, amber for waiting and coral for errors. Use system Chinese fonts, tabular numbers, 8px spacing increments and rounded surfaces. Inline SVG only.

## Components
The dashboard owns local CSS variables. Use a navigation rail, stage rows, time-series chart, tables, native forms, focusable buttons and a status message region. The existing console retains its remote view and settings.

## Accessibility
Target WCAG AA contrast, visible keyboard focus, meaningful native labels, textual values for charts, and alerts that do not rely on color. Respect reduced motion.

## Responsive behavior
Collapse the rail to scrolling navigation below 900px. Stack forms and summaries on phones, allow horizontal scrolling inside wide tables only. Use large touch controls.

## Interaction states
Keep the last snapshot marked stale on network errors. Avoid overwriting active form inputs. Show unknown costs explicitly until rates and usage are available. Never auto-repeat a failed mutation.

## Content voice
Use short Chinese instructions. Include units, what changed, and a recovery action. Distinguish client confirmation from server delivery.

## Implementation constraints
Serve the dashboard from the existing Python service without extra ports, third-party CDNs or dependencies. Test with isolated credentials, desktop and mobile viewports, and mocked provider calls.

## Open questions
- [ ] Owner-specific contractual token rates are unknown. Owner can set them per model in the dashboard. Until configured, amounts remain unknown.
