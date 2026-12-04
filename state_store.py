"""Standard-library file transactions shared by the local processes."""
import errno
import functools
import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager

_locks = {}
_locks_guard = threading.Lock()


@contextmanager
def file_lock(path, timeout=120):
    """Hold a thread/process lock. OS releases it even after a process crash.

    Keep the lock file in place: removing it could create two independent locks.
    Callers must not recursively acquire the same path.
    """
    path = os.path.normcase(os.path.abspath(path))
    with _locks_guard:
        local = _locks.setdefault(path, threading.Lock())
    deadline = time.monotonic() + timeout
    if not local.acquire(timeout=max(0, timeout)):
        raise TimeoutError(f"State is busy: {os.path.basename(path)}")
    try:
        with open(path, "a+b") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            acquired = False
            try:
                while not acquired:
                    try:
                        handle.seek(0)
                        if os.name == "nt":
                            import msvcrt
                            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                    except OSError as exc:
                        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                            raise
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"State is busy: {os.path.basename(path)}") from exc
                        time.sleep(0.05)
                yield
            finally:
                if acquired:
                    handle.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        local.release()


def state_locked(path_variable):
    """Serialize a complete read/modify/write operation, including side effects."""
    def decorate(function):
        @functools.wraps(function)
        def wrapped(*args, **kwargs):
            path = function.__globals__[path_variable]
            with file_lock(path + ".lock"):
                return function(*args, **kwargs)
        return wrapped
    return decorate


def atomic_json(path, value):
    """Publish complete JSON with a unique temporary file on the same volume.

    Use file_lock around read/modify/write transactions to avoid lost updates.
    """
    path = os.path.abspath(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                         dir=os.path.dirname(path),
                                         prefix="." + os.path.basename(path) + ".",
                                         suffix=".tmp", delete=False) as handle:
            temporary = handle.name
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
