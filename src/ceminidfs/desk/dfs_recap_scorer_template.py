"""Weekly recap scorer template.

Copy this file into the desk week folder. Edit I/O only.
D/ST touchdown classification and the G1 blocked-kick weight live in
``ceminidfs.models.scoring``.
"""

from __future__ import annotations

from typing import Any, Mapping

from ceminidfs.models.scoring import dst as score_dst

# The weekly wrapper fills TEAM. Each value is one ESPN summary or one desk record.
TEAM: dict[str, Mapping[str, Any]] = {}


def dst(ab: str) -> tuple[float, str, str]:
    """Return FanDuel D/ST points, the arithmetic note, and the event id."""

    game = TEAM[ab]
    points, note = score_dst(game, ab)
    event_id = str(game.get("eid") or "")
    return points, note, event_id
