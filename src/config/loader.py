"""Load rider configuration from CSV file."""

import csv
import re
from collections.abc import Iterable
from pathlib import Path

from src.models.handicaps import DEFAULT_HANDICAPS, Handicaps
from src.models.rider import Rider, RiderRegistry
from src.models.tour import STAGE_ORDER

CHANGE_COLUMN = "Handicap Group From Stage 2"


def load_riders_from_csv(csv_path: str | Path) -> RiderRegistry:
    """
    Load riders from a CSV file.

    Expected CSV columns:
    - Name
    - ZwiftPower ID
    - Handicap Group (A1, A2, A3, B1, B2, B3, B4)
    - Handicap Group From Stage 2, or another stage (optional): the new group for
      a rider whose handicap changes. Leave it blank for no change
    - ZP Racing Score (optional)
    - Guest (Y/N, optional - defaults to N)
    - Gender (M/F, optional - needed for the women's standings)
    - Raced TDZ before? Y/N (optional, ignored)

    Args:
        csv_path: Path to the CSV file

    Returns:
        RiderRegistry containing all valid riders

    Raises:
        ValueError: If a change of handicap group is not usable
    """
    csv_path = Path(csv_path)
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV file not found: {csv_path}")

    riders: list[Rider] = []

    with csv_path.open(encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        change_columns = _get_change_columns(reader.fieldnames or [])

        for row in reader:
            # Skip rows without required fields
            name = row.get("Name", "").strip()
            zp_id = row.get("ZwiftPower ID", "").strip()
            handicap_group = row.get("Handicap Group", "").strip().upper()

            changes = {
                stage: group
                for stage, column in change_columns.items()
                if (group := (row.get(column) or "").strip().upper())
            }

            # Skip if missing required fields
            if not name or not zp_id or not handicap_group:
                if changes:
                    raise ValueError(f"{name or zp_id}: details missing in {row}")
                continue

            # Skip if handicap group is not valid
            if handicap_group not in [
                "A1",
                "A2",
                "A3",
                "B1",
                "B2",
                "B3",
                "B4",
            ]:
                continue

            # Parse racing score (optional)
            racing_score_str = row.get("ZP Racing Score", "").strip()
            racing_score: int | None = None
            if racing_score_str and racing_score_str.lower() != "tbc":
                try:  # noqa: SIM105
                    racing_score = int(racing_score_str)
                except ValueError:
                    pass

            # Parse guest status (optional, defaults to False)
            guest_str = row.get("Guest", "").strip().upper()
            is_guest = guest_str in ("Y", "YES", "TRUE", "1")

            # Parse gender (optional): needed for the women's standings
            gender = row.get("Gender", "").strip().upper()[:1]

            rider = Rider(
                name=name,
                zwiftpower_id=zp_id,
                handicap_group=handicap_group,
                handicap_from=changes,
                zp_racing_score=racing_score,
                guest=is_guest,
                gender=gender if gender in ("M", "F") else None,
            )
            if rider.handicap_from != changes:
                raise ValueError(f"{name}: unknown handicap group in {changes}")
            riders.append(rider)

    return RiderRegistry(riders=riders)


def _get_change_columns(names: Iterable[str]) -> dict[str, str]:
    """
    Get the columns that hold a later handicap group, by stage.

    Raises:
        ValueError: If a heading looks like one of these but is not usable. If it
            were ignored, the change would be missing from the standings.
    """
    columns: dict[str, str] = {}
    for name in names:
        # Spaces, punctuation and capital letters make no difference
        heading = re.sub(r"[^a-z0-9.]", "", name.lower())
        is_change = heading.startswith("handicapgroup") or (
            "stage" in heading and ("handicap" in heading or "group" in heading)
        )
        if not is_change or heading == "handicapgroup":
            continue

        stage = heading.removeprefix("handicapgroupfromstage")
        if stage not in STAGE_ORDER:
            raise ValueError(
                f"Column {name!r} is not usable. For a change of handicap, use a "
                f"heading such as {CHANGE_COLUMN!r}, with one of these stages: "
                f"{', '.join(STAGE_ORDER)}"
            )
        if stage in columns:
            raise ValueError(f"Two columns for stage {stage}: {name!r}")
        columns[stage] = name
    return columns


def load_riders_from_json(json_path: str | Path) -> RiderRegistry:
    """
    Load riders from a JSON file.

    Args:
        json_path: Path to the JSON file

    Returns:
        RiderRegistry containing all riders
    """
    import json

    json_path = Path(json_path)
    if not json_path.exists():
        raise FileNotFoundError(f"JSON file not found: {json_path}")

    with json_path.open(encoding="utf-8") as f:
        data = json.load(f)

    if isinstance(data, list):
        riders = [Rider.model_validate(r) for r in data]
        return RiderRegistry(riders=riders)

    if isinstance(data, dict) and "riders" in data:
        return RiderRegistry.model_validate(data)

    raise ValueError("Invalid JSON format: expected list or dict with 'riders' key")


def load_handicaps_from_json(json_path: str | Path) -> Handicaps:
    """
    Load the season's handicap minutes, or the defaults if there is no file.

    Raises:
        ValueError: If the file is not valid
    """
    json_path = Path(json_path)
    if not json_path.exists():
        return DEFAULT_HANDICAPS
    return Handicaps.model_validate_json(json_path.read_bytes())


def save_riders_to_json(registry: RiderRegistry, json_path: str | Path) -> None:
    """
    Save riders to a JSON file.

    Args:
        registry: RiderRegistry to save
        json_path: Path to output JSON file
    """
    import json

    json_path = Path(json_path)
    json_path.parent.mkdir(parents=True, exist_ok=True)

    with json_path.open("w", encoding="utf-8") as f:
        json.dump(
            {"riders": [r.model_dump() for r in registry.riders]},
            f,
            indent=2,
        )
