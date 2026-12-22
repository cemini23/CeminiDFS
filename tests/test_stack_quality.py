"""Primary pass-catcher stack quality tests."""

from __future__ import annotations

import pytest

from ceminidfs.export.stack_quality import (
    derive_primary_pass_catchers,
    lineup_stack_violation,
)


def _row(name, team, pos, *, salary=5000, proj=10.0, rec=0.0, rec_yds=0.0, rush=0.0, own=5.0):
    return {
        "name": name,
        "team": team,
        "pos": pos,
        "salary": salary,
        "fd_projection": proj,
        "vegas_receptions": rec,
        "vegas_rec_yds": rec_yds,
        "vegas_rush_yds": rush,
        "Projected Ownership": own,
    }


def test_primary_pass_catchers_are_top_two_wrs_te1_and_rb1():
    rows = [
        _row("QB One", "CAR", "QB", proj=20.0),
        _row("WR A", "CAR", "WR", rec=5.0, rec_yds=60.0, own=10.0),
        _row("WR B", "CAR", "WR", rec=4.0, rec_yds=50.0, own=8.0),
        _row("WR C", "CAR", "WR", rec=2.0, rec_yds=20.0, own=3.0),
        _row("TE Starter", "CAR", "TE", rec=4.0, rec_yds=40.0, own=8.0),
        _row("TE Backup", "CAR", "TE", rec=1.0, rec_yds=8.0, own=0.3),
        _row("RB Starter", "CAR", "RB", rec=2.0, rec_yds=15.0, rush=70.0, own=20.0),
        _row("RB Backup", "CAR", "RB", rec=0.5, rec_yds=2.0, rush=20.0, own=2.0),
    ]

    allowed, banned, details = derive_primary_pass_catchers(rows)

    assert {"wr a", "wr b", "te starter", "rb starter"} <= allowed["CAR"]
    assert "wr c" not in allowed["CAR"]
    assert "te backup" not in allowed["CAR"]
    assert "rb backup" not in allowed["CAR"]
    assert "te backup" in banned
    assert any(item["name"] == "WR A" and item["role"] == "WR1" for item in details)


def test_low_ownership_primary_and_low_volume_te_are_not_allowed():
    rows = [
        _row("QB One", "ARI", "QB", proj=18.0),
        _row("WR Chalk", "ARI", "WR", rec=5.0, rec_yds=60.0, own=15.0),
        _row("WR Ghost", "ARI", "WR", rec=4.5, rec_yds=55.0, own=0.4),
        _row("TE Low", "ARI", "TE", rec=1.0, rec_yds=6.0, own=2.0),
    ]

    allowed, banned, _details = derive_primary_pass_catchers(rows)

    assert "wr ghost" not in allowed.get("ARI", set())
    assert "te low" not in allowed.get("ARI", set())
    assert "wr ghost" not in banned
    assert "te low" in banned


def test_lineup_stack_violation_requires_primary_partner():
    allowed = {"CAR": {"wr a", "wr b", "te starter", "rb starter"}}
    good = [
        {"name": "QB One", "team": "CAR", "pos": "QB"},
        {"name": "WR A", "team": "CAR", "pos": "WR"},
        {"name": "WR C", "team": "CAR", "pos": "WR"},
    ]
    bad = [
        {"name": "QB One", "team": "CAR", "pos": "QB"},
        {"name": "WR C", "team": "CAR", "pos": "WR"},
        {"name": "TE Backup", "team": "CAR", "pos": "TE"},
    ]
    assert lineup_stack_violation(good, allowed, required=1) is None
    assert lineup_stack_violation(bad, allowed, required=1) is not None


def test_pydfs_stack_rule_blocks_backup_te_partner(tmp_path):
    pytest.importorskip("pydfs_lineup_optimizer")
    from pathlib import Path

    from ceminidfs.export.normalize import normalize_csv
    from ceminidfs.export.optimize import generate_lineups

    salary = Path(__file__).resolve().parent / "fixtures" / "synthetic_fd_slate.csv"
    players = tmp_path / "players.csv"
    normalize_csv(salary, players, site="fanduel")
    lineups = generate_lineups(
        players,
        site="fanduel",
        count=1,
        stacks=["qb:3"],
        max_exposure=1.0,
        min_salary=0,
    )
    assert lineups
    primary = {
        "KC": {"rashee rice", "marquise brown", "travis kelce"},
        "BUF": {"stefon diggs", "khalil shakir", "dalton kincaid"},
    }
    for lineup in lineups:
        qbs = [p for p in lineup.players if "QB" in p.positions]
        qb = qbs[0]
        partners = [
            p
            for p in lineup.players
            if p.team == qb.team
            and p is not qb
            and set(p.positions) & {"WR", "TE"}
            and " ".join(p.full_name.lower().split()) in primary.get(qb.team, set())
        ]
        assert len(partners) >= 2
