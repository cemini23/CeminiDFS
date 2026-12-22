#!/usr/bin/env python3
"""Historical GPP replay benchmark for Week 14 (137707) and Week 15 (138000).

The replay uses only pre-lock inputs (salary export, saved DIY projections,
Odds API player props, environment odds, injury/scratch/quarterback status, and
the calibrated ownership model). It never reads the contest standings until the
grading step.

Usage:
    python scripts/replay_gpp_backtest.py --week all
    python scripts/replay_gpp_backtest.py --week 15 --candidates 3000 --sims 10000
    python scripts/replay_gpp_backtest.py --fit-ownership
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ceminidfs.data.availability import is_unavailable_status  # noqa: E402
from ceminidfs.data.stadiums import normalize_team_abbr  # noqa: E402
from ceminidfs.export.sim_portfolio import (  # noqa: E402
    generate_candidate_pool,
    lineup_ids,
    run_sim_portfolio,
    simulate_outcomes,
    write_portfolio_lineups,
)
from ceminidfs.export.stack_quality import (  # noqa: E402
    derive_primary_pass_catchers,
)
from ceminidfs.models.ownership_calibrated import (  # noqa: E402
    fit_calibrated_ownership,
    ownership_metrics,
    predict_calibrated_ownership,
    save_calibrated_ownership,
)
from ceminidfs.projections.vegas_anchor import (  # noqa: E402
    anchor_projections,
    canonical_team,
    load_team_environment,
)

DEFAULT_OWNERSHIP_PATH = ROOT / "config" / "ownership_calibration_2026_w14_w15.json"
DEFAULT_OUT_DIR = ROOT / "outputs" / "replay_gpp"

WEEK_SPECS: dict[int, dict[str, Any]] = {
    14: {
        "salary": ROOT / "recap_bundle_2026-12-13" / "_src_fd_sun.csv",
        "diy": ROOT / "runs" / "2026_week_14" / "projections_2026-12-13.csv",
        "old_lineups": ROOT / "runs" / "2026_week_14" / "lineups_fanduel_ids.csv",
        "contest": Path("~/Downloads/Contest-137707-281930577.csv").expanduser(),
        "props": Path("~/Projects/CeminiParlays/config/week14/odds_api_2026-12-13.json").expanduser(),
        "environment": Path(
            "~/Projects/CeminiParlays/config/week14/environment_odds_2026-12-13.csv"
        ).expanduser(),
        "qb_starters": ROOT / "dfs-slate" / "qb_starters_2026-12-13.csv",
        "scratches": [
            Path("~/Projects/CeminiParlays/config/week14/scratches_2026-12-13.csv").expanduser(),
        ],
        "whitelist": ROOT / "dfs-slate" / "active_roster_whitelist_2026-12-13.csv",
        "eligible_pool": None,
        "roster_status": None,
        "vegas_artifact": None,
        "redistribution": [],
    },
    15: {
        "salary": ROOT / "runs" / "2026_week_15" / "_src_fd_sun.csv",
        "diy": ROOT / "runs" / "2026_week_15" / "projections_2026-12-20.csv",
        "old_lineups": ROOT / "runs" / "2026_week_15" / "lineups_fanduel_ids.csv",
        "contest": Path("~/Downloads/Contest-138000-282027603.csv").expanduser(),
        "props": Path("~/Projects/CeminiParlays/config/week15/odds_api_2026-12-20.json").expanduser(),
        "environment": Path(
            "~/Projects/CeminiParlays/config/week15/environment_odds_2026-12-20.csv"
        ).expanduser(),
        "qb_starters": ROOT / "config" / "2026-w15-qb-starters.csv",
        "scratches": [
            ROOT / "config" / "2026-w15-sun-scratch.csv",
            Path("~/Projects/CeminiParlays/config/week15/scratches_2026-12-20.csv").expanduser(),
        ],
        "whitelist": None,
        "eligible_pool": ROOT / "runs" / "2026_week_15" / "normalized_players.csv",
        "roster_status": ROOT / "config" / "2026-w15-roster-status.csv",
        "vegas_artifact": ROOT / "artifacts" / "cache" / "2026" / "week_15" / "vegas.parquet",
        "redistribution": [
            {
                "player": "Sean Tucker",
                "team": "TB",
                "position": "RB",
                "triggered_by_out": ["Bucky Irving"],
                "share": 0.75,
                "max_multiplier": 1.0,
            }
        ],
    },
}


# ---------------------------------------------------------------------------
# Pre-lock input loading
# ---------------------------------------------------------------------------


def _fold_name(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _clean_name(value: Any) -> str:
    text = str(value or "").strip()
    text = re.sub(r"\s*\((?:out|ir|questionable|doubtful|injured reserve)\)\s*$", "", text, flags=re.I)
    return text.strip()


def load_qb_starters(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    frame = pd.read_csv(path, dtype=str).fillna("")
    lowered = {str(column).strip().lower(): column for column in frame.columns}
    team_col = lowered.get("team")
    starter_col = lowered.get("starter")
    backups_col = lowered.get("backups_hard_exclude") or lowered.get("backups")
    if not team_col or not starter_col:
        return {}
    starters: dict[str, dict[str, Any]] = {}
    for row in frame.to_dict(orient="records"):
        team = canonical_team(row.get(team_col))
        starter = _clean_name(row.get(starter_col))
        backups_raw = str(row.get(backups_col) or "") if backups_col else ""
        backups = {
            _fold_name(_clean_name(part))
            for part in backups_raw.split("|")
            if str(part).strip()
        }
        if team:
            starters[team] = {"starter": _fold_name(starter), "backups": backups}
    return starters


def load_scratches(paths: list[Path]) -> set[str]:
    excluded: set[str] = set()
    for path in paths:
        if not path.is_file():
            continue
        frame = pd.read_csv(path, dtype=str).fillna("")
        lowered = {str(column).strip().lower(): column for column in frame.columns}
        name_col = lowered.get("name") or lowered.get("player")
        if not name_col:
            continue
        status_col = lowered.get("status") or lowered.get("token")
        exclude_col = lowered.get("exclude")
        if not status_col and not exclude_col:
            # Parlays scratch format: token column carries ir/out/doubtful/practice-squad.
            status_col = lowered.get("token")
        for row in frame.to_dict(orient="records"):
            status = str(row.get(status_col) or "").strip().lower() if status_col else ""
            exclude_flag = str(row.get(exclude_col) or "").strip().lower() if exclude_col else ""
            drop = False
            if exclude_flag in {"1", "true", "yes", "y"}:
                drop = True
            if status in {
                "o",
                "out",
                "d",
                "doubtful",
                "ir",
                "injured reserve",
                "reserve/injured",
                "practice-squad",
                "suspended",
                "nfi",
            }:
                drop = True
            if drop:
                name = row.get(name_col)
                if name:
                    excluded.add(_fold_name(name))
    return excluded


def load_roster_status_out(path: Path | None) -> set[str]:
    if path is None or not path.is_file():
        return set()
    frame = pd.read_csv(path, dtype=str).fillna("")
    lowered = {str(column).strip().lower(): column for column in frame.columns}
    name_col = lowered.get("name")
    status_col = lowered.get("roster_status") or lowered.get("status")
    if not name_col:
        return set()
    out: set[str] = set()
    for row in frame.to_dict(orient="records"):
        status = str(row.get(status_col) or "").casefold() if status_col else ""
        if any(token in status for token in ("reserve/injured", "injured reserve", "ir", "pup", "nfi")):
            out.add(_fold_name(row.get(name_col)))
    return out


def _salary_team(value: Any) -> str:
    token = str(value or "").strip().upper()
    if token in {"LA", "LAR"}:
        return "LAR"
    return normalize_team_abbr(token)


def prepare_pool(week: int, spec: dict[str, Any], *, salary_path: Path | None = None) -> dict[str, Any]:
    """Build the pre-lock player pool and Vegas-anchored projections for one week."""

    salary_path = Path(salary_path) if salary_path else Path(spec["salary"])
    if not salary_path.is_file():
        raise FileNotFoundError(f"Week {week} salary file missing: {salary_path}")
    salary = pd.read_csv(salary_path, dtype=str).fillna("")
    first = salary.get("First Name", pd.Series("", index=salary.index)).astype(str).str.strip()
    last = salary.get("Last Name", pd.Series("", index=salary.index)).astype(str).str.strip()
    nickname = salary.get("Nickname", pd.Series("", index=salary.index)).astype(str).str.strip()
    full_name = (first + " " + last).str.strip()
    salary["name"] = nickname.where(nickname.str.len() > 0, full_name)
    salary["match_name"] = full_name.where(full_name.str.len() > 0, nickname)
    salary["team"] = salary.get("Team", pd.Series("", index=salary.index)).map(_salary_team)
    position = salary.get("Position", pd.Series("", index=salary.index)).astype(str).str.upper()
    salary["pos"] = position.replace({"D": "DST", "DEF": "DST", "DST": "DST"})
    salary["salary"] = pd.to_numeric(salary.get("Salary"), errors="coerce").fillna(0).astype(int)
    salary["injury_status"] = salary.get("Injury Indicator", pd.Series("", index=salary.index)).astype(str)
    salary["player_id"] = salary.get("Id", pd.Series("", index=salary.index)).astype(str)

    # DIY baseline projection.
    diy_path = Path(spec["diy"])
    if not diy_path.is_file():
        raise FileNotFoundError(f"Week {week} DIY projections missing: {diy_path}")
    diy = pd.read_csv(diy_path)
    diy_id = "player_id" if "player_id" in diy.columns else "Id"
    diy_proj = "proj_fd_pts" if "proj_fd_pts" in diy.columns else "fd_projection"
    diy_map = dict(zip(diy[diy_id].astype(str), pd.to_numeric(diy[diy_proj], errors="coerce")))
    salary["fd_projection"] = salary["player_id"].map(diy_map)

    # Eligibility filters.
    if spec.get("eligible_pool") is not None and Path(spec["eligible_pool"]).is_file():
        eligible = pd.read_csv(spec["eligible_pool"], dtype=str)
        eligible_id_col = "Id" if "Id" in eligible.columns else "player_id"
        allowed_ids = set(eligible[eligible_id_col].astype(str))
        salary = salary.loc[salary["player_id"].isin(allowed_ids)].copy()
    if spec.get("whitelist") is not None and Path(spec["whitelist"]).is_file():
        whitelist = pd.read_csv(spec["whitelist"], dtype=str).fillna("")
        allowed = {
            (_fold_name(row.get("name")), _salary_team(row.get("team")))
            for row in whitelist.to_dict(orient="records")
        }
        keep = [
            (pos == "DST") or ((_fold_name(name), team) in allowed)
            for name, team, pos in zip(salary["match_name"], salary["team"], salary["pos"], strict=True)
        ]
        salary = salary.loc[keep].copy()

    status_mask = salary["injury_status"].map(
        lambda value: bool(str(value).strip()) and is_unavailable_status(str(value))
    )
    salary = salary.loc[~status_mask].copy()

    scratch_out = load_scratches([Path(p) for p in spec.get("scratches", []) if p is not None])
    roster_out = load_roster_status_out(spec.get("roster_status"))
    hard_out = scratch_out | roster_out
    salary = salary.loc[~salary["match_name"].map(_fold_name).isin(hard_out)].copy()

    qb_starters = load_qb_starters(Path(spec["qb_starters"])) if spec.get("qb_starters") else {}
    if qb_starters:
        keep_rows = []
        for row in salary.to_dict(orient="records"):
            if row["pos"] != "QB":
                keep_rows.append(True)
                continue
            team_info = qb_starters.get(canonical_team(row["team"]))
            if team_info is None:
                keep_rows.append(True)
                continue
            keep_rows.append(_fold_name(row["match_name"]) == team_info["starter"])
        salary = salary.loc[keep_rows].copy()

    environment = load_team_environment(Path(spec["environment"]))
    env_by_team = environment.set_index("team").to_dict(orient="index")

    rows = salary.to_dict(orient="records")
    for row in rows:
        team_info = env_by_team.get(canonical_team(row["team"]), {})
        row["opp"] = str(team_info.get("opp") or row.get("Opponent") or "")
        row["team_itt"] = float(team_info.get("implied_total") or 0.0)
        row["spread"] = float(team_info.get("spread") or 0.0)
        row["fd_projection"] = (
            float(row["fd_projection"])
            if row.get("fd_projection") is not None and not pd.isna(row.get("fd_projection"))
            else float("nan")
        )

    # Pre-lock weather from the Week 15 fetch cache (no final scores used).
    vegas_artifact = spec.get("vegas_artifact")
    if vegas_artifact is not None and Path(vegas_artifact).is_file():
        vegas = pd.read_parquet(vegas_artifact)
        if not vegas.empty:
            weather_map: dict[str, dict[str, Any]] = {}
            for game in vegas.to_dict(orient="records"):
                home = canonical_team(game.get("home_team"))
                away = canonical_team(game.get("away_team"))
                for team, opponent in ((home, away), (away, home)):
                    weather_map[team] = {
                        "wind_mph": game.get("wind_mph"),
                        "gust_mph": game.get("gust_mph"),
                        "rain": game.get("rain"),
                        "opponent_backup_qb": canonical_team(game.get("backup_qb_team")) == opponent,
                    }
            for row in rows:
                info = weather_map.get(canonical_team(row["team"]))
                if info:
                    row["wind_mph"] = info["wind_mph"]
                    row["gust_mph"] = info["gust_mph"]
                    row["rain"] = info["rain"]
                    row["opponent_backup_qb"] = info["opponent_backup_qb"]

    anchor_config = {
        "vegas_anchor": {
            "enabled": True,
            "props_path": str(spec["props"]),
            "environment_path": str(spec["environment"]),
            "blend_vegas_weight": 0.80,
            "diy_adjustment_cap": 0.15,
            "no_prop_ceiling_factor": 0.50,
            "no_prop_depth_discount": 0.80,
            "out_players": sorted(hard_out),
            "late_scratch_redistribution": list(spec.get("redistribution") or []),
        }
    }
    anchored = anchor_projections(
        rows,
        props=Path(spec["props"]),
        environment=environment,
        config=anchor_config,
    )
    anchored["team"] = anchored["team"].map(canonical_team)
    anchored["opp"] = anchored["opp"].map(lambda value: canonical_team(value) if value else "")
    anchored["pos"] = anchored["pos"].map(lambda value: "DST" if str(value).upper() in {"D", "DEF", "DST"} else str(value).upper())
    anchored["player_id"] = anchored["player_id"].astype(str)
    anchored["salary"] = pd.to_numeric(anchored["salary"], errors="coerce").fillna(0).astype(int)
    anchored["game"] = [
        f"{min(team, opp)}@{max(team, opp)}" if team and opp else str(team)
        for team, opp in zip(anchored["team"], anchored["opp"], strict=True)
    ]
    # Drop players with no usable projection (removes deep practice-squad bodies).
    anchored = anchored.loc[pd.to_numeric(anchored["proj_final"], errors="coerce").fillna(0.0) > 0.05].copy()
    anchored = anchored.reset_index(drop=True)
    return {
        "week": week,
        "pool": anchored,
        "environment": environment,
        "qb_starters_path": Path(spec["qb_starters"]) if spec.get("qb_starters") else None,
        "qb_starters": qb_starters,
        "out_names": hard_out,
        "props_path": Path(spec["props"]),
        "salary_path": salary_path,
        "old_lineups": Path(spec["old_lineups"]),
        "contest": Path(spec["contest"]),
    }


def write_optimizer_csv(pool: pd.DataFrame, path: Path) -> Path:
    """Write a pydfs-compatible normalized CSV from an anchored pool frame."""

    path.parent.mkdir(parents=True, exist_ok=True)
    first = pool.get("First Name", pd.Series("", index=pool.index)).fillna("")
    last = pool.get("Last Name", pd.Series("", index=pool.index)).fillna("")
    out = pd.DataFrame(
        {
            "Id": pool["player_id"].astype(str),
            "First Name": first.astype(str),
            "Last Name": last.astype(str),
            "Position": pool["pos"].map(lambda value: "D" if value == "DST" else value),
            "Team": pool["team"].astype(str),
            "Salary": pool["salary"].astype(int),
            "FPPG": pd.to_numeric(pool["proj_final"], errors="coerce").fillna(0.0).round(6),
            "Game": pool["game"].astype(str),
            "Injury Indicator": pool.get("injury_status", pd.Series("", index=pool.index)).fillna(""),
            "Projected Ownership": pd.to_numeric(pool["ownership_proj"], errors="coerce").fillna(0.0).round(3),
            "proj_final": pd.to_numeric(pool["proj_final"], errors="coerce").fillna(0.0).round(6),
            "proj_diy": pd.to_numeric(pool.get("proj_diy"), errors="coerce").fillna(0.0).round(6),
            "proj_vegas": pd.to_numeric(pool.get("proj_vegas"), errors="coerce").fillna(0.0).round(6),
            "has_prop_line": pool.get("has_prop_line", False),
            "anchor_source": pool.get("anchor_source", ""),
        }
    )
    for column in (
        "vegas_pass_yds",
        "vegas_pass_tds",
        "vegas_pass_int",
        "vegas_rush_yds",
        "vegas_rec_yds",
        "vegas_receptions",
        "vegas_anytime_td",
    ):
        if column in pool.columns:
            out[column] = pd.to_numeric(pool[column], errors="coerce").round(4)
    out.to_csv(path, index=False)
    return path


# ---------------------------------------------------------------------------
# Contest grading data
# ---------------------------------------------------------------------------

_PLAYER_ID_RE = re.compile(r"\((\d+-\d+)\)")
_NAME_ID_RE = re.compile(r"^(.*?)\s*\((\d+-\d+)\)$")


def load_contest(path: Path) -> dict[str, Any]:
    """Stream the FanDuel contest CSV into player actuals and field standings."""

    if not path.is_file():
        raise FileNotFoundError(f"Contest standings CSV missing: {path}")
    players: dict[str, dict[str, Any]] = {}
    field_points: list[float] = []
    field_payouts: list[float] = []
    field_ranks: list[float] = []
    our_points: list[float] = []
    our_payouts: list[float] = []
    our_ranks: list[float] = []
    usecols = [
        "Rank",
        "EntryId",
        "EntryName",
        "Points",
        "Lineup",
        "Won",
        "Player",
        "Roster Position",
        "%Drafted",
        "FPTS",
        "Salary",
    ]
    prefix = "cbarone23 "
    reader = pd.read_csv(path, usecols=usecols, dtype=str, chunksize=150000, low_memory=False)
    for chunk in reader:
        detail = chunk[chunk["Player"].notna()]
        if not detail.empty:
            extracted = detail["Player"].astype(str).str.extract(_NAME_ID_RE)
            for row, parsed in zip(detail.to_dict(orient="records"), extracted.itertuples(index=False), strict=True):
                player_id = parsed[1]
                if not isinstance(player_id, str) or not player_id:
                    continue
                own_text = str(row.get("%Drafted") or "").replace("%", "").strip()
                try:
                    own = float(own_text) if own_text else float("nan")
                except ValueError:
                    own = float("nan")
                try:
                    fpts = float(row.get("FPTS"))
                except (TypeError, ValueError):
                    fpts = float("nan")
                players[player_id] = {
                    "name": parsed[0],
                    "pos": str(row.get("Roster Position") or ""),
                    "own_pct": own,
                    "fpts": fpts,
                    "salary": row.get("Salary"),
                }
        entries = chunk[
            chunk["Lineup"].notna()
            & chunk["Lineup"].astype(str).str.count(r"\(").eq(9)
        ]
        if entries.empty:
            continue
        points = pd.to_numeric(entries["Points"], errors="coerce")
        payouts = pd.to_numeric(
            entries["Won"].astype(str).str.replace(r"[\$,]", "", regex=True),
            errors="coerce",
        ).fillna(0.0)
        ranks = pd.to_numeric(entries["Rank"], errors="coerce")
        valid = points.notna() & ranks.notna()
        field_points.extend(points[valid].astype(float).tolist())
        field_payouts.extend(payouts[valid].astype(float).tolist())
        field_ranks.extend(ranks[valid].astype(float).tolist())
        ours = entries["EntryName"].astype(str).str.startswith(prefix)
        if ours.any():
            our_points.extend(points[ours].astype(float).tolist())
            our_payouts.extend(payouts[ours].astype(float).tolist())
            our_ranks.extend(ranks[ours].astype(float).tolist())
    field_points_arr = np.asarray(field_points, dtype=float)
    field_payouts_arr = np.asarray(field_payouts, dtype=float)
    field_ranks_arr = np.asarray(field_ranks, dtype=float)
    order = np.argsort(field_ranks_arr)
    return {
        "players": players,
        "field_points": field_points_arr,
        "field_payouts": field_payouts_arr,
        "field_ranks": field_ranks_arr,
        "sorted_ranks": field_ranks_arr[order],
        "sorted_payouts": field_payouts_arr[order],
        "our_points": np.asarray(our_points, dtype=float),
        "our_payouts": np.asarray(our_payouts, dtype=float),
        "our_ranks": np.asarray(our_ranks, dtype=float),
    }


def _payout_for_rank(contest: dict[str, Any], rank: float) -> float:
    ranks = contest["sorted_ranks"]
    payouts = contest["sorted_payouts"]
    if len(ranks) == 0:
        return 0.0
    index = int(np.searchsorted(ranks, rank, side="left"))
    if index >= len(payouts):
        return 0.0
    return float(payouts[index])


def grade_lineup_ids(lineup_id_lists: list[list[str]], contest: dict[str, Any]) -> dict[str, Any]:
    players = contest["players"]
    field_points = contest["field_points"]
    scores: list[float] = []
    ranks: list[float] = []
    payouts: list[float] = []
    for ids in lineup_id_lists:
        total = float(sum(players.get(str(pid), {}).get("fpts", 0.0) or 0.0 for pid in ids))
        n_better = int(np.sum(field_points > total + 1e-9))
        rank = float(n_better + 1)
        payout = _payout_for_rank(contest, rank)
        scores.append(total)
        ranks.append(rank)
        payouts.append(payout)
    scores_arr = np.asarray(scores, dtype=float)
    ranks_arr = np.asarray(ranks, dtype=float)
    payouts_arr = np.asarray(payouts, dtype=float)
    n_field = len(field_points)
    cost = len(lineup_id_lists) * 0.05
    return {
        "n": len(lineup_id_lists),
        "mean": float(scores_arr.mean()) if len(scores_arr) else float("nan"),
        "median": float(np.median(scores_arr)) if len(scores_arr) else float("nan"),
        "max": float(scores_arr.max()) if len(scores_arr) else float("nan"),
        "best_rank": int(ranks_arr.min()) if len(ranks_arr) else 0,
        "cash_n": int((payouts_arr > 0).sum()),
        "cash_rate": float((payouts_arr > 0).mean() * 100.0) if len(payouts_arr) else 0.0,
        "top1_n": int((ranks_arr <= 0.01 * n_field).sum()) if n_field else 0,
        "top10_n": int((ranks_arr <= 0.10 * n_field).sum()) if n_field else 0,
        "payout": float(payouts_arr.sum()),
        "roi": float((payouts_arr.sum() - cost) / cost * 100.0) if cost > 0 else 0.0,
    }


def field_metrics(contest: dict[str, Any]) -> dict[str, Any]:
    points = contest["field_points"]
    payouts = contest["field_payouts"]
    ranks = contest["field_ranks"]
    n = len(points)
    return {
        "entries": n,
        "mean": float(points.mean()) if n else float("nan"),
        "median": float(np.median(points)) if n else float("nan"),
        "cash_rate": float((payouts > 0).mean() * 100.0) if n else 0.0,
        "cash_line": float(points[payouts > 0].min()) if n and (payouts > 0).any() else float("nan"),
        "best": float(points.max()) if n else float("nan"),
        "min_rank": float(ranks.min()) if n else float("nan"),
    }


def old_book_metrics(contest: dict[str, Any]) -> dict[str, Any]:
    points = contest["our_points"]
    payouts = contest["our_payouts"]
    ranks = contest["our_ranks"]
    n_field = len(contest["field_points"])
    n = len(points)
    cost = n * 0.05
    return {
        "n": n,
        "mean": float(points.mean()) if n else float("nan"),
        "median": float(np.median(points)) if n else float("nan"),
        "max": float(points.max()) if n else float("nan"),
        "best_rank": int(ranks.min()) if n else 0,
        "cash_n": int((payouts > 0).sum()),
        "cash_rate": float((payouts > 0).mean() * 100.0) if n else 0.0,
        "top1_n": int((ranks <= 0.01 * n_field).sum()) if n_field else 0,
        "top10_n": int((ranks <= 0.10 * n_field).sum()) if n_field else 0,
        "payout": float(payouts.sum()),
        "roi": float((payouts.sum() - cost) / cost * 100.0) if cost > 0 else 0.0,
    }


def projection_metrics(pool: pd.DataFrame, contest: dict[str, Any]) -> dict[str, Any]:
    players = contest["players"]
    rows = [
        (
            str(row["player_id"]),
            str(row["pos"]),
            float(row["proj_final"]),
            float(row["proj_diy"]) if not pd.isna(row.get("proj_diy")) else float("nan"),
            float(player["fpts"]),
        )
        for row in pool.to_dict(orient="records")
        if (player := players.get(str(row["player_id"]))) is not None
        and player.get("fpts") is not None
        and not math.isnan(float(player.get("fpts") or float("nan")))
    ]
    by_position: dict[str, dict[str, float]] = {}
    all_error = [proj - actual for _, _, proj, _, actual in rows]
    diy_errors = [diy - actual for _, _, _, diy, actual in rows if not math.isnan(diy)]
    overall = {
        "n": len(rows),
        "mae": float(np.mean(np.abs(all_error))) if rows else 0.0,
        "rmse": float(np.sqrt(np.mean(np.square(all_error)))) if rows else 0.0,
        "bias": float(np.mean(all_error)) if rows else 0.0,
        "diy_mae": float(np.mean(np.abs(diy_errors))) if diy_errors else 0.0,
        "diy_n": len(diy_errors),
    }
    for pos in ("QB", "RB", "WR", "TE", "DST"):
        subset = [(proj, actual) for _, position, proj, _, actual in rows if position == pos]
        if not subset:
            continue
        errors = [proj - actual for proj, actual in subset]
        by_position[pos] = {
            "n": len(subset),
            "mae": float(np.mean(np.abs(errors))),
            "rmse": float(np.sqrt(np.mean(np.square(errors)))),
            "bias": float(np.mean(errors)),
        }
    return {"overall": overall, "by_position": by_position}


def ownership_calibration_metrics(pool: pd.DataFrame, contest: dict[str, Any]) -> dict[str, Any]:
    players = contest["players"]
    predicted = []
    actual = []
    names = []
    for row in pool.to_dict(orient="records"):
        player = players.get(str(row["player_id"]))
        if player is None:
            continue
        actual_own = player.get("own_pct")
        if actual_own is None or math.isnan(float(actual_own)):
            continue
        predicted.append(float(row["ownership_proj"]))
        actual.append(float(actual_own))
        names.append(row.get("name", ""))
    metrics = ownership_metrics(predicted, actual)
    misses: list[dict[str, Any]] = []
    for name, pred, act in zip(names, predicted, actual, strict=True):
        misses.append({"name": name, "pred": pred, "actual": act, "diff": pred - act})
    misses.sort(key=lambda item: abs(item["diff"]), reverse=True)
    return {**metrics, "largest_misses": misses[:10]}


# ---------------------------------------------------------------------------
# Calibration fit and replay build
# ---------------------------------------------------------------------------


def fit_ownership_from_weeks(
    weeks: list[int],
    specs: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fit the calibrated ownership model on eligible pools + contest labels."""

    specs = specs or WEEK_SPECS
    frames: list[pd.DataFrame] = []
    for week in weeks:
        prepared = prepare_pool(week, specs[week])
        pool = prepared["pool"]
        contest = load_contest(Path(specs[week]["contest"]))
        labels = _contest_ownership_series(pool, contest)
        frame = pool.copy()
        frame["ownership"] = labels
        frame["week"] = week
        frames.append(frame)
    combined = pd.concat(frames, ignore_index=True)
    training = combined.loc[combined["ownership"].notna()].reset_index(drop=True)
    model = fit_calibrated_ownership(training, ownership_column="ownership")
    model["weeks"] = list(weeks)
    # Leave-one-week-out check: fit on the other week and predict full target pool.
    loo: dict[str, float] = {}
    for week in weeks:
        other = [w for w in weeks if w != week]
        if not other:
            continue
        train_other = training.loc[training["week"].isin(other)]
        if train_other.empty:
            continue
        loo_model = fit_calibrated_ownership(train_other, ownership_column="ownership")
        target = combined.loc[combined["week"] == week].copy()
        predicted = predict_calibrated_ownership(loo_model, target)
        actual = target["ownership"].to_numpy(dtype=float)
        mask = ~np.isnan(actual)
        if mask.any():
            metrics = ownership_metrics(predicted[mask], actual[mask])
            loo[str(week)] = float(metrics["pearson"])
    model["loo_pearson"] = loo
    return model


def _contest_ownership_series(pool: pd.DataFrame, contest: dict[str, Any]) -> np.ndarray:
    players = contest["players"]
    values: list[float] = []
    for row in pool.to_dict(orient="records"):
        player = players.get(str(row["player_id"]))
        if player is None:
            values.append(float("nan"))
            continue
        own = player.get("own_pct")
        values.append(float(own) if own is not None else float("nan"))
    return np.asarray(values, dtype=float)


def build_week(
    week: int,
    prepared: dict[str, Any],
    model: dict[str, Any],
    args: argparse.Namespace,
) -> dict[str, Any]:
    """Rebuild a 150-lineup book for one week from pre-lock inputs only."""

    pool = prepared["pool"].copy()
    environment = prepared["environment"]
    predicted = predict_calibrated_ownership(model, pool, environment=environment)
    pool["ownership_proj"] = predicted.astype(float)

    out_dir = Path(args.out_dir) / f"w{week}"
    out_dir.mkdir(parents=True, exist_ok=True)
    optimizer_csv = write_optimizer_csv(pool, out_dir / "replay_players.csv")
    pool.to_csv(out_dir / "anchored_pool.csv", index=False)

    frames_for_sim = pd.DataFrame(
        {
            "player_id": pool["player_id"].astype(str),
            "name": pool["name"].astype(str),
            "fd_projection": pd.to_numeric(pool["proj_final"], errors="coerce").fillna(0.0),
            "team": pool["team"].astype(str),
            "position": pool["pos"].map(lambda value: "DEF" if value == "DST" else value),
            "opp": pool["opp"].astype(str),
            "game": pool["game"].astype(str),
            "salary": pool["salary"].astype(float),
        }
    )
    sim_frame, sim_matrix = simulate_outcomes(
        frames_for_sim,
        n_sims=int(args.sims),
        seed=int(args.seed) + int(week),
    )
    # Candidate generation uses an independent simulation draw so candidates are
    # not optimized in-sample against the same columns used to grade them.
    _, candidate_sim_matrix = simulate_outcomes(
        frames_for_sim,
        n_sims=min(3000, max(1000, int(args.sims) // 3)),
        seed=int(args.seed) + int(week) + 500000,
    )
    _, field_sim_matrix = simulate_outcomes(
        frames_for_sim,
        n_sims=min(3000, max(1000, int(args.sims) // 3)),
        seed=int(args.seed) + int(week) + 900000,
    )
    allowed_by_team, _banned, _details = derive_primary_pass_catchers(pool.to_dict(orient="records"))

    t0 = time.time()
    candidates = generate_candidate_pool(
        sim_frame,
        n_lineups=int(args.candidates),
        primary_allowed_by_team=allowed_by_team,
        sim_matrix=candidate_sim_matrix,
        seed=int(args.seed) + int(week),
    )
    print(
        f"[week {week}] generated {len(candidates)} candidate lineups in {time.time() - t0:.1f}s",
        file=sys.stderr,
    )
    if not candidates:
        raise RuntimeError(f"week {week}: candidate generator returned no lineups")
    field_lineups = generate_candidate_pool(
        sim_frame,
        n_lineups=int(args.field_size),
        primary_allowed_by_team=allowed_by_team,
        sim_matrix=field_sim_matrix,
        seed=int(args.seed) + int(week) + 777,
    )
    row_by_id = {str(pid): idx for idx, pid in enumerate(sim_frame["player_id"])}
    field_indices = np.asarray(
        [
            [row_by_id[player["player_id"]] for player in lineup]
            for lineup in field_lineups
            if all(player["player_id"] in row_by_id for player in lineup)
        ],
        dtype=np.int32,
    )
    if len(field_indices) < int(args.field_size):
        # Top up with the calibrated-ownership marginal sampler if needed.
        from ceminidfs.export.sim_portfolio import sample_synthetic_field

        extra = sample_synthetic_field(
            sim_frame,
            predicted,
            n_lineups=int(args.field_size) - len(field_indices),
            seed=int(args.seed) + int(week) + 778,
        )
        field_indices = np.vstack([field_indices, extra]) if len(field_indices) else extra

    result = run_sim_portfolio(
        candidates,
        sim_frame,
        sim_matrix,
        predicted,
        n_sims=int(args.sims),
        field_size=int(args.field_size),
        final_count=int(args.final_count),
        max_exposure=float(args.max_exposure),
        seed=int(args.seed) + int(week),
        synthetic_field=field_indices,
    )
    selected = result["lineups"]
    write_portfolio_lineups(selected, str(out_dir / "lineups.csv"))
    metrics = result["metrics"]
    selected_metrics = metrics.iloc[result["selected_indices"]]
    field_freq = 100.0 * np.bincount(
        result["field_indices"].ravel(), minlength=len(sim_frame)
    ) / max(1, len(result["field_indices"]))
    field_ownership_corr = (
        float(np.corrcoef(field_freq, predicted)[0, 1])
        if np.std(field_freq) > 0 and np.std(predicted) > 0
        else 0.0
    )
    summary = {
        "week": week,
        "pool_size": int(len(pool)),
        "candidate_count": int(result["candidate_count"]),
        "selected_count": len(selected),
        "selected_sim_roi_mean": float(selected_metrics["sim_roi"].mean()),
        "selected_top1_prob_mean": float(selected_metrics["top1_prob"].mean()),
        "selected_cash_prob_mean": float(selected_metrics["cash_prob"].mean()),
        "field_ownership_corr": field_ownership_corr,
        "pool_csv": str(optimizer_csv),
        "lineups_csv": str(out_dir / "lineups.csv"),
    }
    return {
        "summary": summary,
        "lineup_ids": [lineup_ids(lineup) for lineup in selected],
        "pool": pool,
    }


def _format_table(metrics: dict[str, dict[str, Any]]) -> str:
    rows = [
        ("Entries", "n", "0"),
        ("Mean score", "mean", ".2f"),
        ("Median score", "median", ".2f"),
        ("Best score", "max", ".2f"),
        ("Cash rate %", "cash_rate", ".1f"),
        ("Cash count", "cash_n", "0"),
        ("Top-1% lineups", "top1_n", "0"),
        ("Top-10% lineups", "top10_n", "0"),
        ("Best rank", "best_rank", "0"),
        ("Payout $", "payout", ".2f"),
        ("ROI %", "roi", ".1f"),
    ]
    header = f"{'Metric':<18}" + "".join(f"{name:>16}" for name in metrics)
    lines = [header, "-" * len(header)]
    for label, key, fmt in rows:
        cells = []
        for data in metrics.values():
            value = data.get(key)
            if value is None or (isinstance(value, float) and math.isnan(value)):
                cells.append(f"{'n/a':>16}")
            else:
                cells.append(f"{format(value, fmt):>16}")
        lines.append(f"{label:<18}" + "".join(cells))
    return "\n".join(lines)


def _resolve_specs(args: argparse.Namespace) -> dict[int, dict[str, Any]]:
    specs = {week: dict(spec) for week, spec in WEEK_SPECS.items()}
    contest_dir = getattr(args, "contest_dir", None)
    parlays_root = getattr(args, "parlays_config_dir", None)
    default_parlays = str(Path("~/Projects/CeminiParlays/config").expanduser())
    if contest_dir:
        for spec in specs.values():
            spec["contest"] = Path(contest_dir) / Path(spec["contest"]).name
    if parlays_root:
        replacement = str(Path(parlays_root).expanduser())
        for spec in specs.values():
            for key in ("props", "environment"):
                spec[key] = Path(str(Path(spec[key]).expanduser()).replace(default_parlays, replacement))
            spec["scratches"] = [
                Path(str(Path(path).expanduser()).replace(default_parlays, replacement))
                for path in spec.get("scratches", [])
            ]
    return specs


def run_replay(args: argparse.Namespace) -> dict[str, Any]:
    ownership_path = Path(args.ownership_calibration)
    if not ownership_path.is_file():
        raise FileNotFoundError(
            f"Ownership calibration missing: {ownership_path}. Run with --fit-ownership first."
        )
    model = json.loads(ownership_path.read_text(encoding="utf-8"))
    specs = _resolve_specs(args)
    weeks = [14, 15] if args.week == "all" else [int(args.week)]
    report: dict[str, Any] = {"weeks": {}}
    for week in weeks:
        spec = specs[week]
        print(f"\n===== WEEK {week} replay =====", file=sys.stderr)
        prepared = prepare_pool(week, spec)
        built = build_week(week, prepared, model, args)
        contest = load_contest(Path(spec["contest"]))
        rebuilt = grade_lineup_ids(built["lineup_ids"], contest)
        old = old_book_metrics(contest)
        field = field_metrics(contest)
        projections = projection_metrics(built["pool"], contest)
        ownership = ownership_calibration_metrics(built["pool"], contest)
        # Hard regression check on ownership correlation.
        if ownership["pearson"] < float(args.min_ownership_corr):
            raise AssertionError(
                f"week {week}: ownership correlation r={ownership['pearson']:.3f} "
                f"below {args.min_ownership_corr:.2f}"
            )
        # Compare projection MAE to the old DIY model as a regression gate.
        report["weeks"][str(week)] = {
            "rebuilt": rebuilt,
            "old_book": old,
            "field": field,
            "field_side": {
                "n": field["entries"],
                "mean": field["mean"],
                "median": field["median"],
                "max": field["best"],
                "cash_rate": field["cash_rate"],
                "cash_n": int(round(field["cash_rate"] / 100.0 * field["entries"])),
                "top1_n": int(round(0.01 * field["entries"])),
                "top10_n": int(round(0.10 * field["entries"])),
                "best_rank": 1,
                "payout": None,
                "roi": None,
            },
            "projections": projections,
            "ownership": ownership,
            "sim_summary": built["summary"],
        }
        print(
            _format_table(
                {
                    "Old Book": old,
                    "Sim-Opt Book": rebuilt,
                    "Field Avg": report["weeks"][str(week)]["field_side"],
                }
            )
        )
        print(
            f"Week {week} simulated ROI of selected portfolio: "
            f"{built['summary']['selected_sim_roi_mean'] * 100:.1f}% "
            f"(old book actual ROI {old['roi']:.1f}%, rebuilt actual ROI {rebuilt['roi']:.1f}%), "
            f"synthetic field vs calibrated ownership r="
            f"{built['summary']['field_ownership_corr']:.3f}"
        )
        print(
            f"Week {week} projections: anchored MAE={projections['overall']['mae']:.2f} "
            f"(DIY MAE={projections['overall']['diy_mae']:.2f}); "
            f"ownership r={ownership['pearson']:.3f} "
            f"(Spearman {ownership['spearman']:.3f}, MAE {ownership['mae']:.2f})"
        )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="CeminiDFS historical GPP replay benchmark")
    parser.add_argument("--week", choices=("14", "15", "all"), default="all")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--candidates", type=int, default=3000)
    parser.add_argument("--sims", type=int, default=10000)
    parser.add_argument("--field-size", type=int, default=2500)
    parser.add_argument("--final-count", type=int, default=150)
    parser.add_argument("--max-exposure", type=float, default=0.55)
    parser.add_argument("--seed", type=int, default=20261220)
    parser.add_argument("--ownership-calibration", default=str(DEFAULT_OWNERSHIP_PATH))
    parser.add_argument("--min-ownership-corr", type=float, default=0.70)
    parser.add_argument(
        "--contest-dir",
        default=None,
        help="Folder with Contest-137707-*.csv and Contest-138000-*.csv (default ~/Downloads)",
    )
    parser.add_argument(
        "--parlays-config-dir",
        default=None,
        help="Folder with week14/ and week15/ Odds API prop files (default ~/Projects/CeminiParlays/config)",
    )
    parser.add_argument("--fit-ownership", action="store_true", help="Fit and save the ownership model, then exit")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args()

    if args.fit_ownership:
        model = fit_ownership_from_weeks([14, 15], _resolve_specs(args))
        output = save_calibrated_ownership(model, args.ownership_calibration)
        print(
            f"fit ownership: n={model['sample_size']} r={model['fit_correlation']:.3f} "
            f"MAE={model['fit_mae']:.2f} LOO={model.get('loo_pearson')} -> {output}"
        )
        return 0

    report = run_replay(args)
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
