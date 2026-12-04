"""Week 12 D/ST touchdown classification for event 401873092."""

from __future__ import annotations

import ceminidfs.desk.dfs_recap_scorer_template as template
from ceminidfs.models.scoring import dst, fd_points, is_dst_touchdown, is_g1_blocked_kick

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

ARI_NOTE = "PA27->0; 1 sack; 1 INT; 0 oppFL; 0 DST TD; 0 saf; 1 blkKick"
WSH_NOTE = "PA17->1; 1 sack; 4 INT; 2 oppFL; 1 DST TD; 0 saf; 0 blkKick"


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

    assert ari_points == 5.00
    assert ari_note == ARI_NOTE
    assert wsh_points == 20.00
    assert wsh_note == WSH_NOTE


def test_template_dst_uses_the_same_rule() -> None:
    template.TEAM = {"ARI": EVENT_401873092, "WSH": EVENT_401873092}

    ari_points, ari_note, ari_event = template.dst("ARI")
    wsh_points, wsh_note, wsh_event = template.dst("WSH")

    assert ari_points == 5.00
    assert ari_note == ARI_NOTE
    assert ari_event == "401873092"
    assert wsh_points == 20.00
    assert wsh_note == WSH_NOTE
    assert wsh_event == "401873092"


def test_g1_blocked_kick_weight_stays_two_points() -> None:
    assert fd_points({"dst_blocked_kick": 1, "dst_defensive_pat": 1}) == 4.0
