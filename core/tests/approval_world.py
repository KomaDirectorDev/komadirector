"""What the core knows, for tests that build an assistant approval without a running core."""

from __future__ import annotations

from collections.abc import Sequence

from komadirector.assistant import AssistantService
from komadirector.assistant.approval_rules import RULES, Replaces, World
from komadirector.assistant.service import Grant
from komadirector.project.model import Cut, Gap, Project


def world_of(*cuts: str, gaps: Sequence[Gap] = ()) -> World:
    """An open project with these cuts, unnamed, and gaps."""
    return World(Project(version=11, cuts=[Cut(id=c, src=f"cuts/{c}.png") for c in cuts], gaps=list(gaps)))


def issued(service: AssistantService, grant: Grant) -> Grant:
    """`grant` with what it replaces read now, as `request_grant` leaves it.

    With no project open there is nothing to read, and the grant changes nothing.
    """
    covers = RULES[grant.tool].covers
    world = service.approval_world()
    if isinstance(covers, Replaces) and world.project is not None:
        grant.baseline = covers.read(grant.args, world)
    return grant
