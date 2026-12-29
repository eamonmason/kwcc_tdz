"""Stage results processing and management."""

import json
from datetime import UTC, datetime
from pathlib import Path

from src.models.result import StageResult
from src.models.standings import TourStandings
from src.models.tour import STAGE_ORDER, TOTAL_STAGES
from src.processor.gc_standings import build_tour_standings


class StageResultsManager:
    """Manages stage results storage and retrieval."""

    def __init__(self, data_dir: str | Path) -> None:
        """
        Initialize the results manager.

        Args:
            data_dir: Directory for storing results data
        """
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def _results_file(self, stage: str, group: str) -> Path:
        """Get path to results file for a stage and group."""
        return self.data_dir / f"stage_{stage}_group_{group}.json"

    def save_stage_results(
        self,
        stage_number: str,
        group_a_results: list[StageResult],
        group_b_results: list[StageResult],
    ) -> None:
        """
        Save stage results to JSON files.

        Args:
            stage_number: Stage number
            group_a_results: Group A stage results
            group_b_results: Group B stage results
        """
        # Save Group A results
        a_file = self._results_file(stage_number, "A")
        with a_file.open("w", encoding="utf-8") as f:
            json.dump(
                [r.model_dump(mode="json") for r in group_a_results],
                f,
                indent=2,
                default=str,
            )

        # Save Group B results
        b_file = self._results_file(stage_number, "B")
        with b_file.open("w", encoding="utf-8") as f:
            json.dump(
                [r.model_dump(mode="json") for r in group_b_results],
                f,
                indent=2,
                default=str,
            )

    def load_stage_results(
        self,
        stage_number: str,
        group: str,
    ) -> list[StageResult]:
        """
        Load stage results from JSON file.

        Args:
            stage_number: Stage number (e.g., '1', '3.1', '3.2')
            group: Race group ("A" or "B")

        Returns:
            List of stage results, or empty list if not found
        """
        results_file = self._results_file(stage_number, group)
        if not results_file.exists():
            return []

        with results_file.open(encoding="utf-8") as f:
            data = json.load(f)

        return [StageResult.model_validate(r) for r in data]

    def load_all_results(
        self,
        max_stages: int = TOTAL_STAGES,
    ) -> tuple[dict[str, list[StageResult]], dict[str, list[StageResult]]]:
        """
        Load all stage results for both groups.

        Args:
            max_stages: Maximum number of stages to load (uses STAGE_ORDER)

        Returns:
            Tuple of (group_a_results, group_b_results) dicts
        """
        group_a_results: dict[str, list[StageResult]] = {}
        group_b_results: dict[str, list[StageResult]] = {}

        stages_to_load = STAGE_ORDER[:max_stages]
        for stage in stages_to_load:
            a_results = self.load_stage_results(stage, "A")
            if a_results:
                group_a_results[stage] = a_results

            b_results = self.load_stage_results(stage, "B")
            if b_results:
                group_b_results[stage] = b_results

        return group_a_results, group_b_results

    def get_completed_stages(self) -> list[str]:
        """
        Get list of stage numbers that have results.

        Returns:
            List of completed stage numbers (strings)
        """
        completed = []
        for stage in STAGE_ORDER:
            a_file = self._results_file(stage, "A")
            b_file = self._results_file(stage, "B")
            if a_file.exists() or b_file.exists():
                completed.append(stage)
        return completed

    def build_current_standings(self) -> TourStandings:
        """
        Build current tour standings from all available results.

        Returns:
            Current tour standings
        """
        group_a_results, group_b_results = self.load_all_results()
        completed_stages_list = self.get_completed_stages()
        completed_stages = len(completed_stages_list)

        # Determine current stage from actual stage dates
        # Note: This class doesn't have tour_config, so we'll use a conservative default
        if completed_stages > 0:
            current_stage = completed_stages_list[-1]  # Last completed stage
        else:
            current_stage = STAGE_ORDER[0]  # First stage
        is_stage_in_progress = False  # Default to false without tour_config

        last_updated = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")

        return build_tour_standings(
            group_a_results,
            group_b_results,
            completed_stages_list,
            current_stage,
            last_updated,
            is_stage_in_progress,
        )
