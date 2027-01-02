# Mounted Agent Hibernation and On-Demand Wake

Date: 2026-10-21
Updated: 2026-12-29

For the current restart migration and native-pane design, see
[native-pane hibernation](native-pane-hibernation.zh.md).

## 8.8.1 candidate

On Linux tmux, project Auto hibernates verified native OMP, Pi and
OpenCode sessions in their original panes. The terminal relay freezes input
while the daemon confirms inactivity and seals the restorable history.
OMP additionally exits through the Collab admission lock. An attached
tmux client can stay open. A draft, pending Collab input or background
work defers sleep. OMP's separate upstream service can outlive the TUI.

A queued request, panel Wake or the tmux prefix followed by uppercase
`W` restores the same session. The daemon verifies history and editor
readiness before allowing dispatch. Text typed while parked returns as an
unsent draft. The real CLI fixtures exercise project restart, tmux rebuild,
FIFO, process exit and private source state. The
[implementation status](../implementation-status.md) records provider-specific
results. Codex and Claude have native recovery probes and still need
production sleep gates. The full 21-provider acceptance remains open.

### Foreground project opening

Opening a project in a terminal requests wake for every eligible Agent in
the project, not just the selected window, once tmux lists the attaching
client; a start that merely stays alive, a Herdr attach and a headless
start request nothing. This is a one-time wake request, not a change to
the project’s idle sleep policy: the Agents sleep again on the same idle
window. Explicit on-demand Agents still wait for demand, and ordinary
`always` panes, stopped or disabled Agents and Agents already awake or
already opening are left alone. Each wake is the panel’s own wake, queued
on the Agent’s key under the shared wake budgets; a busy budget is waited
for with backoff instead of leaving the Agent asleep, and no instance is
opened twice. Only history a launch already holds is restored: an Agent
that never held a session stays cold for its first task or a person’s wake
(`never_opened`), and a native pane never spends the operator’s one-time
recovery grant (`recovery_grant_pending`). A native question or an
unproven session remains blocked from dispatch until the existing wake
checks succeed. Re-running `ccb` on a project whose pane is already
waking or going to sleep reports that Agent as `wake_in_progress` or
`sleep_in_progress` and leaves its pane, record and binding untouched.

### Named restart of a sleeping pane

An explicit `ccb restart <agent>` on a verified sleeping native pane queues
the ordinary wake of the original session in place. Queue acceptance does
not mean the editor is ready. Unverified or already-waking panes are not
replaced or started twice; bulk restart does not take this shortcut.

The sidebar distinguishes an opening in progress, a verified question waiting
for the user, and a failed, blocked, or timed-out opening. A timeout alone
does not release queued work or discard the retained session. If the editor
later becomes ready, the stale wake error no longer describes the pane.
Storage accounting remains read-only.

Dedicated workers have their own Linux tmux residency policy. It covers OMP
and Providers with a worker driver. A Pi worker can also use Pi's native
terminal. The later sections retain the original proposal and Codex
restart-style prototype.

## Current Opt-In: `CCB_RESIDENCY` (Linux tmux)

Set `CCB_RESIDENCY` in that Agent's `[agents.<name>.env]`. An empty value
counts as absent; any value outside the three modes is a configuration error
at launch, never silently ignored.

- `always` (default): an ordinary resident pane.
- `auto`: a worker owns the native session from launch on and may hibernate it
  when idle.
- `ondemand`: the pane starts with no native process; the first queued task
  opens the native session, exactly the one the launch bound, or a fresh one
  only when no native history is bound. History that cannot be restored keeps
  the queue pending instead of starting a blank session.

OMP is launched by its own worker, not by the residency supervisor, and
follows the same policy. Without `CCB_RESIDENCY`, the legacy `CCB_OMP_WORKER
= "1"` still counts as `auto` for OMP.

In `auto`, a worker may hibernate after 30 minutes of confirmed native and
dispatcher inactivity; the minimum residency after a wake is 10 minutes. A
free or idle-looking screen is not permission to exit. Hibernation is
cooperative: the exact checkpoint is sealed first and the native process
closes itself; nothing is killed. Pending requests and replies wake the same
native session. These are policy constants, not measured outcomes.

### Worker Eligibility

A worker mode is reported only when all of this holds; otherwise the Agent
stays an ordinary pane and the launch records why.

- Linux with the tmux backend and a pane-backed runtime.
- Not Frontdesk (name or role) and not an Agent with dispatch disabled.
- OMP: the standard `omp` command, no session overrides, no command template,
  no explicit session control, and not headless execution mode.
- Any other Provider: a worker driver in `provider_backends/residency` (Pi,
  Claude, Codex, OpenCode).

A launch that asked for a worker but cannot run one safely is refused and
nothing is started in its place: an interactive command template, a context
reset, a start-command override, arguments the driver rejects, an unmanaged
home, a missing working directory or a lease from another project.

### Provider Limitations

A Provider without a driver never gets a worker. Its reason code says what is
missing, and none of them claims the CLI is absent: `no_stdio_rpc` (terminal
UI and one-shot runs only), `stdio_rpc_unverified` (no stdio protocol
evidenced in the repo; no build inspected), `acp_resume_unproven` (ACP server
advertised, native session load with replay unproven) and
`acp_lifecycle_unproven` (load and replay exist; live protocol, process
lifecycle or model support unverified at runtime). This evidence comes from
source research and isolated `--help` runs, not from a live handshake.

OpenCode's built-in agents run shell commands and edits without asking. An
unattended worker must not inherit that, so the worker reads its own copy of
the generated config with a profile that asks before every side effect; only
read, glob, grep, list and todowrite are allowed. A profile the operator
already pinned is kept and the driver validates it; the worker only starts
when every side-effecting tool of the agent it runs is pinned to `ask` or
`deny`. The worker approves nothing: a permission request is answered as
cancelled, so a side effect is refused, never approved or left waiting, and
startup arguments that approve tools or select a session are rejected.

### Guard and Safe Recovery

Non-OMP workers keep `<provider state dir>/residency-guard.json`; only the
supervisor writes it. It binds the native session before any work is accepted
and records a checkpoint after every settled task, so a lost pane reopens the
exact session and never falls back to a blank one. A worker reports `cold`,
`waking`, `resident`, `hibernated` or `blocked`. `blocked` means the guard
cannot prove which native session exists, and the worker then answers status
queries only.

A guard that cannot be read, or that belongs to another Agent or project,
refuses every launch: no pane starts over it. Recover without deleting the
guard or editing it by hand.

- Another Agent or project owns the guard: restore the matching Agent name and
  project, or use a new Agent.
- The policy was moved away from a worker while a session is bound: restore
  `auto` or `ondemand` for that Agent so the worker resumes the session, or
  use a new Agent.
- The Agent's launch configuration changed after the session was bound: a
  bound session only reopens under the configuration that created it.
- A bound session has no durable checkpoint after a crash: the ambiguity is
  reported as blocked; do not restart over it expecting a fresh session.

OMP keeps its own record under the Agent directory. Only the daemon adoption
transaction may move it to a new owner; if ownership or history no longer
matches, the queue stays pending. Preserve the session and inspect the
binding before retrying.

### Mailbox-Only

Unless a Pi worker opts in to its native terminal (next section), a worker
pane takes no interactive input: a prompt typed into it is lost. Work reaches
the Agent only through a claim the mounted daemon makes for a queued request
or reply, and a pane still owned by a worker is never treated as an ordinary
pane. For OMP this replaces terminal input and Mobile Collab with native
task/reply delivery; for other Providers the interactive bridge is not
attached. A reply receipt confirms persistence, not that the caller finished
processing it.

### Native Pi Terminal (Opt-In)

A Pi worker in `auto` or `ondemand` may keep the pane's keyboard for Pi's own
editor; typed prompts and queued requests then share that one native session.
Set `CCB_PI_NATIVE_TUI=1`:

- For an Agent without a bound native session, in its `[agents.<name>.env]`
  next to `CCB_RESIDENCY`.
- For an Agent whose session a mailbox worker already holds, in the
  environment of the project daemon before it starts. Do not add it to that
  Agent's config: a bound session reopens only under the configuration that
  created it. When the Agent record carries the key, its value wins.

An empty value or `0` keeps the mailbox worker, any other value refuses the
launch, and another Provider ignores the key. A worker that is already running
keeps the keyboard it was launched with; the choice applies at its next launch.

- The first printable key typed in a sleeping pane wakes the worker, Chinese
  input included, with no Enter needed; `Alt+Shift+W` wakes without typing
  anything. Typing never queues a task. Keys typed before the session is back
  are pasted into the editor once, not sent: press Enter in Pi to send.
- The session does not hibernate while a typed or queued turn runs, text sits
  unsent in the editor or keystrokes are arriving. A queued request is never
  typed over a draft, and cancelling it never aborts a turn started at the
  keyboard. While a queued task runs, a typed submit is handed back to the
  editor instead of joining that task's reply.
- The session is the one CCB keeps: `/new`, `/resume`, `/fork`, `/clone`,
  `/import` and `/tree` are refused in this mode, and the next wake, task or
  launch restores it. Leaving Pi by hand returns the worker to its sleeping
  state with the history that exit left.

No claim is made here that resource savings, wake latency or restore outcomes
were verified in production; the only recorded run is the isolated prototype
below.

## Legacy Proposal (2026-10-21)

The sections up to the prototype are the original feasibility proposal. They
remain the reference for what a general feature would need; where they differ
from the opt-in above, the opt-in is what exists.

### Owner Goal

Long-unused mounted Agents should release Provider CPU/memory, remain
discoverable and addressable, and restore their conversation when used again.
This applies to ordinary CCB projects, independently of the proposed WezTerm
migration.

### Source Findings

- `ccbd/supervision/loop.py` mounts missing configured runtimes and recovers
  failed ones. `loop_runtime.py` derives desired state as mounted/stopped;
  intentional sleeping needs explicit recognition throughout reconciliation.
- Dynamic-agent `hide`/`park` changes visibility/dispatch policy. `unload`
  removes the Agent from the effective runtime graph. These do not provide a
  transparent, named sleeping target with automatic message-triggered wake.
- `ccbd/handlers/project_restart.py::_restart_busy_gate` already checks runtime
  state, active jobs, queued messages, pending replies, inbound delivery and
  callback blockers. Reuse the concepts, but missing/failed safety observations
  must block hibernation rather than imply idle.
- Provider-specific session restore paths exist, e.g. Codex session bindings,
  Claude restore targets, and Pi exact-session binding. Their existence does not
  prove safe sleep/wake for every Provider or native task.
- `runtime_specs.py` declares idle-timeout environment names; inspection found
  no general mounted-Agent hibernation implementation consuming those names in
  lib. Do not advertise a working switch based on that declaration.

### Proposed Runtime Contract

Keep logical Agent configuration and identity separate from process residency:
`resident -> quiescing -> hibernated -> waking -> resident`, plus explicit wake
failure. Job busy/idle remains a separate concern. These are proposed concepts,
not current config keys or CLI commands.

At hibernation, retain Agent/provider/workspace identity, selected native
session and validated restore evidence, CCB lineage, configuration generation
and enough UI history to explain state. Stop only CCB-owned per-Agent Provider
processes, bridges and eligible descendants; preserve shared services with
other users. Retain a lightweight pane placeholder where needed, and the
ccbd/socket/queue service. Never clear conversations, change external Provider
auth/config, remove an Agent from the configured graph, or use raw pane death
as hibernation authority.

This is process exit plus native-session resume, not a process-memory
snapshot. Unpersisted drafts, foreground tool state and arbitrary background
processes are not automatically recoverable. Unsupported or uncertain cases
stay resident.

### Proposed Eligibility and Wake

Hibernate only after an opt-in timeout and an atomic final safety check: no
executing/queued job, return delivery, unacknowledged inbound, waiting child
callback, native Provider turn/tool activity, draft/modal, interaction lease,
recovery/reload/restart or unresolved process ownership. Externally attached
Providers are excluded. Unknown evidence defers the attempt. A quiet screen,
unchanged transcript, or CCB idle state alone is insufficient.

Use monotonic business-activity age, not runtime heartbeat/last_seen
timestamps. Passive sidebar refresh, Mobile polling, project listing and
history viewing must neither keep an Agent awake nor wake a sleeping one.
Explicit interactive entry/terminal attachment can wake and hold a bounded
interaction lease.

Accepted ask, result return or explicit interactive use requests one
deduplicated wake. Queue authority persists before startup; submit remains
quick, jobs retain FIFO, and delivery waits for verified readiness and correct
session binding. New arrivals cancel quiescing or trigger one wake after a
committed stop. Serialize wake/hibernate/restart/reload through per-Agent
generation/transition control. Provider execution timing starts at the
appropriate ready/dispatch boundary; absolute request expiry and cancellation
still apply during startup.

Wake failure reports a reason and bounded retries/backoff. Never silently
start a blank conversation, drop an accepted job, or permanently retry a
crashing Agent. After daemon restart, persisted hibernation must survive
supervision and UI reads.

### Proposed Rollout and Verification

1. Inventory per-Agent owned process trees, RSS/PSS, idle CPU and child
   services; validate exact-session restore on an isolated Codex test Agent
   first. No projected resource-saving numbers are acceptance evidence.
2. Implement manual sleep/wake and visible state before opt-in auto-timeout.
   Candidate policy: 30 minutes, per-Agent override and keep-resident
   exemption; these defaults remain unapproved. Use a reduced timeout only in
   test projects.
3. Add ask/result/interactive wake and race/failure tests; cover Agent
   sleeping during concurrent arrivals, daemon restart, cancelled wake and
   queued expiry.
4. Real Provider acceptance: known conversation fact before/after sleep; actual
   process-tree release; ask/back exactly-once delivery; chained callbacks;
   drafts and native tools block sleep; Mobile polling does not undo savings.
5. Expand to Claude/Pi/OMP only after individual native-session and
   process-tree evidence. Account for in-flight OMP changes separately; do not
   mix this analysis with unrelated dirty implementation files.

Measure idle process-tree PSS/RSS/CPU and CCB residual cost, sleep eligibility
reasons, wake latency (cold/warm and p95), queue latency and restore outcomes.
Keep resource and correctness evidence together. Never promise zero memory/CPU:
the routing daemon and optional placeholder must remain available.

### Remaining Decisions

Choose initial Providers and timeout policy, exact resume compatibility
criteria, interactive lease behavior, wake timeout/error semantics and limits
on simultaneous cold starts across many sleeping Agents. Implementing a
general feature is separate from this feasibility analysis.

## Legacy Isolated Prototype (2026-10-21)

The owner authorized writing the plan and independent testing, explicitly
asking whether restart-style recovery can be reused. The answer at the time
was yes: an isolated harness calls
`restart_project_agent_panes_in_place` for one Agent and forces native
`restore=True`, with queue and mailbox handling left to CCB and sleep kept as
a separate intentional state recognized only by the test daemon's supervision
hook.

The code is deliberately in `dev_tools/agent_hibernation_probe.py`, outside
production runtime imports. The one-Agent Linux/Codex experiment observed
process release, exact native-session continuation, queued ask wake and
persistence in that isolated project; it is test evidence, not a production
claim. [Independent test evidence](../evidence/agent-hibernation-prototype-20261021.md)
records results and production gaps. The dedicated test project is stopped.

The prototype established no default timeout or config schema, published
command, Mobile wake integration, Windows support, or general Provider
hibernation. A production feature still needed explicit transition authority,
startup/reload hooks, request/maintenance synchronization, interaction leases,
complete failure cleanup, resource samples over a longer interval, and
per-Provider acceptance.
