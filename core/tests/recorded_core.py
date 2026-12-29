"""Runs `komadirector` for a test so that its threads can be read from outside.

`python recorded_core.py serve` is `python -m komadirector serve` plus one watcher thread. The folder named
by `KOMADIRECTOR_TEST_RECORD` is how the test talks to it (`core_record.py`):

- a file `dump` makes the watcher write the stack of every thread to `stacks.txt`;
- while a file `hold` exists, an image attached to an assistant message is not finished: it stands for a
  request that is slow or never answers. The file `held` says that the core is in that step.
- while a file `blank-negative` exists, the fake prompt plugin drafts a blank negative prompt;
- while a file `no-intent` exists, the fake generate plugin does not say that it uses the intent.

The scripted agent (`fake_acp_agent.py`) uses the same folder through `record_agent`, with the files
`dump-agent`, `stacks-agent.txt`, `hold-agent` and `held-agent`: it is held before its first answer.

The core itself has no such switch: this file is for tests only.
"""

from __future__ import annotations

import contextlib
import faulthandler
import os
import runpy
import sys
import threading
import time
from pathlib import Path
from typing import Any

import direct_python  # noqa: F401  (lets this core start the scripted agent with `PYTHON`)

RECORD_ENV = "KOMADIRECTOR_TEST_RECORD"


def watch(folder: Path, who: str = "") -> None:
    """Write the stacks whenever the test asks; runs until the process ends."""
    partial = folder / f"stacks{who}.partial"
    while True:
        # Windows can refuse a file for a moment (a scanner, the test's own handle): the next round tries
        # again, because `dump` goes last.
        with contextlib.suppress(OSError):
            if (folder / f"dump{who}").exists():
                with partial.open("w", encoding="utf-8") as out:
                    faulthandler.dump_traceback(file=out, all_threads=True)
                partial.replace(folder / f"stacks{who}.txt")  # complete once the test sees it
                (folder / f"dump{who}").unlink()
        time.sleep(0.2)


def record_agent() -> None:
    """Let the test read the threads of the scripted agent too, when it runs under a recorded core."""
    if folder := os.environ.get(RECORD_ENV):
        threading.Thread(
            target=watch, args=(Path(folder), "-agent"), name="test-stack-watcher", daemon=True
        ).start()


def hold_agent() -> None:
    """Let the test hold back the agent's first answer with the file `hold-agent`."""
    folder = os.environ.get(RECORD_ENV)
    while folder and Path(folder, "hold-agent").exists():
        Path(folder, "held-agent").touch()
        time.sleep(0.05)


def hold_images(folder: Path) -> None:
    """Let the test hold back the image step of a message with the file `hold`."""
    from komadirector.assistant import service

    real = service._image_block

    def held_image_block(path: Path) -> Any:
        while (folder / "hold").exists():
            (folder / "held").touch()
            time.sleep(0.05)
        return real(path)

    service._image_block = held_image_block


def blank_negative(folder: Path) -> None:
    """Let the test have the fake prompt plugin answer without a negative prompt of use."""
    from komadirector_fake.prompt import FakeTemplate

    real = FakeTemplate.run

    def run(self: FakeTemplate, *args: Any) -> Any:
        result = real(self, *args)
        if (folder / "blank-negative").exists():
            result = result.model_copy(update={"data": {**result.data, "negative_prompt": "  \n"}})
        return result

    FakeTemplate.run = run  # type: ignore[method-assign,assignment]


def no_intent(folder: Path) -> None:
    """Let the test have a generate plugin without the capability `intent`."""
    from komadirector_fake.generate import FakeBlend

    real = FakeBlend.capabilities

    def capabilities(self: FakeBlend) -> frozenset[str]:
        return real - {"intent"} if (folder / "no-intent").exists() else real

    FakeBlend.capabilities = property(capabilities)  # type: ignore[assignment]


if __name__ == "__main__":
    # As with `-m`: the current folder comes first, not the tests' own.
    sys.path[0] = os.getcwd()
    record = Path(os.environ[RECORD_ENV])
    hold_images(record)
    blank_negative(record)
    no_intent(record)
    threading.Thread(target=watch, args=(record,), name="test-stack-watcher", daemon=True).start()
    runpy.run_module("komadirector", run_name="__main__", alter_sys=True)
