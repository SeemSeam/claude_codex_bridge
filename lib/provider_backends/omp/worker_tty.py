"""The dedicated OMP pane's terminal on Linux: the child's native screen and, on a capable pane, its keyboard.

The worker's child renders on a private PTY. :class:`NativeDisplay` relays that output to the pane
terminal byte for byte, sizes the child like the pane and follows its resizes. Nothing is
interpreted, reconstructed or persisted, and nothing of CCB's is ever drawn over the native screen.

A pane whose input is the very terminal the child draws on also keeps the keyboard. While no child
is published the pane takes no ``Enter``: printable keys are held as a draft and ask the mounted
daemon, through its lease, for one official wake; at publication the draft is handed to the native
editor once as a bracketed paste and every later byte is the child's own. A pipe, a dumb terminal or
a terminal whose input is not the pane's keeps the display relay alone: the mailbox stays the only
ingress.

A cooperative sleep closes a display boundary first (``freeze``), and refuses it while keyboard input
is recent, unread, unfinished or newer than the daemon's last observation. Output the child writes
while it closes is held back, replayed in order when the exit is refused (``thaw``) and dropped only
once the exit is confirmed (``detach``): the pane keeps the provider's last real frame through
quiescing, hibernation and the wake, until the restored provider's own screen replaces it. The hold is
bounded; past the bound preservation gives way to ordered passthrough, so a refused exit never loses
or doubles a byte.

A confirmed sleep leaves the provider's last frame on the pane, and the restored provider paints its
screen in steps: a clear of the pane's history first, then partial repaints, each shown as it
arrives. On a wake after a confirmed sleep the first repaint, from that clear on, is held back for
``WAKE_HOLD_S`` and handed over as one packet, so the retained frame gives way to the restored screen
without the clear and the half-painted screens between. The provider's startup probes pass before the
clear, nothing is reordered or dropped, the hold is bounded in time and size, and the keyboard never
waits for it.

All PTY I/O is nonblocking and serialized with ownership changes under one lock. Only the worker
attaches a child and only a publication opens the keyboard. The wake RPC runs on its own thread, never
on the relay and never under the lock, and it never carries the user's text.
"""
from __future__ import annotations

import os
from pathlib import Path
import select
import struct
import threading
import time

HEADLESS_SIZE = (40, 120)  # lines, columns of the child's terminal where no pane gives one
HOLD_LIMIT = 1 << 20  # the bound of the display hold, of what the pane may still owe and of queued input
CHUNK = 65536
RESIZE_S = 0.25  # how often the pane's size is compared with the child's
EOF_S = 2.0  # how long the last output of an unheld child may take to arrive
RECENT_S = 1.0  # how long after a keystroke a sleep still counts the keyboard as in use
WAKE_RETRY_S = 0.5  # how long a failed or busy wake waits before its next attempt
WAKE_TIMEOUT_S = 30.0  # how long an accepted wake may take to attach the child it asked for
WAKE_ATTEMPTS = 3
WAKE_HOLD_S = 0.15  # how long the first repaint of a retained wake is held back to reach the pane as one packet
WAKE_ARM_S = 30.0  # how long after a retained wake the child's history clear is awaited; a later one is an ordinary repaint
CLEAR = b'\x1b[2J\x1b[H'
CLEAR_ALL = b'\x1b[H\x1b[2J\x1b[3J'  # a provider's history clear: where the restored screen's first repaint begins
# The terminal modes a provider may leave engaged once its shutdown output is dropped: synchronized
# output, the kitty keyboard protocol, modifyOtherKeys and SGR. Ending them cannot touch the visible
# frame: no clear, home, cursor move or alternate-screen exit is written.
RETAIN = b'\x1b[?2026l\x1b[<u\x1b[>4;0m\x1b[0m'
PASTE = b'\x1b[200~'
END = b'\x1b[201~'
FAILED = b'\r\nWake failed; draft discarded. Type to retry.\r\n'


def _draft():
    """Pi's keyboard draft: the one decoder CCB's native panes have for typeahead."""
    from provider_backends.residency.pi_tty import _Draft
    return _Draft()


class _StartupHold:
    """One retained wake's first repaint: held back from the pane and handed over as one packet.

    A provider restores its screen in steps, a clear of the pane's history (``CLEAR_ALL``) first and
    partial repaints after, each shown as it arrives. Until the clear everything passes as it arrives,
    so the startup's probes are answered at once. From the clear on, what the child writes is kept
    for ``hold`` seconds and let through together: the pane goes from its retained frame to the
    restored screen without the clear and the partial repaints in between. The clear is awaited for
    ``arm`` seconds after the wake; a later one is an ordinary repaint. Nothing is parsed beyond the
    clear, reordered or dropped, and too much to keep is let through at once. A clear cut in two by a
    read waits for its other half; a fragment left dangling goes through alone when its time is up.
    """

    def __init__(self, hold, limit, arm):
        self._hold, self._limit = hold, limit
        self._fragment = b''  # the end of the last read: maybe the clear's beginning
        self._kept = bytearray()  # the clear and everything written since
        self._armed_until = time.monotonic() + arm  # when a clear is no longer the wake's first repaint
        self._until = self._armed_until  # when a dangling fragment, the kept repaint or the wait ends
        self._done = False  # once the repaint was let through or no longer awaited

    @property
    def deadline(self):
        """When something kept here must reach the pane or the wait for the clear is over."""
        return self._until

    @property
    def done(self):
        """Whether this wake's repaint was let through or is no longer awaited."""
        return self._done

    @property
    def holding(self):
        """Whether the clear or its beginning is kept here."""
        return bool(self._kept or self._fragment)

    def feed(self, data):
        """What may reach the pane now of ``data``; the rest is kept, in order."""
        if self._done:
            return data
        if self._kept:
            self._kept.extend(data)
            return b'' if len(self._kept) < self._limit else self.release()  # too much to keep
        fragment, self._fragment = self._fragment, b''
        data = fragment + data
        at = data.find(CLEAR_ALL)
        if at >= 0:
            self._kept.extend(data[at:])
            self._until = time.monotonic() + self._hold
            return data[:at]
        for size in range(min(len(CLEAR_ALL) - 1, len(data)), 0, -1):
            if data[-size:] == CLEAR_ALL[:size]:
                self._fragment = data[-size:]
                if not fragment or not self._fragment.startswith(fragment):
                    self._until = min(self._armed_until, time.monotonic() + self._hold)
                break
        else:
            self._until = self._armed_until
        return data[:len(data) - len(self._fragment)]

    def expire(self):
        """The time is up: a kept repaint goes through whole and the hold is over; a dangling fragment
        goes through alone; a clear no longer awaited is not held when it comes."""
        if self._kept:
            return self.release()
        data, self._fragment = self._fragment, b''
        if time.monotonic() >= self._armed_until:
            self._done, self._until = True, None
        else:
            self._until = self._armed_until
        return data

    def release(self):
        """Everything kept here, in order; from here on every byte passes as it arrives."""
        data = self._fragment + bytes(self._kept)
        self._kept, self._fragment, self._until, self._done = bytearray(), b'', None, True
        return data


class NativeDisplay:
    """The child's native terminal on the pane terminal: a relay of its screen and of its keyboard.

    On a capable pane terminal every byte of the child's output reaches the pane as it arrives, and
    the child is sized like the pane and follows its resizes. Without a capable terminal the same
    loop only drains the child, so it never blocks on a full one.

    The keyboard (``interactive``) is read from the pane's own input terminal. Until ``publish``
    its keys are a draft, never the child's: a printable key or ``ESC W`` asks the daemon for a wake
    and an ``Enter`` sends nothing. ``publish`` drains what is already readable, pastes the draft
    into the editor once and from then on forwards every byte as it came. ``freeze`` closes the
    screen and the keyboard together for a sleep and refuses to while input is pending; ``thaw``
    hands a surviving child its held keys and screen output back, ``detach`` keeps a confirmed
    exit's held keys as the next activation's draft.
    """

    def __init__(self, fd=1, *, lease=None, actor=None):
        self._fd = fd
        self.enabled = os.isatty(fd) and os.environ.get('TERM', '').strip().lower() not in ('', 'dumb')
        # The keyboard is the pane's own only when its input is the very terminal the child draws on.
        self.interactive = (self.enabled and os.isatty(0)
                            and os.fstat(0).st_rdev == os.fstat(fd).st_rdev)
        self._lease = None if lease is None else Path(lease)
        self._actor = actor
        self._lock = threading.Condition()
        self._master = self._writer = self._saved = self._pump = None
        self._reader = self._notify = None
        self._closed = self._eof = False
        self._epoch = 0
        self._frozen = self._preserve = self._banner = False
        self._sized = None
        self._repaint = None  # the first repaint of a wake after a confirmed sleep while it is awaited or held back
        self._armed = False  # a confirmed sleep left its frame on the pane: the next child's first repaint is held
        self._out = bytearray()  # what the pane is owed
        self._held = bytearray()  # output received after the sleep boundary, replayed or dropped
        self._keyboard = self.interactive
        self._draft = _draft() if self.interactive else None  # typeahead no editor has taken yet
        self._wake = None  # the thread asking the daemon for this activation's wake
        self._published = self._live = False
        self._last_key = 0.0
        self._live_paste, self._tail = False, b''
        self._input_epoch = 0  # the keyboard's generation: one per read, drafted, live or held
        self._to_child = bytearray()  # input the child has not taken yet
        self._in_held = bytearray()  # keys typed behind a closed boundary, raw
        self._handovers = self._observed = 0  # pastes handed to a child, and those a native probe has seen

    @property
    def published(self):
        """Whether the attached child's keyboard is its own; False with no child."""
        return self._published

    @property
    def pending(self):
        """Whether keyboard input is still the worker's to deliver: drafted, unfinished or undelivered."""
        with self._lock:
            return self._pending()

    @property
    def input_epoch(self):
        """The keyboard's generation so far; a sleep names the one it judged idle."""
        with self._lock:
            return self._input_epoch

    def size(self):
        """``(lines, columns)`` of the pane for a new child's terminal; the fixed size where no pane gives one."""
        return self._pane() or HEADLESS_SIZE

    def banner(self):
        """The worker's own banner line is on the pane; the first child's screen replaces it."""
        with self._lock:
            self._banner = True

    def start(self):
        """Put the pane terminal in raw mode and start the relay; once for the worker's life."""
        with self._lock:
            if self._pump is not None or self._closed:
                return
            if self.enabled:
                import termios
                import tty
                # A separate open description: its nonblocking writes leave the worker's own stdout alone.
                self._writer = os.open(f'/proc/self/fd/{self._fd}', os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
                self._saved = termios.tcgetattr(self._fd)
                tty.setraw(self._fd, termios.TCSANOW)  # typed keys neither echo into the frame nor signal
            self._reader, self._notify = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
            self._pump = threading.Thread(target=self._relay, daemon=True, name='omp-display')
            self._pump.start()

    def attach(self, master):
        """Take the PTY master of a new child, its close included.

        Its screen is relayed from its first byte and its keyboard opens only at ``publish``. After a
        confirmed sleep the pane keeps its frame and the child's first repaint, from its history clear
        on, is handed over as one packet.
        """
        self.start()
        os.set_blocking(master, False)
        with self._lock:
            self._release()
            if self._keyboard:
                import termios
                import tty
                tty.setraw(master, termios.TCSANOW)  # nothing written to it is echoed or signaled
            self._master = master
            self._epoch += 1
            self._wake = None  # the wake it asked for has arrived; a late answer of its request is nothing
            self._eof = self._frozen = self._preserve = False
            self._published = self._live = False
            self._held.clear()
            self._to_child.clear()
            self._in_held.clear()
            self._last_key = 0.0
            self._live_paste, self._tail = False, b''
            self._observed = self._handovers
            self._sized = None
            if self.enabled and self._banner:
                # Only ever the worker's own banner, never a provider frame.
                self._out.extend(CLEAR)
                self._banner = False
            # A retained frame of the last sleep stays exactly where it is: the restored provider's
            # own screen replaces it, its first repaint held back for a moment and handed over as one
            # packet. Nothing here clears the pane first.
            self._repaint = _StartupHold(WAKE_HOLD_S, HOLD_LIMIT, WAKE_ARM_S) if self._armed else None
            self._armed = False
            self._resize()
            self._kick()

    def publish(self):
        """The native editor is ready: the keyboard is its own from here and the waiting draft is pasted once."""
        with self._lock:
            if self._master is None or self._published:
                return
            self._published = True
            if self._keyboard:
                self._handover()
                self._kick()

    def freeze(self, expected_input_epoch=None):
        """Close the display boundary before the child is asked to exit.

        What the child already wrote is its screen and is shown; what it writes from here on is held
        until ``thaw`` or ``detach``. With a keyboard, input that is recent, unread, unfinished, still
        undelivered or of another generation than ``expected_input_epoch`` refuses the boundary and
        leaves everything as it was; ``False`` is that refusal.
        """
        with self._lock:
            if self._master is None:
                return True
            if self._keyboard and not self._at_rest(expected_input_epoch):
                return False
            while True:
                data = self._read(self._master)
                if data is None:
                    break
                if data == b'':
                    self._exit()
                    return True  # the child is already gone: nothing is left to hold
                self._display(data)
            self._settle_repaint()  # held back or not, what the child wrote before the boundary is shown
            self._frozen = self._preserve = True
            return True

    def thaw(self):
        """The exit was refused and the child stays: its held output and keys return to it, in order."""
        with self._lock:
            if self._frozen:
                self._frozen = False
                self._out.extend(self._held)  # behind whatever the pane still owed when the boundary closed
                self._held.clear()
                held, self._in_held = bytes(self._in_held), bytearray()
                if held and not self._eof:
                    self._input(held)
                self._kick()

    def detach(self, *, sleeping):
        """The worker settled the child's end.

        A confirmed cooperative close (``sleeping``) drops what the boundary holds, so the pane keeps
        the provider's last real frame, and closes the terminal at once: a leftover process must not
        hold it open. The wake after it hands the child's first repaint over as one packet. Any other
        end has let the child's final output through, so that end is awaited.
        The keyboard leaves with the child: keys typed behind a confirmed exit are the next
        activation's draft, and a draft no editor ever took is not carried into another activation.
        """
        with self._lock:
            if self._master is not None and not sleeping:
                self._lock.wait_for(self._ended, EOF_S)
            self._release()
            self._frozen = self._preserve = False
            self._settle_keyboard()
            if sleeping and self.enabled:
                self._held.clear()
                self._out.extend(RETAIN)
                self._armed = True
                self._kick()

    def close(self):
        """The worker is leaving: the relay ends and the pane's terminal modes return."""
        with self._lock:
            self._closed = True
            self._release()
            self._kick()
        if self._pump is not None:
            self._pump.join()
            os.close(self._reader)
            os.close(self._notify)
        if self._writer is not None:
            os.close(self._writer)
            self._writer = None
        if self._saved is not None:
            import termios
            try:
                termios.tcsetattr(self._fd, termios.TCSANOW, self._saved)
            except termios.error:
                pass  # the pane is gone

    def probe(self, observe):
        """``(probe, input_epoch, editor_busy)`` for one status of the published child.

        ``observe()`` is the worker's native observation. It runs between two looks at the keyboard,
        so a handover it could not have seen yet still counts as busy, and from then on the native
        draft alone says whether unsent text is in the editor. Nothing of any draft is returned.
        """
        with self._lock:
            handovers, epoch, pending = self._handovers, self._input_epoch, self._pending()
        probe = observe()
        with self._lock:
            unobserved = self._handovers > self._observed
            if self._handovers == handovers:
                self._observed = handovers  # this observation has seen every handover so far
            return probe, epoch, pending or unobserved or probe.get('reason') == 'editor_draft'

    def _ended(self):
        return self._eof or self._master is None

    def _release(self):
        self._settle_repaint()  # what the hold kept is shown before the child's terminal goes
        self._repaint = None
        master, self._master = self._master, None
        if master is not None:
            os.close(master)
        self._epoch += 1

    def _exit(self):
        """The child's terminal ended and its master is closed; a held boundary waits for ``detach``."""
        self._release()
        self._eof = True
        self._lock.notify_all()

    def _kick(self):
        self._lock.notify_all()
        if self._notify is not None:
            try:
                os.write(self._notify, b'x')
            except BlockingIOError:
                pass  # the pipe is already readable

    def _pane(self):
        """``(lines, columns)`` of the pane; ``None`` without a terminal or with no rows or columns."""
        import fcntl
        import termios
        try:
            rows, columns = struct.unpack('HHHH', fcntl.ioctl(self._fd, termios.TIOCGWINSZ, bytes(8)))[:2]
        except OSError:
            return None
        return (rows, columns) if rows and columns else None

    def _resize(self):
        """The child takes the pane's size as it changes; a pane with no rows or columns changes nothing."""
        size = self._pane()
        if self._master is None or size is None or size == self._sized:
            return
        import fcntl
        import termios
        try:
            fcntl.ioctl(self._master, termios.TIOCSWINSZ, struct.pack('HHHH', *size, 0, 0))
        except OSError:
            return  # the child just closed
        self._sized = size
        self._settle_repaint()  # the retained frame a resized pane no longer shows is not worth keeping

    def _display(self, data):
        if not self.enabled:
            return  # drained only
        if self._frozen and self._preserve:
            self._held.extend(data)
            if len(self._held) >= HOLD_LIMIT:
                # Preservation is bounded: past it, ordered passthrough keeps the child draining instead
                # of dropping bytes a refused exit would still have to replay.
                self._preserve = False
                self._out.extend(self._held)
                self._held.clear()
        else:
            repaint = self._repaint
            if repaint is None:
                self._out.extend(data)
            else:
                self._out.extend(repaint.feed(data))
                if repaint.done:
                    self._repaint = None

    def _settle_repaint(self):
        """What the hold kept reaches the pane now, in order; a hold that keeps nothing still awaits the
        clear (caller holds the lock)."""
        repaint = self._repaint
        if repaint is not None and repaint.holding:
            self._out.extend(repaint.release())
            self._repaint = None
            self._kick()  # freeze or detach can release while the relay is blocked in poll()

    def _expire_repaint(self):
        """The hold's time is up: the pane gets what it kept, and a wake whose clear never came holds
        nothing from here on (caller holds the lock)."""
        repaint = self._repaint
        if repaint is not None and time.monotonic() >= repaint.deadline:
            self._out.extend(repaint.expire())
            if repaint.done:
                self._repaint = None

    def _flush(self):
        """Give the pane what it is owed; the unwritten suffix stays queued until the pane takes it."""
        try:
            written = os.write(self._writer, self._out)
        except BlockingIOError:
            return
        except OSError:
            self._out.clear()  # the pane is gone
            return
        del self._out[:written]

    def _send(self):
        """Give the child the input it is owed; the unwritten suffix stays queued until it takes it."""
        try:
            written = os.write(self._master, self._to_child)
        except BlockingIOError:
            return
        except OSError:
            self._to_child.clear()  # the child's terminal closed; the relay's next read on it ends it
            return
        del self._to_child[:written]

    @staticmethod
    def _read(fd):
        try:
            return os.read(fd, CHUNK)
        except BlockingIOError:
            return None
        except OSError:
            return b''  # Linux PTY EOF is EIO

    def _handover(self):
        """The draft reaches the editor once, as one paste; from here on every key is the child's.

        Keys already waiting at publication belong to the draft, and a Unicode character or a
        bracketed paste is never split: both wait for the relay to read them in.
        """
        if not self._published or self._live or self._eof or self._draft.incomplete():
            return
        if select.select([0], [], [], 0)[0]:
            return
        text = ''.join(self._draft.text).rstrip('\n')  # an Enter typed before publication sends nothing
        self._draft = _draft()
        self._live = True
        if text:
            self._handovers += 1
            self._to_child.extend(PASTE + text.encode() + END)
            self._kick()

    def _pending(self):
        """Keyboard input the worker still owes an editor: a draft, an unfinished sequence or undelivered keys."""
        return bool(self._to_child or self._in_held
                    or self._draft is not None and (self._draft.text or self._draft.incomplete()))

    def _at_rest(self, expected_input_epoch):
        """No keyboard input is pending, recent, unread, unfinished or newer than the daemon judged idle."""
        return not (not self._live or self._pending() or self._live_paste
                    or self._handovers > self._observed
                    or (expected_input_epoch is not None and expected_input_epoch != self._input_epoch)
                    or time.monotonic() - self._last_key < RECENT_S
                    or select.select([0], [], [], 0)[0])

    def _settle_keyboard(self):
        """No child holds the keyboard now (caller holds the lock)."""
        if not self._keyboard:
            return
        published, held = self._published, bytes(self._in_held)
        self._published = self._live = False
        self._last_key = 0.0
        self._live_paste, self._tail = False, b''
        self._to_child.clear()
        self._in_held.clear()
        self._draft = _draft()  # a draft no editor took ends with the activation that collected it
        self._observed = self._handovers
        if published and held:
            self._input(held)  # typed behind a confirmed exit: typeahead for the next activation

    def _relay(self):
        resize = 0.0
        while True:
            with self._lock:
                if self._closed:
                    return
                timeout = self._draft.expire() if self._keyboard else None
                if self._keyboard:
                    self._handover()  # a publication waiting on unread or unfinished keys completes here
                poll, master, epoch, writer = select.poll(), self._master, self._epoch, self._writer
                poll.register(self._reader, select.POLLIN)
                if self._keyboard and len(self._to_child) + len(self._in_held) < HOLD_LIMIT:
                    poll.register(0, select.POLLIN)
                if self._out and writer is not None:
                    poll.register(writer, select.POLLOUT)
                if master is not None:
                    # A closed boundary keeps draining the child whatever the pane still owes: the hold is
                    # bounded, and past the bound preservation gives way to ordered passthrough.
                    flags = select.POLLIN if self._frozen and self._preserve or len(self._out) < HOLD_LIMIT else 0
                    if self._to_child and not self._eof:
                        flags |= select.POLLOUT
                    if flags:
                        poll.register(master, flags)
                    now = time.monotonic()
                    if now >= resize:
                        self._resize()
                        resize = now + RESIZE_S
                    timeout = resize - now if timeout is None else min(timeout, resize - now)
                    if self._repaint is not None:
                        timeout = min(timeout, self._repaint.deadline - now)
            ready = poll.poll(None if timeout is None else max(0, int(timeout * 1000) + 1))
            with self._lock:
                if self._closed:
                    return
                for fd, flags in ready:
                    if fd == self._reader:
                        os.read(fd, CHUNK)
                    elif writer is not None and fd == writer:
                        self._flush()
                    elif fd == 0:
                        data = self._read(0)
                        if data:
                            self._input(data)
                        elif data == b'':
                            self._keyboard = False  # the pane's input terminal is gone
                    elif fd == master and epoch == self._epoch:
                        if flags & select.POLLOUT:
                            self._send()
                        if flags & (select.POLLIN | select.POLLHUP | select.POLLERR):
                            data = self._read(master)
                            if data == b'':
                                self._exit()
                            elif data:
                                self._display(data)
                self._expire_repaint()  # after what just arrived, so a read at the deadline is kept with the rest

    def _input(self, data):
        self._input_epoch += 1
        if self._live:
            self._last_key = time.monotonic()
            if self._frozen or self._eof:
                self._in_held.extend(data)
                return
            # Byte-transparent, but a paste still open at the boundary vetoes the sleep however long
            # the user pauses next.
            block = self._tail + data if self._tail else bytes(data)
            start, end = block.rfind(PASTE), block.rfind(END)
            if start != end:
                self._live_paste = start > end
            self._tail = block[1 - len(PASTE):]
            self._to_child.extend(data)
        elif self._draft.feed(data) and self._master is None and self._wake is None:
            self._wake = threading.Thread(target=self._request, args=(self._epoch,), daemon=True,
                                          name='omp-wake')
            self._wake.start()

    def _request(self, epoch):
        # A manual sleep can still be completing when the pane re-arms its keyboard. Busy is not
        # acceptance. Never let an old response clear a subsequent activation's draft or suppress its
        # fresh request.
        def obsolete():
            return self._closed or self._epoch != epoch

        for attempt in range(WAKE_ATTEMPTS):
            with self._lock:
                if self._lock.wait_for(obsolete, WAKE_RETRY_S if attempt else 0):
                    return
            try:
                response = self._wake_once()
            except (OSError, RuntimeError, ValueError):
                continue
            if not isinstance(response, dict):
                break
            if response.get('status') == 'accepted':
                # Queued, not published: the daemon's own wake attaches the child and ends this request.
                with self._lock:
                    self._lock.wait_for(obsolete, WAKE_TIMEOUT_S)
                break
            if response.get('reason') != 'busy':
                break
        with self._lock:
            if not obsolete():
                self._draft = _draft()
                self._wake = None
                self._out.extend(FAILED)
                self._kick()

    def _wake_once(self):
        """One official wake of this Agent, through the mounted lease alone: never cwd, never the draft."""
        from ccbd.socket_client import CcbdClient
        from provider_backends.residency.supervisor import read_lease

        lease = read_lease(self._lease)
        path = lease.get('socket_path')
        if (lease.get('mount_state') != 'mounted' or not isinstance(lease.get('project_id'), str)
                or not lease['project_id'] or not isinstance(path, str) or not os.path.isabs(path)
                or '\x00' in path):
            return {}
        return CcbdClient(path, timeout_s=2).request('project_residency', {'action': 'wake', 'agent': self._actor})


__all__ = ['NativeDisplay']
