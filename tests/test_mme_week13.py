"""Week 13 pool guards. The full 149-lineup solve stays out of this file."""

from __future__ import annotations

import pandas as pd

from ceminidfs.export.mme_portfolio import fold_name
from ceminidfs.export.mme_week13 import (
    JOIN_GAMES,
    PACKET_HARD_EXCLUDES,
    Q_QB_CAPS,
    _qb_status,
    join_game,
    join_team,
    week13_blocked,
)
from ceminidfs.export.recap_guards import build_opportunity_index


def _index():
    return build_opportunity_index(pd.DataFrame(), pd.DataFrame(), season=2026, before_week=13)


def _row(**kwargs: object) -> dict[str, object]:
    injury = kwargs.pop("injury", "")
    base = {
        "Nickname": "",
        "First Name": "",
        "Last Name": "",
        "Position": "WR",
        "Team": "ATL",
        "Game": "DET@ATL",
        "Salary": 6000,
        "Played": 8,
        "FPPG": 12.0,
        "Injury Indicator": injury,
        "Injury Details": "",
    }
    base.update(kwargs)
    return base


def test_join_folds_jac_and_was() -> None:
    assert join_team("JAC") == "JAX"
    assert join_team("WAS") == "WSH"
    assert join_game("JAC@CHI") == "JAX@CHI"
    assert join_game("WAS@TEN") == "WSH@TEN"
    assert "HOU@PIT" not in JOIN_GAMES
    assert len(JOIN_GAMES) == 11


def test_penix_cap_keeps_the_period_in_jr() -> None:
    key = fold_name("Michael Penix Jr.")
    assert key == "michael penix jr."
    assert Q_QB_CAPS[key] == 10
    assert _qb_status("Michael Penix Jr.") == "Q"


def test_packet_hard_exclude_count_is_27() -> None:
    assert len(PACKET_HARD_EXCLUDES) == 27
    assert "Dyami Brown" in PACKET_HARD_EXCLUDES
    assert "Isiah Pacheco" in PACKET_HARD_EXCLUDES


def test_dyami_brown_and_pacheco_are_blocked() -> None:
    index = _index()
    dyami = _row(
        Nickname="Dyami Brown",
        Position="WR",
        Team="WAS",
        Game="WAS@TEN",
        Salary=4000,
        FPPG=1.7,
        injury="",
    )
    pacheco = _row(
        Nickname="Isiah Pacheco",
        Position="RB",
        Team="DET",
        Game="DET@ATL",
        Salary=4000,
        injury="IR",
    )
    assert week13_blocked(dyami, index) is True
    assert week13_blocked(pacheco, index) is True


def test_saturday_activation_stays_when_the_csv_says_ir() -> None:
    index = _index()
    harvey = _row(
        Nickname="RJ Harvey",
        Position="RB",
        Team="DEN",
        Game="MIA@DEN",
        Salary=5400,
        FPPG=9.15,
        injury="IR",
    )
    assert week13_blocked(harvey, index) is False


def test_backup_qb_is_blocked_and_penix_stays() -> None:
    index = _index()
    mac = _row(
        Nickname="Mac Jones",
        Position="QB",
        Team="SF",
        Game="SF@NYG",
        Salary=6700,
        FPPG=3.4,
        injury="Q",
    )
    penix = _row(
        Nickname="Michael Penix Jr.",
        Position="QB",
        Team="ATL",
        Game="DET@ATL",
        Salary=6700,
        FPPG=13.9,
        injury="Q",
    )
    assert week13_blocked(mac, index) is True
    assert week13_blocked(penix, index) is False


def test_lenient_returner_is_not_dropped() -> None:
    index = _index()
    higgins = _row(
        Nickname="Tee Higgins",
        Position="WR",
        Team="CIN",
        Game="CIN@CLE",
        Salary=7500,
        FPPG=16.5,
        injury="Q",
    )
    assert week13_blocked(higgins, index) is False
