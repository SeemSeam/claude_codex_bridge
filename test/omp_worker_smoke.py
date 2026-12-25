"""Opt-in Linux smoke of the dedicated OMP mailbox worker: residency, replacement, cancellation, checkpoint refusal.

Run inside isolated PID, network and mount namespaces with a private ``/tmp`` tmpfs (the rig refuses
anything less and prints this command)::

    unshare --user --map-root-user --mount --pid --fork --net --mount-proc --propagation private sh -c 'mount -t tmpfs -o mode=1777,size=512m ccb-worker-fixture /tmp && exec env -i PATH="$PATH" CCB_FIXTURE_KEEP="${XDG_RUNTIME_DIR:-}" .venv/bin/python test/omp_worker_smoke.py'
    # --keep copies the project to $XDG_RUNTIME_DIR: the private /tmp ends with the namespace

Two OMP workers of one isolated project (``alpha`` the caller, ``beta`` the asked worker, both on the M5
``CCB_OMP_WORKER=1`` contract) are launched by the real launcher, mounted by a real CCBD daemon and answered
by the loopback provider of test/omp_fixture_classifier.py. Every model request is recorded and classified
there: the counts below are of classified primary inferences, never of requests that merely quote a token.

Proven per run: a task wakes a hibernated worker for one native request and leaves it hibernated again with
its native child gone; concurrent asks run one at a time in FIFO order with a receipt each; a separate CCBD
process adopts the sleeping workers and runs a task; a cancelled task closes its model stream and leaves no
receipt; a wrongly checkpointed task never reaches the model.
"""
from __future__ import annotations

from pathlib import Path
import statistics
import uuid

from omp_worker_fixture import CALLER, WORKER, Fixture, isolated_run


class Smoke(Fixture):
    """The mailbox smoke over the shared rig: both actors are eager M5 workers."""
    script = Path(__file__)

    def adopt_cycle(self, state):
        """The replacement daemon: mount over the running panes, run one task, hibernate, unmount."""
        self.ask(state['token'])
        d = self.app.dispatcher

        def completed():
            job = d.latest_for_agent(WORKER)
            return job and job.request.body == state['token'] and job.status.value == 'completed'

        self.wait('replacement completed', completed, timeout=45)
        self.sleep_proof()

    def run(self):
        self.environment()
        self.write_config()
        try:
            self.mount()
            self.mailbox_round(1)
            self.mailbox_round(1)
            token = uuid.uuid4().hex
            turn = self.loop.expect(WORKER, token)
            before = len(self.loop.history(WORKER, 'task'))
            self.replacement(token=token)
            assert len(self.loop.history(WORKER, 'task')) == before + 1 and turn.state == 'done'
            item = turn.primary
            assert token in item.prompt.text and all(seen in item.shape.raw for seen in self.calls)
            self.calls.append(token)
            self.mailbox_round(2)
            self.mailbox_round(1)
            print('tasks', len(self.calls), 'instances', len(self.seen), 'parent CLI ms', [round(x * 1000) for x in self.acks],
                  'first model ms', [round(x * 1000) for x in self.wakes], 'PSS/SwapPss KiB', self.mem,
                  'median reduction', round(statistics.median(1 - b[0] / a[0] for a, b in self.mem) * 100, 2), flush=True)
            self.stage(f'caller model requests: {len(self.loop.history(CALLER, "caller"))}')
            self.cancel_scenario()
            self.wrong_session()
            self.loop.settle()
        finally:
            self.unmount()
            self.cleanup()


if __name__ == '__main__':
    isolated_run(Smoke)
