"""An environment for a test's child process that a failing test does not print."""

from __future__ import annotations


class HiddenEnv(dict[str, str]):
    """Environment variables whose values stay out of reports.

    When a test fails, pytest prints the arguments of the functions on the way, those in `subprocess` too.
    A plain dict would put the whole environment of the machine into the CI log.
    """

    def __repr__(self) -> str:
        """The number of variables only: pytest and `subprocess` errors show this text."""
        return f"<{len(self)} environment variables>"
