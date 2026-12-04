"""Pre-lock exposure warnings for co-occurrence and a low projection floor."""

from __future__ import annotations

from ceminidfs.data.availability import (
    SlatePlayer,
    _exposure_text,
    co_occurrence_warnings,
    low_floor_exposure_warnings,
)


def _player(player_id: str, name: str, team: str, pos: str, projection: str) -> SlatePlayer:
    return SlatePlayer(
        player_id=player_id,
        name=name,
        team_raw=team,
        team=team,
        pos=pos,
        salary="5000",
        proj_fd_pts=projection,
        ownership_proj="",
        fd_status="",
    )


def test_co_occurrence_flags_a_cross_team_skill_pair_over_10_percent() -> None:
    chase = _player("1", "Ja'Marr Chase", "CIN", "WR", "22")
    hall = _player("2", "Breece Hall", "NYJ", "RB", "18")
    allen = _player("3", "Braelon Allen", "NYJ", "RB", "12")
    lineups = [
        ["Ja'Marr Chase", "Breece Hall"],
        ["Ja'Marr Chase", "Breece Hall"],
        ["Braelon Allen", "Breece Hall"],
    ]
    from ceminidfs.data.availability import _resolve_lineups

    resolved = _resolve_lineups([chase, hall, allen], lineups)
    warnings = co_occurrence_warnings(resolved, 3)

    assert any("Ja'Marr Chase + Breece Hall in 2/3" in line for line in warnings)
    assert not any("Braelon Allen" in line and "Breece Hall" in line for line in warnings)


def test_low_floor_warns_above_5_percent_and_skips_a_blank_projection() -> None:
    trap = _player("1", "Teagan Quitoriano", "HOU", "TE", "3.20")
    zero = _player("2", "Phil Mafah", "WAS", "RB", "0")
    blank = _player("3", "Unknown Back", "DAL", "RB", "")
    fine = _player("4", "Healthy Star", "KC", "WR", "9.0")
    players = [trap, zero, blank, fine]
    lineups = [
        ["Teagan Quitoriano", "Phil Mafah", "Unknown Back", "Healthy Star"],
        ["Teagan Quitoriano", "Phil Mafah", "Unknown Back", "Healthy Star"],
        ["Unknown Back", "Healthy Star"],
    ]
    from ceminidfs.data.availability import _resolve_lineups

    resolved = _resolve_lineups(players, lineups)
    warnings = low_floor_exposure_warnings(players, resolved, 3)
    text = "\n".join(warnings)

    assert "Teagan Quitoriano projects 3.20 under 8" in text
    assert "Phil Mafah projects 0.00 under 8" in text
    assert "Unknown Back" not in text
    assert "Healthy Star" not in text

    report = _exposure_text(
        "2026-11-29",
        3,
        [],
        [],
        title="exposure summary 2026-11-29",
        pool_players=players,
        lineups=lineups,
    )
    assert "LOW_FLOOR_EXPOSURE: Teagan Quitoriano" in report
    assert "## Co-occurrence" in report
    assert "## Low-floor exposure" in report
