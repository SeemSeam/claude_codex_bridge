"""The model side of the full-project OMP smoke: the loopback model, the test extension and the native evidence.

``omp_project_smoke.py`` starts a real project with the real ``ccb_test``. Nothing here mounts a daemon, tags a
pane or writes a session record. :func:`prepare` gives the project's :class:`Project` what its two OMP Agents
need to reach one loopback model: the request :class:`Ledger` and :class:`Provider` of
``omp_fixture_classifier.py``, unchanged, so every HTTP request is recorded and classified by its structure
alone; one test-only extension file, which the Agents name in ``startup_args`` the way any user extension is
named; and each Agent's ``env``. The extension registers the provider under OMP's ``openai-completions``
protocol, a passive observer of the native editor and session, and the one hold tool by which the classifier
tells the agent loop from a side request. Production extensions and bridges are neither modified nor mocked.

Everything else reads what the real launch, the real daemon and the real native child wrote: the observer's
sample of the live child (:func:`observe`, :func:`editor`), the native session JSONL (:func:`history`,
:func:`records`), the completion events of the current launch (:func:`events`) and the daemon's hibernation
record (:func:`checkpoint`). Nothing here writes a session file, a session sidecar or a hibernation record.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / 'lib', REPO / 'test'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from omp_fixture_classifier import TOOL, TOOL_FIELD, Ledger, Provider, content_text, without_reminders  # noqa: E402

ALPHA, BETA = 'alpha', 'beta'
ACTORS = (ALPHA, BETA)
PROVIDER, MODEL_ID = 'loopback', 'fixture'
MODEL = f'{PROVIDER}/{MODEL_ID}'  # the full selector a startup arg names
API = 'openai-completions'  # the installed OMP's chat protocol; it has no "openai-complet" API
HELD_S = 45  # seconds the native hold tool waits for the smoke
EMPTY_DIGEST = hashlib.sha256(b'').hexdigest()
PROBE = '#{pane_pid}|#{pane_dead}|#{@ccb_agent}'

# What the real launch copies from the source home into each Agent's private OMP home. No setup wizard on a
# fresh home and no update check; the session title from the title model, whose one tool-less request is the
# side request the classifier proves (OMP's default "fork" title is a side turn over the whole conversation
# with the agent tools, which no rule tells from a task turn); and no idle recap, which would be such a side
# turn too.
OMP_CONFIG = ('startup:\n  setupWizard: false\n  checkUpdate: false\n'
              'title:\n  generator: tiny\nrecap:\n  enabled: false\n')

EXTENSION = '''import { mkdirSync, existsSync, renameSync, writeFileSync } from "node:fs";
import { createHash } from "node:crypto";

export default function (pi: any) {
  const actor = process.env.CCB_CALLER_ACTOR || "";
  // The loopback model of the full-project smoke, registered for this actor alone. Its window is wide so that
  // OMP's automatic compaction, a model request of its own, stays out of every scenario.
  pi.registerProvider("loopback", { baseUrl: "http://127.0.0.1:FIXTURE_PORT/" + actor + "/v1", apiKey: "local",
    api: FIXTURE_API, models: [{ id: "fixture", name: "Fixture", reasoning: false, input: ["text"],
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 200000, maxTokens: 512 }] });

  // A passive observer of the native editor and session, and one registered tool the model may hold.
  // Both write below the smoke's own directory, which the Agent's env names; without it nothing is written.
  const root = process.env.CCB_FIXTURE_DIR || "";
  const dir = root + "/" + actor;
  const observation = dir + "/observation.json", held = dir + "/held", release = dir + "/release";
  let context: any = null;
  let timer: ReturnType<typeof setInterval> | null = null;
  const observe = () => {
    if (!root || !context) return;
    try {
      const manager = context.sessionManager;
      const value = { pid: process.pid, at: Date.now(), idle: context.isIdle(),
        pending: context.hasPendingMessages?.() ?? null,
        draft_sha256: createHash("sha256").update(context.ui.getEditorText()).digest("hex"),
        session_id: manager.getSessionId(), session_file: manager.getSessionFile(), leaf_id: manager.getLeafId?.() ?? null,
        columns: process.stdout.columns ?? 0, rows: process.stdout.rows ?? 0 };
      writeFileSync(observation + ".tmp", JSON.stringify(value));
      renameSync(observation + ".tmp", observation);
    } catch (error) { try { writeFileSync(observation + ".error", String(error)); } catch {} }
  };
  pi.on("session_start", async (_event: any, ctx: any) => {
    context = ctx;
    if (!root) return;
    mkdirSync(dir, { recursive: true });
    if (timer) clearInterval(timer);
    timer = setInterval(observe, 40);
    timer.unref();
  });
  pi.registerTool({ name: FIXTURE_TOOL, label: "Local fixture hold", loadMode: "essential",
    description: "Wait for the isolated smoke controller", parameters: pi.zod.object({ FIXTURE_FIELD: pi.zod.string() }),
    async execute(_id: string, params: any, signal: any, _update: any, _ctx: any) {
      if (!root) throw new Error("The fixture directory is not configured");
      writeFileSync(held, String(params?.[FIXTURE_FIELD] ?? ""));
      const until = Date.now() + FIXTURE_HOLD_MS;
      while (!existsSync(release)) {
        if (signal?.aborted || Date.now() > until) throw new Error("Local fixture hold timed out/aborted");
        await new Promise((resolve) => setTimeout(resolve, 30));
      }
      return { content: [{ type: "text", text: "Local fixture hold released" }], details: {} };
    },
  });
}
'''


def digest(text: str) -> str:
    """The SHA-256 of an editor text, as the observer digests the native editor's."""
    return hashlib.sha256(text.encode()).hexdigest()


def extension(port: int) -> str:
    """The test extension for the loopback on ``port``."""
    return (EXTENSION.replace('FIXTURE_PORT', str(port)).replace('FIXTURE_API', json.dumps(API))
            .replace('FIXTURE_HOLD_MS', str(HELD_S * 1000)).replace('FIXTURE_TOOL', json.dumps(TOOL))
            .replace('FIXTURE_FIELD', json.dumps(TOOL_FIELD)))


def source_home(p) -> Path:
    """Where the real launch reads each Agent's OMP ``config.yml`` from: ``CCB_SOURCE_HOME``, or the HOME.

    Only the isolated HOME or a directory below it is accepted: a source home outside it would project a real
    account's OMP auth and config into the Agents of the test.
    """
    home = Path(p.home).resolve()
    explicit = str(os.environ.get('CCB_SOURCE_HOME') or '').strip()
    if not explicit:
        return home
    named = Path(explicit).expanduser().resolve()
    if named != home and not named.is_relative_to(home):
        raise ValueError('CCB_SOURCE_HOME must be the isolated HOME or a directory below it')
    return named


def seed_omp_config(home) -> Path:
    """Write :data:`OMP_CONFIG` into the OMP home the launch copies from, only when none is there; the file."""
    path = Path(home) / '.omp' / 'agent' / 'config.yml'
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(OMP_CONFIG)
    return path


def prepare(p):
    """Start the loopback model of ``p``'s project and lay out its fixture; returns the provider to close.

    Sets ``p.loop``, the request ledger every scenario registers its inferences on; ``p.model``, the full
    selector; ``p.extension``, the test extension, and ``p.agent_args``, the startup args each Agent's own
    before ``--model``; ``p.fx``, the actors' fixture directory; and ``p.agent_env``, each Agent's fixture env,
    the directory its observer and hold tool write below. The residency mode of each Agent is the driver's to
    configure. The OMP ``config.yml`` the real launch copies into each Agent's private home is seeded into the
    source home (:func:`seed_omp_config`). The loopback interface must already be up: the provider binds
    ``127.0.0.1``.
    """
    p.root, p.home = Path(p.root), Path(p.home)
    p.fx = p.root / 'fixture'
    for name in ACTORS:
        fx(p, name).mkdir(parents=True, exist_ok=True)
    p.loop = Ledger()
    provider = Provider(p.loop).start()
    p.model = MODEL
    p.extension = p.root / 'local.ts'
    p.extension.write_text(extension(p.loop.port))
    p.agent_args = {name: ('--extension', str(p.extension)) for name in ACTORS}
    p.agent_env = {name: dict(CCB_FIXTURE_DIR=str(p.fx)) for name in ACTORS}
    seed_omp_config(source_home(p))
    return provider


# -- what the real launch and the daemon wrote ------------------------------------------------------

def sidecar(p, name=BETA) -> dict | None:
    """``name``'s session record as the real launcher wrote it; ``None`` while the project has none."""
    from provider_core.pathing import session_filename_for_agent
    try:
        return json.loads((p.root / '.ccb' / session_filename_for_agent('omp', name)).read_bytes())
    except (OSError, ValueError):
        return None


def checkpoint(p, name=BETA) -> dict | None:
    """The daemon's hibernation record of ``name`` as it is on disk; ``None`` while ``name`` never hibernated."""
    record = sidecar(p, name) or {}
    state = record.get('omp_state_dir')
    directory = Path(state).parents[1] if state else p.root / '.ccb' / 'agents' / name
    try:
        return json.loads((directory / 'hibernation.json').read_bytes())
    except (OSError, ValueError, IndexError):
        return None


def events(p, name=BETA) -> Path | None:
    """The completion events log of ``name``'s current launch, where the real launcher wrote it; ``None`` without a launch."""
    path = (sidecar(p, name) or {}).get('omp_completion_event_log')
    return Path(path) if path else None


def events_since(p, name, offset) -> list[dict]:
    """The completion events ``name``'s current launch appended since ``offset`` bytes; a trailing partial row is not an event yet."""
    log = events(p, name)
    if log is None:
        return []
    try:
        with log.open('rb') as stream:
            stream.seek(offset)
            return [json.loads(row) for row in stream if row.endswith(b'\n') and row.strip()]
    except (OSError, ValueError):
        return []


def session_file(p, name=BETA) -> Path | None:
    """``name``'s native session file: the live child's, else the one the checkpoint names, else the launch's last observation."""
    live = observe(p, name).get('session_file')
    if live and Path(live).is_file():
        return Path(live)
    saved = (checkpoint(p, name) or {}).get('checkpoint') or {}
    if saved.get('session_path') and Path(saved['session_path']).is_file():
        return Path(saved['session_path'])
    for row in reversed(events_since(p, name, 0)):
        if row.get('type') == 'native_session' and row.get('omp_session_path') and Path(row['omp_session_path']).is_file():
            return Path(row['omp_session_path'])
    return None


def records(p, name=BETA) -> list[dict]:
    """Every complete row of ``name``'s native session JSONL; ``[]`` while there is none."""
    path = session_file(p, name)
    if path is None:
        return []
    try:
        lines = path.read_bytes().decode('utf-8', 'replace').splitlines(keepends=True)
        return [json.loads(line) for line in lines if line.endswith('\n') and line.strip()]
    except (OSError, ValueError):
        return []


def history(p, name=BETA) -> list[dict]:
    """The native session's messages as OMP persisted them: every ``message`` dict of a ``message`` row, in order."""
    return [dict(row['message']) for row in records(p, name)
            if row.get('type') == 'message' and isinstance(row.get('message'), dict)]


def session_text(p, name, role) -> list[str]:
    """The text of every message of ``role`` in the native session, in order, OMP's own reminder blocks removed."""
    return [without_reminders(content_text(message.get('content')))
            for message in history(p, name) if message.get('role') == role]


def fingerprint(p, name=BETA) -> str | None:
    """One digest of the whole persisted history (role and content of every message); ``None`` before any session file."""
    rows = records(p, name)
    if not rows:
        return None
    messages = [(row['message'].get('role'), row['message'].get('content')) for row in rows
                if row.get('type') == 'message' and isinstance(row.get('message'), dict)]
    return hashlib.sha256(json.dumps(messages, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def receipt_source(row) -> str | None:
    """The task job a receipt answers: the ``job=`` field of the delivery header inside its content. The
    ``delivery_id`` in the details is the reply dispatch's own job, a separate identity never reused as one."""
    header = str(row.get('content') or '').split('\n', 1)[0].split()
    return next((field[4:] for field in header if field.startswith('job=') and len(field) > 4), None)


def receipts(p, job_id=None, name=ALPHA) -> list[dict]:
    """The native receipt rows (``ccb-reply``) of ``name``'s session: all of them, or those answering ``job_id``.
    A receipt counts only with its own identity intact: a nonempty ``delivery_id`` apart from the source job its
    header names, and a ``body_sha256`` that hashes its content."""
    rows = []
    for row in records(p, name):
        if row.get('customType') != 'ccb-reply':
            continue
        details = row.get('details') or {}
        delivery = details.get('delivery_id')
        assert isinstance(delivery, str) and delivery and delivery != receipt_source(row), \
            'a receipt names no delivery job apart from its source'
        assert details.get('body_sha256') == digest(row.get('content') or ''), 'a receipt does not hash its content'
        if job_id is None or receipt_source(row) == job_id:
            rows.append(row)
    return rows


def session(p, name=BETA) -> str | None:
    """The native session id: the live child's, else the checkpoint's, else the one the launch bound."""
    live = observe(p, name).get('session_id')
    if live:
        return str(live)
    saved = (checkpoint(p, name) or {}).get('checkpoint') or {}
    return str(saved.get('session_id') or (sidecar(p, name) or {}).get('omp_session_id') or '') or None


# -- the live child and what it reports --------------------------------------------------------------

def _born(pid: int) -> int | None:
    """The kernel start time of ``pid``; ``None`` once it is gone or a zombie."""
    from provider_backends.omp.worker import process
    try:
        return process(pid)[1]
    except (ProcessLookupError, OSError, IndexError):
        return None


def _children(pid: int) -> set[int]:
    return {int(child) for path in Path(f'/proc/{pid}/task').glob('*/children') for child in path.read_text().split()}


_workers: dict[str, tuple[str, int, int]] = {}  # agent -> (pane id, the worker's pid, its start time)


def worker(p, name=BETA) -> int | None:
    """The pid of ``name``'s worker, the pane's own process; ``None`` while its pane is gone or foreign."""
    record = sidecar(p, name) or {}
    try:
        pane = record.get('pane_id') or p.pane(name)
        known = _workers.get(name)
        if known is None or known[0] != pane or _born(known[1]) != known[2]:
            _workers.pop(name, None)
            pid, dead, actor = p.tmux('display-message', '-p', '-t', pane, PROBE).strip().split('|')
            born = _born(int(pid)) if dead == '0' and actor == name else None
            if born is None:
                return None
            known = _workers[name] = (pane, int(pid), born)
        return known[1]
    except (OSError, ValueError, TypeError, LookupError, subprocess.SubprocessError):
        _workers.pop(name, None)
        return None


def child(p, name=BETA) -> int | None:
    """The pid of ``name``'s native child while exactly one live one hangs under its worker; ``None`` while childless."""
    pid = worker(p, name)
    if pid is None:
        return None
    try:
        live = [candidate for candidate in _children(pid) if _born(candidate) is not None]
    except OSError:
        return None
    return live[0] if len(live) == 1 else None


def observe(p, name=BETA) -> dict:
    """The observer's last sample of the live child of ``name``: its pid, idle and pending state, the editor's
    digest, the session id, file and leaf, and the terminal size; ``{}`` until that child has reported."""
    pid = child(p, name)
    if pid is None:
        return {}
    try:
        sample = json.loads((fx(p, name) / 'observation.json').read_bytes())
    except (OSError, ValueError):
        return {}
    return sample if isinstance(sample, dict) and sample.get('pid') == pid else {}


def editor(p, name=BETA) -> str | None:
    """The SHA-256 of the native editor's text as the live child holds it; ``EMPTY_DIGEST`` when it is empty,
    ``None`` while no live child has reported."""
    return observe(p, name).get('draft_sha256')


def empty_and_idle(p, name=BETA) -> bool:
    """The live child has reported an empty editor and is idle."""
    sample = observe(p, name)
    return sample.get('idle') is True and sample.get('draft_sha256') == EMPTY_DIGEST


# -- the hold tool ------------------------------------------------------------------------------------

def fx(p, name=BETA) -> Path:
    """``name``'s fixture directory: the observer's ``observation.json`` and the hold tool's ``held`` and ``release``."""
    return Path(p.fx) / name


def arm_tool(p, name=BETA) -> None:
    """Make the native hold tool wait again."""
    for file in ('held', 'release'):
        (fx(p, name) / file).unlink(missing_ok=True)


def held(p, name=BETA) -> str | None:
    """The marker the native hold tool was called with; ``None`` while it does not run."""
    try:
        return (fx(p, name) / 'held').read_text()
    except OSError:
        return None


def release_tool(p, name=BETA) -> None:
    """Let the native hold tool return."""
    (fx(p, name) / 'release').write_text('release')


__all__ = ['ACTORS', 'ALPHA', 'API', 'BETA', 'EMPTY_DIGEST', 'EXTENSION', 'HELD_S', 'MODEL',
           'OMP_CONFIG', 'arm_tool', 'checkpoint', 'child', 'digest', 'editor', 'empty_and_idle',
           'events', 'events_since', 'extension', 'fingerprint', 'fx', 'held', 'history', 'observe', 'prepare',
           'receipt_source', 'receipts', 'records', 'release_tool', 'seed_omp_config', 'session', 'session_file', 'session_text',
           'sidecar', 'source_home', 'worker']
