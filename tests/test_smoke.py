"""End-to-end smoke tests: drive the real curses app in a pseudo-terminal
with keystrokes, in --mock mode (no cluster required).

Run from the repo root:
    python3 -m unittest discover -s tests -v
"""

import fcntl
import os
import pty
import select
import shutil
import signal
import struct
import sys
import termios
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "tui", "mtv_tui.py")


class PtySession:
    """Forks the TUI under a pty; records all output for substring matching."""

    def __init__(self, args, cols=130, rows=32, env_extra=None):
        self.buf = bytearray()
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            # child: set window size BEFORE exec so curses sees it immediately
            try:
                fcntl.ioctl(0, termios.TIOCSWINSZ,
                            struct.pack("HHHH", rows, cols, 0, 0))
                env = dict(os.environ)
                env["TERM"] = "xterm-256color"
                env["LINES"] = str(rows)
                env["COLS"] = str(cols)
                if env_extra:
                    env.update(env_extra)
                os.execve(sys.executable, [sys.executable, APP] + args, env)
            except Exception:
                os._exit(127)
        # parent
        self.cols, self.rows = cols, rows

    def read_until(self, pattern, timeout=8.0):
        pat = pattern.encode() if isinstance(pattern, str) else pattern
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pat in self.buf:
                return True
            remaining = deadline - time.time()
            r, _, _ = select.select([self.fd], [], [], max(0.0, min(0.2, remaining)))
            if not r:
                continue
            try:
                chunk = os.read(self.fd, 65536)
            except OSError:
                break
            if not chunk:
                break  # EOF: child died
            self.buf.extend(chunk)
        return pat in self.buf

    def drain(self, seconds=0.5):
        deadline = time.time() + seconds
        while time.time() < deadline:
            r, _, _ = select.select([self.fd], [], [], max(0.0, deadline - time.time()))
            if not r:
                break
            try:
                chunk = os.read(self.fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            self.buf.extend(chunk)

    def send(self, data):
        if isinstance(data, str):
            data = data.encode()
        os.write(self.fd, data)

    def wait_exit(self, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            pid, st = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                return os.waitstatus_to_exitcode(st)
            # keep draining so a chatty child can't block on a full pty buffer
            self.drain(0.05)
        return None

    def terminate(self):
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            os.kill(self.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            os.waitpid(self.pid, 0)
        except ChildProcessError:
            pass


class SmokeTestBase(unittest.TestCase):
    def setUp(self):
        self.sessions = []

    def tearDown(self):
        for s in self.sessions:
            s.terminate()

    def spawn(self, args, **kw):
        s = PtySession(args, **kw)
        self.sessions.append(s)
        return s

    def expect(self, s, pattern, timeout=8.0):
        if not s.read_until(pattern, timeout):
            tail = bytes(s.buf[-800:]).decode("utf-8", "replace")
            self.fail("timed out waiting for %r\n--- last output ---\n%s"
                      % (pattern, tail))

    def expect_absent(self, s, pattern, settle=0.6):
        s.drain(settle)
        pat = pattern.encode() if isinstance(pattern, str) else pattern
        if pat in s.buf:
            tail = bytes(s.buf[-400:]).decode("utf-8", "replace")
            self.fail("unexpectedly saw %r\n--- last output ---\n%s" % (pattern, tail))


@unittest.skipIf(not hasattr(os, "fork"), "needs fork/pty")
class TestMockFlows(SmokeTestBase):
    def test_full_cutover_flow(self):
        """plans -> detail -> select VM -> immediate cutover -> providers ->
        detect -> fix -> quit."""
        s = self.spawn(["--mock"])
        self.expect(s, "MTV Cutover Console")
        self.expect(s, "single-vm-test")
        self.expect(s, "warm-cutover-demo")
        self.expect(s, "cold-migration")

        # open first plan (cursor starts at row 0)
        s.send("\r")
        self.expect(s, "test-vm1")
        self.expect(s, "Completed")
        self.expect(s, "CopyingPaused (50%)")

        # select vm2 (j -> space), then trigger immediate cutover.
        # NB: curses emits only the changed '*' cell as a diff, so the
        # contiguous string "* test-vm2" never appears in the byte stream;
        # anchor on the atomic counter line and the confirm-dialog body.
        s.send("j")
        s.send(" ")
        self.expect(s, "1 VM(s) selected")
        s.send("c")
        self.expect(s, "Cutover now")
        s.send("\r")  # empty time = immediate
        self.expect(s, "Confirm cutover")
        self.expect(s, "VMs: test-vm2")
        s.send("y")
        self.expect(s, "cutover triggered for test-vm2 (immediately)")

        # back to the plans list, then providers view
        s.send("\x1b")
        self.expect(s, "CUTOVER")
        s.send("p")
        self.expect(s, "broken-vcenter")
        self.expect(s, "SECRET")

        # detect.sh (read-only) via 'd'
        s.send("d")
        self.expect(s, "detect.sh result")
        self.expect(s, "broken-vcenter-secret")
        s.send("q")  # close dialog

        # fix.sh via 'f' (confirmation required)
        s.send("f")
        self.expect(s, "Run fix.sh?")
        s.send("y")
        self.expect(s, "Triggering reconcile")
        s.send("q")  # close dialog

        # quit
        s.send("q")
        self.assertEqual(s.wait_exit(), 0)

    def test_start_warm_plan(self):
        s = self.spawn(["--mock"])
        self.expect(s, "MTV Cutover Console")
        s.send("j")  # row 1: warm-cutover-demo
        s.send("S")
        self.expect(s, "Start warm plan 'warm-cutover-demo'")
        s.send("\r")  # empty = server default (+1h)
        self.expect(s, "started plan 'warm-cutover-demo'")
        s.send("q")
        self.assertEqual(s.wait_exit(), 0)

    def test_cold_plan_start_declined(self):
        s = self.spawn(["--mock"])
        self.expect(s, "MTV Cutover Console")
        s.send("jj")  # row 2: cold-migration
        s.send("S")
        self.expect(s, "Start cold plan 'cold-migration'")
        s.send("n")  # decline
        self.expect_absent(s, "started plan 'cold-migration'")
        s.send("q")
        self.assertEqual(s.wait_exit(), 0)

    def test_not_started_status_and_start_guard(self):
        """Unstarted plans render 'NotStarted'; S starts them from the detail
        view; already-started plans are refused in both views."""
        s = self.spawn(["--mock"])
        self.expect(s, "MTV Cutover Console")
        self.expect(s, "NotStarted")  # warm-cutover-demo & cold-migration
        s.send("j")                   # row 1: warm-cutover-demo
        s.send("\r")
        self.expect(s, "STATUS: NotStarted")
        self.expect(s, "Not started yet - press S")
        s.send("S")
        self.expect(s, "Start warm plan 'warm-cutover-demo'")
        s.send("\r")                 # empty = CLI default (+1h)
        self.expect(s, "started plan 'warm-cutover-demo'")
        self.expect(s, "(running)")  # refreshed: migration now exists
        s.send("S")                  # guard: already started
        self.expect(s, "already started")
        s.send("\x1b")               # back to list (cursor at row 0)
        s.send("S")                  # single-vm-test is running
        self.expect(s, "already started")
        s.send("q")
        self.assertEqual(s.wait_exit(), 0)

    def test_help_and_refresh_and_autotide(self):
        s = self.spawn(["--mock"])
        self.expect(s, "MTV Cutover Console")
        s.send("?")
        self.expect(s, "HELP")
        s.send("q")  # close help
        s.send("r")  # manual refresh should not crash
        s.drain(0.3)
        s.send("a")  # toggle auto-refresh off
        self.expect(s, "auto-refresh OFF")
        s.send("q")
        self.assertEqual(s.wait_exit(), 0)

    def test_auto_refresh_ticks_cleanly(self):
        """With --auto-refresh 1, repeated background refreshes must not
        corrupt the screen or raise into the fatal-error path."""
        s = self.spawn(["--mock", "--auto-refresh", "1"])
        self.expect(s, "MTV Cutover Console")
        s.drain(2.5)  # let a couple of ticks fire
        self.expect_absent(s, "INTERNAL ERROR")
        s.send("q")
        self.assertEqual(s.wait_exit(), 0)

    def test_all_namespaces_column(self):
        s = self.spawn(["--mock", "-A"])
        self.expect(s, "MTV Cutover Console")
        self.expect(s, "NAMESPACE")   # extra column header present
        self.expect(s, "single-vm-test")
        s.send("q")
        self.assertEqual(s.wait_exit(), 0)

    def test_terminal_too_small(self):
        s = self.spawn(["--mock"], cols=40, rows=10)
        self.expect(s, "Terminal too small")
        s.send("q")
        self.assertEqual(s.wait_exit(), 0)


@unittest.skipUnless(shutil.which("kubectl"), "needs kubectl")
class TestLiveGracefulFailure(SmokeTestBase):
    def test_no_cluster_shows_error_screen(self):
        """This workstation has no kube context; the live path must degrade to
        a readable error screen instead of crashing."""
        s = self.spawn(["--timeout", "3"], env_extra={"KUBECONFIG": "/nonexistent"})
        self.expect(s, "Cannot reach the cluster", timeout=15.0)
        self.expect(s, "current-context")
        s.send("q")
        self.assertEqual(s.wait_exit(), 0)


if __name__ == "__main__":
    unittest.main()