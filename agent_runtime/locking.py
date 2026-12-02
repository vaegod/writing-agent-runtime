"""Reentrant advisory file locks shared by local CLI and API processes."""
from contextlib import contextmanager
import os
from pathlib import Path
import threading
import time

_local = threading.local()


class RunBusyError(RuntimeError):
    pass


@contextmanager
def file_lock(path: Path, *, timeout: float = 0.0):
    key = str(path.resolve())
    held = getattr(_local, "held", {})
    if key in held:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    file = path.open("a+b")
    file.seek(0, os.SEEK_END)
    if file.tell() == 0:
        file.write(b"0")
        file.flush()
    deadline = time.monotonic() + timeout
    locked = False
    try:
        while True:
            try:
                file.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RunBusyError("This run is being modified by another worker")
                time.sleep(.01)
        held[key] = file
        _local.held = held
        yield
    finally:
        if locked:
            held.pop(key, None)
            file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(file.fileno(), fcntl.LOCK_UN)
        file.close()
