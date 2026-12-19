"""Validate the pre-lock recap bundle.

Check b passes only when ``projections_YYYY-MM-DD.csv`` holds DIY optimizer
points. A file that copies FanDuel season FPPG fails.
"""

from __future__ import annotations

import csv
from pathlib import Path

CHECK_LABELS = ("a", "b", "c", "d", "e")
DEFAULT_RECAP_ROOT = Path("/workspace/dfs-recap")


def find_recap_bundle(
    slate_date: str,
    root: str | Path | None = None,
    *,
    explicit: str | Path | None = None,
) -> Path:
    """Return the first bundle directory that exists.

    Search order: an explicit path, ``outputs/recap_bundle_<date>``,
    ``recap_bundle_<date>``, ``/workspace/dfs-recap/<date>``,
    ``dfs-slate/<date>``, and ``dfs-recap/<date>``.
    """

    if explicit:
        return Path(explicit)
    base = Path(root) if root else Path.cwd()
    date = str(slate_date).strip()
    candidates = [
        base / "outputs" / f"recap_bundle_{date}",
        base / f"recap_bundle_{date}",
        DEFAULT_RECAP_ROOT / date,
        base / "dfs-slate" / date,
        base / "dfs-recap" / date,
    ]
    for path in candidates:
        if path.is_dir():
            return path
    return candidates[0]


def bundle_issues(
    bundle_dir: str | Path,
    slate_date: str,
    *,
    expected_entries: int | None = None,
) -> dict[str, str]:
    """Return ``{letter: message}``. An empty message is a pass.

    ``expected_entries`` adds check f. A short ``_src_lineups.csv`` fails
    that check. Omit the argument to leave the check off.
    """

    bundle = Path(bundle_dir)
    date = str(slate_date).strip()
    issues = {letter: "" for letter in CHECK_LABELS}
    salary = bundle / "_src_fd_sun.csv"
    projections = bundle / f"projections_{date}.csv"
    lineups = bundle / "_src_lineups.csv"
    report = bundle / f"exposure_report_{date}.md"
    snapshot = bundle / f"prelock_roster_snapshot_{date}.csv"
    if not _nonempty(salary):
        issues["a"] = f"missing or empty: {salary.name}"
    issues["b"] = _check_b(projections, salary)
    if not _nonempty(lineups):
        issues["c"] = f"missing or empty: {lineups.name}"
    if not _nonempty(report):
        issues["d"] = f"missing or empty: {report.name}"
    if not _nonempty(snapshot):
        issues["e"] = f"missing or empty: {snapshot.name}"
    if expected_entries is not None:
        count = _lineup_row_count(lineups)
        expected = int(expected_entries)
        if count < expected:
            issues["f"] = (
                f"LINEUP SHORT: {lineups.name} has {count} rows. "
                f"Expected {expected}. "
                "A short book can leave an old lineup live on FanDuel."
            )
        else:
            issues["f"] = ""
    return issues


def format_check_report(issues: dict[str, str]) -> str:
    """Return one line per check."""

    letters = list(CHECK_LABELS)
    if "f" in issues:
        letters.append("f")
    lines: list[str] = []
    for letter in letters:
        message = issues.get(letter, "missing result")
        if message:
            lines.append(f"check {letter} FAIL: {message}")
        else:
            lines.append(f"check {letter} PASS")
    return "\n".join(lines)


def bundle_ok(issues: dict[str, str]) -> bool:
    return not any(issues.get(letter) for letter in (*CHECK_LABELS, "f"))


def mirror_bundle(
    bundle_dir: str | Path,
    slate_date: str,
    recap_root: str | Path = DEFAULT_RECAP_ROOT,
) -> Path | None:
    """Copy the bundle into ``<recap_root>/<date>/`` when the root exists.

    A missing root is not an error. The caller keeps the original bundle.
    """

    root = Path(recap_root)
    if not root.is_dir():
        return None
    source = Path(bundle_dir)
    destination = root / str(slate_date).strip()
    destination.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        if not item.is_file():
            continue
        target = destination / item.name
        if item.resolve() == target.resolve():
            continue
        target.write_bytes(item.read_bytes())
    return destination


def _nonempty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def _lineup_row_count(path: Path) -> int:
    """Return the number of lineup rows. The header is not a lineup."""

    if not path.is_file():
        return 0
    with path.open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.reader(handle))
    if len(rows) <= 1:
        return 0
    return sum(1 for row in rows[1:] if any(str(cell).strip() for cell in row))


def _check_b(projections: Path, salary: Path) -> str:
    """Return a failure message. Return an empty string when check b passes."""

    if not _nonempty(projections):
        return f"missing or empty: {projections.name}"
    with projections.open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    if not rows:
        return "projections file has no rows"
    fields = set(rows[0])
    if "proj_fd_pts" not in fields:
        return "projections file has no proj_fd_pts column"
    if "projection_source" not in fields:
        return "projections file has no projection_source column"
    scored = [row for row in rows if str(row.get("proj_fd_pts") or "").strip()]
    if not scored:
        return "projections file has no proj_fd_pts values"
    if any(str(row.get("projection_source") or "").strip() != "diy" for row in scored):
        return "projection_source is not diy"
    fppg = _fppg_by_id(salary)
    compared = 0
    equal = 0
    for row in scored:
        left = _float_cell(row.get("proj_fd_pts"))
        right = fppg.get(str(row.get("player_id") or "").strip())
        if left is None or right is None:
            continue
        compared += 1
        if abs(left - right) <= 0.05:
            equal += 1
    if compared > 0 and equal == compared:
        return "projections match FanDuel season FPPG"
    return ""


def _fppg_by_id(salary: Path) -> dict[str, float]:
    if not salary.is_file():
        return {}
    found: dict[str, float] = {}
    with salary.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            return {}
        lowered = {str(name or "").strip().lower(): str(name) for name in reader.fieldnames}
        id_key = lowered.get("id") or lowered.get("player_id")
        fppg_key = lowered.get("fppg") or lowered.get("avgpointspergame")
        if not id_key or not fppg_key:
            return {}
        for row in reader:
            ident = str(row.get(id_key) or "").strip()
            value = _float_cell(row.get(fppg_key))
            if ident and value is not None:
                found[ident] = value
    return found


def _float_cell(value: object) -> float | None:
    text = str(value or "").strip().replace("%", "").replace("$", "").replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None
