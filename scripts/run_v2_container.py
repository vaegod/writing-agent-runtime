"""Keep one V2 worker and one Uvicorn process under the same container lifecycle."""

from __future__ import annotations

from signal import SIGINT, SIGTERM, signal
from subprocess import Popen, TimeoutExpired
import sys
from time import monotonic, sleep


def main() -> int:
    stopping = False

    def request_stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal(SIGINT, request_stop)
    signal(SIGTERM, request_stop)
    commands = {
        "worker": [sys.executable, "-m", "agent_runtime.v2.worker"],
        "api": [sys.executable, "-m", "uvicorn", "agent_runtime.v2.api:app",
                "--host", "0.0.0.0", "--port", "8000"],
    }
    children: dict[str, Popen] = {}
    try:
        for name, command in commands.items():
            if stopping:
                return 0
            children[name] = Popen(command)
        while not stopping:
            for name, child in children.items():
                status = child.poll()
                if status is not None and not stopping:
                    print(f"{name} exited with status {status}", file=sys.stderr, flush=True)
                    return status if status > 0 else 1
            sleep(0.25)
        return 0
    finally:
        for child in children.values():
            if child.poll() is None:
                child.terminate()
        deadline = monotonic() + 8
        for child in children.values():
            try:
                child.wait(timeout=max(0, deadline - monotonic()))
            except TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    raise SystemExit(main())
