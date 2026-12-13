"""Offline tests for the ESPN roster-gate CSV builder."""

from __future__ import annotations

from pathlib import Path

import pytest

from ceminidfs.cli import build_parser
from ceminidfs.data.availability import (
    _load_qb_starter_file,
    fold_person,
    load_roster_whitelist_keys,
)
from ceminidfs.data.roster_gates import (
    GatePlayer,
    active_whitelist_rows,
    apply_injury_feed,
    depth_chart_qbs,
    fetch_and_write_gates,
    injury_index,
    is_daytime_kickoff,
    is_hard_inactive,
    parse_confirm_qb,
    players_from_roster,
    qb_starter_rows,
    slate_teams_from_scoreboard,
    write_qb_starters_csv,
    write_whitelist_csv,
)


def _player(
    name: str,
    team: str,
    position: str,
    roster_status: str = "active",
    injury_status: str = "",
    injury_date: str = "",
) -> GatePlayer:
    return GatePlayer(
        name=name,
        team=team,
        position=position,
        roster_status=roster_status,
        injury_status=injury_status,
        injury_date=injury_date,
    )


def test_daytime_slate_drops_sunday_night_and_maps_washington() -> None:
    payload = {
        "events": [
            {
                "date": "2026-12-13T18:00Z",
                "competitions": [
                    {
                        "competitors": [
                            {"team": {"abbreviation": "WSH", "id": "28"}},
                            {"team": {"abbreviation": "HOU", "id": "34"}},
                            {"team": {"abbreviation": "LA", "id": "14"}},
                        ]
                    }
                ],
            },
            {
                "date": "2026-12-14T01:20Z",
                "competitions": [
                    {
                        "competitors": [
                            {"team": {"abbreviation": "BUF", "id": "2"}},
                            {"team": {"abbreviation": "GB", "id": "9"}},
                        ]
                    }
                ],
            },
        ]
    }
    assert is_daytime_kickoff("2026-12-13T18:00Z", "2026-12-13")
    assert not is_daytime_kickoff("2026-12-14T01:20Z", "2026-12-13")
    assert slate_teams_from_scoreboard(payload, "2026-12-13") == [
        ("HOU", "34"),
        ("LAR", "14"),
        ("WAS", "28"),
    ]


def test_hard_statuses_leave_the_whitelist_and_questionable_stays() -> None:
    assert is_hard_inactive("practice-squad", "")
    assert is_hard_inactive("active", "Injured Reserve")
    assert is_hard_inactive("active", "Doubtful - Knee")
    assert is_hard_inactive("active", "Out")
    assert is_hard_inactive("suspended", "")
    assert is_hard_inactive("physically-unable-to-perform", "")
    assert is_hard_inactive("non-football-injury", "")
    assert is_hard_inactive("waived", "")
    assert not is_hard_inactive("active", "Questionable")
    assert not is_hard_inactive("day-to-day", "")

    roster = {
        "athletes": [
            {
                "position": "offense",
                "items": [
                    {
                        "displayName": "Dameon Pierce",
                        "position": {"abbreviation": "RB"},
                        "status": {"type": "practice-squad"},
                    },
                    {
                        "displayName": "Joe Mixon",
                        "position": {"abbreviation": "RB"},
                        "status": {"type": "active"},
                        "injuries": [
                            {"status": "Out", "date": "2026-12-01T00:00Z"},
                            {"status": "Injured Reserve", "date": "2026-12-10T00:00Z"},
                        ],
                    },
                    {
                        "displayName": "Tank Dell",
                        "position": {"abbreviation": "WR"},
                        "status": {"type": "active"},
                        "injuries": [
                            {"status": "Out", "date": "2026-12-01T00:00Z"},
                            {"status": "Questionable", "date": "2026-12-13T00:00Z"},
                        ],
                    },
                    {
                        "displayName": "Nico Collins",
                        "position": {"abbreviation": "WR"},
                        "status": {"type": "day-to-day"},
                    },
                ],
            }
        ]
    }
    rows = active_whitelist_rows(players_from_roster(roster, "HOU"))
    names = [row["name"] for row in rows]
    assert names == ["Nico Collins", "Tank Dell"]
    assert rows[0]["team"] == "HOU"
    assert rows[0]["position"] == "WR"


def test_injury_feed_overlays_only_a_newer_status() -> None:
    players = [
        _player("Nick Chubb", "HOU", "RB", injury_status="Questionable", injury_date="2026-12-10"),
        _player("Joe Mixon", "HOU", "RB", injury_date="2026-12-12"),
    ]
    feed = injury_index(
        {
            "injuries": [
                {
                    "athlete": {"displayName": "Nick Chubb"},
                    "status": "Out",
                    "date": "2026-12-13T12:00Z",
                },
                {
                    "athlete": {"displayName": "Joe Mixon"},
                    "status": {"name": "Doubtful"},
                    "date": "2026-12-01T00:00Z",
                },
            ]
        }
    )
    merged = apply_injury_feed(players, feed)
    assert merged[0].injury_status == "Out"
    assert merged[1].injury_status == ""


def test_qb_file_skips_an_injured_qb1_and_confirms_an_override(tmp_path: Path) -> None:
    players = [
        _player("C.J. Stroud", "HOU", "QB", injury_status="Out"),
        _player("Davis Mills", "HOU", "QB"),
        _player("Case Keenum", "HOU", "QB", injury_status="Injured Reserve"),
        _player("Practice Guy", "HOU", "QB", roster_status="practice-squad"),
        _player("Nico Collins", "HOU", "WR"),
    ]
    depth = {
        "HOU": depth_chart_qbs(
            {
                "depthchart": [
                    {
                        "positions": {
                            "qb": {
                                "athletes": [
                                    {"displayName": "C.J. Stroud"},
                                    {"displayName": "Davis Mills"},
                                    {"displayName": "Case Keenum"},
                                ]
                            }
                        }
                    }
                ]
            }
        )
    }
    auto = qb_starter_rows(players, depth)
    assert auto == [
        {
            "Team": "HOU",
            "Starter": "Davis Mills",
            "backups_hard_exclude": "C.J. Stroud|Case Keenum",
            "status": "depth_chart",
        }
    ]
    confirmed = qb_starter_rows(players, depth, parse_confirm_qb(['HOU="C.J. Stroud"']))
    assert confirmed[0]["Starter"] == "C.J. Stroud"
    assert confirmed[0]["status"] == "confirmed"
    assert confirmed[0]["backups_hard_exclude"] == "Case Keenum|Davis Mills"

    questionable = qb_starter_rows(
        [_player("C.J. Stroud", "HOU", "QB", injury_status="Questionable")],
        {"HOU": ["C.J. Stroud"]},
    )
    assert questionable[0]["status"] == "Q"

    whitelist = tmp_path / "active_roster_whitelist_2026-12-13.csv"
    starters = tmp_path / "qb_starters_2026-12-13.csv"
    write_whitelist_csv(whitelist, active_whitelist_rows(players))
    write_qb_starters_csv(starters, confirmed)
    assert whitelist.read_text(encoding="utf-8").splitlines()[0] == "name,team,position"
    assert starters.read_text(encoding="utf-8").splitlines()[0] == (
        "Team,Starter,backups_hard_exclude,status"
    )
    keys = load_roster_whitelist_keys(whitelist)
    assert fold_person("Davis Mills") in keys
    assert fold_person("Nico Collins") in keys
    assert fold_person("C.J. Stroud") not in keys
    assert fold_person("Practice Guy") not in keys
    assert fold_person("Case Keenum") not in keys
    loaded_starters, backups = _load_qb_starter_file(starters)
    assert loaded_starters["HOU"] == fold_person("C.J. Stroud")
    backup_names = {item.name for item in backups}
    assert backup_names == {"Case Keenum", "Davis Mills"}


def test_fetch_gates_parser_and_bad_date_do_not_use_the_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = build_parser().parse_args(
        ["fetch-gates", "--date", "2026-12-13", "--confirm-qb", 'HOU="C.J. Stroud"']
    )
    assert args.date == "2026-12-13"
    assert args.out_dir == Path("dfs-slate")
    assert args.confirm_qb == ['HOU="C.J. Stroud"']
    assert args.handler.__name__ == "_cmd_fetch_gates"

    def boom(url: str, timeout: float = 30.0) -> None:
        raise AssertionError(url)

    monkeypatch.setattr("ceminidfs.data.roster_gates.fetch_json", boom)
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        fetch_and_write_gates("20261213")
