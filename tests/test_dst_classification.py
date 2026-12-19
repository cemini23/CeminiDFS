"""Week 12 D/ST touchdown classification for event 401873092."""

from __future__ import annotations

import ceminidfs.desk.dfs_recap_scorer_template as template
from ceminidfs.models.scoring import (
    dst,
    fd_dst_points_allowed,
    fd_points,
    is_dst_touchdown,
    is_g1_blocked_kick,
)

# Minimal box for WSH at ARI. The live archive is not rewritten by this test.
EVENT_401873092 = {
    "eid": "401873092",
    "header": {
        "competitions": [
            {
                "competitors": [
                    {
                        "team": {"abbreviation": "ARI", "id": "22"},
                        "score": "17",
                        "homeAway": "home",
                    },
                    {
                        "team": {"abbreviation": "WSH", "id": "28"},
                        "score": "27",
                        "homeAway": "away",
                    },
                ]
            }
        ]
    },
    "boxscore": {
        "teams": [
            {
                "team": {"abbreviation": "WSH"},
                "statistics": [
                    {"name": "interceptions", "displayValue": "1"},
                    {"name": "fumblesLost", "displayValue": "0"},
                    {"name": "interceptions", "displayValue": "1"},
                ],
            },
            {
                "team": {"abbreviation": "ARI"},
                "statistics": [
                    {"name": "interceptions", "displayValue": "4"},
                    {"name": "fumblesLost", "displayValue": "2"},
                    {"name": "interceptions", "displayValue": "4"},
                ],
            },
        ],
        "players": [
            {
                "team": {"abbreviation": "ARI"},
                "statistics": [{"name": "defensive", "keys": ["sacks"], "totals": ["1"]}],
            },
            {
                "team": {"abbreviation": "WSH"},
                "statistics": [{"name": "defensive", "keys": ["sacks"], "totals": ["1"]}],
            },
        ],
    },
    "scoringPlays": [
        {
            "id": "4018730921250",
            "team": {"abbreviation": "ARI"},
            "type": {"text": "Fumble Recovery (Own)"},
            "text": "Tyler Allgeier 13 Yd pass from Josh Johnson (Chad Ryland Kick)",
        },
        {
            "id": "4018730923228",
            "team": {"abbreviation": "WSH"},
            "type": {"text": "Kickoff"},
            "text": "Jordan Magee 24 Yd Fumble Return (Drew Stevens Kick)",
        },
        {
            "id": "4018730921019",
            "team": {"abbreviation": "WSH"},
            "type": {"text": "Rushing Touchdown"},
            "text": "Jacory Croskey-Merritt 5 Yd Rush (Drew Stevens Kick)",
        },
    ],
    "plays": [
        {
            "id": "4018730921677",
            "type": {"text": "Blocked Field Goal"},
            "text": (
                "D.Stevens 34 yard field goal is BLOCKED (D.Stills). "
                "RECOVERED by ARZ-D.Taylor-Demerson."
            ),
            "scoringPlay": False,
            "teamParticipants": [
                {"id": "22", "type": "defense"},
                {"id": "28", "type": "offense"},
            ],
        }
    ],
}

ARI_NOTE = "PA20->1; 1 sack; 1 INT; 0 oppFL; 0 DST TD; 0 saf; 1 blkKick; 0 xpRet"
WSH_NOTE = "PA17->1; 1 sack; 4 INT; 2 oppFL; 1 DST TD; 0 saf; 0 blkKick; 0 xpRet"


def test_own_fumble_is_not_a_dst_td_and_a_kickoff_return_is() -> None:
    own = EVENT_401873092["scoringPlays"][0]
    magee = EVENT_401873092["scoringPlays"][1]
    rush = EVENT_401873092["scoringPlays"][2]
    blocked = EVENT_401873092["plays"][0]

    assert is_dst_touchdown(own) is False
    assert is_dst_touchdown(magee) is True
    assert is_dst_touchdown(rush) is False
    assert is_dst_touchdown(blocked) is False
    assert is_g1_blocked_kick(blocked) is True
    assert is_g1_blocked_kick(magee) is False


def test_event_401873092_dst_points() -> None:
    ari_points, ari_note = dst(EVENT_401873092, "ARI")
    wsh_points, wsh_note = dst(EVENT_401873092, "WSH")

    assert ari_points == 6.00
    assert ari_note == ARI_NOTE
    assert wsh_points == 20.00
    assert wsh_note == WSH_NOTE


def test_template_dst_uses_the_same_rule() -> None:
    template.TEAM = {"ARI": EVENT_401873092, "WSH": EVENT_401873092}

    ari_points, ari_note, ari_event = template.dst("ARI")
    wsh_points, wsh_note, wsh_event = template.dst("WSH")

    assert ari_points == 6.00
    assert ari_note == ARI_NOTE
    assert ari_event == "401873092"
    assert wsh_points == 20.00
    assert wsh_note == WSH_NOTE
    assert wsh_event == "401873092"


def test_g1_blocked_kick_weight_stays_two_points() -> None:
    assert fd_points({"dst_blocked_kick": 1, "dst_defensive_pat": 1}) == 4.0


def _two_team_box(cle_score: int, hou_score: int, scoring: list, plays: list) -> dict:
    return {
        "header": {
            "competitions": [
                {
                    "competitors": [
                        {"team": {"abbreviation": "CLE", "id": "5"}, "score": str(cle_score)},
                        {"team": {"abbreviation": "HOU", "id": "34"}, "score": str(hou_score)},
                    ]
                }
            ]
        },
        "boxscore": {"teams": [], "players": []},
        "scoringPlays": scoring,
        "plays": plays,
    }


def test_blocked_pat_and_extra_point_wordings_score_two() -> None:
    for text in ("PAT blocked", "extra point is BLOCKED"):
        play = {
            "id": "pat-block",
            "team": {"abbreviation": "HOU"},
            "type": {"text": "Extra Point"},
            "text": text,
        }
        game = _two_team_box(10, 7, [], [play])
        points, note = dst(game, "CLE")

        assert is_g1_blocked_kick(play) is True
        assert "1 blkKick" in note
        assert points == fd_dst_points_allowed(7) + 2


def test_opponent_return_td_is_left_out_of_points_allowed() -> None:
    """A 7-point return inside a 21-point final score moves one points-allowed tier."""

    own = {
        "id": "own-td",
        "team": {"abbreviation": "HOU"},
        "type": {"text": "Fumble Recovery (Own)"},
        "text": "Back 4 Yd Rush (Kicker Kick)",
    }
    returned = {
        "id": "return-td",
        "team": {"abbreviation": "HOU"},
        "type": {"text": "Kickoff"},
        "text": "Receiver 90 Yd Kickoff Return (Kicker Kick)",
    }
    game = _two_team_box(0, 21, [own, returned], [])
    points, note = dst(game, "CLE")

    assert is_dst_touchdown(own) is False
    assert is_dst_touchdown(returned) is True
    assert note.startswith("PA14->1")
    assert points == fd_dst_points_allowed(14)


def test_extra_point_return_scores_two_and_not_six() -> None:
    play = {
        "id": "xp-return",
        "team": {"abbreviation": "CLE"},
        "type": {"text": "Extra Point"},
        "text": "extra point is BLOCKED and returned by the defense for a score",
    }
    game = _two_team_box(2, 0, [play], [play])
    points, note = dst(game, "CLE")

    assert is_dst_touchdown(play) is False
    assert "0 DST TD" in note
    assert "1 blkKick" in note
    assert "1 xpRet" in note
    assert points == fd_dst_points_allowed(0) + 2 + 2


def test_return_td_and_blocked_pat_add_five_points() -> None:
    """Week 14 BAL was 5 points short: one tier step of 3 plus a blocked kick."""

    plain = _two_team_box(0, 13, [], [])
    returned = {
        "id": "return-td",
        "team": {"abbreviation": "HOU"},
        "type": {"text": "Kickoff"},
        "text": "Receiver 90 Yd Kickoff Return (Kicker Kick)",
    }
    blocked = {
        "id": "pat-block",
        "team": {"abbreviation": "HOU"},
        "type": {"text": "Extra Point"},
        "text": "PAT blocked",
    }
    rich = _two_team_box(0, 13, [returned], [blocked, returned])

    assert dst(rich, "CLE")[0] - dst(plain, "CLE")[0] == 5
