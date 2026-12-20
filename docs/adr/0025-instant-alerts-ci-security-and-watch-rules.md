# ADR 0025: Instant alerts, CI status, security alerts and watch rules

- Status: Accepted
- Date: 2026-12-20

## Context

A group learns about its repositories once a day, from the digest. Some events cannot
wait for it: a new release, a force-push that rewrote the branch, a tag deleted or
moved, the default branch's CI turning red, a new security alert, a pull request that
touches code a team owns. The hourly sync already notices releases, tags and
force-pushes; CI, security alerts and pull requests were not read at all. Too many
notifications would drown the group, so every one of them must be wanted.

## Decision

- **Monitors after each sync.** After the hourly sync (`run_sync`), `monitor.alerts`
  runs per subscription:
  - releases, tag changes and force-pushes are read from the rows the sync stored since
    the previous run (releases and tag snapshots by time, force-push events by row id);
  - the default branch's CI is read every time (status replies, the digest and the chat
    agent show it): GitHub's rollup of checks and statuses (one GraphQL query) for the
    ten newest commits; the newest concluded rollup is the state, a pending or
    unreadable one keeps the last concluded state;
  - security alerts (Dependabot, code scanning, secret scanning, published advisories;
    four REST reads) and pull requests (one GraphQL query: the 50 updated last, with
    labels, author and files) are read only while those alerts are on. A source the
    token may not read is shown as unavailable, never as a failure.
  A monitor that fails is logged and never fails the sync.
- **Every kind is off until an admin turns it on**, per subscription
  (`subscriptions.alerts`, only the kinds that are on are stored):
  `release` (`stable`, `all`), `tag` (`changes`: deleted or moved, `all`), `force_push`,
  `ci` (`failures`: turned red, `changes`: also back to green), `security` (lowest
  severity: `critical`, `high`, `medium`, `all`), `watch`. The api's `PATCH` changes
  only the kinds it names.
- **Little noise by construction.** CI alerts only on a change between passing and
  failing, so a branch that stays red alerts once. Security alerts and watched pull
  requests start from a baseline: the first check after the kind is turned on reports
  nothing, and turning it off forgets the baseline. A security source that becomes
  readable (Dependabot turned on for the repository, a token given the permission)
  starts from a baseline as well, since all its existing alerts appear at once. All lines of one sync go out as one
  message (at most twelve lines, then a count), to the subscription's chat and topic.
- **Each event once.** An event becomes an `alerts` row only if its kind is on, keyed
  (`release:<id>`, `ci:<state>:<sha>`, `security:<source>:<number>`,
  `watch:<pr>:<opened|merged>`, …) so it is never recorded twice. Rows are sent after
  the sync and marked sent with their `message_id`; rows Telegram keeps refusing wait
  for the next sync and expire after a day. A crash between Telegram's answer and the
  mark could repeat one message, an accepted trade-off for a notice.
- **Watch rules** (`subscriptions.watch`, at most 20): `path` (glob, `**` across
  directories, a plain path covers what is under it), `label`, `author`, `keyword`
  (title or description). An opened pull request, or one merged into the default
  branch, matching any rule is an alert naming the rules it matched.
- **Settings from Telegram with buttons.** `/alerts` shows a subscription's settings
  with one inline button per kind; every member sees them, a press by a Telegram admin
  of the group moves that kind to its next option through the api and redraws the
  message (a press by anyone else gets a short refusal). Text forms exist too
  (`/alerts <repo> ci changes`, `/alerts <repo> off`). `/watch` lists rules; admins add
  (`/watch add path:src/auth/** label:security`, which also turns watch alerts on) and
  remove them. The admin group has both for every subscription. The chat service now
  asks Telegram for `callback_query` updates; a button's data names the subscription,
  which must be in the scope of the chat it was pressed in (ADR 0016).
- **CI in the digest and the chat.** A digest whose default branch is red at render
  time says so in one line with the failing checks. `/status` and the agent's
  repository card show CI, open security alerts and the alerts that are on; the
  agent's `github_checks` tool reads a commit's check runs with the failed ones'
  summaries and annotations.

## Consequences

- Groups choose exactly what interrupts them; an instance where nobody turns anything
  on behaves as before, plus one GraphQL query per subscription and hour for CI.
- Alerts depend on the hourly sync (`SYNC_INTERVAL_MINUTES`): "instant" means within
  that interval. Releases seen first by a digest's own collection are told by the next
  sync.
- Security alerts need the matching token permissions (Dependabot alerts, code scanning
  alerts, secret scanning alerts; usually only for repositories the token's owner
  administers); without them the source is listed as unreadable in `/status`.
- The digest is unchanged apart from the CI line; it stays the complete record.
