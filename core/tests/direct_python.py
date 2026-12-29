"""Starts the tests' own Python processes without the launcher of the virtual environment.

On Windows the `python.exe` of a virtual environment only starts the base Python again: two processes for each
start. `PYTHON` is that base Python. The launcher tells it which environment it stands for with the variable
`LAUNCHER_ENV`. Importing this module sets the same variable here, so a child started with `PYTHON` has the
environment's packages, `sys.prefix` and `sys.executable` (`test_direct_python.py`). `multiprocessing` starts
its children the same way.

- The child takes the variable out of its own environment. A process that starts `PYTHON` in turn imports this
  module itself, as `recorded_core.py` and `fake_acp_agent.py` do.
- Only for processes that a test starts by itself. What the product starts (`sys.executable`) goes through the
  launcher as before, which sets the variable for its own child.
- The variable stays set in the test process (and in a `recorded_core.py`), so a plain base Python started
  from there, for example by a plugin's own `python` setting, takes itself for the tests' environment; the
  `python.exe` of any virtual environment sets the variable again and is not affected.
- Without a virtual environment, or elsewhere than on Windows, `PYTHON` is `sys.executable`.
"""

from __future__ import annotations

import os
import sys

LAUNCHER_ENV = "__PYVENV_LAUNCHER__"


def _direct() -> str:
    if sys.platform != "win32" or sys.prefix == sys.base_prefix:
        return sys.executable
    os.environ[LAUNCHER_ENV] = sys.executable
    return str(sys._base_executable)  # type: ignore[attr-defined]


PYTHON = _direct()
"""The Python for `subprocess` and for agent commands in tests."""
