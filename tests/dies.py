"""A death midway through a write, for the tests that every file that matters is
written whole: whatever does the writing, the kernel stops it."""
import logging
import os
import resource
import signal


def kill_midway():
    """From here on the kernel kills this process at the first byte past the
    eighth of any file it writes. Only inside dies()."""
    signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
    resource.setrlimit(resource.RLIMIT_FSIZE, (8, 8))


def dies(call, armed=True):
    """Run call() in a fork of this process, which kill_midway() has to kill:
    at once, or (armed=False) where call() itself asks for it."""
    pid = os.fork()
    if pid == 0:
        try:
            logging.disable(logging.CRITICAL)  # a line to a log file is a write too
            if armed:
                kill_midway()
            call()
        finally:
            os._exit(0)
    status = os.waitpid(pid, 0)[1]
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGXFSZ, 'it never got as far as that write'
