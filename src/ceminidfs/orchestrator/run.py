from __future__ import annotations

import csv
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

import pandas as pd

from ceminidfs.manifest import RunManifest, config_sha256, git_commit
from ceminidfs.orchestrator.validate import validate_lineups_csv

try:
    from ceminidfs.pipeline.project import project_week
except ImportError:  # pragma: no cover - defensive for partial installs
    project_week = None  # type: ignore[assignment]


STAGE_ORDER = ("fetch", "project", "normalize", "optimize")


def run_pipeline(
    season: int,
    week: int,
    salary_path: str | Path,
    stages: str | Iterable[str],
    config: Mapping[str, Any] | None = None,
) -> Path:
    """Run the requested CeminiDFS stages and write a JSON manifest."""
    cfg = dict(config or {})
    # A test may inject a play-by-play frame. It is not a manifest field.
    participation_pbp = cfg.pop("participation_pbp", None)
    if not cfg.get("salary_path"):
        cfg["salary_path"] = str(Path(salary_path))
    selected_stages = _parse_stages(stages)
    work_dir = Path(cfg.get("work_dir", Path("runs") / f"{season}_week_{week}"))
    work_dir.mkdir(parents=True, exist_ok=True)

    run_id = f"{season}_week_{week}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    manifest = RunManifest(
        run_id=run_id,
        git_commit=git_commit(),
        config_sha256=config_sha256(cfg),
        input_artifacts={
            "season": season,
            "week": week,
            "salary_path": str(Path(salary_path)),
            "stages": selected_stages,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "artifacts": {},
        },
    )
    manifest_path = work_dir / "manifest.json"
    manifest.write(manifest_path)

    canonical_csv: Path | None = None
    normalized_csv = work_dir / "normalized_players.csv"
    lineups_csv = work_dir / "lineups.csv"
    stage_config = {**cfg, "work_dir": work_dir, "season": season, "week": week}
    if participation_pbp is not None:
        stage_config["participation_pbp"] = participation_pbp
    if "optimize" in selected_stages and not stage_config.get("team_spreads"):
        # An odds failure must not stop the solve. The RB cap then stays off.
        try:
            from ceminidfs.data.vegas import (
                build_week_vegas,
                load_team_spreads,
                team_spreads_from_frame,
            )

            odds_path = stage_config.get("environment_odds")
            if odds_path:
                stage_config["team_spreads"] = load_team_spreads(odds_path)
            elif stage_config.get("fetch_vegas_spreads"):
                stage_config["team_spreads"] = team_spreads_from_frame(
                    build_week_vegas(season, week)
                )
        except Exception:
            stage_config["team_spreads"] = {}

    # Copy the salary file before normalize or the solve. A failed copy stops the run.
    if "optimize" in selected_stages:
        from ceminidfs.export.recap_guards import prelock_salary_archive

        prelock_salary_archive(
            salary_path,
            season=int(season),
            week=int(week),
            work_dir=work_dir,
            slate_date=cfg.get("slate_date"),
            fixture_id=cfg.get("fixture_id"),
            recap_root=cfg.get("recap_root", "/workspace/dfs-recap"),
        )

    try:
        if "fetch" in selected_stages:
            artifact = _run_fetch(season, week, stage_config)
            manifest.record_artifact("fetch", artifact)
            manifest.record_stage("fetch", "complete")
            manifest.write(manifest_path)

        if "project" in selected_stages:
            if project_week is None:
                raise RuntimeError("Projection stage unavailable: ceminidfs.pipeline.project missing")
            canonical_csv = project_week(season, week, salary_path, stage_config)
            manifest.record_artifact("canonical_csv", canonical_csv)
            manifest.record_stage("project", "complete")
            manifest.write(manifest_path)

        if "normalize" in selected_stages:
            if canonical_csv is None:
                canonical_csv = _resolve_canonical_csv(work_dir, season, week)
            _reject_salary_canonical(canonical_csv, salary_path)
            normalized_csv = _run_normalize(
                canonical_csv,
                normalized_csv,
                site=str(cfg.get("site", "fanduel")),
                config=stage_config,
            )
            manifest.record_artifact("normalized_csv", normalized_csv)
            manifest.record_stage("normalize", "complete")
            manifest.write(manifest_path)

        if "optimize" in selected_stages:
            expected_count = int(cfg.get("count", 150))
            lineups_csv = _run_optimize(
                normalized_csv,
                lineups_csv,
                expected_count,
                stage_config,
            )
            validation = validate_lineups_csv(
                lineups_csv,
                site=str(cfg.get("site", "fanduel")),
                expected_count=expected_count,
                players_csv=normalized_csv,
            )
            manifest.record_artifact("lineups_csv", lineups_csv)
            from ceminidfs.export.optimize import fanduel_artifact_paths

            upload_path, ids_path = fanduel_artifact_paths(lineups_csv)
            if upload_path.is_file():
                manifest.record_artifact("lineups_fanduel_upload_csv", upload_path)
            if ids_path.is_file():
                manifest.record_artifact("lineups_fanduel_ids_csv", ids_path)
            projection_mode = str(cfg.get("projection_mode", "auto")).lower()
            manifest.input_artifacts.update(
                {
                    "lineup_count": validation["lineup_count"],
                    "lineup_validation": validation,
                    "projection_mode": projection_mode,
                    "projection_source": _projection_source(projection_mode, work_dir),
                }
            )
            manifest.record_stage("optimize", "complete")
            manifest.write(manifest_path)

        manifest.record_stage("pipeline", "complete")
        manifest.write(manifest_path)
        return manifest_path
    except Exception:
        manifest.record_stage("pipeline", "failed")
        manifest.write(manifest_path)
        raise


def _parse_stages(stages: str | Iterable[str]) -> list[str]:
    if isinstance(stages, str):
        requested = [part.strip() for part in stages.split(",") if part.strip()]
    else:
        requested = [str(part).strip() for part in stages if str(part).strip()]

    if not requested or requested == ["all"] or "all" in requested:
        return list(STAGE_ORDER)

    unknown = [stage for stage in requested if stage not in STAGE_ORDER]
    if unknown:
        raise ValueError(f"Unknown stage(s): {', '.join(unknown)}")

    selected = [stage for stage in STAGE_ORDER if stage in requested]
    if "optimize" in selected and "normalize" not in selected:
        optimize_idx = selected.index("optimize")
        selected.insert(optimize_idx, "normalize")
    return selected


def _projection_source(projection_mode: str, work_dir: Path) -> str:
    if projection_mode == "diy":
        return "diy"
    if projection_mode == "fppg":
        return "fppg"
    if (work_dir / "player_projection_base.parquet").is_file():
        return "diy"
    return "fppg"


def _run_fetch(season: int, week: int, config: Mapping[str, Any]) -> Path:
    allow_stub = bool(config.get("allow_stub", False))

    try:
        from ceminidfs.pipeline.fetch import fetch_week

        return Path(fetch_week(season=season, week=week, config=config))
    except ImportError as exc:
        if allow_stub:
            return _write_fetch_stub(season, week, config)
        raise RuntimeError(
            "Fetch stage requires nflreadpy. Install with: pip install ceminidfs[data]"
        ) from exc
    except Exception:
        if not allow_stub:
            raise
        return _write_fetch_stub(season, week, config)


def _resolve_canonical_csv(work_dir: Path, season: int, week: int) -> Path:
    """Find this week's model file. Never return another week or the salary CSV."""

    preferred_name = f"canonical_projections_{season}_w{week}.csv"
    preferred = work_dir / preferred_name
    if preferred.is_file():
        return preferred
    others = sorted(
        path.name
        for path in work_dir.glob("canonical_projections_*.csv")
        if path.is_file()
    )
    if others:
        raise FileNotFoundError(
            f"Missing {preferred_name} in {work_dir}. "
            f"Refusing to use another canonical file: {', '.join(others)}."
        )
    raise FileNotFoundError(
        f"No canonical projections CSV in {work_dir}. Expected {preferred_name}."
    )


def _reject_salary_canonical(canonical: Path, salary_path: str | Path) -> None:
    """Raise when normalize would read the FanDuel salary file."""

    if canonical.resolve() == Path(salary_path).resolve():
        raise ValueError(
            f"Refusing to normalize the salary CSV {canonical}. "
            "The run pipeline requires a canonical projections file."
        )


@dataclass(frozen=True)
class _RoleGatePlan:
    week: int
    skip: bool
    names: set[str]


def _role_gate_plan(config: Mapping[str, Any]) -> _RoleGatePlan | None:
    """Load prior-week touches. Return None when this call is not a week run.

    ``allow_stub`` skips the gate. Week 1 has no prior week. A missing
    play-by-play cache raises before normalize writes the pool.
    """

    if config.get("week") is None or config.get("season") is None:
        return None
    week = int(config["week"])
    if bool(config.get("allow_stub")):
        return _RoleGatePlan(week=week, skip=True, names=set())
    if week <= 1:
        return _RoleGatePlan(week=week, skip=False, names=set())

    pbp = config.get("participation_pbp")
    if pbp is None:
        from ceminidfs.pipeline.backtest import load_season_pbp

        pbp = load_season_pbp(int(config["season"]))
    from ceminidfs.export.pool_guards import names_with_participation

    names = names_with_participation(pbp, through_week=week - 1)
    return _RoleGatePlan(week=week, skip=False, names=names)


def _apply_role_gate_file(output_path: Path, plan: _RoleGatePlan) -> None:
    """Filter the normalized pool. A skipped gate logs and leaves the file."""

    if plan.skip:
        print(
            f"role gate: skipped (allow_stub); floor=1 touch in weeks 1..{plan.week - 1}",
            file=sys.stderr,
        )
        return

    from ceminidfs.export.pool_guards import apply_participation_gate

    with output_path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        fieldnames = list(reader.fieldnames or [])
        rows = [dict(row) for row in reader]
    if not fieldnames:
        raise ValueError(f"normalized pool has no header: {output_path}")
    kept = apply_participation_gate(rows, plan.names, week=plan.week)
    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in kept:
            writer.writerow({key: row.get(key, "") for key in fieldnames})


def _run_normalize(input_path: Path, output_path: Path, site: str, config: Mapping[str, Any]) -> Path:
    from ceminidfs.export.normalize import normalize_csv

    plan = _role_gate_plan(config)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    normalize_csv(input_path, output_path, site=site)
    if plan is not None:
        _apply_role_gate_file(output_path, plan)
    return output_path


def _friday_trend_force_names(input_path: Path, config: Mapping[str, Any]) -> list[str]:
    """Return display names that get a lineup floor for this week.

    The rule is Friday limited or full practice, plus a touch last week,
    plus salary at or above the trend floor. A miss on any part stays
    eligible when the player is still in the pool. An empty season or week
    skips the rule.
    """

    season = config.get("season")
    week = config.get("week")
    if season is None or week is None:
        return []
    from ceminidfs.export.pool_guards import (
        is_questionable_row,
        load_friday_trend_keys,
        split_trend_names_by_salary,
    )

    keys = load_friday_trend_keys(int(season), int(week))
    frame = pd.read_csv(input_path)
    questionable = [
        row for row in frame.to_dict(orient="records") if is_questionable_row(row)
    ]
    forced, eligible = split_trend_names_by_salary(questionable, keys)
    print(
        f"trend include: force={len(forced)} eligible_only={len(eligible)} "
        f"from {len(keys)} Friday names",
        file=sys.stderr,
    )
    if forced:
        print("trend include force: " + ", ".join(sorted(forced)), file=sys.stderr)
    if eligible:
        print("trend include eligible only: " + ", ".join(sorted(eligible)), file=sys.stderr)
    return forced


def _run_optimize(input_path: Path, output_path: Path, count: int, config: Mapping[str, Any]) -> Path:
    from ceminidfs.data.availability import (
        assert_lineups_clean,
        build_prelock_gate,
        finish_lineup_outputs,
        format_questionable_warning,
        overlay_diy_projections,
        using_solver_csv,
    )
    from ceminidfs.export.exposure_tiers import fragility_settings
    from ceminidfs.export.optimize import optimize_lineups

    output_path.parent.mkdir(parents=True, exist_ok=True)
    salary_path = Path(str(config.get("salary_path") or input_path))
    fragility = fragility_settings(config)
    gate = build_prelock_gate(
        salary_path,
        scratch_csv=config.get("scratch_csv"),
        qb_starters_csv=config.get("qb_starters_csv"),
        roster_whitelist_csv=config.get("roster_whitelist_csv"),
        roster_status_csv=config.get("roster_status_csv"),
        exclude_players=config.get("exclude_players"),
        questionable_policy=str(config.get("include_questionable_policy") or "keep"),
        slate_date=config.get("slate_date"),
        lineup_path=output_path,
        unproven_qb_teams=_team_list(fragility.get("unproven_qb_teams")),
        severe_weather_teams=_team_list(fragility.get("severe_weather_teams")),
        thin_team_share=float(config.get("thin_team_exposure_floor", 0.10) or 0.10),
        questionable_dnp_cap=float(fragility.get("questionable_dnp_cap", 0.08)),
    )
    print(format_questionable_warning(gate))
    with using_solver_csv(input_path, gate) as solver_path:
        build_kwargs = _optimize_build_kwargs(config)
        build_kwargs.update(_fragility_build_kwargs(gate, config))
        trend_names = _friday_trend_force_names(solver_path, config)
        if trend_names:
            build_kwargs["friday_trend_keys"] = trend_names
        if _portfolio_selection_enabled(config):
            from ceminidfs.export.sim_portfolio import run_portfolio_from_csv

            run_portfolio_from_csv(
                solver_path,
                output_path,
                count=count,
                config=config,
                stacks=list(config.get("stacks") or []),
            )
        elif _sim_rerank_enabled(config):
            from ceminidfs.export.sim_rerank import optimize_with_sim_rerank

            rerank_cfg = _sim_rerank_config(config)
            sim_matrix, player_index = _load_or_build_sim_rerank_inputs(input_path, config)
            mode = str(rerank_cfg.get("mode", "ceiling") or "ceiling")
            ownership_lookup = None
            ownership_penalty = float(rerank_cfg.get("ownership_penalty", 0.0) or 0.0)
            if ownership_penalty > 0 or mode == "leverage":
                from ceminidfs.export.sim_rerank import build_ownership_lookup

                ownership_lookup = build_ownership_lookup(input_path)
            optimize_with_sim_rerank(
                csv_path=solver_path,
                out_path=output_path,
                sim_matrix=sim_matrix,
                player_index=player_index,
                candidates=int(rerank_cfg.get("candidates", config.get("candidates", 2000))),
                final=int(rerank_cfg.get("final_count", config.get("final_count", count))),
                site=str(config.get("site", "fanduel")),
                quantile=float(rerank_cfg.get("quantile", 0.85)),
                mode=mode,
                ownership_lookup=ownership_lookup,
                ownership_penalty=ownership_penalty,
                **build_kwargs,
                **_review_report_kwargs(config),
            )
        else:
            optimize_lineups(
                csv_path=solver_path,
                out_path=output_path,
                site=str(config.get("site", "fanduel")),
                count=count,
                **build_kwargs,
                **_review_report_kwargs(config),
            )
    legacy_archive = config.get("archive_dir")
    recap_dir = _recap_bundle_dir(config, gate)
    archive_dir = recap_dir or (Path(str(legacy_archive)) if legacy_archive else None)
    exposure_caps: dict[str, str] = {}
    role_flag_cells: dict[str, str] = {}
    tier_rows: list[dict[str, str]] = []
    role_cliff_rows: list[dict[str, str]] = []
    if archive_dir is not None:
        exposure_caps, role_flag_cells, tier_rows, role_cliff_rows = _recap_maps(
            gate, config, input_path
        )
    overlay_diy_projections(gate, input_path)
    _projections, _report, summary = finish_lineup_outputs(
        gate,
        salary_csv=salary_path,
        lineups_csv=output_path,
        output_dir=output_path.parent,
        archive_dir=archive_dir,
        archive_lineups_csv=_upload_lineups_path(output_path),
        exposure_caps=exposure_caps,
        role_flags=role_flag_cells,
        tier_rows=tier_rows,
        role_cliff_rows=role_cliff_rows,
    )
    if recap_dir is not None:
        _assert_recap_bundle(recap_dir, gate.slate_date, strict=True)
        from ceminidfs.export.prelock_bundle import mirror_bundle

        mirrored = mirror_bundle(recap_dir, gate.slate_date)
        if mirrored is not None:
            print(f"mirrored recap bundle: {mirrored}", file=sys.stderr)
    elif archive_dir is not None:
        _assert_recap_bundle(archive_dir, gate.slate_date, strict=False)
    print(summary)
    assert_lineups_clean(output_path, gate)
    _publish_slate_fade(config, salary_path, output_path)
    return output_path


def _publish_slate_fade(
    config: Mapping[str, Any],
    salary_path: Path,
    lineups_path: Path,
) -> None:
    """Write fade-coverage markdown and CSV after the salary file and the book exist."""

    if config.get("season") is None or config.get("week") is None:
        return
    if not salary_path.is_file() or not lineups_path.is_file():
        return
    from ceminidfs.pipeline.fade_coverage import fade_output_dirs, publish_week_fade

    written = publish_week_fade(
        int(config["season"]),
        int(config["week"]),
        salary_path,
        lineups_path,
        fade_output_dirs(lineups_path),
    )
    for path in written:
        print(f"wrote {path}", file=sys.stderr)


def _recap_bundle_dir(config: Mapping[str, Any], gate: Any) -> Path | None:
    explicit = config.get("recap_bundle_dir")
    if explicit:
        return Path(str(explicit))
    if config.get("recap_bundle_default"):
        return Path("outputs") / f"recap_bundle_{gate.slate_date}"
    return None


def _upload_lineups_path(lineups_csv: Path) -> Path:
    from ceminidfs.export.optimize import fanduel_artifact_paths

    upload, _ids = fanduel_artifact_paths(lineups_csv)
    return upload if upload.is_file() else lineups_csv


def _recap_maps(
    gate: Any,
    config: Mapping[str, Any],
    input_path: Path,
) -> tuple[dict[str, str], dict[str, str], list[dict[str, str]], list[dict[str, str]]]:
    """Return projection cells and report rows for the recap bundle."""

    from ceminidfs.data.availability import is_questionable_status
    from ceminidfs.export.build_gates import name_key
    from ceminidfs.export.exposure_tiers import (
        exposure_cap_map,
        exposure_tier_config,
        fragility_caps_for_players,
        fragility_settings,
        override_caps,
        position_caps_from_config,
        tighten_exposure_map,
    )
    from ceminidfs.export.optimize import role_flags_from_csv

    flags_by_name = role_flags_from_csv(input_path)
    caps: dict[str, float] = {}
    reasons: dict[str, str] = {}
    if exposure_tier_config(config) is not None:
        caps, reasons = exposure_cap_map(
            gate.players,
            config=config,
            spreads=config.get("team_spreads") or {},
            role_flags=flags_by_name,
        )
        fragility = fragility_settings(config)
        fragility_caps = fragility_caps_for_players(
            gate.players,
            config,
            unproven_teams=_team_list(fragility.get("unproven_qb_teams")),
            weather_teams=_team_list(fragility.get("severe_weather_teams")),
        )
        tighten_exposure_map(
            caps,
            reasons,
            gate.players,
            position_caps=position_caps_from_config(config),
            fragility_caps=fragility_caps,
        )
        for key, cap in override_caps(config).items():
            caps[key] = float(cap)
            reasons[key] = "override"
    id_caps: dict[str, str] = {}
    id_flags: dict[str, str] = {}
    tier_rows: list[dict[str, str]] = []
    role_cliff_rows: list[dict[str, str]] = []
    for player in gate.players:
        key = name_key(player.name)
        if key in caps:
            cell = f"{caps[key]:.2f}"
            id_caps[player.player_id] = cell
            tier_rows.append(
                {
                    "name": player.name,
                    "team": player.team,
                    "pos": player.pos,
                    "salary": player.salary,
                    "cap": cell,
                    "reason": reasons.get(key, ""),
                }
            )
        flag = flags_by_name.get(key, "")
        if flag:
            id_flags[player.player_id] = flag
        if flag or is_questionable_status(player.effective_status):
            role_cliff_rows.append(
                {
                    "name": player.name,
                    "team": player.team,
                    "pos": player.pos,
                    "salary": player.salary,
                    "injury_status": player.effective_status,
                    "role_flags": flag,
                }
            )
    return id_caps, id_flags, tier_rows, role_cliff_rows


def _assert_recap_bundle(bundle_dir: Path, slate_date: str, *, strict: bool = False) -> None:
    required = [
        bundle_dir / "_src_fd_sun.csv",
        bundle_dir / "_src_lineups.csv",
        bundle_dir / f"projections_{slate_date}.csv",
        bundle_dir / f"exposure_report_{slate_date}.md",
    ]
    if strict:
        required.append(bundle_dir / f"prelock_roster_snapshot_{slate_date}.csv")
    for path in required:
        if not path.is_file() or path.stat().st_size == 0:
            raise RuntimeError(f"recap bundle file missing or empty: {path}")
    if not strict:
        return
    from ceminidfs.export.prelock_bundle import bundle_issues, bundle_ok, format_check_report

    issues = bundle_issues(bundle_dir, slate_date)
    print(format_check_report(issues), file=sys.stderr)
    if not bundle_ok(issues):
        failed = [
            f"check {letter}: {message}"
            for letter, message in issues.items()
            if message
        ]
        raise RuntimeError("prelock bundle check failed: " + "; ".join(failed))


def _team_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, Mapping):
        return [str(item).strip() for item in value.keys() if str(item).strip()]
    return [str(item).strip() for item in value if str(item).strip()]


def _fragility_build_kwargs(gate: Any, config: Mapping[str, Any]) -> dict[str, Any]:
    """Return position and fragility caps for the solver.

    Salary tiers stay off unless the profile enables them. These caps are a
    separate minimum. An explicit player override still wins inside the solver.
    """

    from ceminidfs.export.exposure_tiers import (
        fragility_caps_for_players,
        position_caps_from_config,
    )

    kwargs: dict[str, Any] = {}
    positions = position_caps_from_config(config)
    if positions:
        kwargs["position_caps"] = positions
    caps = fragility_caps_for_players(
        gate.players,
        config,
        unproven_teams=gate.unproven_qb_teams,
        weather_teams=gate.severe_weather_teams,
    )
    if caps:
        kwargs["fragility_caps"] = caps
    return kwargs


def _optimize_build_kwargs(config: Mapping[str, Any]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    stacks = config.get("stacks")
    if stacks:
        kwargs["stacks"] = list(stacks)
    locks = config.get("locks")
    if locks:
        kwargs["locks"] = list(locks)
    excludes = config.get("excludes")
    if excludes:
        kwargs["excludes"] = list(excludes)
    if config.get("max_exposure") is not None:
        kwargs["max_exposure"] = config.get("max_exposure")
    thin_wr = config.get("thin_wr_exposure", 0.15)
    if thin_wr is not None:
        kwargs["thin_wr_cap"] = float(thin_wr)
    if config.get("max_team_exposure") is not None:
        kwargs["max_team_exposure"] = config.get("max_team_exposure")
    if config.get("min_salary") is not None:
        kwargs["min_salary"] = config.get("min_salary")
    if config.get("max_repeating_players") is not None:
        kwargs["max_repeating_players"] = config.get("max_repeating_players")
    if config.get("uniques") is not None:
        kwargs["uniques"] = config.get("uniques")
    if config.get("no_offense_vs_dst"):
        kwargs["no_offense_vs_dst"] = True
    if config.get("one_rb_per_team"):
        kwargs["one_rb_per_team"] = True
    if config.get("projection_floor") is not None:
        kwargs["projection_floor"] = config.get("projection_floor")
    if config.get("min_skill_pool") is not None:
        kwargs["min_skill_pool"] = int(config.get("min_skill_pool"))
    keep_team_dart = config.get("keep_team_dart")
    if keep_team_dart:
        kwargs["keep_team_dart"] = float(keep_team_dart)
    soft_fade = config.get("soft_fade")
    if soft_fade:
        kwargs["soft_fade"] = dict(soft_fade)
    player_soft_fade = config.get("player_soft_fade")
    if player_soft_fade:
        kwargs["player_soft_fade"] = list(player_soft_fade)
    open_qb_teams = config.get("open_qb_teams")
    if open_qb_teams:
        kwargs["open_qb_teams"] = list(open_qb_teams)
    gates = config.get("gates")
    if gates:
        kwargs["gates"] = dict(gates)
    overrides = config.get("fppg_overrides")
    if overrides:
        kwargs["fppg_overrides"] = dict(overrides)
    exposure_tiers = config.get("exposure_tiers")
    if isinstance(exposure_tiers, Mapping) and exposure_tiers.get("enabled"):
        kwargs["exposure_config"] = dict(exposure_tiers)
    spreads = config.get("team_spreads")
    if spreads:
        kwargs["team_spreads"] = dict(spreads)
    return kwargs


def _review_report_kwargs(config: Mapping[str, Any]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if config.get("flag_wr_triples"):
        kwargs["flag_wr_triples"] = True
    if config.get("late_swap_audit"):
        kwargs["late_swap_audit"] = True
    if config.get("ownership_fade_report"):
        kwargs["ownership_fade_report"] = True
    if config.get("ownership_calibration"):
        kwargs["ownership_calibration"] = config.get("ownership_calibration")
    if config.get("flag_duplicate_cores"):
        kwargs["flag_duplicate_cores"] = True
    if config.get("dart_ceiling_report"):
        kwargs["dart_ceiling_report"] = True
    if config.get("flag_qb_starter"):
        kwargs["flag_qb_starter"] = True
    if config.get("flag_stack_concentration"):
        kwargs["flag_stack_concentration"] = True
    if config.get("flag_correlated_pairs"):
        kwargs["flag_correlated_pairs"] = True
    if config.get("defense_context_report"):
        kwargs["defense_context_report"] = True
    if config.get("projection_bands"):
        kwargs["projection_bands"] = True
    if config.get("environment"):
        kwargs["environment"] = config.get("environment")
    if config.get("season") is not None:
        kwargs["season"] = config.get("season")
    if config.get("week") is not None:
        kwargs["week"] = config.get("week")
    return kwargs


def _sim_rerank_enabled(config: Mapping[str, Any]) -> bool:
    rerank_cfg = config.get("sim_rerank", {})
    if isinstance(rerank_cfg, Mapping):
        return bool(rerank_cfg.get("enabled"))
    return bool(rerank_cfg)


def _portfolio_selection_enabled(config: Mapping[str, Any]) -> bool:
    """Return True when the simulation portfolio selector owns lineup choice."""

    rerank_cfg = _sim_rerank_config(config)
    mode = str(rerank_cfg.get("mode", "") or "").strip().lower()
    if mode == "portfolio":
        return True
    nested = rerank_cfg.get("portfolio_selection")
    if isinstance(nested, Mapping):
        return bool(nested.get("enabled"))
    return bool(nested)


def _sim_rerank_config(config: Mapping[str, Any]) -> Mapping[str, Any]:
    rerank_cfg = config.get("sim_rerank", {})
    return rerank_cfg if isinstance(rerank_cfg, Mapping) else {}


def _load_or_build_sim_rerank_inputs(
    normalized_csv: Path,
    config: Mapping[str, Any],
) -> tuple[Any, dict[str, int]]:
    from ceminidfs.export.sim_rerank import build_player_index
    from ceminidfs.models.simulate import simulate_fd_points

    saved = _load_saved_sim_matrix(normalized_csv, config)
    if saved is not None:
        return saved

    source = _canonical_for_sim(config) or normalized_csv
    sim_rows = _simulation_rows(pd.read_csv(source))
    if not sim_rows:
        raise ValueError(f"no simulation-ready player rows found in {source}")

    rerank_cfg = _sim_rerank_config(config)
    simulate_cfg = config.get("simulate", {})
    if not isinstance(simulate_cfg, Mapping):
        simulate_cfg = {}
    n_iterations = int(
        rerank_cfg.get(
            "n_iterations",
            simulate_cfg.get("n_iterations", config.get("simulation_iterations", 5000)),
        )
    )
    seed = rerank_cfg.get("seed", simulate_cfg.get("seed", config.get("simulation_seed")))
    method = str(simulate_cfg.get("method", config.get("simulation_method", "team_shock")))
    sim_matrix = simulate_fd_points(
        pd.DataFrame(sim_rows),
        n_iterations=n_iterations,
        seed=int(seed) if seed is not None else None,
        method=method,
        config=config,
    )
    return sim_matrix, build_player_index(sim_rows)


def _load_saved_sim_matrix(
    normalized_csv: Path,
    config: Mapping[str, Any],
) -> tuple[Any, dict[str, int]] | None:
    from ceminidfs.export.sim_rerank import build_player_index

    work_dir = Path(config.get("work_dir", "."))
    candidates = [
        config.get("sim_matrix_path"),
        work_dir / "simulation.parquet",
        work_dir / "sim_matrix.parquet",
    ]
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        if not path.is_file():
            continue
        frame = pd.read_parquet(path)
        numeric = frame.select_dtypes(include="number")
        if numeric.empty:
            raise ValueError(f"simulation parquet has no numeric matrix columns: {path}")
        name_columns = ("name", "Name", "player_name", "Player Name", "Nickname", "First Name")
        if any(column in frame.columns for column in name_columns):
            player_index = build_player_index(frame.to_dict("records"))
        else:
            raise ValueError(
                f"simulation parquet must include a player name column for sim rerank: {path}"
            )
        return numeric.to_numpy(dtype=float), player_index
    return None


def _canonical_for_sim(config: Mapping[str, Any]) -> Path | None:
    """Return this week's model file for sim rerank.

    An explicit ``canonical_path`` wins. A different week's canonical file
    raises. An empty folder returns ``None`` so the caller can use the
    normalized pool.
    """

    configured = config.get("canonical_path")
    if configured and Path(configured).is_file():
        return Path(configured)

    work_dir = Path(config.get("work_dir", "."))
    season = config.get("season")
    week = config.get("week")
    if season is None or week is None:
        others = sorted(
            path.name
            for path in work_dir.glob("canonical_projections_*.csv")
            if path.is_file()
        )
        if others:
            raise FileNotFoundError(
                f"sim rerank needs season and week to choose a canonical file in {work_dir}. "
                f"Refusing to use another canonical file: {', '.join(others)}."
            )
        return None
    try:
        return _resolve_canonical_csv(work_dir, int(season), int(week))
    except FileNotFoundError as exc:
        if "Refusing to use another canonical file" in str(exc):
            raise
        return None


def _simulation_rows(frame: pd.DataFrame) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for index, raw in frame.fillna("").iterrows():
        row = raw.to_dict()
        name = _first_present(row, ("name", "player_name", "Name", "Player Name", "Nickname"))
        if not name:
            first = _first_present(row, ("First Name", "first_name"))
            last = _first_present(row, ("Last Name", "last_name"))
            name = " ".join(part for part in (first, last) if part).strip()
        if not name:
            continue
        rows.append(
            {
                "name": name,
                "player_id": _first_present(row, ("player_id", "fd_id", "dk_id", "Id", "ID"))
                or index,
                "fd_projection": _first_present(
                    row,
                    ("fd_projection", "FPPG", "projection", "AvgPointsPerGame"),
                )
                or 0.0,
                "team": _first_present(row, ("team", "Team", "TeamAbbrev")) or "",
                "opp": _first_present(row, ("opp", "Opponent")) or "",
                "game": _first_present(row, ("game", "Game", "Game Info")) or "",
                "position": _first_present(row, ("fd_position", "Position", "dk_position")) or "",
                "coherence_risk_flag": _first_present(row, ("coherence_risk_flag",)) or False,
                "pass_protection_stress": _first_present(row, ("pass_protection_stress",)) or 1.0,
                "workload_index": _first_present(row, ("workload_index",)) or 0.0,
                "workload_risk_flag": _first_present(row, ("workload_risk_flag",)) or False,
            }
        )
    return rows


def _first_present(row: Mapping[str, Any], keys: Iterable[str]) -> str:
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _write_fetch_stub(season: int, week: int, config: Mapping[str, Any]) -> Path:
    path = Path(config.get("work_dir", ".")) / "fetch_stub.json"
    path.write_text(
        json.dumps(
            {
                "season": season,
                "week": week,
                "status": "stub",
                "message": "Fetch stage placeholder until data connectors are implemented.",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return path
