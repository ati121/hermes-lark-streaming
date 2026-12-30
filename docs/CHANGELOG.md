# Changelog

This public changelog intentionally omits deployment topology, private service
identifiers, production log excerpts, credentials, and environment-specific
filesystem paths.

## v1.85 (2026-12-30, personal fork)

### Fixed — delivery, lifecycle, and operation history

- Keep every tool operation in the card history, including sub-second operations.
  Retain display details for the latest 128 entries and compact older completed
  operations into pageable rows. `max_tool_steps` limits the tools on a page.
- Match tool completion events by `tool_call_id` first, then by arguments when
  an upstream event has no ID. Preserve explicit error states even when an
  error message is empty.
- Prevent short answer and reasoning fragments from being replaced by the
  initial processing frame while a card is being created. The first frame is
  held for up to 250 ms and can flush earlier after 12 characters or sentence
  punctuation; tool state and timing updates keep their existing cadence.
- Isolate non-Feishu turns from stale callback context, clean interruption
  mappings in both directions, and ensure only the final recursive turn owns
  completion delivery. Keep same-card continuation usage totals and callbacks.
- Keep native delivery available when card creation or completion fails. Capture
  background results sent directly through the adapter even when the upstream
  method returns `None`. Retry explicitly rejected native sends through the card.

### Fixed — configuration and multiplexed profiles

- Update configuration through a validated temporary file, timestamped backup,
  and atomic replacement. A failed reload keeps the last known-good profile
  configuration, and runtime TTL reads follow the refreshed value.
- Share monitoring counters and patch state across plugin copies in one process.
  Use the active profile's controller for configuration reloads.
- Recognize the official standalone Feishu adapter used with Hermes `v1.1.2`.

### Validation

- Default suite: **2,804 passed**.
- Both interactive and CardKit tests followed the navigation buttons through
  **153 operations** after completion and checked the order of every row.
- Official Hermes compatibility suite: **28 passed, 2 optional legacy reaction
  checks skipped** because the upstream `add_reaction`/`delete_reaction` names
  no longer exist; the current private methods were verified.
- Ruff reported 326 existing diagnostics, down from 332 with no new findings.
  Verified the wheel against source and imported it in an isolated installation.

## v1.83 (2026-12-22, personal fork)

### Changed — more complete first answer frame

- Buffer the first short answer fragment on interactive cards for at most 250 ms.
  Flush earlier once the answer reaches 12 characters or a sentence boundary,
  so the initial frame is less likely to show a lone word.
- Keep reasoning previews, tool status and subsequent answer updates on their
  existing immediate / throttled paths.

### Validation

- Regression tests cover early flush after more text and the bounded 250 ms
  fallback for short answers.

## v1.82 (2026-12-20, personal fork)

### Fixed — Responses API and tool-call decode speed measurement

- Keep tool-call chunks alongside visible text after subtracting
  `reasoning_tokens`, preventing reasoning responses with short preamble text
  and tool calls from being misclassified as buffered bursts.
- Support providers that buffer structured tool-call JSON arguments until
  complete by checking chunk span across tool-bearing decode windows while
  preserving 10%–90% burst detection for plain text streams.
- Observe Responses API reasoning deltas (`response.reasoning_summary_text.delta`
  and `response.reasoning_text.delta`) and `function_call` item announcements
  (`response.output_item.added`) in decode timing. Subtract `reasoning_tokens`
  when only tool-call output is visible alongside hidden reasoning.

### Changed — minimum decode window

- Lower the minimum measurable decode window from 0.5 seconds to 0.3 seconds so
  faster models still report speed on shorter replies while keeping short
  buffered bursts and 10,000 token/s outliers excluded.

### Validation

- All **2,753 tests** in the default suite passed. Regression tests cover the
  0.3-second cutoff, Responses reasoning and tool-call chunks, hidden-reasoning
  tool calls, and server-buffered tool-call JSON delivery.

## v1.81 (2026-12-19, personal fork)

### Fixed — first text and reasoning in Feishu cards

- Give the first reasoning or answer text priority on interactive cards. Hold
  the initial processing indicator for up to 150 ms so it does not use the
  first update just before text arrives. Keep the normal update limits.
- Restore missing callbacks independently when Hermes reuses an agent. Accept
  reasoning-only previews from compatible Hermes versions and reconcile missing
  or partial reasoning at completion using the current turn's results.
- Preserve the live two-line preview and the expandable reasoning section on
  completed cards when reasoning display is enabled.

### Changed — tool labels and elapsed time

- Show both a preparatory file operation and the main task in recognized
  sequential shell commands. Keep the main task's icon.
- Hide sub-second durations in the process panel title. Refresh the elapsed
  time every 15 seconds while a tool runs, subject to Feishu rate limits.

### Validation

- All **2,742 tests** in the default suite passed. Regression tests cover
  first-text priority, reasoning recovery, tool labels and timer cleanup.

## v1.80 (2026-12-18, personal fork)

### Added — time to first token in the card footer

- Show the average time to first token for the current turn alongside weighted
  generation speed, for example `TTFT 1.2s · 50 token/s`. The optional `ttft`
  field lets you position it separately without duplication.
- Count valid first-token timings even when a request is too short to measure
  speed. Show TTFT on its own when no speed sample qualifies.

### Changed — speed sampling and card layout

- Include valid decode windows of 0.5 seconds or longer. Keep the existing
  weighted calculation and buffered-burst checks. Log sample coverage and
  skip reasons and omit the coverage ratio from the footer.
- Collapse tool-step errors by default. Expand the red `Error` panel to see
  the details. Keep the panel with its tool step during pagination.
- Separate card sections by 12px and add 4px above subsequent top-level
  paragraphs for a total gap of 16px on reply and static cards.

### Validation

- The default test suite passed all **2,713 tests**. Offline stream replay
  verified the 0.5-second cutoff, weighted speed and independent TTFT.

## v1.79 (2026-12-17, personal fork)

### Changed — consistent spacing for all top-level paragraphs

- Treat authored blank lines between top-level headings, ordinary paragraphs,
  horizontal rules, lists and tables as element boundaries with one 12px top
  margin. Apply the same layout to interactive streaming and sealed cards,
  CardKit native cards, and static cron and gateway cards.
- Set `body.vertical_spacing` explicitly to `"0px"` on reply and static cards
  so container spacing does not add to the authored margins. Keep the first
  element of each card without a top margin, including after static pagination.
- Keep blank lines inside list items, nested lists, continuations, consecutive
  blockquotes and code fences in the same element. Preserve paired multiline
  formatting, single newlines, CRLF and whitespace, and the 64-block spacing
  budget.

### Validation

- Full default suite: **2,682 passed**. New spacing tests cover streaming and
  sealed rendering, static chunk and page boundaries, structural exclusions
  and the spacing budget. No live Feishu messages were sent.

## v1.78 (2026-12-17, personal fork)

### Added — semantic labels for Python and browser tool scripts

- Inspect `execute_code` and `browser_exec` script arguments statically,
  without executing code or calling a model. Recognize Hermes tool wrappers
  (`web_search`, `web_extract`, `terminal`), common `subprocess` and
  `urllib.request` calls, local file reads and browser navigation/page reads.
- Show a useful target in the detail row (first search query, domain, inner
  terminal command or filename) while keeping the full script in the details
  view. A script with two main operations gets a combined title such as
  `联网搜索 + 抓取网页`; GitHub operations keep the official GitHub brand icon,
  including combined titles. Unrecognized, truncated or oversized scripts keep
  the generic `执行代码` label.
- Handle simple local helper functions and loop bindings when collecting the
  operation order and first representative target. The script itself is never
  executed.

### Validation

- Full default suite: **2,654 passed**. New code-label tests cover search,
  extraction, terminal, HTTP, file, browser, mixed, helper, fallback and
  history-detail cases. No live Feishu messages were sent.

## v1.77 (2026-12-17, personal fork)

### Changed — compact 12px paragraph spacing

- Use a shared 12px top margin for blank-line spacing around tables, after
  lists and between headings and lists, across interactive streaming cards,
  sealed CardKit cards and static cron/gateway cards. Text, line breaks and
  element budgets are unchanged.

### Validation

- Full default suite: **2,640 passed**; spacing and controller tests cover
  12px margins on streaming, seal and static cards. No live Feishu messages
  were sent.

## v1.76 (2026-12-17, personal fork)

### Changed — error and interrupt panels start collapsed

- Keep the red Error (or orange Interrupted) marker visible while the details
  start folded, so a failure no longer takes over the card. Click the panel to
  open the full error message, technical details and debug ID when needed.
- Explicit `expanded=True` still opens a panel. The background review panel,
  execution panel and ordinary reply layout are unchanged.

### Validation

- Full default suite: **2,640 passed**; final card suite: **189 passed**.
  No live Feishu messages were sent.

## v1.75 (2026-12-17, personal fork)

### Fixed — spacing between headings and lists

- Preserve an authored blank line between a heading and a top-level list with a
  16px margin on the list. Supports Markdown headings and standalone bold
  headings, including emoji and Feishu color markup such as
  `<font color='blue'>**Title**</font>`. A single newline, nested lists, code
  and ordinary paragraphs keep their previous layout.

### Fixed — oversized execution panels during physical pagination

- When an already rendered execution panel exceeds a card's budget, paginate it
  into multiple cards while keeping the panel's header, `element_id` and
  collapsed/expanded state on every page. Keep each tool title, detail and
  output or reasoning title and body together where it fits on one card; split
  only a record that cannot fit on its own.
- Preserve all rows and existing hints, without adding static fold notices.
  Ordinary history navigation and long error, interrupt and review panel
  delivery remain unchanged.

### Validation

- Full default suite: **2,640 passed**. No live Feishu messages were sent.

## v1.74 (2026-12-17, personal fork)

### Changed — cleaner status row

- Remove the extra command count from tool labels. A grouped preview such as
  `ls -la AI + 2 commands` now shows only `浏览目录 · AI`.
- Align the loading animation and tool label with a native 4px column gap
  instead of stacked indentation, keeping both columns vertically centered.

### Validation

- Full default suite: **2,580 passed**. No live Feishu messages were sent.

## v1.73 (2026-12-17, personal fork)

### Added — interactive execution history

- Browse earlier steps, move forward or jump back to the latest activity on
  new Feishu cards. Completed cards remain navigable while their snapshots
  are cached. In group chats, navigation changes the shared card.
- Use full tool arguments when available to recover filenames and show up to
  120 characters of a command. Hover on desktop or click for longer details
  within the card size limits. No extra background polling is required.

### Changed — terminal labels and errors

- Identify inline Python scripts, shell loops, file and directory operations,
  archives and system commands. Show target names when available and preserve
  the extra command count reported by Hermes.
- Summarize terminal errors before clipping long output, keeping the exit code,
  error information and the end of the log when available.

### Validation

- Full default suite: **2,577 passed**. No live Feishu messages were sent.

## v1.72 (2026-12-17, personal fork)

### Changed — terminal labels and model activity

- Show recognizable terminal commands in the Feishu status row and tool panel.
  Examples include Python scripts, SSH targets, speed tests, Git and Docker.
  Common shell wrappers, `uv run` and Windows executables are supported.
  SSH targets and command details remain visible, so apply any required
  filtering at the gateway before forwarding tool events.
- Distinguish processing, reasoning, tool preparation, execution and reply
  generation. A first stream chunk alone no longer triggers the thinking label.

### Fixed — Card JSON 2.0 and CardKit updates

- Update the loading row without resending its top-level `tag` or `element_id`
  in `partial_element`.
- Render reasoning as Markdown. Keep previews compact, preserve code indentation,
  lists and tables when expanded, and close fenced code before truncation notices.
  Expanding reasoning respects the card size budget without changing the answer.

### Validation

- Full default suite: **2,469 passed**. No live Feishu messages were sent.

## v1.71 (2026-12-13, personal fork)

### Fixed — duplicate quotes on Feishu status messages

- Hindsight and other native status notices no longer automatically quote the
  user's message a second time in DMs and ordinary group chats. The main
  streaming card keeps its reply, even after an interruption.
- Explicit reply targets and topic routing still take precedence. Status
  notices remain separate messages so Hermes can edit or remove them. Feishu
  may display intervening messages between a card and its status.

### Validation

- Full default suite: **2,399 passed**. Regression checks cover status delivery
  before and after card creation, worker handoff and repeated interruptions.
- Offline Feishu adapter checks confirmed standalone notices by default and
  preserved explicit replies and topic routing. No live messages were sent.

## v1.70 (2026-12-13, personal fork)

### Fixed — Feishu reply targets for status messages and cards

- In DMs and ordinary groups, Hindsight and other native status notices now
  reply to the same user message as the streaming card. Explicit reply targets
  and existing topics take precedence. Notices remain separate native messages
  so Hermes can still edit and clean them up.
- Follow the active card after repeated interruptions. Keep reply context
  scoped to the chat and profile, including when a worker starts without the
  caller's context. Background tasks and internal wakes stay standalone.
- Recognize Hermes' `reply_to_message_id` on clarification cards and preserve
  the target when converting gateway notifications to cards, including pages
  added by later edits.
- Keep topic replies in their topic. Only a confirmed withdrawn or missing
  flat reply target can trigger a standalone card fallback; an uncertain
  delivery is not sent again.

### Validation

- Full default suite: **2,395 passed**. Regression coverage includes native
  receipts, worker handoff, profile isolation, topic routing, interruptions,
  pagination, withdrawn messages and unconfirmed deliveries.
- Offline Hermes routing checks verified ordinary replies, explicit targets,
  topics and fallback after withdrawal. No live Feishu messages were sent.

## v1.69 (2026-11-28, personal fork)

### Fixed — native message suppression after busy-turn interruptions

- Resolve the continuation session when checking whether a busy follow-up
  already owns a streaming card. Previously the card used a continuation ID
  while native sends checked only the inbound ID, leaking duplicate interim
  answers and long-running `Working` messages alongside the live card.
- Apply the same lookup to the gateway's final-reply suppression check, so a
  continuation card also prevents a duplicate native final response.
- Do not latch final-delivery state when merely suppressing a live-card send.
  A later interruption can replace that card with one that never lands; native
  fallback must remain available, including after completion clears the chain.
- Preserve native fallback while the continuation card is pending, missing or
  failed, never fall back to a superseded card for deduplication, and retain the
  dedicated memory-status channel's native receipts.

### Validation

- Full default suite: **2,365 passed**.
- Behavior regressions exercise first and repeated busy interruptions, native
  answers and heartbeats, streamed interim deduplication, gateway final replies,
  undelivered-card fallback and dedicated memory-status delivery.
- Freeze the elapsed-time snapshot in the panel-builder comparison test so
  coarse platform timers cannot produce inconsistent `0s` headers.
- The new regression file passes Ruff; changed files introduce no new Ruff
  diagnostics compared with v1.68. `git diff --check` passes.
- Clean wheel payload: all **44** source/asset files match the workspace, with
  no cached bytecode. Installed-wheel continuation and memory-status smoke
  checks pass.

## v1.68 (2026-11-26, personal fork)

### Fixed — strict Card JSON 2.0 output and CardKit error handling

- Enable `config.update_multi` on the streaming card, matching the interactive
  builder, so a card entity shared across messages or chats stays updatable.
- Stop emitting the unsupported `text_color` property inside `lark_md`; colored
  icons, section titles, footer notes and the help notice now use inline
  `<font color='…'>` markup instead.
- Render fenced code blocks with a `markdown` component instead of embedding
  them in `lark_md`: `/aowen config reload` error details and tool-step output
  rows (`tag: markdown`, keeping role text size and 22px indent) are affected.
- Remove legacy `column` `width`/`weight` under non-`none` `flex_mode` and the
  `width: auto` on clarify choice columns, all of which are rejected or ignored
  by the 2.0 schema.
- Treat the 10-minute streaming auto-close timeouts (200850 from the text
  stream API, 200510 from the add-element API) like 300309, so drain, seal and
  loading paths fall back to `partial_update_element` instead of retrying.
- Disambiguate 230099/11310: `card action is lock` is now a transient retry,
  `template is not visible` is permanent, and only genuine element/table limit
  reports trigger the card-limit recovery path.
- Classify the remaining 230099 content sub-codes (100290, 200380, 200381,
  200550, 200570, 200621, 200732, 200861, 200914) as permanent instead of
  retrying them.
- Add 300120 (server internal error) and 200810 (card locked during an
  interaction callback) to the transient retry policy, and treat 300312
  (element tag cannot be changed) as a schema error so rebuild paths engage.
- Validate CardKit `sequence` values (`1..2147483647`), default them to `1`
  instead of `0`, and send an incrementing sequence for gateway card updates to
  avoid 300317 conflicts.
- Mark messages that were deleted or belong to a dissolved chat (230110,
  232009), the 14-day edit window (230031), and missing or expired card
  entities (200740, 200750) as terminal, so they stop being retried.

### Validation

- Full default suite: **2,341 passed**.
- New `tests/test_card_v2_compliance.py` audits every card builder against the
  strict 2.0 constraints (element IDs, `lark_md`, `column_set`, `update_multi`),
  covers error-code classification, streaming-timeout fallback, gateway
  sequence increments, and sequence validation.
- Changed files introduce no new Ruff diagnostics compared with v1.67; the new
  regression file passes Ruff. `git diff --check` passes.
- Wheel build reports version **1.68** and all **44** packaged source/asset
  files match the workspace.

## v1.67 (2026-11-21, personal fork)

### Fixed — preserve Hindsight's native memory status messages

- Exempt Hermes' dedicated status-send coroutine from answer suppression, so
  Hindsight recall notices reach Feishu even after a streaming card is created.
- Preserve native send/update routing, thread metadata, real delivery failures
  and message IDs used by Hermes' progress cleanup.
- Scope the exemption to each status coroutine and share it across profile
  plugin copies; concurrent answer sends still use the existing suppression.
- Keep Hindsight's indicator settings, injected-memory counts, reflect wording
  and retain queue notices under the official integration's control.
- Document the checked upstream contracts and automatic-recall behavior in
  [Hindsight compatibility](HINDSIGHT_COMPAT.md).

### Validation

- Full default suite: **2,306 passed**.
- Behavior regressions cover status delivery before and after card creation,
  native updates and cleanup, failure/cancellation, concurrent answers and
  multiple profile plugin copies.
- Frozen upstream status contracts match Hermes 0.21.4 canary and v0.23.3;
  callback and receipt-cleanup fixtures match the checked official source.
- New helper and regression files pass Ruff; existing changed files introduce
  no new Ruff diagnostics compared with v1.66. `git diff --check` passes.
- Clean wheel payload: all **44** source/asset files match the workspace;
  installed import and status-scope checks pass. SDK minimum remains
  `lark-oapi>=1.6.0`.

## v1.66 (2026-11-21, personal fork)

### Fixed — Zimage labels for remote image-profile scripts

- Recognize the image profile's generated `z_run<N>.py` scratch entry points
  from the terminal command itself, including `timeout` wrappers.
- Keep the Zimage label, model and safe `Zimage API` detail when the terminal
  backend is remote or containerized and the plugin cannot read its script.
- Keep the fallback limited to the known image-profile paths and exclude help,
  inline Python and unrelated scratch directories.

### Validation

- Image-label and callback regression tests pass, including remote-backend
  no-read coverage; Ruff passes for changed files.

## v1.65 (2026-11-20, personal fork)

### Fixed — Zimage wrapper calls from terminal scripts

- Recognize the image profile's local `zimage_gen.gen(...)` wrapper when a
  terminal command runs a custom Python script such as `z_run8.py`.
- Preserve the Zimage label, model and safe display detail in live tool rows
  and completed history instead of falling back to a generic terminal or the
  selected GPT image model.
- Keep the static classifier conservative: it follows only the allow-listed
  import/call shape, never executes scripts, and does not inspect imported
  remote files.

### Validation

- Full default suite: **2,267 passed**, including the timeout wrapper negative
  case and the custom `zimage_gen.gen` script coverage.
- Ruff and `git diff --check` pass for all changed files.

## v1.64 (2026-11-20, personal fork)

### Fixed — image labels for prompt-file script calls

- Keep the `Zimage · Generate image` label when a terminal command first writes
  a prompt with a quoted literal `cat` heredoc, then invokes the known generator
  script with that prompt file. Preserve the matching image label in the live
  status and completed tool history.
- Treat heredoc contents as data and derive the display detail from the actual
  outer generator command. Remove its environment and program prefixes from
  the detail even when inline values contain quoted spaces or newlines.
- Keep image detection conservative for examples, unfinished input, multiple
  heredocs and unsupported shell control flow. Display classification never
  executes the command or reads the prompt file.

### Validation

- Image labels, tool tracking, card callbacks and patch regressions:
  **643 passed**, including prompt-body isolation, quoted environment values
  and shell-control boundaries.
- The new regression tests pass Ruff; changed source files introduce no new
  Ruff diagnostics compared with the release base. `git diff --check` passes.
- All 43 packaged source/asset files match the workspace, including the updated
  image classifier and v1.64 manifest; `lark-oapi>=1.6.0` remains required.

## v1.63 (2026-11-20, personal fork)

### Fixed — IM card update frequency and recovery

- Pace full-card IM streaming at a minimum of two seconds while keeping the
  first visible content immediate. Skip frames identical to the last acknowledged
  card, including source events that do not change the rendered preview.
- Serialize every plugin IM PATCH attempt per message, including terminal writes,
  callbacks and retries. Leave margin below the documented single-message limit
  and recheck card/session validity immediately before sending queued work.
- Share IM rejection cooldowns between callers, increase repeated rejection
  backoff, and honor Feishu's `x-ogw-ratelimit-reset` and `Retry-After` headers.
  Apply API-wide rejection cooldowns across messages using the same client.
- Preserve dirty content after failed or skipped live writes. Only confirmed live
  frames can suppress a later update; final-card repair and duplicate prevention
  remain in place. Keep pending final repair alive across session TTL cleanup,
  and release cached frames when the session completes.
- Include a hashed message reference, provider trace and recent attempt counts in
  frequency-limit diagnostics so subsequent incidents can be distinguished
  without logging card contents or credentials.

### Validation

- Full default suite: **2,188 passed**, including concurrent writers, unchanged
  frames, provider cooldowns, cancellation and final-delivery TTL regressions.
- Transport/recovery regressions with `lark-oapi 1.7.5`: **107 passed**, using
  mocked transport without sending live messages.
- No new changed-file Ruff diagnostics compared with the release base;
  `git diff --check` passes. All 43 packaged source/asset files match the workspace.

## v1.62 (2026-11-20, personal fork)

### Fixed — Feishu card formatting, budgets and delivery

- Preserve blank lines inside fenced and indented code blocks, including CRLF
  and CR input. Keep source text intact across pagination; avoid cutting inline
  code and render oversized table rows safely as literal text. Preserve normal
  table headers and use component margins for paragraph/table spacing.
- Apply shared UTF-8 byte and nested-element budgets to generated cards,
  streaming previews and final pagination. Shorten oversized display labels;
  keep full answers available through final continuation cards. Check complete
  outgoing cards again after resolving brand images, without imposing a full-card
  budget on CardKit batch actions.
- Keep clarification cards within their budget, preserve original choice
  indices, and retain free-text answers when all choices cannot fit. Validate
  native callback authorization and persist accepted results consistently.
- Serialize CardKit writes per card, honor write-rate limits and reuse request
  UUIDs on retry. Treat missing acknowledgements as uncertain instead of blindly
  duplicating cards or inserted elements; resume only undelivered continuations.
- Keep approval results consistent with host validation, persist successful
  results before recalling the card, and handle overlapping actions and display
  failures without repeating the approval decision.
- Align generated cards with documented JSON 2.0 component fields: use the
  supported default Markdown text-size value and remove unsupported div-icon
  size fields. Migrate the CI notification card to JSON 2.0 and report test or
  notification failures correctly. Host-native approval cards retain their host
  protocol and validation for compatibility.

### Changed

- Require `lark-oapi>=1.6.0`; use the Feishu China API domain
  `https://open.feishu.cn/open-apis` exclusively.

### Validation

- Full default suite: **2,141 passed**, including real SDK request serialization
  against mocked HTTP transport and Unicode/element-budget boundary tests.
- Ruff comparison against the previous commit reports no new diagnostics;
  `git diff --check` passes.
- Live Feishu tenant rendering and production gateway deployment have not been
  exercised as part of this release.

## v1.61 (2026-11-19, personal fork)

### Changed — localize and clear Feishu approval cards

- Display native approval titles, buttons, and outcome labels in Chinese while
  preserving the original request details and approval options.
- Recall the original card five seconds after an approval decision is accepted,
  using the same bot that sent it. Expired and unauthorized actions do not
  schedule a recall.

## v1.60 (2026-11-19, personal fork)

### Changed — answer short clarification prompts with one tap

- Show up to three localized choice buttons below the full option text. Longer
  lists keep the compact dropdown, and custom text answers remain available.
- Return the confirmed card with the chosen answer as part of the native
  callback, without waiting for the agent's next reply. Keep compatibility with
  existing dropdown callbacks and the older adapter routing path.

## v1.59 (2026-11-18, personal fork)

### Fixed — persist approval results immediately after a click

- Write the native allowed/denied result to the original approval card as soon as
  Hermes accepts the decision, rather than relying only on the SDK callback card
  which some clients display after the agent finishes. Remove the buttons while
  preserving the command and flagged reason.
- Use the approval adapter's own bot for the IM PATCH. Preserve native validation,
  requester and request checks, and update only successfully settled requests.
  Expired or racing answers never PATCH a successful result.
- Retry IM frequency limits only for the result-card update. A display failure
  never repeats approval settlement or prevents the agent from continuing.
- Keep the native resolver unchanged on older hosts without the required APIs.

### Validation

- Full default suite: **2,031 passed**. Timing regressions keep the agent running
  while asserting the original card is patched for both allow and deny. Coverage
  includes duplicate clicks, expired/racing requests, rejected users/chats,
  asynchronous revalidation, transport failures and frequency-limit recovery.
- Current native Hermes callback code reproduces the missing IM update and
  confirms immediate persistence after the fix with mocked transport and settlement.
- New tests pass Ruff; changed source files introduce no new diagnostics.
  `git diff --check` passes.
- Wheel version is **1.59**; all 42 packaged files match the source, and installed
  native callback checks confirm result updates while the agent remains running.

## v1.58 (2026-11-18, personal fork)

### Fixed — paired users can answer approval cards with different Feishu ID tiers

- Check the SDK operator's open and union IDs against the host's existing
  authorization gate when its preferred tenant user ID has no grant. A user
  paired through a message's open ID can now answer a card callback that also
  supplies a tenant user ID.
- Keep explicit Feishu admin/user lists authoritative. Each alias must pass the
  same profile and chat authorization check; no pairing or allowlist is changed.
- Preserve native approval routing, requester checks, asynchronous revalidation,
  request targeting and timeout handling. The shared identity gate also applies
  to other native interactive prompts without replacing their handlers.

### Validation

- Approval and clarify tests: **158 passed**, including paired ID tiers, native
  allow/deny dispatch from an SDK callback captured before patching, duplicate
  clicks, unpaired operators, wrong chats, explicit restrictions and profile isolation.
- Extracted live Hermes callback code reproduces the original failure and verifies
  native approval settlement and expiry handling after the fix, with settlement mocked.
- Full default suite: **2,017 passed**. Wheel version is **1.58**; all 42 packaged
  files match the source, and installed native callback checks pass. New tests pass
  Ruff; changed source files introduce no new diagnostics. `git diff --check` passes.

## v1.57 (2026-11-18, personal fork)

### Changed — show only the model name in reply footers

- Hide channel and provider prefixes in the reply footer. For example,
  `octopus/deepseek-v4.1-flash` now displays as `deepseek-v4.1-flash`.
  Nested routes also use the final model name; plain names remain unchanged.
- Apply the same display rule to both languages and all footer rendering paths.
  Keep the full model identifier in the source data for routing and usage.

### Validation

- CardKit tests: **187 passed**. Direct rendering checks cover provider prefixes,
  nested routes, plain names, empty values, both languages and source-data retention.
- Full default suite: **2,001 passed**. Wheel version metadata is **1.57**;
  all 42 packaged files match the source, and installed imports and footer checks pass.
- No new changed-file Ruff diagnostics; `git diff --check` passes.

## v1.56 (2026-11-15, personal fork)

### Fixed — card-first delivery at completion boundaries

- Deliver a static result card when delayed seal repair ends with a network or
  non-frequency API failure, instead of clearing the held answer without delivery.
  Successful repair still produces only the original card; stale/deleted sessions
  do not trigger another reply.
- Keep reviews accepted before completion inside the final card. Reviews arriving
  during or after sealing get a separate static notification card with the current
  device text sizes, without overwriting the completed response.
- Send background tasks and internal recovery results directly to the chat, both
  for initial streaming cards and static/text fallbacks. Preserve task IDs for
  callbacks, and keep independent tasks from interrupting the user's active card.
- Use the existing context-aware adapter send interception for background tasks
  instead of temporarily replacing the shared adapter's send method. Suppress
  duplicate plain replies while preserving concurrent task and foreground routing.
- Preserve gateway and clarify card contents, controls and configuration when
  adding or clearing a reaction status. Status edits use the latest saved payload.
- Plain text remains the last resort after a static card cannot be sent, and
  reasoning-tag contents are excluded from text fallbacks.
- Track patched adapter classes with weak references instead of integer IDs,
  so reloading an adapter cannot skip card/clarify patches when Python reuses
  a retired class's ID.

### Tests

- Regression coverage checks a review arriving after the final PATCH snapshot,
  early and post-turn reviews, failed seal repair, internal fallback recipients,
  concurrent background tasks in both transports, and status edits on gateway and
  clarify cards, plus adapter class-ID reuse during reload. All remote calls in
  these regressions are mocked.
- Full default suite: **2,001 passed**. Wheel version metadata, all 12 changed
  packaged files and installed imports verified. No new changed-file Ruff
  diagnostics; `git diff --check` passes.

## v1.55 (2026-11-14, personal fork)

### Fixed — speed scoped to each user question

- Compute the footer speed from all measured main-model requests made for the
  current user question. A later question starts fresh even when Hermes reuses
  the same session and cached agent; its coverage count is also turn-local.
- Keep internal continuations and main-model requests on both sides of context
  compression in the same turn total. Retain auxiliary-call filtering, hidden
  reasoning handling, short-window rejection and partial-sample coverage.
- Remove the cross-turn session speed table and its post-compaction window.
- Regression coverage checks two questions with 12 and 15 requests in one
  session, a second question with no measurable samples, compression, internal
  continuations and interrupted turns.

### Tests

- Targeted speed, decode, CardKit, controller, callback and multiplex tests:
  **456 passed**. Full default suite: **1,980 passed**.
- No new changed-file Ruff diagnostics; `git diff --check` passes.

## v1.54 (2026-11-13, personal fork)

### Fixed — whole-card table budget

- Apply the five-table IM limit across the assembled card rather than treating
  each Markdown element separately. This covers live updates, final sealing,
  static fallback and reasoning expansion, including nested panels and locale
  variants. Extra tables become fenced code with all rows preserved.
- Recheck cron/gateway cards after chunking; repeating headers for one long
  table can otherwise create more than five rendered tables in the final card.
- Recognize CRLF, short delimiters and optional outer pipes, skip fenced code,
  and use a fence longer than backticks in the downgraded table. Copy rendered
  containers so source elements and session data are unchanged.

### Tests

- Reproduce a six-table answer across streaming, sealing and static fallback;
  verify only the original card is updated. Cover nested content, locales,
  CRLF/code protection, safe fences, preserved rows and long-table chunking.
- Full suite: **1,980 passed**. Replay of the affected answer passed against the
  installed Hermes/SDK without sending messages. Feishu accepted creation and
  final update of an unsent synthetic six-table card with the overflow rendered
  as code. Plugin Guard allowed the candidate with a clean scan; no new
  changed-file Ruff diagnostics.

## v1.53 (2026-11-12, personal fork)

### Fixed — IM frequency limit 230429

- Recognize both `230020` and `230429` as IM frequency limits through one
  shared predicate. Preserve the existing `IM_FREQUENCY_LIMIT` constant for
  callers that use the original code.
- Apply streaming cooldown, opt-in terminal backoff and delayed original-card
  repair to both codes. A `230429` seal rejection no longer immediately sends
  a second result card while leaving the first card frozen.
- Keep streaming API calls and message creation fail-fast on frequency limits;
  only terminal sealing opts into the longer retry budget. Persistent rejection
  still reaches the existing single fallback after bounded repair is exhausted.

### Tests

- Exercise both codes across retry policy, streaming cooldown, repair success,
  exhaustion, stale snapshots and cleanup. Drive real client error responses
  through terminal retry and delayed repair, checking that only the original
  card is updated and no duplicate reply is sent.
- Full suite: **1,959 passed**. Installed Hermes/SDK replay recovered the
  original card for both codes without network sends. Plugin Guard allowed
  the candidate with a clean scan; no new changed-file Ruff diagnostics.

## v1.52 (2026-11-11, personal fork)

### Fixed — transient failures while sending initial cards

- Apply the existing bounded network/token/transient-API retry policy to IM
  message creation and replies. An initial connection or TLS failure no longer
  immediately disables the streaming card for the whole turn.
- Set one Feishu message UUID per logical delivery and reuse the same request
  across retries, preserving caller-supplied UUIDs. A lost response after an
  accepted send can be retried without sending a second card.
- Keep permanent API errors, IM frequency limits and cancellation fail-fast;
  sustained failures still reach the existing fallback after three retries.

### Tests

- Cover direct cards, CardKit references, standalone sends and text fallbacks;
  transient TLS recovery, lost-response deduplication, independent-send UUIDs,
  bounded failure, permanent rejections, cancellation and controller readiness.
- Full suite: **1,942 passed**. Installed Hermes/SDK serialization and controller
  recovery passed in isolation without sending messages. Plugin Guard allowed
  the candidate with a clean scan; no new changed-file Ruff diagnostics.

## v1.51 (2026-11-10, personal fork)

### Fixed — clarify callbacks on current Hermes

- Intercept plugin dropdown and text-input actions at Hermes' native synchronous
  clarify handler, which newer hosts call before the generic card-event hook.
  Native numbered buttons and "Other" retain the host's behavior.
- Register sent cards with the adapter's clarify state so callbacks use the
  host's operator, chat and session checks, and timeout/typed-answer retirement.
- Return the confirmed card only after the pending waiter accepts the answer;
  consume adapter state before waking it to avoid duplicate clicks and retirement
  races. Correct an invalid argument in the older submitted-card fallback.

### Tests

- Cover native dispatch through an SDK callback retained before patching, both
  choices, free text, form submit, native controls, authorization, invalid
  options, expired/session-mismatched prompts and concurrent/duplicate answers.
- Full suite: **1,926 passed**. Real Hermes/SDK isolated dispatch accepted both
  choices, text and form submission and returned confirmation cards without
  sending messages. Plugin Guard allowed the candidate with a clean scan;
  changed files introduce no new Ruff diagnostics.

## v1.50 (2026-11-04, personal fork)

### Fixed — spacing after lists

- A blank line after a top-level list is now a real 16px margin between
  Markdown elements, so the next heading or paragraph does not stick to the
  final item. Preserve blank lines inside items, nested lists, continuation
  paragraphs and code; a single newline does not add a margin.
- Interactive streaming and completed cards, CardKit sealing, cron cards and
  gateway static cards share the spacing rules. Existing table spacing stays
  intact and does not double the margin at a list/table boundary.
- Cap answer spacing at 64 elements, keeping the remaining text together when
  an answer contains many small sections, to leave room for the panel/footer.

### Tests

- Added regression coverage for list/heading boundaries, nested content, code
  examples, CRLF, table combinations, device sizes, streaming chunk boundaries,
  CardKit seal actions, static cards and the spacing element budget.
- Full suite: **1,908 passed**. Wheel install, metadata, import and spacing smoke
  checks passed; no new changed-file Ruff diagnostics, and `git diff --check`
  passed. Hermes Plugin Guard allowed the complete candidate tree with a clean
  scan. The real Feishu API accepted creation, five spacing blocks and sealing
  of an unsent synthetic card. Client appearance still needs visual testing.

## v1.49 (2026-11-04, personal fork)

### Fixed — installation scanner compatibility

- v1.48's inline-code regex was misidentified as an executable shell snippet
  by Hermes' plugin scanner, so unattended updates were rejected and kept the
  installed v1.47. Replace it with linear pairing of equal-length backtick
  runs, preserving code examples and the native-list indentation fix.
- Verified the candidate tree with the same Plugin Guard version running on
  DXP4800: verdict `safe`, allowed without an override; the installed v1.47
  baseline produces the same finding counts.

### Tests

- Full default suite: 1,841 passed. Wheel metadata, installation and import
  smoke checks passed for version 1.49.
- Added five cases for unmatched, mixed-length and independent code spans.

## v1.48 (2026-11-04, personal fork)

### Fixed — native list indentation

- Convert literal `•`, `●`, `▪` and `◦` bullets at the start of an item into
  native Markdown lists, so Feishu handles hanging indentation when long items
  wrap at different card widths. Keep existing Markdown markers, numbering,
  nesting, emoji, bold text and links.
- Apply the same normalization to streamed answers, sealed answers and
  cron/gateway static cards without adding card elements or hard line breaks.
- Leave bullets in fenced, inline and indented code, ordinary prose and table
  cells untouched. Preserve CRLF line endings and multiline item text.

### Tests

- Full default suite: 1,836 passed.
- Added 21 regression cases in `tests/test_list_indentation.py` for long items,
  both answer render modes, nested lists, code examples and static cards.
- Feishu client rendering remains to be tested after upgrading and restarting
  the gateway; existing cards are not rewritten.

## v1.47 (2026-11-04, personal fork)

### Fixed — card lifecycle

- A reply that finished while the card was still being created (or whose first
  Phase 2 batch failed) had no answer element, and the seal skipped the answer,
  leaving a footer-only card that still counted as delivered. The seal now
  inserts the missing panel and answer elements before the footer.
- A delta landing while Phase 2 was on the wire made Phase 3 replay the Phase 2
  `add_elements` batch. `_do_unified_flush` is now split into
  `_flush_interactive`, `_flush_phase2` and `_flush_phase3`, each with its own
  action list. Phase 2/3 non-API failures restore the panel dirty flags.
- A duplicate `_do_create_linear_card` while the first create was in flight
  signalled `_card_ready` with no `card_id`; completion then sent a fallback
  reply and the late card spun forever. It now leaves readiness to the owner.
- Seal hardening: network errors in the complete/seal drains no longer abort the
  seal; a sequence-conflict retry no longer replays a delivered batch (which
  duplicated the footer); a non-conflict retry error returns False instead of
  escaping; seal failures are logged. An unexpected completion exception marks
  the session terminal so it is pruned instead of staying COMPLETING.
- `footer_show_label` no longer crashes on an empty `footer:` section, and a
  non-mapping YAML root degrades to an empty config with a warning.

### Fixed — Markdown

- `escape_markdown_asterisks` restores placeholders in one regex pass instead
  of one full-text replace per placeholder (100 KB bold-heavy text: ~500 ms to
  ~13 ms under the stream lock).
- `*` inside `~~~` fences and inside a fence still open mid-stream is no longer
  escaped; blank lines inside code blocks are no longer collapsed.
- Cron and gateway static cards split long text without breaking code fences
  (closed and reopened with the language kept) or table rows (header repeated),
  and now escape stray `*` per chunk like the streaming path. Their summary
  gains `i18n_content`.
- The error panel fences its technical detail with a fence longer than any
  backtick run inside it.

### Fixed — cron delivery isolation

- Cron delivery no longer swaps `send` on the shared Feishu adapter instance.
  The `_deliver_result` wrapper sets `_cron_delivery_ctx`; Hermes schedules the
  send with a copy of that context, so only the cron send becomes a card and
  concurrent sessions keep their normal path. A card that was sent is never
  followed by a duplicate text send; card failures log and fall back to text.

### Removed

- Unused `FeishuClient.upload_image` / `_download_image` (unbounded download of
  arbitrary URLs), the `on_cron_deliver` hook and `on_cron_deliver_async`,
  `HermesCompat.resolve_feishu_adapter_class_fresh`, the unused `is_repatch`
  parameter, always-false epoch guards and an unreachable `on_completed` branch.
- Silent `except Exception: pass` blocks in the adapter patches now log at
  debug; the create_adapter hook no longer logs "patched" when patching failed.

### Tests

- Full default suite: 1,815 passed.
- Added `tests/test_seal_lifecycle.py` (10), `tests/test_markdown_fixes.py`
  (19), cron isolation tests in `tests/test_monkey_patch.py` (5) and config
  edge cases (3); removed 8 tests of the deleted cron hook.

## v1.46 (2026-11-04, personal fork)

### Fixed — hidden reasoning no longer inflates Gemini speed

- Hermes' Gemini adapter reports `completion_tokens` as visible candidates plus
  hidden `thoughtsTokenCount`, while hidden thinking usually has no streamed
  content. v1.45 divided that full count by the much shorter visible stream and
  could display implausibly high rates such as 400+ t/s.
- For reasoning responses with visible text, count only
  `output_tokens - reasoning_tokens` and start the decode window at the first
  visible text. If there is no text but paced reasoning is visible, time the
  output from the first reasoning chunk. Hidden reasoning with no observable
  timing contributes no sample.
- Require a decode window longer than one second. Windows at or below one second,
  buffered bursts, and samples above 10,000 t/s remain excluded.
- Keep session-level weighting, compaction windows, coverage labels and
  auxiliary-call filtering from v1.45 unchanged.

### Tests

- Full default suite: 1,786 passed.
- Targeted speed, decode, CardKit and controller suite: 401 passed.
- Added a Hermes/Gemini-shaped usage regression where 400 hidden reasoning
  tokens no longer enter the speed numerator, plus the one-second minimum-window
  boundary and hidden-reasoning cases.

## v1.45 (2026-11-04, personal fork)

### Fixed — session-level weighted decode speed

- Aggregate `speed` across every main-model request in the same Hermes
  session, matching DeepSeek Harness: total measured output tokens divided by
  total provider decode seconds. Tool rounds and user turns in one session now
  contribute to the same weighted rate.
- Keep the lifetime session totals across context compaction. A compaction
  starts a fresh `speed_recent_*` window, while the card's primary speed remains
  the whole-session average. Compaction and other auxiliary model calls are
  excluded from both windows.
- Count the provider's complete output (including reasoning) over the complete
  provider stream window. Remove the old reasoning-only window rewrite and
  subtraction from the numerator.
- Continue displaying a usable weighted rate when some requests lack reliable
  samples, and label its coverage as `(measured/total)` (for example,
  `91 t/s (9/10)`). The suffix appears only for an incomplete sample set.
- Keep the footer `API` count scoped to the current turn through
  `speed_api_requests`, instead of showing the lifetime session request count.
  Forward every `speed_*` field from completion into the card footer.
- Bound the process-wide session speed table to 64 least-recently-used sessions.
  A session still keeps only one entry across turns and compactions.

### Tests

- Full default suite: 1,784 passed.
- Targeted speed, decode, CardKit and controller suite: 399 passed.
- Added coverage for cross-turn session weighting, partial-sample display,
  auxiliary-call exclusion, compaction window reset, current-turn API counts,
  arbitrary `speed_*` footer propagation and LRU eviction.

## v1.44 (2026-11-03, personal fork)

### Fixed — visible spacing around tables

- v1.43 preserved whitespace-only stream chunks, but Feishu still collapsed
  the blank lines around tables inside one Markdown element. Split those
  boundaries into separate Markdown elements with an explicit 16px top margin.
- Apply the layout during interactive streaming and completion, at CardKit
  entity seal, and in static answer fallback cards. Keep device text sizes.
- Only add spacing where the answer contains a blank line; preserve ordinary
  line breaks, fenced code examples, table content and non-table paragraphs.
- Count the additional answer elements in the seal's element-budget check.

### Tests

- Full default suite: 1,776 passed.
- Regression coverage checks table boundaries, adjacent tables, fenced code,
  CRLF, incomplete input, device text sizes and both card transports.
- Feishu accepted the unsent card structure and CardKit seal batch update.
  Client-visible spacing still needs an actual client rendering check.

## v1.43 (2026-11-03, personal fork)

### Fixed — preserve blank lines around tables in streamed answers

- Keep whitespace-only answer chunks instead of dropping them before they
  reach the accumulated answer. A provider sending a newline or space in its
  own chunk no longer joins a table to the preceding or following paragraph.
- Preserve a single blank line before and after a table in both streaming
  and final card content, regardless of provider chunk boundaries. Existing
  final Markdown normalization still collapses extra blank lines to one.
- Keep reasoning-marker handling and upstream activity status behavior.

### Tests

- Full default suite: 1,756 passed.
- Regression coverage includes whole-answer, table-boundary, line and
  character chunks, plus whitespace-only answer accumulation and both
  streaming and final interactive card content.

## v1.42 (2026-11-02, personal fork)

### Changed — ParseHub (`ph`) rows render as themselves

- `ph` / `parsehub` runs through `terminal`, so every parse/download row read
  🖥️ 终端命令 and the card never said which half of the pipeline ran.
  Resolve the program from the command line the way `smart-search` and `gh`
  already are, and label it 🕷️ ParseHub.
- Titles follow the subcommand: `ph d|dl|download` → 🕷️
  ParseHub · 解析并下载, `ph p|parse` → 🕷️ ParseHub · 解析链接,
  bare `ph` or a share text → 🕷️ ParseHub, `ph ls|platforms` →
  🗂️ ParseHub · 支持平台, `ph set …` → ⚙️
  ParseHub · 平台设置, `ph -h|--help|-v` → 📖 ParseHub · 查看帮助.
- Drop the subcommand from the detail line once the title carries it (`ph ls`
  no longer repeats "ls") and keep the argument tail (`'<link>' -o <dir>`,
  `proxy xhs …`). Paths stay basename-only, as for every command row.
- Matching stays strict: `echo ph`, `grep ph notes.txt`, `photoshop` and `phx`
  all remain 🖥️ 终端命令.

### Tests

- Full default suite: 1,752 passed.
- New `tests/test_parsehub_label.py` covers the subcommand titles, the
  detail de-duplication, the spinner label and the look-alike commands that
  must not be promoted.

## v1.41 (2026-10-30, personal fork)

### Fixed — Magpie image MCP rows no longer report a pending render as success

- Magpie's `generate_image` returns `The image is still being made` plus
  `_meta.usemagpie.ai/pending` when the upstream takes longer than its 20 s
  wait; `isError` is false, so Hermes reports a normal completion. Read the
  result text and mark that row `pending` (orange) instead of `success`
  (green). Only `Generated with …` or `MEDIA:` / files metadata counts as a
  delivered image.
- Keep 🎨 on the live status row while a generation is pending, and keep the
  row when a side tool (`read_file`, `terminal`, …) lands in the same batch.
- `tool.completed` carries the full result in its `result` keyword while
  `preview` is `None`; forward that text for Magpie rows (and for errors on
  every tool) so the pending/success markers are visible to the tracker.
  Tool errors now render red with their message.
- Magpie labels name the family only: `magpie · GPT · 生成图片`,
  `magpie · 等待生成结果`, `magpie · 生成视频`; GPT-family models all collapse
  to `GPT`, and the rows no longer append a duration parenthesis.

### Fixed — Hindsight labels match the tools the plugin registers

- `hindsight_recall` now reads `Hindsight · 记忆检索` (multi-strategy search,
  not a literal look-back), and `hindsight_reflect` reads
  `Hindsight · 记忆反思`, matching Hindsight's official `反思` term.
- Drop the `hindsight_operation` label: the plugin registers only
  retain/recall/reflect; `_run_hindsight_operation` is an internal method,
  not a tool name.

### Tests

- Full default suite: 1,722 passed.
- New regression cases cover pending/status-row behaviour, Magpie result
  forwarding, tool-error colours and the Hindsight labels.

## v1.40 (2026-10-30, personal fork)

### Changed — Magpie MCP image tools render as generation steps

- Recognise Magpie's MCP image channel (`mcp__magpie_image__generate_image`,
  `mcp__magpie_image__generation_result`, `mcp__magpie_image__generate_video`,
  plus the shorter `mcp__magpie__*` server alias) instead of the generic
  🔧 "magpie image · generate image" row.
- Show 🎨 `magpie · GPT · 生成图片`, 🎨 `magpie · 获取生成结果` and
  🎬 `magpie · 生成视频`. The model family is read from the optional `model`
  argument (`provider/model` or a routing group such as
  `group/gpt-image-2.5`); when the call omits it, the label falls back to the
  deployment defaults (GPT for images, MiniMax for videos).
- Keep 🎨 generation steps on the live status row when a side tool
  (`read_file`, `terminal`, …) is recorded in the same batch, matching the
  native `image_generate` behaviour.
- Add six regression cases covering model families, the omitted-model
  fallback, video/poll rows and status-row stickiness.

## v1.39 (2026-10-28, personal fork)

### Changed - reply cards fill the available chat width

- Set `config.width_mode` to `fill` for both CardKit streaming cards and
  ordinary interactive reply cards. Wider chat windows can use the available
  space instead of keeping the default fixed card width and clipping tables.
- Apply the same width mode with default, scalar and device-specific text
  sizes; font sizes and card content are unchanged. No new configuration is
  required, and historical cards are not rewritten.
- Add six regression cases covering both transports and all three text-size
  configurations.

## v1.38 (2026-10-24, personal fork)

### Fixed — status and monitor cards show their real colors again

- The `aowen` color map never contained the semantic keys the metric builders
  actually pass (`success`, `error`), so `_metric_block` silently resolved them
  to no font color and a grey icon. Readiness, credential and API-error metrics
  on the status and monitor cards rendered in the same neutral grey as healthy
  values — on every client, because the fallback happened while building the
  card, not while rendering it.
- The map now resolves `success` to green and `error` to red, so those metrics
  carry colored text and icons, matching the `green=success, red=error` legend
  the code has always documented.

### Changed — about 460 lines of duplicated code removed

- Three cleanup passes, with the full test suite green after each: dead
  helpers, write-only patch flags, unused i18n keys and no-op branches deleted;
  isomorphic card-builder, Feishu-client, config and metrics blocks merged into
  shared helpers; the seal, drain, clarify-dispatch and COMPLETE-hook paths
  that had been copy-pasted per branch unified behind parameterized helpers.
- Each unified path keeps its historical per-branch behavior explicitly — log
  deduplication, dirty-flag clearing order, and result-key names are
  parameterized, not silently aligned. Apart from the color fix above, card
  JSON, API traffic and log output are unchanged.

## v1.37 (2026-10-22, personal fork)

### Fixed — background completions and priority follow-ups keep streaming cards

- Internal gateway events carry producer identities instead of platform message
  IDs. Use a process-local card ID and send their streaming card directly to the
  chat, so background completions no longer fail with an invalid reply target
  and fall back to a gateway card containing a raw Reasoning block.
- Observe accepted steer/redirect input and actual interruptions on newer
  Hermes priority paths. Seal the previous card and continue under the new
  user message, with the existing per-message deduplication protecting paths
  that also reach the older busy hook. Internal events and rejected folds do
  not trigger this transition.

## v1.36 (2026-10-20, personal fork)

### Fixed — a rate-limited seal no longer duplicates the answer

- When a terminal seal is rejected by IM rate limiting (`230020`) the
  controller both sent a static fallback reply and kept a bounded repair of
  the original card running. If that repair then succeeded, the chat held the
  answer twice: once in the repaired card, once in the reply.
- The completion path now holds the static reply while a repair is in flight
  and hands its answer snapshot to the repair. The reply goes out only when
  the repair is exhausted, which is the case the fallback exists for.
- A repair that lands (or stops because the card was replaced, deleted, or
  its session disposed) sends nothing extra, so there is exactly one copy of
  the answer.

## v1.35 (2026-10-19, personal fork)

### Fixed — the GitHub row: where the mark goes, and keeping the animation

- The mark was first routed into the status row's `icon` slot. That slot holds
  exactly one object — Feishu's `div.icon` has no list form — and `lark_md`
  does not support images at all ("不支持在 text 元素的 lark_md 类型中使用"),
  so the mark *replaced* the loading animation instead of sitting beside it.
  It also rendered at the card's far-left edge, further out than the panel's
  tool icons.
- The status row now always carries the animation (`_LOADING_IMG_KEY`) on
  every path. Brand artwork stays on the panel's tool row, where it lines up
  with the other tool icons.
- Removing the mark from the status row entirely left a bare `••• GitHub`:
  when the panel is collapsed the tool row is not visible, so nothing on the
  card showed what the call was. An animation and a mark cannot share one
  `div`, so the row is now a fixed two-column `column_set` — animation on the
  left, brand mark plus label on the right. The shape is the same with and
  without a brand: `partial_update_element` refuses to change an element's
  `tag`, so a row that flipped between `div` and `column_set` would be
  rejected the moment a `gh` call started.
- The status row keeps an 8px left inset (`_STATUS_ROW_INSET`) matching the
  panel's own 8px padding, so both icon columns sit on one optical line.
- `brand` now travels through `_current_loading_status` as part of a 4-tuple.
  It used to be passed only by the whole-card render, so the
  `partial_update_element` path that runs during every tool call sent the
  emoji alone and the row showed 🐙 for the whole request.
- A tool switch that only changes the brand (`gh pr list` → `ls`) is no longer
  skipped as "same label"; the last pushed brand is tracked on the session.
- `feishu/assets/github.png` was a grey rounded badge with a reversed-out cat,
  which at 16px read as a grey square rather than GitHub's mark. It is now the
  official Octocat silhouette on a transparent background, cropped to the ink
  and padded optically.

## v1.33 (2026-10-18, personal fork)

### Changed — a real GitHub mark, and only when `gh` actually talks to GitHub

- The card used to show 🐙 GitHub for every `terminal` row that ran `gh`, so
  `gh --version`, `gh --help` and `gh config get` looked like GitHub requests.
  A `gh` invocation now stays 🖥️ 终端命令 unless it can reach GitHub.
- Local-only: bare `gh`, any `--help`/`-h`/`--version`, `gh help …`,
  `gh completion …`, `gh config …`, `gh alias …`, `gh licenses`,
  `gh extension` (bare) and `gh extension list`. Everything else, including
  `gh auth status` (it validates the token over the network) and
  `gh extension install`, still renders as GitHub.
- The detail line for a local `gh` row keeps the whole command
  (`gh --version`) instead of dropping the program name, since no alias
  matched.
- GitHub rows carry a real mark from `feishu/assets/github.png` instead of the
  🐙 stand-in, uploaded once per bot and cached by the same `BrandAssets` path
  as OpenViking; a failed upload falls back to `setting_outlined`.
- Rename the internal segment walker `_command_programs` to
  `_command_invocations` so it also returns each segment's trailing arguments,
  which is what separates a local call from a GitHub one.
- Rename the internal segment walker `_command_programs` to
  `_command_invocations` so it also returns each segment's trailing arguments,
  which is what separates a local call from a GitHub one.

### Fixed — the flush loop could not stop

- `UnifiedLinearState.has_dirty` counted `bg_review_messages`, a list that is
  only ever appended to. After the first background review every flush saw
  dirty state and scheduled another flush, so an idle card kept rewriting
  itself. Reviews are rendered by the seal footer only and are no longer part
  of the dirty predicate.
- An immediate flush left the previously armed timer in place, so one update
  produced two flushes (two CardKit writes and two sequence increments). The
  immediate branch now cancels the timer before dispatching.
- An invalid `text_sizes` value raised while the session was still `CREATING`,
  before the creation `try` block. `_card_ready` never fired and completion
  blocked for its full 30 s timeout. The value is validated inside the guarded
  block, which records `CREATION_FAILED` and signals readiness.

### Fixed — element budget and collapse hint

- There was a second, divergent copy of the element-limit enforcement in
  `cards.py`, and the panel one counted only top-level `tag` objects, so a
  panel could pass the check and still be rejected by Feishu (200-object cap at
  every nesting level). There is now one `enforce_element_limit` implementation
  that counts recursively, and `cards.py` delegates to it.
- The collapse hint lost its identity: trimming rebuilt the hint from scratch
  and its text could not be parsed back, so repeated trims dropped the earlier
  counts. The hint now carries a fixed `element_id` (`panel_collapse_hint`) and
  parses all three of its forms, folding the trimmed total into the "other"
  bucket.
- The seal path still carried its own copy of the trim loop, which had drifted
  from `enforce_element_limit` in two ways: it recognised the hint by matching
  "已折叠" anywhere in a row's content, and it re-parsed the hint's "N 项" text,
  so a second pass dropped the first pass's tally. The seal and its
  sequence-conflict retry now build the prospective card body and hand it to
  `enforce_element_limit`; because trimming edits the panel's child list in
  place, the queued action needs no rebuild step.

### Changed — tool row rendering is 11× cheaper

- `build_display_steps` resolves every row four times (title, emoji, brand,
  alias stripping), and each resolution re-ran `shlex.split` plus the segment
  walker. Profiling 20 terminal rows put 45 % of the render inside `shlex`.
  The command analysis is now memoised (`_cached_terminal_program_spec`,
  512 entries), taking a full 20-row render from 2.49 ms to 0.22 ms. At the
  one-second interactive refresh interval that is 0.02 % of a core.

### Fixed — tool step storage and concurrency

- `record_end` stored tool output verbatim. A single large result was
  re-serialised on every flush and pushed the card toward its body limit.
  Stored output is now clipped at 4000 characters with an explicit marker.
- `record_end` could also push the step list past `max_steps` when it appended
  a fallback row, and it matched names without normalisation, which left a row
  stuck on `running` when the host changed case between start and end.
- Phase 2/3 flushes cleared the dirty flags before the network write and lost
  the update when the write failed. The flags are now snapshotted under
  `_stream_lock` and restored on transient failure; permanent schema errors
  drop the snapshot instead.
- The sequence-conflict seal retry rebuilt the panel but skipped the element
  trim, so a card that only just fit could fail on retry and degrade to plain
  text. Both paths now share the same trimming step.

### Changed — one markdown exit, one panel builder

- Answer text reached Feishu through four hand-rolled pipelines that
  disagreed: streaming skipped the table limit, the static fallback card
  skipped both the limit and the asterisk escape, and the interactive card
  normalised only on the final frame. Everything now goes through
  `render_answer_markdown(text, final=…)`, so the last streamed frame and the
  sealed frame are produced identically.
- The eight `build_unified_panel` call sites each assembled their own argument
  set and had drifted (live reasoning text vs. empty, `active_tool` on two of
  eight, a clock on the final frames only). They now go through
  `_build_session_panel`, which supplies the defaults and takes overrides for
  the genuinely different frames.
- The plain-text fallback (`TextState`) kept an `accumulated` buffer that was
  written once on the first delivery and never updated, so a multi-block
  answer fell back to its first block only. The buffer and its `on_partial`
  writer are gone; `display_text` returns the full delivered text.
- `defer_background_review` returned `True` — "the card took it" — for a
  session whose card had already gone (creation failed, or data released),
  which silently dropped background reviews. It now returns `False` so the
  caller's original sender delivers them.

### Removed — dead lifecycle code

- `CardSession.transition()`, `is_legal_transition()` and the
  `TERMINAL_REASON_TO_PHASE` map had no production callers; every write to
  `session.state` assigns directly. `PHASE_TRANSITIONS` stays as lifecycle
  documentation. `enter_terminal()` remains the terminal entry point and still
  bumps the epoch that stale callbacks check.
- The deferred-review queue (`deferred_background_reviews` and its lock/closed
  flag) and `_flush_deferred_background_reviews`, which had no caller: linear
  mode was the only path, and it consumes reviews immediately.
- `Controller.on_cron_deliver` (sync variant), unreachable because the hook
  awaits `on_cron_deliver_async`.
- Unused imports and an unused `reasoning_elapsed_ms` computation across
  `cardkit/`, `controller/`, `state/` and `patching/`.
- `_tool_brand` unpacked the program spec as `(en, zh, emoji)` while it is
  declared `(zh, en, emoji)`. The two values happen to be equal for `gh`, so
  nothing misrendered, but the unpacking is now indexed explicitly.

### Changed — duplicated scaffolding collapsed into helpers

- `controller/linear_mixin.py` carried six identical copies of the panel's
  `partial_update_element` dict and five of the answer's, plus three copies of
  the cumulative-answer prefix/extension decision and two near-identical
  answer-stream error handlers. These are now `_panel_update_action`,
  `_answer_update_action`, `_merge_streamed_answer` and `_write_answer_stream`.
  The merge also replaces the prefix slice with `str.startswith`, which no
  longer copies the whole existing answer on every delta.
- `patching/__init__.py` held a 70-line copy of the `run_conversation`
  wrapper for the direct-`AIAgent` patch path; it now calls the same
  `_wrap_run_conversation` the patched path uses. `patching/adapter.py` and
  `patching/gateway.py` had eight copies of the delayed `SendResult`
  construction, now `_send_result`.
- `aowen/__init__.py` built seven cards from the same five-line dict skeleton
  by hand, now `_card(title, template, elements)`. `cardkit/special.py` had two
  copies of the 120-character summary trim, now `_static_summary`.
- Unused imports (`CARDKIT_SCHEMA_ERROR`, `_TERMINAL`,
  `_enforce_card_element_limit`, `_role_text_size`) and two
  `asyncio.TimeoutError` aliases removed; `linear_mixin.py` is down from 13
  lint findings to 6, all deliberate cross-layer `except Exception` guards.

### Fixed — packaging

- `pyproject.toml` used `packages.find` on a flat repo root, which installed
  `config`, `state`, `plugin` and friends as generic top-level packages and
  omitted `runtime_globals.py` and `__main__.py`. An explicit package list with
  `package-dir` maps the root to `hermes_lark_streaming`; a built wheel now
  contains only that package plus its dist-info.
- `feishu/assets/github.png` is tracked in git; it was previously produced
  locally and absent from the repository.

## v1.32 (2026-10-16, personal fork)

### Fixed — measure decode speed instead of request latency

- Replace the v1.29 request-throughput denominator with provider-stream decode
  windows, excluding first-token waiting/prefill and host teardown. Observe raw
  chunks before Relay buffering and UI callbacks; ignore empty/role/usage events.
- Keep the weighted aggregate across every main-model request in the current
  card turn, including same-card continuations and tool-only streamed requests.
  Make the API-count footer use the same accumulator rather than a terminal
  continuation's local request count.
- Follow magpie's reasoning/window rules: time non-reasoning output from first
  answer text, or paced visible reasoning when no answer text exists. Reject
  short, implausible, or buffered-burst windows rather than inflating speed.
- Hide the whole-turn rate when any request lacks reliable usage or stream
  timing, including non-streamed responses and ambiguous internal retries. Do
  not substitute full request latency or silently average only a measurable subset.
- Add numeric-only diagnostics and regression coverage for executor context
  propagation, provider-side timing, reasoning, buffering, and API-count parity.
- Preserve one-second interactive refreshes and the existing rate-limit recovery
  and device-specific text-size behavior.

## v1.31 (2026-10-16, personal fork)

### Changed — faster interactive card refreshes

- Reduce the minimum whole-card streaming PATCH interval from 1.5 seconds to
  1 second. A larger configured interval still takes precedence.
- Keep the rate-limit cooldown, terminal backoff, delayed repair, static-card
  fallback, and interruption/deletion protections introduced in v1.30.

## v1.30 (2026-10-16, personal fork)

### Fixed — interactive cards recover after prolonged IM rate limits

- Preserve PC/mobile text sizes while limiting whole-card streaming PATCHes to
  at most one every 1.5 seconds (or the configured interval, if larger).
- On IM frequency-limit code `230020`, pause streaming updates for 12 seconds
  and coalesce new content into the next snapshot. Forced and first-frame
  flushes cannot bypass the cooldown; a rejected update no longer resets the
  first-visible-content fast path.
- Give terminal PATCHes five retries with 1/2/4/8/16-second backoff. Other
  transient errors keep their short retry budget, including mixed failures.
- If terminal rate limiting persists, retain the final card and try repairing
  the original message after another 20, 30, and 60 seconds. Retries are bounded,
  target only the original card, and stop on cleanup, deletion, replacement,
  or invalidated snapshots.
- Deliver a static result card before resorting to plain text. Preserve the
  final layout and device-size snapshot; reasoning buttons on a replacement
  reply target that reply rather than the original message.
- Make completion idempotent, drain in-flight streaming updates before sealing,
  and preserve stopped status if an interruption arrives during terminal retry.

## v1.29 (2026-10-16, personal fork)

### Changed — rebuild card speed as per-turn request throughput

- Replace final-answer chunk timing with request-boundary measurements. The
  card reports the sum of generated tokens divided by the sum of model-request
  durations across the current user turn, including all tool-call rounds.
- Include reasoning tokens exactly once and include request waiting/prefill
  time. Tool execution, card delivery, and idle gaps between requests do not
  enter the denominator. This is average request throughput, not decode speed.
- Streaming, buffered, and non-streaming replies use the same calculation;
  short replies no longer depend on an observable text-chunk window.
- Keep totals isolated across cached-agent turns, recursive interruptions, and
  detached review forks; share the accumulator across executor context copies.
- Hide incomplete measurements rather than presenting the final request or a
  subset as the average of all requests. Preserve normal usage/cost accounting.

## v1.28 (2026-10-14, personal fork)

### Fixed — process-panel duration no longer double-counts reasoning time

- Keep the process-panel clock aligned with the request total shown in the
  footer instead of adding reasoning-round durations a second time.
- Preserve seconds in the compact display (`46m 50s`, or `13s` for short runs).
- Apply the same authoritative duration to interactive and CardKit card paths.

## v1.27 (2026-10-12, personal fork)

### Maintenance — clean controller lint findings

- Remove stale imports and import-order violations in the controller.
- Replace silent exception suppression with debug diagnostics while preserving
  the existing best-effort fallback behavior.
- Normalize timeout handling for interrupted flushes.

## v1.26 (2026-10-12, personal fork)

### Fixed — interrupted busy turns no longer create duplicate cards

- Coordinate Hermes' busy-supersede and recursive-interrupt paths when they
  observe the same inbound message, so only one continuation card is created.
- Reuse a card that is still being created instead of opening an orphan card
  that remains stuck on `等待上游模型响应`.
- Make concurrent session publication idempotent and clean continuation aliases
  when the turn finishes.
- Added regression coverage for both callback orderings. The full test suite
  passes with 1,593 tests.

## v1.25 (2026-10-11, personal fork)

### Fixed — a batched side tool no longer steals the generation label

- The live status row keeps `GPT · 生成图片` / `生成视频` for as long as a
  generation tool runs, even when the same model batch also calls a side tool
  (`read_file`, `terminal`). The side tool is recorded after the generation
  step, so the sticky "latest step" rule used to replace the label for the
  whole render — observed on the CC `ca` profile, where the spinner read
  `📄 读取文件` for 63 s while the panel already held the GPT image row.
- Only the status row changes: panel rows, row order, panel collapse defaults
  and tool arguments are untouched. Once the generation finishes, the row
  follows the newest step again.

## v1.23 (2026-10-05, personal fork)

### Changed — OpenViking artwork and persistent retrieval records

- Use the supplied official OpenViking artwork in retrieval status and tool
  rows. Bundle the image, upload/cache it per Feishu client, and fall back to a
  standard icon if upload is unavailable. Both card transports resolve assets.
- Retain automatic memory retrieval outcomes and durations in the process
  panel, including retrievals completed before the first card appears. Show
  failures/timeouts separately without exposing recalled content.
- Completed preparation records do not own the live status, interrupt current
  reasoning, or count subsequent model waiting time as retrieval time. Preserve
  the waiting hint while showing these records before the first model response.

## v1.22 (2026-10-03, personal fork)

### Fixed — GPT image labels for Hermes provider scripts

- Recognize local terminal Python scripts and inline Python that directly call
  Hermes's image-generation dispatcher. GPT Image providers now display
  `GPT · 生成图片` in both the running status and completed tool panel even when
  the gateway only reports a `terminal` tool event.
- Snapshot labels once at tool start using bounded static inspection, without
  executing scripts or modifying tool arguments. Imports, mentions, uncalled
  functions, help and image copying retain their existing labels; unsupported
  commands and unavailable files fall back to the terminal label.
- Read Octopus's effective model through the loaded provider's configuration
  helpers, respecting its model precedence and defaults across profiles.

## v1.21 (2026-10-03, personal fork)

### Fixed — incoming image preprocessing status

- Display `图像分析中…` while the gateway waits for auxiliary vision, including
  image-only messages and separately configured vision providers. Restore the
  waiting hint on completion, failure or cancellation without overwriting later
  model, tool or compression activity. Both card transports preserve the status
  when image analysis races card creation; request tokens isolate late completions.
- Register the optional gateway wrapper through the shared per-method guard so
  multiplex plugin copies do not duplicate it. Image routing is unchanged.
- Native attachments show `图像分析中…` before the main model responds, with
  memory retrieval/compression taking precedence; stale attachments are ignored.
- Use `GPT · 生成图片` for GPT Image generation scripts and explicit GPT Image
  model arguments or profile model configuration on `image_generate`; retain
  edit/help actions and generic labels when the model is unknown.

## v1.20 (2026-09-29, personal fork)

### Changed — OpenViking status needs no server modifications

Automatic recall now displays `OpenViking · 查询记忆` for the bounded Hermes
prefetch operation, then returns to the normal model status. Internal intent
analysis and retrieval are no longer presented as independently observable
stages. No preparation hint is shown.

Removed the custom HTTP progress transport, server extension, and startup
installer. OpenViking uses its official image and entrypoint with no plugin
mounts or patches. Existing installations of the extension should remove their
progress mount and entrypoint override, then recreate the service from the
official image; see `integrations/README.md`. Image tool labels are unchanged.

## v1.13 (2026-09-28, personal fork)

### Fixed — extra OpenViking preparation step before real stages

Automatic prefetch now shows only the loading animation until a real stage
arrives, then displays `意图分析` → `记忆检索`. Removed the preparation hint
from initial cards and live updates, including when prefetch begins after the
card is created. Real stages remain visible when spinner text updates are
unsupported; completion restores the normal model-waiting status.

## v1.12 (2026-09-28, personal fork)

### Added — real OpenViking prefetch phases

Automatic prefetch now supports `意图分析` → `记忆检索` using events from the
actual server method entries. The optional OpenViking extension streams stages
and the original HTTP result in one opt-in request; ordinary clients retain
normal JSON responses. Unmodified servers remain compatible and show
`准备记忆上下文` while waiting. Direct `find` skips analysis, zero-query plans
skip retrieval, and late worker events cannot revive a completed or timed-out
prefetch. Setup and removal are documented in `integrations/README.md`.

### Fixed — image script help and inspection labelled as image generation

Terminal labels now recognize the known GPT Image and Zimage script entry
points and their arguments. GPT help gets a help label; reference-image calls
get an edit label. Empty invocations, script inspection and unrelated programs
containing `image` keep the terminal label. Quoted examples and heredoc contents
are not treated as executable script calls.

## v1.11 (2026-09-26, personal fork)

### Fixed — `/aowen` commands lost on slow hosts

The Hermes plugin loader gives `register()` 10 seconds. On slower hosts importing
the patches takes longer than that inside the gateway; the patches still land once
the import finishes, but the loader ignores any `register_hook()` call made after
the timeout, so the `pre_gateway_dispatch` hook behind `/aowen` was silently
dropped. `register()` now registers the hook first, before config injection and
patching.

## v1.10 (2026-09-25, personal fork)

### Fixed — short-lived `hermes` CLI commands no longer pay for the plugin

Hermes loads every enabled plugin in every process, including one-shot CLI
commands such as `hermes profile list` and `hermes gateway status`. Web UIs spawn
those per request. `register()` imported the patching package, which pulls in
`lark_oapi` through the plugin's Feishu client — about 7 seconds of the ~12 a
`profile list` took, all spent in a process that exits without ever sending a
card. A caller with a 10-second timeout killed the command every time and fell
back to a slower path.

`register()` now returns immediately unless the process is a `gateway run`
(`gateway` immediately followed by `run` anywhere in argv, so
`--profile X gateway run` still qualifies and `gateway status` does not). The
gateway itself is unchanged: config injection, patches, the `/aowen` hook and the
FeishuClient pre-warm all still run there.

## v1.9 (2026-09-22, personal fork)

### Fixed — the streaming reasoning preview no longer unfolds into a column of fragments

The preview shows the newest reasoning trimmed to about two lines, capped by
display width (`REASONING_PREVIEW_CELLS`, 200 cells). Two lines was the right
estimate for a model that thinks in prose. A model that thinks one short clause
per line — including lines carrying nothing but `(output tool call)` — spends the
same 200 cells on a dozen-plus separate lines, and the block becomes a tall
ragged column with the shape of the whole card distorted.

Reasoning is now flattened before it is measured: hard line breaks collapse into
a single space, so the same 200-cell budget fills two lines whatever the model's
line habits are. The cap itself is unchanged, and so is the amount of reasoning
on screen. The expanded view flattens too — a 5000-character cap used to mean
over a thousand lines for such a model. The tail cut still snaps to a former line
boundary, or to the end of a sentence, so the preview never opens mid-word.

## v1.8 (2026-09-22, personal fork)

### Fixed — a rate-limited seal no longer strands the card

Feishu rate-limits the IM message API per chat at 5 calls per second and answers
the excess with `230020` (`This operation triggers the frequency limit`). Two
things lined up badly:

- the default refresh interval was 200 ms — exactly 5 calls per second, so the
  streaming refresh consumed the whole budget by itself. A card creation, a seal,
  or a busy-interruption notice landing in the same second was rejected;
- `230020` was not in the retryable set, and a rejected seal gets no second
  chance. The interactive card was left on its last accepted render — still
  showing the streaming footer — `_do_interactive_linear_complete` reported
  `CREATION_FAILED`, and the controller fell back to `_send_text_fallback`. That
  fallback is a `msg_type=text` reply, so the entire card, its layout and its
  markdown, collapsed into a plain message with raw asterisks.

`230020` is now recognised and retried with a **1 / 2 / 4 second** backoff, but
only where waiting is worth it. `_retry_transient` gained an optional
`frequency_limit_delays` argument and treats the code as retryable only when one
is passed; `update_card` exposes it as `retry_frequency_limit`, and the terminal
seal is the only caller that sets it. Streaming refreshes keep failing fast on
purpose — their output is superseded by the next render, so blocking on a backoff
there would only pile up stale frames.

### Changed — default refresh interval 200 ms → 500 ms

The old default sat exactly on Feishu's per-chat limit. At 2 calls per second the
refresh loop leaves headroom for the calls that cannot simply be retried away.
Deployments that pin an explicit `flush_interval_ms` are unaffected: only the
default, and the value injected into a fresh `config.yaml`, moved.

Worth knowing when changing it: the interval is served from the cached config, so
an edited `config.yaml` needs `/aowen config reload` or a gateway restart to take
effect. Editing the file alone does nothing — there is no mtime check.

## v1.7 (2026-09-22, personal fork)

### Changed — the version number is now two segments

From this release the version reads `MAJOR.MINOR` (`1.7`, `1.8`, …) instead of
three segments. `plugin.yaml` stays the single source of truth, and nothing in
the plugin parses or compares the version string — `__init__.py` and `setup.py`
both read the field verbatim — so the shorter form is inert.

### Chore — ignore local agent tooling state

`.local/` (the `gh` CLI's own on-disk state) and `.workbuddy/` (local agent
memory notes) are now ignored, alongside the existing `.cortexkit/`, `.zcode/`
and `.pi/` entries. Both live in the working tree but must never be committed:
the notes quote machine paths and service identifiers that the plugin security
scanner flags, and they are meaningless on any other machine.

## v1.6.39 (2026-09-22, personal fork)

### Fixed — only the first busy interruption opened a fresh card

- The busy-path fix in v1.6.37 sealed the card in progress and continued on a new
  one, but it worked exactly **once per chat**. The target picker refused to
  consider a card that was itself a continuation, on the theory that re-sealing
  one would chain cards out of control. In practice the only live card at the
  *second* interruption is precisely the continuation opened by the first, and
  the card it replaced is already completing — so every candidate was rejected and
  the second interruption did nothing at all. The user saw the feature work once
  and then go silent.
- The exclusion is gone: a continuation is a valid target. Duplicate protection
  now comes from the two places that actually describe it — one event is claimed
  once per inbound message id (`_claim_busy_trigger`), and a card that was already
  sealed cannot be sealed again (its continuation mapping exists). Repeated
  interruptions in the same chat now each get their own card.
- Continuation mappings are chains (`M1 → M2-cont-1 → M3-cont-1`), so lookups and
  completion now walk to the tail instead of one hop. A one-hop lookup handed the
  callbacks back to the card that had just been sealed, which would put the output
  on a finished card. Completion consumes the whole chain and seals the last card.
- The "nothing to seal" branch logs at INFO rather than debug: a silent no-op is
  indistinguishable from a broken feature, and that is what let this hide.

## v1.6.38 (2026-09-22, personal fork)

### Fixed — a plugin copy loaded later could not install its own new patches

- Under multiplex every profile is served by one gateway process, so each
  profile's copy of this plugin patches the *same* host objects — in particular
  the single, process-wide `GatewayRunner` class. The class-level marker that
  guards against double-wrapping was also used as a short-circuit: whichever
  copy loaded first dropped the marker, and any copy loaded afterwards saw it
  and skipped the whole pass.
- That made a partial upgrade silently self-defeating. With one profile still on
  v1.6.36 and another on v1.6.37, the v1.6.37 copy skipped everything, so its new
  busy-path wrapper never installed — while the startup summary still reported
  `GatewayRunner=✓`, which is why the logs looked clean.
- The marker now records the first installer for diagnostics only. The
  per-method pass always runs, and `_wrap_method_once` keeps it idempotent
  ("adopted" for wrappers another copy already installed), so a later copy adds
  exactly the wrappers the earlier one could not know about and never stacks a
  duplicate. `test_multiplex_isolation.py` covers the case.

## v1.6.37 (2026-09-21, personal fork)

### Fixed — a message sent while the bot was busy kept answering in the old card

- A message that arrives while an agent is already running is handed to
  `_handle_active_session_busy_message`, which queues it as the next turn and
  interrupts the running one. That entry bypasses `_handle_message_with_agent`
  — Hermes's own note reads "busy callbacks bypass the message handler" — so the
  plugin never got a new message id: the start hook never fired, no new card was
  created, and everything the follow-up produced kept streaming into the card of
  the turn it had just interrupted. The output landed above the fold and the user
  had to scroll back to find it.
- The plugin now wraps that busy entry and, once it has consumed a real user
  message, seals the card in progress and continues on a fresh one. Internal
  events (background-delegation completions, heartbeats) share the same entry and
  are ignored — they are frequent and are not a user interruption. The sealed
  card is marked as superseded rather than completed, so it does not read as a
  finished answer, and the new card is anchored to the message that triggered it.
- Later callbacks still carry the interrupted turn's message id, so a
  continuation id is now resolved in `_get_active_session`: answers, reasoning
  and tool updates all land on the new card without each hook having to know
  about it. An aborted turn's completion no longer consumes the continuation —
  that card belongs to the next turn and is sealed by its own completion.
- Set `hermes_lark_streaming.busy_supersede_new_card: false` to keep the previous
  behaviour (everything stays on the card that was interrupted).

## v1.6.36 (2026-09-21, personal fork)

### Fixed — a CLI called through a shell variable still showed 终端命令

- The bots often pin a program to a variable on the same line and call it
  later — `GH=/opt/data/.local/bin/gh; … $GH api repos/…` or
  `export GH=…` followed by `$GH pr list`. The matcher only read literal
  program names, so every one of those rows fell back to 🖥️ 终端命令 even
  though `gh` alone has rendered as 🐙 GitHub since v1.6.33. `NAME=value`
  and `export NAME=value` assignments are now collected first and `$NAME` /
  `${NAME}` references resolved through them; the interpreter rule applies
  to the resolved name too, so `$PY zimage_gen.py` still reads as 🎨 生成图片.
- The detail line no longer stops at a leading assignment: when the program
  is only reached in a later shell segment, the row restarts from that
  segment, so the line reads `api repos/…` instead of `GH=gh; echo …`.
- Unresolved or unrelated variables are untouched — `$DC exec …` (docker),
  `SSH_OPTS="-F …"` and a bare `$NOT_SET` all stay 🖥️ 终端命令.

## v1.6.35 (2026-09-21, personal fork)

### Fixed — image scripts still showed 终端命令 on Feishu; OpenViking knowledge base reads labelled as memory

- On Feishu Hermes caps the tool preview at 40 characters
  (`display.tool_preview_length`, tier default), so the preview for
  `python3 /opt/data/.hermes/profiles/image/workspace/scripts/zimage_gen.py …`
  ends at `profiles/im...` and never contains the script name; the v1.6.34
  matcher had nothing to match. `tool.started` also carries Hermes's
  display-redacted argument dict as its fourth positional, which the plugin
  now keeps on the tool step and prefers over the preview: the row is
  identified from the full command, and its detail line is rebuilt from the
  full arguments (clipped to one line of 80 characters) so `gh api …` no
  longer stops at 40 characters either.
- `viking_read` / `viking_browse` on a `viking://resources/…` URI now render
  as 📖 OpenViking · 知识库 / 浏览知识库; `viking://user/…` keeps the memory
  labels. The URI is not a preview key, so this too comes from the argument
  dict.

## v1.6.34 (2026-09-21, personal fork)

### Added — image-generation scripts run through terminal render as 🎨 生成图片

- The image bot drives its generators as `python3 …/zimage_gen.py "prompt"`,
  `gpt_image_gen.py` and friends, which the card showed as 🖥️ 终端命令.
  Terminal matching now looks past an interpreter (`python3`, `bash`, `node`
  …) to the script it runs, and a new pattern table maps any program or
  script whose basename contains `image` to the native `image_generate`
  title and emoji. `image` appearing only in arguments (`pip install
  imageio`, `ls …/images/`) does not match. The detail line drops the
  interpreter and script and keeps the arguments.

## v1.6.33 (2026-09-21, personal fork)

### Added

- `gh` (GitHub CLI) joins `_TERMINAL_PROGRAM_SPECS` and renders as
  🐙 GitHub instead of 🖥️ 终端命令; the detail line keeps only the
  subcommand and arguments (`api repos/...`).

## v1.6.32 (2026-09-21, personal fork)

### Added — terminal programs can render as their own tool row

- A CLI the owner installs is reported by Hermes as a `terminal` call with
  the command line as the preview, so the card showed 🖥️ 终端命令 for it.
  `_TERMINAL_PROGRAM_SPECS` in `state/tooluse.py` maps a program name to its
  own title and emoji; a listed program renders as itself in the tool row,
  the spinner label and the panel-header fallback, and its name is dropped
  from the detail line. The program is matched at the head of each shell
  segment (after `sudo`/`env`/variable assignments, with any path stripped),
  so it does not fire when the name only appears as an argument. First
  entry: `smart-search` → 🔍 smart-search.

## v1.6.31 (2026-09-21, personal fork)

### Changed — the process panel lists tools only on interactive cards

- With the reasoning block pinned above it, the collapsible `执行过程` panel
  was rendering the same reasoning a second time. On the interactive card
  path the panel now shows tool steps only and its title drops the
  `N 轮` count; a turn with no tool calls renders no panel at all instead
  of an empty shell. The CardKit path has no pinned block and keeps
  reasoning inside the panel.

## v1.6.30 (2026-09-20, personal fork)

### Added — a pinned reasoning block with an expand/collapse button

- The interactive card now shows the model's reasoning outside the collapsed
  panel: while streaming, a `🫧 思考过程` button plus the latest two lines of
  thought; once the answer is sealed, only the button. Tapping it renders the
  full reasoning (capped at `REASONING_EXPANDED_LIMIT`, 5000 characters, to
  stay under the ~30KB message-card ceiling); tapping again collapses it.
- The button keeps working after the session is released: the controller
  keeps a bounded snapshot of the sealed card (`_REASONING_SNAPSHOT_CARDS`,
  60 cards) and re-renders it through the same whole-card PATCH the seal
  uses. When a snapshot has been evicted, the tap replies with a short note
  instead of doing nothing.
- Card-action callbacks carry `hls_action: reasoning_toggle`; the adapter
  wrapper routes those to the controller and suppresses the `/card` synthetic
  command. The `expanded` flag is parsed leniently because Feishu may return
  it as the string `"false"`.

### Changed — reasoning found inside the answer stream is no longer dropped

- `<think>` / `<thinking>` / `Reasoning:` segments in `stream_delta` are
  split out per session by `ReasoningStreamSplitter` and fed to the reasoning
  panel; tag pairs split across two chunks are handled by holding the
  open/close state and the partial tag tail until the next chunk.
- `reasoning.available` events from Hermes carry the first 500 characters of
  the answer body for models without native chain-of-thought; only real
  reasoning tag segments are shown as thinking now.

### Fixed

- `strip_reasoning_tags` never removed an unclosed `<think>` tail: the stray
  open tag was deleted first, so the "drop everything after an unclosed tag"
  step could never match, and the reasoning text leaked into the answer at
  completion reconciliation.
- Tapping the reasoning button while the seal PATCH was in flight could
  overwrite the sealed card with a non-final "Processing..." card. The toggle
  now only flips the flag once the session is `COMPLETING` or terminal.
- The auto-collapse at completion was wired into `enter_terminal`, which the
  normal completion path never calls; the reset now happens right before the
  seal card is built.
- `on_reasoning_toggle` iterated `_sessions` without the lock while worker
  threads mutate it; it now uses the locked snapshot helper.
- Two `tests/test_config.py` cases failed on Windows (cleared `USERPROFILE`
  broke `Path.home()`, and a forward-slash string assertion).
- `.pi/` planning scratch is now ignored like the other local agent dirs.

### Docs

- `SKILL.md` was three months stale: the Hook index now follows the injection
  numbering in `patching/hooks.py` (it had disagreed with the architecture
  diagram in the same file), the test list covers every file under `tests/`,
  the "3–4 elements" claim is corrected, and multiplex isolation, memory
  prefetch, the speed field and the reasoning block are summarised as design
  decisions 4.18–4.21.
- `AGENT_GUIDE.md` documents the reasoning block, splits the speed-field
  paragraph into a list, finishes a sentence that had been cut off, drops
  the hand-maintained "last updated" line, and strips deployment-specific
  paths and boot timestamps from the `.install-*` section (the CHANGELOG
  entry for v1.6.29 is trimmed the same way).
- `plugin.yaml` now declares `on_memory_prefetch_updated`, matching the code
  and the guide. `$HERMES_HOME` replaces the hard-coded `~/.hermes` in
  `SKILL.md` and `ISSUES_TEMPLATE.md`. `README.zh-CN.md` was a byte-for-byte
  copy of the Chinese-only `README.md` and is removed.

## v1.6.29 (2026-09-19, personal fork)

### Fixed — Chinese cards showing English tool rows, and five padlocks that all looked alike

- Translates 53 Hermes tools that were falling back to the English
  `_humanize_tool_name` output on a `zh_cn` card. The tool table in
  `state/tooluse.py` had been written against older Hermes builds, so its keys
  (`todo`, `cronjob`) no longer matched the live registrations
  (`todo_list`, `cronjob_manage`, `process_manage`). Exact specs are added for
  the whole reachable set: the gateway tools (`process_manage`, `todo_list`,
  `cronjob_manage`, `browser_vault_*`, `manage_connections`, `computer_use`),
  the kanban board (14), Spotify (7), Discord (2), Yuanbao (5), the desktop GUI
  toolset (8), xAI video (2), Hermes-internal schemas (5) and the `ha_*` /
  tooling helpers (7). Family labels read `家族 · 动作`, matching the existing
  `Hindsight · 记忆写入` rows.
- Fixes five `browser_vault_*` tools collapsing into a single "Browser" row.
  The legacy prefix alias `browser` in `_TOOL_DESCRIPTORS` matched them first;
  an exact spec now wins, and each half of the flow gets its own label
  (list / unlock / fill / save login / one-time code).
- Replaces the `standard_icon` token on a tool panel row with a coloured emoji.
  Feishu's `standard_icon` set is monochrome line art, so every token rendered
  as a grey block — that is why the five vault rows were indistinguishable. The
  emoji sits *outside* the bold run (`⚙️ **进程管理**`), because Feishu drops a
  bold span that mixes an emoji into it. `standard_icon` remains only where it
  is not a tool row (panel collapse arrow, context clock).
- Names `process_manage` 「进程管理」, not 「流程管理」: its Hermes schema
  (`tools/process_registry.py`) manages `terminal(background=true)` OS
  processes — poll / wait / kill / log / write / submit / close / handoff — so
  "workflow" would misdescribe it.
- MCP tools (`mcp__server__tool`) intentionally keep their English
  lowercased rendering; not translated.

### Tests

- Adds `TestHermesCoreToolNamesHaveChineseLabels` (every newly covered name must
  resolve to a non-English label and a non-default emoji),
  `TestBrowserVaultToolsAreDistinct`, `TestNewToolEmojiAreUniqueWithinFamily`,
  `TestNewToolLabelsAndEmoji`, `TestProcessManageIsProcessesNotFlows` and
  `TestToolStepTitleRendersEmoji` (emoji leads the text, sits outside the bold
  run, and no `standard_icon` slot survives).

### Fixed — an interrupted `hermes plugins install` could leave a second copy that outranked the real one

- `hermes plugins install` clones into a `.install-*` temp directory under
  `plugins/` and relies on `__exit__` to remove it; a SIGTERM (for example an
  automation script's `timeout`) skips that cleanup. The installer's security
  scan flags a HIGH `exfiltration` finding in this repo's own `AGENT_GUIDE.md`
  and then blocks on `Install anyway? [y/N]`, so a script without a TTY and
  without `--force` hangs until it is killed.
- Plugin discovery walks `sorted(path.iterdir())` and `.` sorts before any
  letter, so the leftover loads as a *second* plugin ahead of the real
  directory. The process-wide dedup markers make whichever copy installs first
  win, silently; both copies still print `GatewayRunner=✓`.
- Fix on the caller side: `hermes plugins install --force --enable "$URL"
  </dev/null` with a longer timeout. Detection and quarantine steps are in
  `AGENT_GUIDE.md` under the multiplex section, plus a troubleshooting row.

## v1.6.28 (2026-09-19, personal fork)

### Fixed — the speed field losing the live turn's usage to a background fork

- Keeps detached agent forks from taking over the live turn's usage ownership.
  Hermes runs its background memory/skill review (and `/btw` side questions) on a
  throwaway fork that deliberately shares the parent's session id and inherits
  the parent's ContextVars, so the operator's still-open turn also looks
  "current" to it. Wrapping that fork's callbacks overwrote the completion
  hook's agent reference with an agent that had not answered anything yet, so a
  turn whose own timing window was perfectly measurable was reported as
  `speed hidden … reason=no_visible_output visible=0` and lost its `speed`
  field. The review fork now keeps its own callbacks: `_persist_disabled` is
  Hermes' own marker for exactly these detach-from-persistence forks.
- Also stops the review fork's own reasoning/answer text from being routed into
  the operator's card while it is still streaming, which the same overwrite
  allowed.

### Tests

- Adds a regression test that starts a review-style fork mid-answer and asserts
  the live turn keeps both its usage ownership and its rendered `speed` figure.
  It fails against the previous build with the production symptom.

## v1.6.27 (2026-09-19, personal fork)

### Tests

- Extends the two-copy isolation suite to every remaining patch target
  (`conversation_loop`, `cron._deliver_result`, the `create_adapter` hook and
  the direct `AIAgent` patch).
- Covers both sides of the profile secret-scope reset: a failing host reset must
  not escape into `enabled`, and the normal path must restore the prior scope.

## v1.6.26 (2026-09-19, personal fork)

### Fixed — follow-up hardening after the multiplex fix

- `/aowen config reload` reaches the per-profile controllers again. A controller
  holds a `Config(profile_home)` instance, and those deliberately bypass the
  shared singleton, so a reload that only cleared the singleton left every
  controller reading the values it parsed at first access — `enabled: false` or
  `gateway_cards: false` needed a gateway restart to take effect. `Config.reload()`
  now bumps a class-level generation that every instance observes on its next
  read.
- Binds the gateway-card config lookup to the current profile. The unbound
  singleton cached whichever home resolved first, so `gateway_cards: false` in
  one profile silently downgraded every other profile's cards to plain text.
- Treats a class marker as proof only for the class that carries it. The check
  used `getattr`, which also sees an inherited marker, so a subclass of a patched
  `FeishuAdapter` (host variant, test double) was reported as already patched and
  never wrapped — cards degraded to plain text while the log still printed
  success.
- Ties the cached "enabled" verdict to the config generation, so a reload can
  still turn cards off for a profile that had them on.
- Creates the cross-copy lock atomically. Two plugin copies importing
  concurrently hold separate module locks, so the previous check-then-set could
  build two locks and defeat the mutual exclusion it exists to provide.
- Drops the duplicated, half-written test blocks appended during the multiplex
  work; the surviving copies are the ones that assert behaviour, plus new
  coverage for the reload contract, the profile-bound card config, and the
  inherited-marker case above.
- No longer lets a host secret-scope API change take the hot path down. The
  profile scope's reset is the only cleanup step in that block, so a signature
  change there would have propagated out of `enabled` and failed every hook
  that reads it; the reset now logs a warning and leaves the scope for the next
  caller's own check.

### Tests

- Extends the two-copy isolation suite to every remaining patch target
  (`conversation_loop`, `cron._deliver_result`, the `create_adapter` hook and
  the direct `AIAgent` patch), so the "second copy adopts, never re-wraps" rule
  is covered wherever it applies rather than only on the two targets that
  visibly stacked in production.
- Covers both sides of the scope reset: a failing host reset must not escape,
  and the normal path must still restore the previous scope.

## v1.6.25 (2026-09-19, personal fork)

### Fixed — correct cards on a multiplexed (multi-profile) gateway

- Isolates every streaming controller by Hermes profile. The gateway's
  `gateway.multiplex_profiles` mode (now the official default) serves several
  profiles from one process, and loads a directory plugin once **per served
  profile**. Each copy now resolves its own home, config and credentials, so a
  reply for one profile can no longer be sent with another profile's bot — that
  mismatch was rejected by Feishu with `230002 Bot/User can NOT be out of the
  chat` and silently downgraded the card to plain text.
- Reads credentials through the host's profile secret scope instead of
  `os.environ`. Under multiplexing the process environment holds only the launch
  profile's values, and the scope is fail-closed, so a profile can never borrow
  another's app id or secret. Older Hermes builds without that API still read
  the environment.
- Deduplicates the runtime patches across those per-profile copies. The
  "already patched" markers now live on the shared host objects — the
  `GatewayRunner` / `FeishuAdapter` classes and the wrapped callables themselves
  — instead of in per-copy module globals. Previously each copy wrapped the same
  class again, so one inbound message was processed once per copy: it produced
  repeated session creation and repeated card creation, all racing on the same
  chat.
- Shares process-wide plugin state (the per-home controller registry) through a
  host module, so two copies cannot each build a controller for the same profile
  and create two cards for one message.
- Parses the gateway's nested platform credentials
  (`gateway.platforms.<feishu|lark>.extra`) in addition to the flat `feishu:` /
  `lark:` shape, and honours `domain: lark` for the Larksuite base URL.

## v1.6.24 (2026-09-18, personal fork)

### Fixed — speed field disappearing on burst answers

- Falls back to the model call's own span (first upstream activity → last
  visible chunk) when a provider flushes a short answer in one burst. That
  collapsed the visible-chunk span below the 0.3 s measurement floor and hid
  the `speed` footer field on exactly those turns, so the field appeared on
  some replies and vanished on others.
- Keeps the tighter visible-chunk span whenever it is measurable, so answers
  that really stream token by token are reported unchanged. The fallback span
  includes that call's own reasoning/prefill time, so it reports the call's
  upstream throughput and reads low when long reasoning precedes a burst.
- Resets the whole measurement window at every model-call boundary — a tool
  start, and the context compaction that runs between two calls. Neither the
  visible-chunk span nor the fallback span can then include the tool or the
  compaction, and the next call cannot reuse the earlier call's anchor; a
  compaction used to leave the visible-chunk span open across it and report a
  badly deflated figure.
- Keeps the same window in step with interim-assistant answers (verify-on-stop,
  length continuations): they previously reached the card body without any
  timing, so a call whose start was known still lost the speed field. An answer
  delivered by a single interim callback with nothing streamed has no measurable
  window and stays hidden, as before.
- Logs one `HLS: speed hidden …` line with `reason`, `delta_span`, and
  `call_span` when the field cannot be shown, making "sometimes shown,
  sometimes not" diagnosable from the agent log.

## v1.6.23 (2026-09-15, personal fork)

### Fixed — output speed for separately counted reasoning tokens

- Preserves the provider's original usage totals before Hermes normalizes them.
  Gemini-compatible endpoints that count completion and reasoning separately no
  longer lose their speed field or have visible output tokens undercounted.
- Keeps standard OpenAI reasoning subtraction and the minimum streaming window.
  Missing usage or a failed final request cannot reuse an earlier call's counts.
- Refreshes usage ownership for cached agents without wrapping callbacks twice.

## v1.6.22 (2026-09-14, personal fork)

### Added — OpenViking automatic recall status

- Shows `📖 OpenViking · 自动检索记忆` while Hermes prepares OpenViking memory
  before a model turn, including its session-aware `/api/v1/search/search` request.
- Restores the waiting status when retrieval returns, fails, or times out;
  later model/tool activity takes precedence. Automatic recall does not add a
  model tool step.

### Changed — distinguish memory providers in tool status

- Adds Hermes, Hindsight, and OpenViking names to memory-tool labels in both
  languages, including session search, deletion, and resource import.
- Uses distinct status-row emoji for built-in memory (🧠), all Hindsight
  operations (👁️), and all OpenViking operations (📖).

## v1.6.21 (2026-09-14, personal fork)

### Added — OpenViking tool labels and icons

- Maps Hermes' six `viking_*` tools to localized names and operation icons in
  the tool panel, with memory, deletion, and resource-import emoji in the status row.
- Documents each operation, including OpenViking's memory extraction behavior.

## v1.6.20 (2026-09-06, personal fork)

### Reverted — incoming image analysis status

- Withdraws the image-preprocessing status changes introduced in v1.6.19.
- Restores the runtime code and existing tests from v1.6.18, including its
  earlier streaming recovery, race handling, and context-compression fixes.

## v1.6.19 (2026-09-06, personal fork)

### Fixed — show incoming image analysis before the main model runs

- Shows `正在识别图片...` / `Analyzing images...` while Hermes preprocesses
  incoming images with its vision model, including images sent without text.
- Restores the waiting status when analysis returns, fails, or is cancelled;
  later model activity keeps its current status.
- Supports both CardKit and device-sized interactive cards, including analysis
  that starts before the placeholder finishes being created.

## v1.6.18 (2026-08-23, personal fork)

### Fixed — preserve streaming updates across races and recovery boundaries

- Makes CardKit answer snapshots and dirty-flag consumption atomic, so tokens
  arriving while an update is in flight remain queued for the next flush.
- Restores pending answer content after cancellation, API failures, and
  unexpected transport errors instead of leaving the card stale.
- Seals a completing session against late answer callbacks and prevents a late
  callback from opening an unnecessary continuation card.
- Binds continuation flush controllers to their target event loop and adds
  regression coverage for worker-thread scheduling, final-seal races, and
  failed stream retries.

## v1.6.17 (2026-08-23, personal fork)

### Fixed — context compression is shown explicitly

- Changes the initial card status from `等待上游模型响应` to `上下文压缩中...`
  while Hermes compacts a large conversation before the next model request.
- Restores the previous waiting/model/tool state when compression completes,
  fails, is cancelled, or times out, while ensuring a first model stream event
  wins the race and remains `模型思考中...`.
- Preserves Hermes' original activity callback and covers worker-thread
  updates, card-creation races, CardKit fallback rendering, and all known
  compression terminal events.

## v1.6.16 (2026-08-23, personal fork)

### Fixed — thinking starts at the upstream stream boundary

- Stops treating Hermes' `on_first_delta` callback as a wire-level signal: in
  Hermes 0.20.x it fires only after a chunk contains renderable text,
  reasoning, or a complete tool name, which can be almost the end of a model
  call.
- Moves the card from `等待上游模型响应` to `模型思考中...` when the upstream
  produces its first raw stream chunk, with the existing visible delta
  callbacks retained as provider-compatible fallbacks. Opening HTTP headers
  alone does not change the state.
- Preserves Hermes' activity callback and adds idempotence and regression
  coverage for raw-chunk and waiting-state events.

## v1.6.15 (2026-08-23, personal fork)

### Fixed — first upstream activity now reaches the card immediately

- Schedules CardKit updates thread-safely when Hermes delivers stream events
  from its worker pool, so the card changes from `等待上游模型响应` to
  `模型思考中...` as soon as the first model activity arrives.
- Recognizes Hermes' first-delta boundary, tool-call generation, and
  `reasoning.available` events even when they contain no visible answer text.
- Resolves cached-agent callbacks against the current session before stale
  thread-local fallback context, preventing a new turn from updating the
  previous card.
- Adds regression coverage for the worker-thread wake-up and interactive-card
  status transition.

## v1.6.14 (2026-08-23, personal fork)

### Fixed — recovery turns keep the unified streaming card

- Assigns an internal message id when Hermes reconstructs a gateway recovery
  event without a platform message id, so the turn stays on the streaming-card
  path instead of producing standalone gateway cards.
- Sends recovery cards directly to the chat when there is no valid reply
  anchor, while preserving CardKit updates for the rest of the turn.
- Registers the active turn context by Hermes session id so worker-thread
  callbacks still reach the answer, reasoning, and tool-card handlers when
  `ContextVar` propagation is unavailable.

## v1.6.13 (2026-08-23, personal fork)

### Fixed — first upstream activity now shows model thinking

- Treats reasoning markers such as `<think>` and `Reasoning:` as upstream
  activity even when the first chunk has no visible answer text.
- Treats whitespace-only control chunks the same way without starting the
  visible-answer speed timer.
- Ensures the spinner transitions from `等待上游模型响应` to `模型思考中...`
  during the first model generation phase, including after a tool call.

## v1.6.12 (2026-08-22, personal fork)

### Removed — upstream Gitee release tooling

- Deleted `scripts/create_release.py` and `.workflow/release-pipeline.yml`.

Both belong to upstream's Gitee Go pipeline and cannot fire in this fork: the
workflow triggers on pushes to `github_sync`, a branch that does not exist here
(this repo is `main`), and the script posts to the Gitee v5 API using
Gitee-issued `OWNER`/`TOKEN` credentials that were never configured. Releases
in this repository have always been created by hand — v1.6.11 included — so
neither file has ever run.

Recorded because v1.6.1 restored this same pair after an earlier cleanup
removed it: the tooling looks like it belongs to the release process, and the
only way to tell it doesn't is to notice which forge it targets. It is not
dead code to be revived — it is live code for a different repository.

## v1.6.11 (2026-08-22, personal fork)

### Changed — spinner row reads as a status line, not a sentence

- Each tool now shows an emoji before its name, resolved from the icon token
  the tool already declares in `_TOOL_SPECS`. One entry per token covers a
  whole family, so both the exact specs and the legacy alias table are handled
  without a per-tool mapping; a by-name table sits above it for the tokens that
  span unrelated tools (`time_outlined` is both memory and cron,
  `report_outlined` is every media tool). MCP and unknown tools fall back to a
  default mark, so the row never loses its shape.
- Dropped the `正在调用` / `Calling ...` prefix from the row. The spinner
  already reads as in-progress and every tool title is itself a verb phrase, so
  the prefix was a third repetition — and produced doubled verbs on titles like
  `读取文件`. The panel-title fallback keeps its prefix: there the label is
  appended to `agent loop · …` and needs the verb to parse.
- The thinking state carries its own emoji for the same reason, so the text
  doesn't shift sideways when a tool takes over the row and hands it back.
- Added leading padding (EN SPACE, not ASCII — a leading ASCII run is the sort
  of thing a renderer feels free to collapse) so the text isn't crowded against
  the spinner.

Note: these are Unicode emoji, which Feishu renders in colour but not animated.
Animated stickers need `lark_md`, and the row must stay `plain_text` — Feishu
rejects a changed `tag` on a partial update, which would drop the status line
into its degraded path.

## v1.6.10 (2026-08-22, personal fork)

### Fixed — 模型思考中 is now actually visible

v1.6.9 pushed the status onto `context_loading_hint`, but that element is
deleted in the same flush that renders the first visible content. The update
and the deletion were one or two API round-trips apart, so the line was gone
before it could be read: the card still appeared to jump from
`等待上游模型响应` straight to the answer, and the status push was a wasted
request. The scheduling was self-defeating too — `on_answer` flipped to
`thinking` and fired a status-only flush, but that flush is fire-and-forget, so
by the time it ran `answer_dirty` was already set and it took the full render
path.

- The status now lives on the spinner row (`loading_icon`), which survives
  until the card is sealed. It shows `模型思考中...` / `Model is thinking...`
  from the first upstream token, a running tool's name while a tool holds the
  turn, and returns to thinking when the tool finishes.
- A card created mid-stream opens directly on `模型思考中...` with no waiting
  hint, instead of flashing a stale `等待上游模型响应`.
- The waiting hint is dropped on the first upstream token even when that token
  renders nothing visible (reasoning with the panel hidden), so the card can no
  longer show `等待上游模型响应` above a spinner that says thinking.
- Removed the now-redundant status-only flush from the answer path; the hint
  rewrite is kept only as a fallback for cards where Feishu has rejected
  spinner-row updates.
- Content elements now anchor their `insert_before` to the hint when present
  and to the spinner otherwise — the hint is absent on mid-stream cards, and
  previously a discarded hint would have broken the insert.

## v1.6.9 (2026-08-22, personal fork)

### Fixed — first upstream byte always shows model thinking

- The placeholder switches from `等待上游模型响应` / `Waiting for upstream
  model...` to `模型思考中...` / `Model is thinking...` on the first upstream
  token of any kind. Previously only reasoning/thinking callbacks triggered
  the switch; a turn whose first delta was answer text jumped straight past
  it, leaving the stale waiting hint (or a blank card) until the answer
  element rendered.
- Tool-only openings (a model call that starts with a tool call and emits no
  text) are also treated as upstream activity for the creation-time snapshot.

## v1.6.8 (2026-08-21, personal fork)

### Fixed — distinguish upstream waiting from model thinking

- Detects native reasoning and interim thinking callbacks even when the
  configured reasoning panel is hidden.
- Changes the initial placeholder from `等待上游模型响应` / `Waiting for
  upstream model...` to `模型思考中...` / `Model is thinking...` as soon as
  upstream reasoning begins.
- Keeps tool activity and visible answer streaming as separate response phases,
  so the placeholder and spinner do not report stale status between phases.

## v1.6.7 (2026-08-21, personal fork)

### Fixed — align output-speed numerator and timing window

- Resets the speed measurement window when a tool starts, so pre-tool text and
  tool execution time do not dilute the final model call's output rate.
- Measures from the first to the last visible answer delta instead of ending at
  completion bookkeeping.
- Subtracts reasoning tokens from the final API call's output token count.
- Hides `speed` when final-call usage or a meaningful streamed-answer window is
  unavailable. It no longer mixes cumulative session tokens or whole-message
  duration with a final-call window.

The `v1.6.6` tag remains available as the rollback point for the first
final-call token implementation.

## v1.6.6 (2026-08-20, personal fork)

### Fixed — output speed for multi-call turns

- Uses the final API call's output tokens for the `speed` footer field instead
  of Hermes's cumulative session total, preventing inflated values such as
  `330 t/s`, `475 t/s`, and `1976 t/s` on turns with tool loops.
- Keeps the cumulative token total available in the existing `tokens` footer
  field.

The `v1.6.5` tag remains available as the rollback point for the original
output-speed implementation.

## v1.6.5 (2026-08-20, personal fork)

### Added — output speed footer field

- Adds a `speed` footer field showing output throughput such as `50 t/s`,
  enabled by default. Remove it from `footer.fields` to hide it.
- Measures the rate over the window from the first answer token to completion,
  so time-to-first-token and tool execution do not dilute the figure. For agent
  turns with tool loops, the numerator is taken from the final API call rather
  than Hermes's cumulative session output token total. Falls back to the whole-
  message duration when the answer arrives in one piece rather than streaming.
- Suppresses the field when output tokens are absent or the measurement window
  is too short to be meaningful.

The `v1.6.4` tag remains the rollback point for the previous footer layout.

## v1.6.4 (2026-08-19, personal fork)

### Fixed — plugin scan compatibility

- Moved the Feishu integration-test notification code from workflow YAML into a
  Python script so environment-variable handling receives the scanner's normal
  source-code treatment.
- Removed an unused notification script that read an unrelated secret at import
  time.
- Removed secret-length and broad environment dumps from the release workflow.
- Reduced integration-test checkout permissions to read-only and disabled
  persisted checkout credentials before installing upstream dependencies.
- Clarified the initial card state as `等待上游模型响应` / `Waiting for upstream
  model...`.

The existing `v1.6.2` and `v1.6.3` tags remain rollback points.

## v1.6.3 (2026-08-18, personal fork)

### Added — tool progress labels and status markers

- Shows the currently called tool beside the streaming indicator, with localized
  Chinese names for Hermes tools and Hindsight memory operations.
- Keeps the last tool label visible until the next tool starts, so fast tools do
  not make the status flicker away immediately.
- Adds green, stop-sign, and red markers to completed, `/stop`-interrupted, and
  failed footer statuses.
- Localizes the unified panel title to `执行过程` while retaining the English
  `agent loop` title.
- Falls back to the unified panel header when the CardKit transport does not
  accept a partial update to the streaming indicator.

### Fixed — tool label flush timing

Tool-label updates now run before the streaming flush phases. This prevents
phase-level early returns from skipping the update entirely.

### Tests

- Added coverage for real Hermes tool names, Hindsight naming, localized labels,
  sticky tool status, CardKit fallback behavior, and footer markers.
- Focused card tests and end-to-end tests pass.


### Fixed — gateway startup deadlock

Resolving Hermes internals could hang the gateway permanently before it wrote
a single log line or connected any platform.

`HermesCompat._resolve_modules()` used blocking imports (`from gateway.run
import GatewayRunner` and five similar sites). Hermes calls plugin `register()`
from a background discovery thread while holding its plugin-discovery lock, and
the main thread asks for that same lock from inside `import gateway.run`,
because tool-module import triggers plugin discovery as a side effect. The two
threads then wait on each other: the discovery thread wants a module import lock
the main thread owns, and the main thread wants the discovery lock the discovery
thread owns. Neither wait has a timeout, so the process never recovers.

The fix adds `_try_import()`, which reads `sys.modules` first — never blocking,
and tolerating partially initialized modules — and only falls back to a real
import when no host module import is in flight on another thread. The main
thread is exempt because a module import lock is re-entrant for its owner. All
six resolution sites and the `platform_registry` lookup now use it.

Because any target can now start out unresolved, the deferred patch thread
retries every unfinished patch (gateway runner, conversation loop, agent, cron,
platform adapter, adapter-creation hook) instead of only the gateway runner. Its
backoff starts at 0.1s and grows to 2s, so patches land before the first message
is dispatched; the 60-second deadline is unchanged. Per-target completion flags
prevent a retry from wrapping an already-wrapped callable.

Also fixed: resolution no longer replaces `sys.modules["agent.conversation_loop"]`
while the host is still executing that module, which corrupted the host's own
import.

Note on the host side: plugin discovery executes arbitrary third-party imports
while holding a lock, with no timeout. This release removes our side of the
cycle, but the same pattern is reachable by any plugin whose import blocks.

### Documentation

- Corrected the documented fork source to
  `Aowen-Nowor/hermes-lark-streaming` and restored full installation,
  configuration, troubleshooting, and maintenance documentation.
- Documented the local `hermes_lark_streaming.text_sizes` feature for
  independent PC/mobile sizing of body, reasoning, tool, notice, and footer
  text.
- Added a maintenance context with the upstream baseline, sync workflow,
  lifecycle invariants, regression commands, and private-information rules.

## v1.6.1 (2026-08-07, personal fork)

- Simplified the README into a fork-of-upstream, personal-use statement that
  records the local `text_sizes` feature.
- Restored upstream release tooling (`scripts/`, `.workflow/release-pipeline.yml`)
  deleted from an earlier cleanup.
- Bumped version to 1.6.1.

## v1.6.0 (2026-07-21)

- Fixed Clarify cards after Hermes platform adapters are loaded lazily.
- Added adapter-creation hook coverage and Clarify dispatch regression tests.
- Kept compatibility checks for supported Hermes releases.

## v1.5.0 (2026-07-08)

- Simplified the CardKit streaming lifecycle and removed unused fallback paths.
- Consolidated CardKit error handling.
- Removed obsolete header transition and repatching code.

## v1.4.x (2026-06-30 to 2026-07-07)

- Fixed Clarify card action handling and suppressed invalid `/card` fallback
  commands.
- Fixed stale bound-method behavior in the Feishu SDK integration.
- Fixed repeated element-not-found retries during streaming updates.
- Improved compatibility with deferred-loaded Feishu platform adapters.

## v1.3.x (2026-06-23 to 2026-06-25)

- Improved concurrency, session cleanup, retry behavior, and streaming-card
  finalization.
- Fixed markdown placeholder leakage and several CardKit edge cases.
- Expanded unit, integration, and end-to-end coverage.

## v1.2.x (2026-06-22 to 2026-06-23)

- Added configurable card presentation and operational diagnostics.
- Improved configuration reload behavior, rate-limit handling, and error cards.
- Added broader compatibility and regression testing.

## v1.1.x and earlier

- Introduced the CardKit v2 streaming lifecycle, unified reasoning/tool panel,
  plugin commands, monitoring, and installation diagnostics.
- Added Feishu/Lark compatibility, message fallback handling, and packaging
  fixes.
