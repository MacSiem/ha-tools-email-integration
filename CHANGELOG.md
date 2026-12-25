# Changelog

## 2.5.1 (2026-12-24)

- Energy reports for a long period, such as a year, are computed much faster and no longer hold up Home Assistant while they are prepared. All values, including costs across tariff zones and clock changes, are the same as before.
- The `ha_tools_email_schedules_changed` event is now small, so the Recorder no longer warns about its size when you have many schedules. It contains the action, the number of schedules, a revision and the ID of the changed schedule, and no longer the schedules themselves with their recipients. If your own automation read `schedules` from this event, read the list with `ha_tools_email/list_schedules` instead. Released HA Tools cards are not affected.
- `ha_tools_email/list_schedules` accepts optional `offset` and `limit` to read a long list in parts. Without them it returns the whole list as before.
- When the integration is not loaded, its actions and commands say so, in English or Polish, after checking that you are allowed to use them.
- If the integration fails to start, everything that attempt started is stopped again, including the schedules. Settings, schedules and history are kept.
- Schedules run only while the integration is loaded.
- An unexpected error of the SMTP test is logged by its type only, so the log does not contain an address or server name.
- A failed send now says what happened, in English or Polish: rejected login, refused recipients, no secure connection, no connection, or a connection lost while sending, when the message may have been sent. The server's own text, which can contain addresses, is no longer shown or logged by the integration's actions.
- A message that could not reach the server, or that the server refused, is recorded as not sent instead of as an unknown result.
- Messages sent at the same time are all kept in the attempt history.
- A double tap or a held key on **Send now**, on the SMTP test and in the `send_now` action and command sends one message.
- The SMTP test in **Configure** names a refused recipient, a partly accepted message and a lost connection instead of “could not connect” or “settings are incomplete”.
- Line breaks in a subject become spaces, so such a message is sent. An address with a line break or an accented letter, and a login that SMTP cannot carry, are refused with a clear message that does not show the password.
- An error in `secrets.yaml` no longer shows a part of that file.
- Removing the integration erases the stored SMTP password, also from copies of a damaged settings file. Other settings stay for adding it again; the README says how to delete them.
- A settings file restored before the integration is added is read instead of being replaced by an empty one, and unexpected content is kept as a copy. Restore files in `.storage` while Home Assistant is stopped.
- On a phone, the energy report no longer cuts off “no data” in the cost column, and amounts in the Polish tariff rows no longer touch or break.
- Saving or deleting a schedule no longer drops reports of other schedules that are due in the same minute and wait to be sent.
- The SMTP test message is in the language of Home Assistant, English or Polish.
- Polish texts use the menu names of Home Assistant.
- The minimum version is now Home Assistant 2025.1. This is the oldest version on which 2.5.1 was tested; older versions stay on 2.5.0.
- Log Digest lists the same problem once instead of once for every hour, with its real text, count and first and last time. The most severe problems come first, then the most frequent. “Unique problems” counts them the same way.
- The log text in the report is shortened, and more private values are hidden than before, when the integration recognises them: passwords, PINs and codes, tokens and keys (also inside links and paths), email addresses, user and login names, account folder names in file paths, IP and hardware (MAC) addresses, host and domain names (except localhost and the official documentation host www.home-assistant.io), Wi-Fi network names, map coordinates and phone numbers. It cannot recognise everything, so choose the recipients with care.
- The text is not saved. It stays available after the integration is reloaded; after a restart of Home Assistant, the report says that the text is not available for a problem that has not come back. Only the texts of the last 2048 different log entries are kept, and the report says when one was not. If the reason itself is no longer retained, the report says it is unknown. The saved history has the same format as in 2.5.0.
- Only the first 4096 characters of a very long log message are read for that text, so logging it does not hold up Home Assistant.
- A sending error says that the message may have been sent only when the connection failed after the message had started to be handed over.
- In **Configure**, a refused test recipient is marked next to the address that was used.
- Fixed a possible crash while Home Assistant stops: the energy data is no longer read from the Recorder at that moment.
- The images in the README show the current reports.

## 2.5.0 (2026-12-06)

- New entities for dashboard cards, found by their translation key: **Log errors in 24 hours** (ERROR and CRITICAL entries) and **Log warnings in 24 hours** (WARNING entries), counted over the last 24 hours independent of schedules and refreshed every 5 minutes and shortly after new log entries; **SMTP configured** (on when the settings are complete and the last SMTP test succeeded) and **Last report sent**. Their attributes contain numbers only.
- New `ha_tools_email.send_now` action (administrator only; automations and scripts may call it) sends an existing schedule now. Each schedule's **Send now** button calls this action, so a button press needs an administrator.
- SMTP without a login: leave the username empty for a relay that accepts mail without authentication. No `AUTH` is sent; STARTTLS and SSL work as before.
- Every message has a `Date` header in the Home Assistant time zone and a unique `Message-ID` on the sender's domain. A sender display name with non-ASCII characters is encoded on its own, so the address stays readable.
- Energy Email stays below Gmail's clipping limit: a day with 15-minute readings is shown as 24 hourly bars, included sub-meters beyond twelve are summarised in HTML (the text version lists all), and repeated column widths are written once. A typical day is about 30% smaller.
- Log Digest groups identical problems, including ones that differ only by an IP address, with their count and first and last occurrence. IPv4 and IPv6 addresses in log text are masked (`192.168.x.x`, `fe80:x:x:x`).
- Energy dashboards load faster: one report request reads each Recorder window once, completed windows are reused for five minutes within the clock hour, and identical concurrent requests share one computation. The results are unchanged.
- Diagnostics contain only flags and counts: no addresses, SMTP host, user name or log content.
- Icons for all entities and actions; per-schedule last attempt, next report and result sensors are diagnostic entities.

## 2.4.10 (2026-12-05)

- `send` and `send_log_digest` reject a recipient that is not an email address with a clear message in your language, instead of an unknown error and a failed attempt.
- Choices in the actions (encryption, period, period mode) show readable labels in English and Polish.
- English log report charts now label a single event as “1 occurrence” in HTML and plain text.
- Administrators can remove unused schedule devices from Home Assistant after deleting the associated schedule. Active and disabled schedules keep their devices.
- All actions now show their names, descriptions and field labels in English and Polish in Developer tools and the automation editor.
- New `ha_tools_email.send_log_digest` action (administrator only) sends the Home Assistant log digest by email from an automation or script, with optional period, recipients and entry limit, and can return the attempt result.
- The README documents every action with its fields and copy-paste automation examples, including `send_energy_report`.

## 2.4.9 (2026-11-24)

- Show missing Energy readings and configuration facts in reports without creating Repairs; remove the integration’s retired Energy Repairs on setup. Preserve comparisons over valid common measurements.

## 2.4.8 (2026-11-18)

- Keep monthly previews and comparisons available when meters begin reporting partway through a period.
- Keep long annual reads available when Recorder advances to the next sample window.

## 2.4.7 (2026-11-18)

- Show available source readings, tariff zones and purchase-price costs consistently across Energy reports and entities, and compare matching source-hours. Keep full residual balances gated on complete measurements.
- Allow Recorder to complete the latest interval before reporting gaps. Identify missing sources and label device costs estimated at the grid purchase price when PV or a battery is configured.
- Keep 33 days of local Log Digest aggregates and report any observation gaps after a restart. Localize schedule names and show 24-hour log counters alongside their coverage.
- Show persistent Energy source outages in Home Assistant Repairs and highlight the relevant outage in reports.

## 2.4.6 (2026-11-04)

- Energy reports show available source readings when some sources are missing, with source-hour coverage and missing intervals. Full balances and comparisons remain restricted to complete measurements.


## 2.4.5 (2026-11-03)

- Preserve source value types and precision in the Energy report CSV raw_json column alongside the existing readable values.
- Include the configured safe external URL in calendar report mail, when available.

## 2.4.4 (2026-11-03)

- Make Log Digest readable in Polish and English, summarize long diagnostics and keep full retained details in the local Home Assistant log.
- Distinguish last-observed period counts from current or undated retained entries.

## 2.4.3 (2026-11-03)

- Calculate period comparisons over matched measured hours and include a known legacy combined fixed fee without inventing its components.
- Clarify all-day tariff labels, historical rates and missing price components in Polish and English energy reports.
- Distinguish incomplete readings and known source subtotals from a complete household balance and total, while retaining fixed fees separately.

## 2.4.2 (2026-10-21)

- Retain known source readings from incomplete household hours as a separate, explicitly partial report subtotal. Keep qualified import balances, costs and missing values unchanged. Include Home Assistant device names for device-scoped energy sensor labels.

## 2.4.1 (2026-10-21)

- Keep Energy reports available when precise meter readings produce zero residuals or very small amounts in internal decimal notation. Preserve the exact measurement values, existing price calculations, and strict validation of external decimal strings.

## 2.4.0 (2026-10-21)

- Fit previous-period chart glyphs inside their two-pixel line so Gmail on iOS preserves readable foreground markers. Separate English rate labels from complete equations on narrow clients; retain model values, text alternatives and plot geometry.

- Preserve native tariff-zone ENUM options during temporary snapshot unavailability, while keeping values unavailable. Prevent self-generated registry updates from interrupting authorized statistics reads; explicitly removing a tariff still clears its options.
- Keep unmeasured energy cost unknown when grid and device measurements do not support the same residual. Preserve independently valid device costs and real zero balances.
- Notify authorized active report cards when schedules change, without forwarding schedule contents or overwriting unsaved drafts. Include all seven Energy entities in source-device reassociation and keep Reports status on its own device.
- Keep English tariff rows readable on narrow mail clients without changing the Polish tariff rows or the plain-text alternatives.

- Add native daily import and cheap-energy-share sensors from completed five-minute Recorder evidence plus non-overlapping full hours. Today’s usage-cost sensor uses the same cutoff. Current-zone states now identify the actual zone; classification remains an attribute. Preserve stable entity IDs and explicitly reject stale or incomplete measurements.
- Add explicit native/mobile/email delivery targets, channel-aware schedules and attempt history with batch/period metadata. Unconfirmed handoffs are not automatically retried; report delivery problems surface through native status and Repairs.

- Polish the complete Energy mail layout, including aligned lower tables, contextual KPIs, consistent units and light/dark surfaces. Localize numbers with one kWh decimal in tiles, two in daily tables (one for longer periods), two for amounts/rates, whole shares and one-decimal percentage changes; retain exact source precision and bound tiny nonzero values without changing CSV facts. Distinguish both repeated daylight-saving hours and show missing amounts/currencies once.

- Add selected-baseline context and published effective price to report summaries, explicit chart-zone legends, and table-only From/To composition bars with matching stable device colors. Require complete non-overlapping producer partitions; retain exact CSV values beside readable HTML and plain-text labels.

- Read the import cost already recorded by HA Energy when no tariff book exists, with explicit currency and source-hour coverage. Return the same native fact in analysis and HTML/text/CSV reports; keep current price observations separate from history and components/fixed fees unknown. Recheck the complete published source set after native IO, including cached responses.

- Share schema-2 calendar analysis, historical tariff-book versions, measured source/group comparisons and HTML/text/CSV reports across all Energy cards. Reports can be read inside HA without SMTP; email delivery remains an explicit separate action.
- Add administrator-saved feature policies with separate visibility, read and execution checks, native source permissions and revocation fences. Keep secrets and mail configuration private when sharing analysis.
- Publish native hourly usage-cost statistics only after explicit consent to their global authenticated-user visibility. Preserve delayed measurements, resumable pending hours, disable/re-enable boundaries and explicit seven-day backfill without replaying unconfirmed imports.
- Attach stable Energy entities to an unambiguous source meter device, preserving identifiers and customizations. Prefer the active shared tariff book; use the legacy profile only when no book exists or an explicit override is requested. Invalid or inactive books do not silently fall back.

- Add shared light/dark mail surfaces and an explicit preview theme, readable severity badges and values beside chart bars. Keep the complete shared Log caveat once, preserving per-chart omissions and missing/zero explanations.
- Format generated mail dates and period bounds in Home Assistant’s configured time zone and PL/EN language, with DST offsets and separate technical UTC time. Preserve calendar boundaries, source identities and pricing. Use readable dates in chart labels and comparisons while retaining calendar-day identities and both offsets of repeated hours.
- Keep source-table energy, cost and share values together on narrow mail clients; let source names wrap to the remaining width.

- Add one shared Energy snapshot and stable tariff entities: tariff classification, current usage price, cheap-zone binary state, next cheap start and cost today. Prices use tariff currency; missing data or variable fees stay unavailable and fixed monthly fees remain separate.
- Price Energy Optimizer 4.0 card histories through the same EnergyTariff engine, including ephemeral card overrides. Bound batch size, CPU work and pending jobs; do not read Recorder or change settings for supplied-history pricing.
- Refresh shared measurements by exact source/unit/day context and completed absolute hours. Reprice tariff boundaries without redundant Recorder work, stop listeners/timers on unload, and reject late results after reload, authorization or revision changes.
- Preserve optional explicit cheap/expensive/mixed classification on zones and dynamic intervals. Never infer classification from names, minimum prices or legacy tariff mode.
- Expose daily monetary usage cost as a total with an explicit reset at the measurement-calendar day boundary; current price remains a measurement in currency/kWh. Add native coverage across the actual minimum, stable and beta Home Assistant versions.

## 2.3.1 (2026-10-16)

- Keep valid Energy Recorder measurements when another source has a gap, invalid interval or unsupported metadata. Show recorded usage, per-source measured hours, overall coverage, the available hourly profile and a source ranking; incomplete full-period totals and comparisons remain unavailable.
- Replace empty completed-period Log totals with an explicit unavailable-history notice. When the current HA buffer contains newer diagnostics, show them in a separate, clearly labelled section outside the requested period. A restart is never presented as evidence of zero errors.
- Give Energy and Log emails a shared self-contained table layout, clear metric panels, semantic coverage colours and responsive source tables. Retain plain-text alternatives and inline charts without external assets or tracking.
- Use Recorder display names for external statistics without a state entity, and compact chart labels while preserving UTC offsets, DST distinctions and raw interval metadata. Keep report dates separate from actual generation timestamps.

## 2.3.0 (2026-10-15)

- Preview the actual subject, plain text and self-contained HTML without sending or changing schedules, history or digest state. The same composer builds the requested manual report.
- Choose daily, weekly or monthly rolling windows or previous completed calendar periods for manual Energy and Log reports. Explicit manual Log sends are independent of scheduled digest deduplication.
- Compare completed calendar Energy reports with the adjacent previous calendar period, preserving actual durations, DST, missing data and measured zero. Unsupported comparisons remain unavailable.
- Keep the source notes, charts and footer inside one readable email column; include UTF-8 and viewport metadata.
- Preserve full Unicode messages and emoji while replacing malformed unpaired surrogate characters at the mail boundary; a malformed log entry can no longer prevent MIME encoding.

## 2.2.0 (2026-10-15)

- Add shared measured-energy tariff profiles with revision checks, household reads and administrator writes. Energy, variable charges and monthly fixed fees stay separate; no tariff is assumed.
- Retain up to 128 dispatch-attempt metadata records for 90 days across manual reports, schedules, services and options tests. SMTP acceptance remains separate from delivery and history availability.
- Add explicit schedule timezone, weekday/month day and computed next fire; scheduled reports use previous completed local calendar periods with DST handling. Read-only calendar previews do not send or write.
- Add self-contained static charts and matching text data from the same report payload, preserving missing measurements and units.
- Require confirmed HA Store writes before publishing settings, schedules, attempt history or duplicate-fire state. Failed legacy SMTP migration keeps the original file; failed metadata after SMTP acceptance never becomes a failed-send claim.
- Report unconfirmed options saves safely in English/Polish and enable native storage tests in Linux CI, including minimum/current/beta HA Core.

## 2.1.2 (2026-09-30)

- Energy reports use unique configured Energy Dashboard grid-import sources and Recorder metadata units, with exact completed-hour windows for the last 24 hours, 7 days or 30 days.
- Withhold totals for missing, incomplete or unsupported statistics; preserve measured zero and reject nonfinite values. Costs remain unavailable without a tariff.
- Add administrator-only read-only `preview_energy_report`, using the same composer as manual sends and schedules without sending mail or updating schedule state.

## 2.1.1 (2026-09-30)

- Report successful scheduled sends as `accepted_by_smtp`; detect partial SMTP recipient refusal without logging addresses.
- Serialize schedule callbacks under a lock before checking and persisting the per-period send key; redact recipient and secret-key details from logs and errors.

## 2.1.0

- **Security:** the SMTP password is no longer accepted as action data. Home Assistant records action data in its database, so a password passed to `ha_tools_email.save_config` was also kept in the recorder database and in backups. The action now rejects `password` with a clear error and accepts `password_secret` (a `secrets.yaml` key name); omitting both keeps the current password.
- **New:** SMTP settings are edited in **Settings → Devices & services → HA Tools Email → Configure**, with validation and an optional test email before saving. The password is never shown again and is not stored in the config entry options.
- **New:** a repair notice asks users who saved a literal password through the action before 2.1.0 to rotate it; it disappears once a password is saved in Configure.
- **Security:** the `get_config` and `list_schedules` websocket commands now require an administrator, matching the documentation.
- **New:** config entry diagnostics with passwords, usernames, addresses and the server name redacted.
- Error messages point to the integration options instead of the retired HA Tools panel; the integration allows only one config entry.
- **Fix:** server-side schedules work again. Setup failed with a `TypeError` whenever a schedule was stored, because the scheduler passed an unsupported `local` argument to Home Assistant's time tracker; creating a schedule failed the same way.
- CI: the integration is now tested inside a real Home Assistant core (options flow, repair, admin gates, diagnostics, schedules).
## 2.0.3

- Verify SMTP server certificates and hostnames for both implicit TLS and STARTTLS using Home Assistant's client SSL context.
- Restrict the `send` and `test` services to administrators while preserving internal automation calls without a user context.
- Remove the accidentally committed agent run log and ignore future `codex-runs` output.

## 2.0.2

- Moved SMTP credentials from the legacy JSON file to Home Assistant's Store helper, with save-before-delete migration for existing installations.
- Restricted the legacy `save_config`, `get_config`, and `list_secrets` services to administrators.
- Removed password fragments, `!secret` references, and secret-key discovery from `get_config` responses.
- Raised the declared minimum Home Assistant version to 2024.7.0 and removed duplicate logo assets.

## 2.0.1

- Fixed `send.to` service documentation: the field is optional (matching the actual service schema) and falls back to the default recipient saved in the SMTP configuration when omitted.
- Translated the SMTP test email copy from Polish to English.
- Test email footer now reports the current integration version instead of a hardcoded "v1.0".

## 2.0.0

- Added a zero-input config flow for UI-based installation.
- Added Store-backed report schedules for log digests and energy reports.
- Added server-side log digest composition from Home Assistant `system_log`.
- Added server-side energy report composition from recorder statistics for discovered kWh energy sensors.
- Added websocket commands for non-secret config reads, schedule CRUD, schedule listing, and immediate report sending.
- Added HACS and hassfest GitHub workflows.
- Added English and Polish config-flow translations.
- Added pure-python tests for composer rendering and scheduler next-fire behavior.

## 1.0.0

- Initial SMTP service integration for HA Tools cards.
- Added `ha_tools_email.send`, `test`, `save_config`, `get_config`, and `list_secrets` services.
- Supported file-backed SMTP settings in `<config>/ha-tools/smtp-config.json`.
- Supported `!secret <key>` password references resolved from `secrets.yaml` at send time.
