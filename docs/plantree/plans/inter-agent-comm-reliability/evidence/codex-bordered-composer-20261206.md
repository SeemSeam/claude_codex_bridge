# Codex 0.174.0 composer compatibility

Date: 2026-12-06

Local source verification for the [communication roadmap](../roadmap.md)
and its [draft protection contract](../topics/input-draft-delivery-guard.md).

## Reproduction and fix

With no terminal background color, Codex 0.174.0 draws rules above and
below the input. CCB 8.7.25 expects a blank separator and holds delivery with
`composer_layout_unknown`. A narrow pane can also wrap a status field after
the first turn. This blocked the next queued request during the first
managed test of the border fix.

The parser now recognizes matching rules immediately around a single
placeholder at the initial cursor. It accepts the observed status
continuation across indented rows when the status line contains a field
separator and the native shortcut row follows it. This covers a path split
mid-field and a title split across multiple rows in a narrow pane.
The bordered path requires empty-input evidence before it can
release a job. Manual drafts, attachments, menus, editor modes, and busy
panes remain blocked in the regression tests. [Upstream rendering change](https://github.com/openai/codex/pull/63741)

Queue detail and ProjectView expose the cached reason for the current
delivery wait. The sidebar displays separate labels for input recognition,
draft wait, and provider confirmation. The observer reads existing job and
guard state without capturing or modifying the composer.

## Verification

- 563 Python tests passed across Codex, draft protection, FIFO, reply delivery,
  and ProjectView. The native tmux capture is under `test/fixtures/composer/`.
- 89 Rust sidebar tests passed, including the three delivery-wait labels.
- A disposable Linux project started two real Codex 0.174.0 processes under
  candidate ccbd. The model endpoint was a loopback Responses fixture.
  Two asks queued behind an unsent draft. Both queue detail and ProjectView
  identified the same waiting job, and the fixture received no requests
  while the draft was present. Manual removal released both asks in FIFO
  order. The caller consumed the first reply, it appeared in the caller's
  Codex pane, and both queues drained. The test project was unmounted.
- Standalone probes used real Codex 0.173.0 and 0.174.0 with the same fixture.
  CCB read each accepted message, final reply, and turn boundary.

## Local installation and narrow-pane verification

The five changed Python modules and the rebuilt Rust sidebar were installed
into the existing CCB 8.7.25 directory at `~/.local/share/ccb3/app`. The
installed files matched their source or build SHA-256 hashes. The original
files are backed up in
`~/.local/state/ccb/local-install-backups/codex-01740-frol7mik/`.

The final Linux test used the installed `~/.local/bin/ccb`, two real Codex
0.174.0 panes with the sidebar enabled, and the loopback Responses fixture.
The first installed run reproduced path wrapping. A subsequent run also
reproduced a title wrapping after the first turn. The final installed
candidate passed all of these checks:

- An unsent draft held two asks. Queue detail and ProjectView agreed on the
  waiting job, and the fixture saw no request while the draft was present.
- Clearing the draft released both asks in order. The first reply reached
  the caller's pane and its reply event was consumed.
- A slash menu held a queued ask. Cancelling it and closing the menu left
  the request unsent.
- Restarting the idle worker restored prior conversation history and the
  worker completed the next ask. A full stop and remount of the disposable
  project retained completed job records and delivered a new ask.
- The expanded Python regression suite passed 707 tests. The Rust sidebar
  suite passed 89 tests and the formatting and whitespace checks passed.

## App Server follow-up

A separate 0.174.0 App Server probe accepted an in-turn `turn/steer` and
rejected both an incorrect turn ID and a request after turn completion.
Ordinary `ask` still uses the pane transport. A transport migration needs
validation of native turn ownership, reconnect and retry behavior, and
coordination with drafts and manual TUI input.
