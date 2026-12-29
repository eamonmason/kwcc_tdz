"""Jinja2 template rendering for website generation."""

import hashlib
import shutil
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from src.generator.my_rider import RiderCard, build_rider_cards
from src.json_types import JsonObject
from src.models.penalty import as_utc
from src.models.result import StageResult
from src.models.rider import RiderRegistry
from src.models.site_state import SiteState
from src.models.standings import GCStandings, TourStandings
from src.models.tour import STAGE_ORDER, TOTAL_STAGES, TourConfig
from src.persistence.results_cache import is_settled
from src.processor.changes import (
    PlacesSince,
    comparable_places,
    count_places,
    describe_change,
    list_stages,
    ordinal,
)
from src.processor.gc_standings import (
    calculate_gc_standings,
    calculate_women_gc_standings,
)
from src.processor.ranking import rank_by_time
from src.processor.regroup import GroupedResults, results_for_gc

# How many changes the home page shows, and how many more on request
RECENT_CHANGES = 6
OLDER_CHANGES = 24
# Stands for a page's version until the rest of the page has been written
VERSION_MARK = "PAGE_VERSION"
# Holds a folder of styles and scripts for each version of the design
ASSETS_DIR = "assets"


def create_jinja_env(template_dir: str | Path | None = None) -> Environment:
    """
    Create Jinja2 environment for template rendering.

    Args:
        template_dir: Path to templates directory

    Returns:
        Configured Jinja2 Environment
    """
    if template_dir is None:
        # Default to package templates directory
        template_dir = Path(__file__).parent / "templates"

    env = Environment(
        loader=FileSystemLoader(template_dir),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["count_places"] = count_places
    env.filters["ordinal"] = ordinal
    env.filters["list_stages"] = list_stages
    return env


def _get_design_version(*folders: Path) -> str:
    """Get a version that changes when any template, style or script does."""
    version = hashlib.sha256()
    for folder in folders:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                version.update(path.relative_to(folder).as_posix().encode())
                version.update(path.read_bytes())
    return version.hexdigest()[:12]


def _format_tour_dates(tour_config: TourConfig) -> str:
    """Format the tour's date range, e.g. "5 January to 22 February 2026"."""
    if not tour_config.stages:
        return str(tour_config.year)
    start = min(s.start_date for s in tour_config.stages)
    end = max(s.end_date for s in tour_config.stages)
    return f"{start.day} {start:%B} to {end.day} {end:%B %Y}"


def _changes_to_show(
    state: SiteState | None,
    registry: RiderRegistry,
    stage_results: dict[str, GroupedResults],
) -> Sequence[JsonObject]:
    """Get the recent changes, leaving out riders who are no longer listed."""
    names = {
        r.rider_id: r.rider_name
        for groups in stage_results.values()
        for group in groups
        for r in group
    } | {r.zwiftpower_id: r.name for r in registry.riders}
    return [
        {"at": change.at, "rider_id": change.rider_id, "text": text}
        for change in (state.changes if state else [])
        if (text := describe_change(change, names))
    ]


class WebsiteGenerator:
    """Generate static HTML website from results data."""

    def __init__(
        self,
        output_dir: str | Path,
        template_dir: str | Path | None = None,
        static_dir: str | Path | None = None,
        tour_name: str | None = None,
        available_years: list[int] | None = None,
        url_prefix: str = "",
        is_mock_data: bool = False,
        poll_seconds: int = 30,
    ) -> None:
        """
        Initialize website generator.

        Args:
            output_dir: Directory to write generated HTML files
            template_dir: Path to Jinja2 templates (defaults to package templates)
            static_dir: Path to static assets (CSS, JS, images)
            tour_name: Name of the tour (e.g., "Tour de Zwift 2026")
            available_years: List of available tour years for archive navigation
            url_prefix: URL prefix for archived tours (e.g., "/archive/tdz-2025/")
            is_mock_data: Whether results are mock/sample data (shows warning banner)
            poll_seconds: How often open pages look for new results
        """
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        templates = Path(template_dir or Path(__file__).parent / "templates")
        self.env = create_jinja_env(templates)

        if static_dir is None:
            # Default to package static directory
            self.static_dir = Path(__file__).parent.parent.parent / "static"
        else:
            self.static_dir = Path(static_dir)

        # Open pages reload if this changes. Styles and scripts are in a folder named
        # after it, so that a page never gets an old copy from a cache
        self.design = _get_design_version(templates, self.static_dir)
        self.assets = f"{ASSETS_DIR}/{self.design}"

        # Tour information for templates
        self.tour_name = tour_name or TourConfig().name
        self.available_years = available_years or []
        self.url_prefix = url_prefix
        self.is_mock_data = is_mock_data
        self.poll_seconds = poll_seconds
        # The version of each page written. Open pages use it to see if they are old
        self.page_versions: dict[str, str] = {}

    def _get_base_context(self) -> JsonObject:
        """Get base context for all templates."""
        return {
            "tour_name": self.tour_name,
            "available_years": self.available_years,
            "url_prefix": self.url_prefix,
            "is_mock_data": self.is_mock_data,
            "poll_seconds": self.poll_seconds,
            "page_version": VERSION_MARK,
            "design": self.design,
            "assets": f"{self.url_prefix}{self.assets}",
            "stage_order": STAGE_ORDER,
            "total_stages": TOTAL_STAGES,
        }

    def _render_template(self, template_name: str, context: JsonObject) -> str:
        """Render a template with context (includes base context)."""
        template = self.env.get_template(template_name)
        # Merge base context with provided context
        full_context = {**self._get_base_context(), **context}
        return template.render(**full_context)

    def _write_html(self, filename: str, content: str) -> Path:
        """Write HTML content to file, with a version that depends on the content."""
        version = hashlib.sha256(content.encode()).hexdigest()[:16]
        self.page_versions[filename] = version
        output_path = self.output_dir / filename
        output_path.write_text(
            content.replace(VERSION_MARK, version, 1), encoding="utf-8"
        )
        return output_path

    def copy_static_assets(self) -> None:
        """Copy the styles, scripts and other static files to the output directory."""
        if self.static_dir.exists():
            shutil.copytree(
                self.static_dir, self.output_dir / self.assets, dirs_exist_ok=True
            )

    def generate_index(
        self,
        tour_standings: TourStandings,
        tour_config: TourConfig,
        registry: RiderRegistry,
        women_gc: GCStandings | None = None,
        stage_results: dict[str, GroupedResults] | None = None,
        state: SiteState | None = None,
        since: PlacesSince | None = None,
    ) -> Path:
        """
        Generate index.html (homepage).

        Args:
            tour_standings: Current tour standings
            tour_config: Tour configuration
            registry: Current rider list and handicap minutes
            women_gc: Women's GC standings (optional)
            stage_results: Stage results for position change calculation (optional)
            state: What has changed recently (optional)
            since: Places after the last closed stage, to compare with (optional)

        Returns:
            Path to generated file
        """
        # Get the next upcoming stage if any
        upcoming = tour_config.upcoming_stages
        next_stage = upcoming[0] if upcoming else None

        # Calculate position changes from previous stage
        position_changes_a = {}
        position_changes_b = {}
        position_changes_women = {}

        # Get previous stage number
        prev_stage_num, _ = tour_config.get_adjacent_stages(
            tour_standings.latest_stage or STAGE_ORDER[0]
        )

        if stage_results and prev_stage_num:
            # Rank riders as they were after the previous stage
            results = results_for_gc(stage_results, registry, prev_stage_num)
            closed = tour_standings.closed_stages
            position_changes_a, position_changes_b, position_changes_women = (
                comparable_places(previous, current)
                for previous, current in (
                    (
                        calculate_gc_standings(
                            results[0], "A", closed, prev_stage_num, include_guests=True
                        ),
                        tour_standings.group_a,
                    ),
                    (
                        calculate_gc_standings(
                            results[1], "B", closed, prev_stage_num, include_guests=True
                        ),
                        tour_standings.group_b,
                    ),
                    (
                        calculate_women_gc_standings(
                            *results, closed, prev_stage_num, include_guests=True
                        ),
                        women_gc,
                    ),
                )
            )

        cards = self._rider_cards(
            tour_standings,
            tour_config,
            registry,
            women_gc,
            stage_results or {},
            since,
        )
        changes = _changes_to_show(state, registry, stage_results or {})

        # Get active stage objects for display
        active_stage_objects = [
            tour_config.get_stage(s) for s in tour_standings.active_stages
        ]
        active_stage_objects = [s for s in active_stage_objects if s]  # Filter None

        context = {
            "handicaps": registry.handicaps.root,
            "group_a": tour_standings.group_a,
            "group_b": tour_standings.group_b,
            "women_gc": women_gc,
            "stages": tour_config.stages,
            "tour_started": any(not s.is_upcoming for s in tour_config.stages),
            "tour_dates": _format_tour_dates(tour_config),
            "current_stage": tour_standings.current_stage,
            "active_stages": active_stage_objects,
            "is_provisional": tour_standings.is_provisional,
            "is_stage_in_progress": tour_standings.is_stage_in_progress,
            "next_stage": next_stage,
            "rider_cards": cards,
            "recent_changes": changes[:RECENT_CHANGES],
            "older_changes": changes[RECENT_CHANGES:][:OLDER_CHANGES],
            "position_changes_a": position_changes_a,
            "position_changes_b": position_changes_b,
            "position_changes_women": position_changes_women,
        }

        content = self._render_template("index.html", context)
        return self._write_html("index.html", content)

    def _rider_cards(
        self,
        tour_standings: TourStandings,
        tour_config: TourConfig,
        registry: RiderRegistry,
        women_gc: GCStandings | None,
        stage_results: dict[str, GroupedResults],
        since: PlacesSince | None,
    ) -> list[RiderCard]:
        """Get the "Find me" cards, from the same standings as the home page."""
        latest = tour_standings.latest_stage
        groups = results_for_gc(stage_results, registry, latest)
        standings = [
            s
            for results, race_group in zip(groups, "AB", strict=True)
            for s in calculate_gc_standings(
                results,
                race_group,
                tour_standings.closed_stages,
                latest,
                include_guests=True,
                include_pending=True,
            ).standings
        ]
        grouped = [
            r for group in groups for by_rider in group.values() for r in by_rider
        ]
        ungrouped = [r for groups in stage_results.values() for r in groups[2]]
        return build_rider_cards(
            registry.as_of(latest) if latest else registry,
            tour_config,
            standings,
            women_gc.standings if women_gc else [],
            ungrouped + grouped,
            since,
        )

    def generate_gc_page(
        self,
        tour_standings: TourStandings,
        tour_config: TourConfig,  # noqa: ARG002
        stage_results: dict[str, GroupedResults],
        registry: RiderRegistry,
    ) -> Path:
        """
        Generate gc.html (GC standings page).

        Args:
            tour_standings: Current tour standings
            tour_config: Tour configuration
            stage_results: Dict mapping stage number to (group_a, group_b, uncategorized) results
            registry: Current rider list and handicap minutes

        Returns:
            Path to generated file
        """
        # Offer every stage up to the latest one that has closed or has results
        default_stage = tour_standings.latest_stage or STAGE_ORDER[0]
        stages_to_calculate = STAGE_ORDER[: STAGE_ORDER.index(default_stage) + 1]

        # Calculate GC for each stage (in order)
        gc_by_stage_a = {}
        gc_by_stage_b = {}
        gc_by_stage_women = {}

        for stage_num in stages_to_calculate:
            group_a_results, group_b_results = results_for_gc(
                stage_results, registry, stage_num
            )
            options = {
                "closed_stages": tour_standings.closed_stages,
                "target_stage": stage_num,
                "is_provisional": tour_standings.is_provisional,
                "include_guests": True,
                "include_pending": True,
            }
            gc_by_stage_a[stage_num] = calculate_gc_standings(
                group_a_results, "A", **options
            )
            gc_by_stage_b[stage_num] = calculate_gc_standings(
                group_b_results, "B", **options
            )
            gc_by_stage_women[stage_num] = calculate_women_gc_standings(
                group_a_results, group_b_results, **options
            )

        context = {
            "completed_stages": len(tour_standings.closed_stages),
            "closed_stages": tour_standings.closed_stages,
            "active_stages": (
                tour_standings.active_stages
                if tour_standings.is_stage_in_progress
                else []
            ),
            "is_provisional": tour_standings.is_provisional,
            "gc_by_stage_a": gc_by_stage_a,
            "gc_by_stage_b": gc_by_stage_b,
            "gc_by_stage_women": gc_by_stage_women,
            "available_stages": stages_to_calculate,
            "default_stage": default_stage,
        }

        content = self._render_template("gc.html", context)
        return self._write_html("gc.html", content)

    def generate_stats_page(
        self,
        stage_results: dict[str, GroupedResults],
    ) -> Path:
        """
        Generate stats.html (participation statistics page).

        Args:
            stage_results: Dict mapping stage number to (group_a, group_b, uncategorized) results

        Returns:
            Path to generated file
        """
        # Count riders in each event. One event can hold more than one stage
        events: dict[tuple[str, str], tuple[datetime, list[StageResult]]] = {}
        all_results: list[StageResult] = []
        for stage_num, groups in stage_results.items():
            for result in (r for group in groups for r in group):
                all_results.append(result)
                if result.event_id and result.timestamp:
                    start = as_utc(result.timestamp)
                    _, riders = events.setdefault(
                        (stage_num, result.event_id), (start, [])
                    )
                    riders.append(result)

        event_data: list[JsonObject] = []
        for (stage_num, event_id), (start, results) in events.items():
            event_data.append(
                {
                    "event_id": event_id,
                    "stage": stage_num,
                    "day": f"{start:%a}",
                    "time_slot": f"{start:%H}:00",
                    "count": len(results),
                }
            )

        # Results with no event, such as some manual ones, count in the totals
        total_participants = len(all_results)
        unique_riders = len({r.rider_id for r in all_results})
        total_events = len({event_id for _, event_id in events})
        stages_with_data = len(stage_results)

        context = {
            "event_data": event_data,
            "total_participants": total_participants,
            "unique_riders": unique_riders,
            "total_events": total_events,
            "stages_with_data": stages_with_data,
        }

        content = self._render_template("stats.html", context)
        return self._write_html("stats.html", content)

    def generate_stage_page(
        self,
        stage_number: str,
        group_a_results: list[StageResult],
        group_b_results: list[StageResult],
        tour_config: TourConfig,
        uncategorized_results: list[StageResult] | None = None,
        now: datetime | None = None,
    ) -> Path:
        """
        Generate stage results page.

        Args:
            stage_number: Stage number (e.g., '1', '3.1', '3.2')
            group_a_results: Group A stage results
            group_b_results: Group B stage results
            tour_config: Tour configuration
            uncategorized_results: Uncategorized rider results (not in GC)
            now: Current time, to mark times that ZwiftPower may still correct

        Returns:
            Path to generated file
        """
        stage = tour_config.get_stage(stage_number)

        all_results = group_a_results + group_b_results
        if uncategorized_results:
            all_results += uncategorized_results

        is_provisional = bool(all_results) and not (stage and stage.is_final)

        now = now or datetime.now(UTC)
        unsettled = {
            r.rider_id
            for r in all_results
            if r.timestamp and not is_settled(r.timestamp, now)
        }

        # Get courses and check for penalty events
        courses = stage.courses if stage else []
        has_penalty_events = any(c.has_penalties for c in courses)

        # Rank the women from both groups together
        all_women = rank_by_time(
            [r for r in group_a_results + group_b_results if r.gender == "F"],
            lambda r: r.stage_time_seconds,
        )

        # Get previous and next stages for navigation
        prev_stage, next_stage = tour_config.get_adjacent_stages(stage_number)

        context = {
            "stage_number": stage_number,
            "stage_name": stage.name if stage else f"Stage {stage_number}",
            # Use display properties that handle legacy and new course formats
            "route": stage.display_route if stage else "",
            "distance_km": stage.display_distance_km if stage else 0,
            "elevation_m": stage.display_elevation_m if stage else 0,
            # Course information for multi-course stages
            "courses": courses,
            "has_penalty_events": has_penalty_events,
            "group_a_results": group_a_results,
            "group_b_results": group_b_results,
            "women_results": all_women,
            "uncategorized_results": uncategorized_results or [],
            "is_provisional": is_provisional,
            "unsettled": unsettled,
            # Navigation
            "prev_stage": prev_stage,
            "next_stage": next_stage,
        }

        content = self._render_template("stage.html", context)
        return self._write_html(f"stage_{stage_number}.html", content)

    def generate_all(
        self,
        stage_results: dict[str, GroupedResults],
        tour_standings: TourStandings,
        tour_config: TourConfig,
        registry: RiderRegistry,
        state: SiteState | None = None,
        now: datetime | None = None,
        since: PlacesSince | None = None,
    ) -> list[Path]:
        """
        Generate all website pages.

        Args:
            stage_results: Dict mapping stage number to (group_a, group_b, uncategorized) results
            tour_standings: Current tour standings
            tour_config: Tour configuration
            registry: Current rider list and handicap minutes
            state: What has changed recently (optional)
            now: Current time (optional)
            since: Places after the last closed stage, to compare with (optional)

        Returns:
            List of generated file paths
        """
        generated_files: list[Path] = []

        # Copy static assets
        self.copy_static_assets()

        # Calculate women's GC for index page
        women_gc = calculate_women_gc_standings(
            *results_for_gc(stage_results, registry, tour_standings.latest_stage),
            tour_standings.closed_stages,
            tour_standings.latest_stage,
            tour_standings.is_provisional,
            include_guests=True,
        )

        # Generate index page
        generated_files.append(
            self.generate_index(
                tour_standings,
                tour_config,
                registry,
                women_gc,
                stage_results,
                state,
                since,
            )
        )

        # Generate GC page
        generated_files.append(
            self.generate_gc_page(tour_standings, tour_config, stage_results, registry)
        )

        # Generate stats page
        generated_files.append(self.generate_stats_page(stage_results))

        # Generate stage pages
        for stage_num, (group_a, group_b, uncategorized) in stage_results.items():
            generated_files.append(
                self.generate_stage_page(
                    stage_num,
                    group_a,
                    group_b,
                    tour_config,
                    uncategorized,
                    now,
                )
            )

        # Generate placeholder pages for stages without results
        for stage in tour_config.stages:
            if stage.number not in stage_results:
                generated_files.append(
                    self.generate_stage_page(stage.number, [], [], tour_config)
                )

        return generated_files
