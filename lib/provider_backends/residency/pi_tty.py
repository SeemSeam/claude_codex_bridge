"""Linux Pi pane: one raw keyboard, one driver-owned child, no shell or second editor.

All PTY I/O is nonblocking and serialized with ownership changes. Only the
driver attaches a child; only the supervisor's publication opens its keyboard.
The wake RPC never holds the relay lock or receives the user's text.

A cooperative sleep freezes the boundary: input typed while it closes is held
raw, and child output received after the freeze is held as display output,
bounded, replayed in order when the close is refused and discarded only once
the exit is confirmed — so Pi's last real frame stays on the terminal and a
surviving session keeps every byte of its screen.

Human input may be admitted before publication while the native editor waits on
a person: from then on only the keys read afterwards reach the child, raw and
unanswered, and the complete draft held so far waits for the publication that
reconciles it with the verified composer.
"""
from __future__ import annotations

import codecs
import fcntl
import os
from pathlib import Path
import re
import select
import termios
import threading
import time
import tty

from .supervisor import read_lease


RECENT_S = 1.0
ESC_WAIT_S = 0.2
WAKE_RETRY_S = 0.5
WAKE_TIMEOUT_S = 30.0
LIMIT = 1 << 20
CHUNK = 65536
PASTE = b"\x1b[200~"
END = b"\x1b[201~"
CLEAR = b"\x1b[2J\x1b[H"
RESET = b"\x1b[?2026l\x1b[?1049l\x1b[<u\x1b[>4;0m\x1b[0m\x1b[?25h"
# Terminal-mode cleanup for a retained sleeping frame: the keyboard protocols and synchronized
# updates Pi left behind are restored, but no clear, home, cursor move, newline or alternate-screen
# exit may touch the visible frame, and the cursor is left exactly as Pi drew it.
RETAIN = b"\x1b[?2026l\x1b[<u\x1b[>4;0m\x1b[0m"
BRACKET = b"\x1b[?2004h"
_OSC_TITLE = re.compile(rb"\x1b\](?:0|2);([^\x00-\x1f]{0,128})(?:\x07|\x1b\\)")
_TITLE_TAIL = 136


class _Draft:
    """Decode keys across reads. Only Unicode text and normalized line breaks
    can enter the paste; terminal replies and pasted escapes are never replayed.
    """

    def __init__(self):
        self.decoder = codecs.getincrementaldecoder('utf-8')('ignore')
        self.text = []
        self.escape = ''
        self.paste = self.cr = False
        self.last = 0.0

    def incomplete(self):
        return self.escape or self.paste or self.decoder.getstate()[0]

    def feed(self, data):
        wake = False
        self.last = time.monotonic()
        for char in self.decoder.decode(data):
            if self.escape:
                if self.escape == '\x1b':
                    if char == 'W' and not self.paste:  # Alt+Shift+W, not an editor key
                        wake = True
                    elif char in '[O]P_^X':
                        self.escape = char
                        continue
                    elif char == '\x1b':
                        if not self.paste:
                            self.text.clear()
                        continue
                elif self.escape.startswith('['):
                    if ' ' <= char <= '?':
                        if len(self.escape) < 32:
                            self.escape += char
                        continue
                    if char == '~' and self.escape in ('[200', '[201'):
                        self.paste = self.escape == '[200'
                        self.cr = False
                elif self.escape != 'O':  # OSC, DCS, APC, PM or SOS to BEL/ST
                    if char != '\a' and not (self.escape == 'string-esc' and char == '\\'):
                        self.escape = 'string-esc' if char == '\x1b' else 'string'
                        continue
                self.escape = ''
                continue
            if char == '\x1b':
                self.escape = char
                continue
            cr, self.cr = self.cr, char == '\r'
            if char in '\r\n':
                if (self.text or self.paste) and not (cr and char == '\n') and len(self.text) < LIMIT:
                    self.text.append('\n')
            elif char.isprintable() or char in '\u200c\u200d':
                if len(self.text) < LIMIT:
                    self.text.append(char)
                    wake = True
            elif not self.paste:
                if char == '\x03':
                    self.text.clear()
                elif char in '\x08\x7f' and self.text:
                    self.text.pop()
                elif char == '\x15':
                    while self.text and self.text.pop() != '\n':
                        pass
                elif char == '\x17':
                    while self.text and self.text[-1].isspace():
                        self.text.pop()
                    while self.text and not self.text[-1].isspace():
                        self.text.pop()
        return wake

    def expire(self):
        if not self.incomplete() or self.paste:
            return None
        delay = ESC_WAIT_S if self.escape == '\x1b' else 1.0
        remaining = self.last + delay - time.monotonic()
        if remaining <= 0:
            if self.escape == '\x1b':
                self.text.clear()
            self.escape = ''
            self.decoder.reset()
            return None
        return remaining


def _write(fd, queue):
    """Leave exactly the unwritten suffix queued until POLLOUT."""
    try:
        n = os.write(fd, queue)
    except BlockingIOError:
        return True
    except OSError:
        return False
    del queue[:n]
    return n > 0


class NativeTerminal:
    def __init__(self, opts: dict):
        self._actor, self._project = opts['actor'], opts['project_id']
        self._wake_on_input = opts.get('wake_on_input', True)
        self._retain_draft_on_failed_wake = opts.get('retain_draft_on_failed_wake', False)
        self._observe_title = opts.get('observe_title', False)
        self._child_title = None
        self._title_tail = b''
        self._lease = Path(opts['lease'])
        if not self._lease.is_absolute():
            raise ValueError('absolute supervisor lease required')
        self.enabled = os.isatty(0) and os.isatty(1) and os.fstat(0).st_rdev == os.fstat(1).st_rdev
        self._lock = threading.Condition()
        self._master = self._writer = self._saved = self._pump = None
        self._closed = self._eof = False
        self._keyboard = self.enabled
        self._epoch = self._input_epoch = 0
        self._wake = None
        self._draft = _Draft()
        self._published = self._live = self._frozen = False
        self._admitted = False  # the human keyboard is the child's before any publication
        self._retained = None  # the complete draft held back at admission, for the publication to reconcile
        self._preserve = True  # the frozen boundary still holds the child's display output
        self._last_key = 0.0
        self._live_paste, self._tail = False, b''
        self._held, self._out, self._screen = bytearray(), bytearray(), bytearray()
        self._hold = bytearray()  # child output received after the sleep boundary, replayed or discarded
        self._frame = False  # the terminal shows the last real frame of a confirmed cooperative sleep

    @property
    def active(self):
        return self.enabled and self._master is not None

    @property
    def pending(self):
        with self._lock:
            return bool(self._held or self._out or self._draft.text or self._draft.incomplete()
                        or (self._retained is not None and self._retained.text))

    def start(self):
        with self._lock:
            if self._pump or self._closed:
                return
            if self.enabled:
                # Separate open description: nonblocking writes cannot change the
                # status renderer's flags, even when fd 0 and 1 are dup'd.
                self._writer = os.open('/proc/self/fd/1', os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
                self._saved = termios.tcgetattr(0)
                tty.setraw(0, termios.TCSANOW)
                self._screen.extend(BRACKET)
            self._reader, self._notify = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
            self._pump = threading.Thread(target=self._relay, daemon=True, name='pi-terminal')
            self._pump.start()

    def _kick(self):
        self._lock.notify_all()
        try:
            os.write(self._notify, b'x')
        except BlockingIOError:
            pass  # the pipe is already readable

    def attach(self, master_fd: int):
        with self._lock:
            if self._closed or self._master is not None:
                raise RuntimeError('terminal_unavailable')
            if master_fd < 3 or not os.isatty(master_fd):
                raise ValueError('terminal_master_invalid')
            self.start()
            tty.setraw(master_fd, termios.TCSANOW)
            os.set_blocking(master_fd, False)
            self._master = master_fd
            self._child_title = None
            self._title_tail = b''
            self._epoch += 1
            self._wake = None
            self._eof = False
            self._resize()
            if self.enabled:
                # A retained sleeping frame stays where it is until the new child's own screen
                # establishment replaces it: no eager clear before the restore has succeeded.
                if not self._frame:
                    self._screen.extend(CLEAR)
                self._frame = False
            self._kick()

    @property
    def child_title(self):
        with self._lock:
            return self._child_title

    def _observe_child_title(self, data):
        combined = self._title_tail + data
        for match in _OSC_TITLE.finditer(combined):
            if match.end() > len(self._title_tail):
                self._child_title = match[1].decode('utf-8', errors='replace')
        self._title_tail = combined[-_TITLE_TAIL:]

    def publish(self):
        with self._lock:
            if self._master is not None and not self._published:
                self._published = True
                self._handover()
                self._kick()

    def _handover(self):
        # Include keystrokes already waiting at publication, even if the pump
        # hasn't run yet. Never split a Unicode character or a bracketed paste.
        if not self._published or self._live or self._eof or self._draft.incomplete():
            return
        if self._keyboard and select.select([0], [], [], 0)[0]:
            return
        text = ''.join(self._draft.text).rstrip('\n')
        if text:
            self._out.extend(PASTE + text.encode() + END)
        self._draft = _Draft()
        self._live = True

    @property
    def input_epoch(self):
        with self._lock:
            return self._input_epoch

    @property
    def admitted(self):
        with self._lock:
            return self._admitted

    def admit_input(self, *, input_epoch=None) -> bool:
        """Make the keyboard the child's before publication; only the keys read from here on reach it.

        The complete draft held so far is kept apart for the publication that reconciles it with the
        verified composer: nothing is replayed or synthesized. Refused, changing nothing, while an input
        boundary is unresolved (a partial escape, paste or character is pending, the keyboard is
        readable, output is queued) or the epoch the daemon probed is no longer the current one. A
        keyboard already the child's answers True; a fenced or detached one never admits.
        """
        with self._lock:
            if self._master is None or self._eof or self._frozen:
                return False
            if self._live:
                return True
            if ((input_epoch is not None and input_epoch != self._input_epoch) or self._draft.incomplete()
                    or self._out or self._held or self._live_paste
                    or (self._keyboard and select.select([0], [], [], 0)[0])):
                return False
            self._retained, self._draft = self._draft, _Draft()
            self._admitted = self._live = True
            self._kick()
            return True

    def publish_draft(self, install) -> bool:
        """Open keyboard input after the verified editor acknowledges its buffered draft."""
        with self._lock:
            if self._master is None or self._eof:
                return False
            if self._live and not self._admitted:
                return True
            admitted = self._admitted
        if admitted:
            return self._reconcile(install)
        with self._lock:
            # The relay is paused while the native editor is updated. Keep
            # absorbing input as draft until a clean boundary is reached.
            if self._keyboard and select.select([0], [], [], 0)[0]:
                data = self._read(0)
                if data:
                    self._input(data)
                else:
                    return False
            if self._draft.incomplete():
                return False
            if not install(''.join(self._draft.text).rstrip('\n')):
                return False
            if self._keyboard and select.select([0], [], [], 0)[0]:
                return False
            self._draft = _Draft()
            self._published = self._live = True
            self._kick()
            return True

    def drain_exit(self):
        deadline = time.monotonic() + .25
        with self._lock:
            while (not self._eof or self._screen) and time.monotonic() < deadline:
                self._lock.wait(timeout=.02)

    def control_input(self, data):
        """Inject a native editor key while the ordinary keyboard is fenced."""
        with self._lock:
            if self._master is None or self._eof or (self._live and not self._frozen):
                return False
            self._out.extend(data)
            self._kick()
            return True

    def publish_frontend_draft(self, install):
        """Use the native external editor without holding the PTY pump lock."""
        with self._lock:
            if self._master is None or self._eof:
                return False
            if self._live and not self._admitted:
                return True
            admitted = self._admitted
        if admitted:
            return self._reconcile(install)
        with self._lock:
            if self._draft.incomplete() or (self._keyboard and select.select([0], [], [], 0)[0]):
                return False
            epoch = self._input_epoch
            text = ''.join(self._draft.text).rstrip('\n')
        if not install(text):
            return False
        with self._lock:
            if epoch != self._input_epoch or (self._keyboard and select.select([0], [], [], 0)[0]):
                return False
            self._draft = _Draft()
            self._published = self._live = True
            self._kick()
            return True

    def _reconcile(self, install) -> bool:
        """Hand the publication the draft held back at admission.

        The daemon verified the composer and the install keeps its own digest protection, so text the
        human typed since admission is never overwritten; a refused install leaves the draft retained
        for a later attempt. The keyboard is fenced as for a cooperative close, so no key reaches the
        external editor: the keys typed meanwhile are held raw and reach the child afterwards, in order.
        """
        with self._lock:
            if not self._admitted or not self.freeze():
                return False
            text = ''.join(self._retained.text).rstrip('\n')
        installed = install(text)
        with self._lock:
            self.thaw()
            if not self._admitted:  # the child left meanwhile; its detach kept the draft for the next wake
                return False
            if installed:
                self._retained = None
                self._published, self._admitted = True, False
                self._kick()
            return installed

    @property
    def frame_ready(self):
        with self._lock:
            return self._frame and not self._screen

    def restore_frame(self, screen: bytes):
        with self._lock:
            self._frame = True
            self._screen.extend(screen)
            self._flush_screen()
            self._kick()

    @property
    def input_quiet(self):
        with self._lock:
            return self._input_quiet()

    def _input_quiet(self):
        return (self._live and self._master is not None and not self._eof
                and not self._out and not self._live_paste
                and time.monotonic() - self._last_key >= RECENT_S
                and not (self._keyboard and select.select([0], [], [], 0)[0]))

    def freeze(self, *, input_epoch=None) -> bool:
        with self._lock:
            if not self._input_quiet() or (input_epoch is not None and input_epoch != self._input_epoch):
                return False
            if input_epoch is not None:
                self._flush_screen()
                if self._screen:
                    return False
            self._frozen = True
            self._preserve = True
            return True

    def thaw(self):
        with self._lock:
            if self._frozen:
                self._frozen = False
                if self._hold:
                    # A refused close returns the child its screen output, in order, behind
                    # whatever legitimate output was still queued when the boundary closed.
                    self._screen.extend(self._hold)
                    self._hold.clear()
                self._preserve = True
                if self._held and not self._eof:
                    self._input(self._held)
                    self._held.clear()
                self._kick()

    def discard_frame(self):
        """The pane stopped treating a retained frame as the display (a diagnostic drew over it),
        so the next child gets its clear again."""
        with self._lock:
            self._frame = False

    def detach(self, *, preserve_draft=False):
        with self._lock:
            if self._master is None:
                return
            sleeping = self._frozen  # the supervisor's confirmed cooperative close, not a teardown
            os.close(self._master)
            if self._retained is not None:
                # The draft held back at admission is still unsent: ahead of anything typed
                # since, the next wake pastes it once.
                self._draft.text[:0] = self._retained.text
                self._retained = None
            if not self._published and not preserve_draft:
                # A failed startup is not a hibernation. Its unsent text
                # must not appear on some later, unrelated activation.
                self._draft = _Draft()
            self._master = None
            self._epoch += 1
            self._wake = None
            self._published = self._live = self._frozen = self._eof = False
            self._admitted = False
            self._out.clear()
            self._last_key = 0.0
            self._live_paste, self._tail = False, b''
            if self.enabled:
                if sleeping:
                    self._frame = True  # the last real frame is the pane's display from here on
                    self._screen.extend(RETAIN + BRACKET)
                else:
                    self._screen.extend(RESET + BRACKET + CLEAR)
                self._flush_screen()
            self._hold.clear()  # the held shutdown output is replayed on a refusal, never on an exit
            self._preserve = True
            if self._held:
                self._input(self._held)
                self._held.clear()
            self._kick()

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._master is not None:
                os.close(self._master)
                self._master = None
            if self._pump:
                self._kick()
        if self._pump:
            self._pump.join()
            os.close(self._reader)
            os.close(self._notify)
        if self._writer is not None:
            self._screen.extend(RESET + b'\x1b[?2004l')
            self._flush_screen()
            os.close(self._writer)
        if self._saved is not None:
            try:
                termios.tcsetattr(0, termios.TCSANOW, self._saved)
            except termios.error:
                pass  # pane destroyed

    def _resize(self):
        if self.enabled and self._master is not None and not self._eof:
            try:
                size = fcntl.ioctl(0, termios.TIOCGWINSZ, bytes(8))
                if size[:4] != bytes(4):
                    fcntl.ioctl(self._master, termios.TIOCSWINSZ, size)
            except OSError:
                pass  # pane or child just closed

    def _flush_screen(self):
        if not _write(self._writer, self._screen):
            self._screen.clear()

    def _relay(self):
        resize = 0.0
        while True:
            with self._lock:
                if self._closed:
                    return
                timeout = self._draft.expire()
                self._handover()
                poll = select.poll()
                poll.register(self._reader, select.POLLIN)
                if self._keyboard and len(self._out) + len(self._held) < LIMIT:
                    poll.register(0, select.POLLIN)
                if self._screen:
                    poll.register(self._writer, select.POLLOUT)
                epoch = self._epoch
                if self._master is not None and not self._eof:
                    flags = select.POLLOUT if self._out else 0
                    # The frozen boundary keeps draining the child whatever the screen queue
                    # holds: the display hold is bounded, and past that bound preservation
                    # gives way to ordered passthrough rather than a blocked or starved child.
                    if self._frozen and self._preserve or len(self._screen) < LIMIT:
                        flags |= select.POLLIN
                    if flags:
                        poll.register(self._master, flags)
                    if self.enabled:
                        now = time.monotonic()
                        if now >= resize:
                            self._resize()
                            resize = now + 0.25
                        timeout = min(timeout or 0.25, resize - now)
            ready = poll.poll(None if timeout is None else int(timeout * 1000) + 1)
            with self._lock:
                if self._closed:
                    return
                for fd, flags in ready:
                    if fd == self._reader:
                        os.read(fd, CHUNK)
                    elif fd == self._writer:
                        if self._screen:
                            self._flush_screen()
                    elif fd == 0:
                        data = self._read(fd)
                        if data:
                            self._input(data)
                        elif data == b'':
                            self._keyboard = False
                    elif epoch == self._epoch:  # a new child can reuse the same fd
                        if flags & ~select.POLLOUT:
                            data = self._read(fd)
                            if data == b'':
                                self._eof = True
                            elif data:
                                if self._observe_title:
                                    self._observe_child_title(data)
                                if self._frozen and self._preserve and self.enabled:
                                    # The sleeping display is held, not forwarded; output queued
                                    # before the boundary keeps flushing in front of it.
                                    self._hold.extend(data)
                                    if len(self._hold) >= LIMIT:
                                        # Preservation is bounded: past it, ordered passthrough
                                        # keeps the child draining instead of dropping bytes a
                                        # refused close would still have to replay.
                                        self._preserve = False
                                        self._screen.extend(self._hold)
                                        self._hold.clear()
                                elif self.enabled:
                                    self._screen.extend(data)
                        if flags & select.POLLOUT and self._out and not self._eof:
                            if not _write(fd, self._out):
                                self._eof = True
                            else:
                                self._last_key = time.monotonic()

    @staticmethod
    def _read(fd):
        try:
            return os.read(fd, CHUNK)
        except BlockingIOError:
            return None
        except OSError:
            return b''  # Linux PTY EOF is EIO

    def _input(self, data):
        self._input_epoch += 1
        if self._live:
            self._last_key = time.monotonic()
            if self._frozen or self._eof:
                self._held.extend(data)
                return
            # Keep the relay byte-transparent, but veto sleep between paste
            # delimiters even if the user pauses longer than the idle grace.
            block = self._tail + data if self._tail else data
            start, end = block.rfind(PASTE), block.rfind(END)
            if start != end:
                self._live_paste = start > end
            self._tail = bytes(block[1 - len(PASTE):])
            self._out.extend(data)
        elif self._draft.feed(data) and self._wake_on_input and self._master is None and self._wake is None:
            self._wake = threading.Thread(target=self._request, args=(self._epoch,), daemon=True,
                                          name='pi-wake')
            self._wake.start()

    def _request(self, epoch):
        # A manual sleep can still be completing when detach re-arms the
        # keyboard. Busy is not acceptance. Never let an old response clear a
        # subsequent activation's draft or suppress its fresh request.
        def obsolete():
            return self._closed or self._epoch != epoch

        for attempt in range(3):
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
                with self._lock:
                    self._lock.wait_for(obsolete, WAKE_TIMEOUT_S)
                break
            if response.get('reason') != 'busy':
                break
        with self._lock:
            if not obsolete():
                self._wake = None
                if not self._retain_draft_on_failed_wake:
                    self._draft = _Draft()
                    self._screen.extend(b'\r\nWake failed; draft discarded. Type to retry.\r\n')
                self._kick()

    def _wake_once(self):
        from ccbd.socket_client import CcbdClient

        lease = read_lease(self._lease)
        if lease.get('mount_state') != 'mounted' or lease.get('project_id') != self._project:
            return {}
        # A long runtime path can relocate the socket. Only the supervisor's
        # mounted lease can name that placement, never cwd or a caller's env.
        path = lease.get('socket_path', str(self._lease.with_name('ccbd.sock')))
        if not isinstance(path, str) or not os.path.isabs(path) or '\x00' in path:
            return {}
        return CcbdClient(path, timeout_s=2.0).request('project_residency',
                                                      {'action': 'wake', 'agent': self._actor})


__all__ = ["NativeTerminal"]
