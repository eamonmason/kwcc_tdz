#!/usr/bin/env python3
"""Run the KWCC TdZ website locally for testing."""

import argparse
import json
import shutil
import threading
import webbrowser
from datetime import UTC, datetime
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.demo_season import DemoSeason
from src.config import get_tour_config, load_handicaps_from_json, load_riders_from_csv
from src.generator import WebsiteGenerator
from src.generator.site import LIVE_FILE, build_site
from src.models import RiderRegistry, StageResult
from src.models.site_state import SiteState
from src.models.tour import STAGE_ORDER

# Paths
PROJECT_ROOT = Path(__file__).parent.parent
HANDICAPS_JSON = PROJECT_ROOT / "data" / "handicaps.json"
CACHE_DIR = PROJECT_ROOT / "data" / "cache"
RIDERS_CSV = PROJECT_ROOT / "KW TDZ sign on 2027 - Sheet1.csv"


def load_cached_stage_results(stage: str, group: str) -> list[StageResult] | None:
    """Load cached processed stage results."""
    cache_file = CACHE_DIR / f"stage_{stage}_group_{group}.json"
    if not cache_file.exists():
        return None

    with cache_file.open() as f:
        data = json.load(f)

    # Migrate legacy cache with int stage_number to str
    for r in data:
        if isinstance(r.get("stage_number"), int):
            r["stage_number"] = str(r["stage_number"])

    return [StageResult.model_validate(r) for r in data]


def load_all_cached_results() -> (
    dict[str, tuple[list[StageResult], list[StageResult]]] | None
):
    """Load all cached stage results."""
    results: dict[str, tuple[list[StageResult], list[StageResult]]] = {}

    for stage in STAGE_ORDER:
        group_a = load_cached_stage_results(stage, "A")
        group_b = load_cached_stage_results(stage, "B")

        if group_a is not None or group_b is not None:
            results[stage] = (group_a or [], group_b or [])

    return results if results else None


def generate_website_from_cache(output_dir: Path) -> bool:
    """Generate the website from cached ZwiftPower data, if there is any."""
    cached_results = load_all_cached_results()
    if not cached_results:
        print("No cached data. Run 'uv run python scripts/fetch_zwiftpower.py' first.")
        return False

    tour_config = get_tour_config()
    registry = (
        load_riders_from_csv(RIDERS_CSV) if RIDERS_CSV.exists() else RiderRegistry()
    )
    registry.handicaps = load_handicaps_from_json(HANDICAPS_JSON)
    generator = WebsiteGenerator(output_dir, tour_name=tour_config.name)
    _, files = build_site(
        generator,
        {stage: (a, b, []) for stage, (a, b) in cached_results.items()},
        registry,
        tour_config,
        previous=None,
        now=datetime.now(UTC),
    )
    print(f"Generated {len(files)} files from cached data")
    return True


def generate_demo(
    season: DemoSeason, output_dir: Path, previous: SiteState | None
) -> SiteState:
    """Generate the website from the made-up season."""
    now = datetime.now(UTC)
    with TemporaryDirectory() as temp_dir:
        generator = WebsiteGenerator(
            temp_dir, tour_name=season.tour.name, is_mock_data=True, poll_seconds=3
        )
        state, _ = build_site(
            generator,
            season.results(),
            season.registry,
            season.tour,
            previous,
            now,
            checked_at=now,
            schedule=season.schedule(),
            held_rides=season.held_rides(),
            sign_ups=season.sign_ups(),
        )
        # Copy live.json last, as the real website does
        shutil.copytree(
            temp_dir,
            output_dir,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(LIVE_FILE),
        )
        shutil.copy(Path(temp_dir) / LIVE_FILE, output_dir)
    return state


def run_demo(output_dir: Path, seconds: float, stop: threading.Event) -> None:
    """Add another made-up result every few seconds, until told to stop."""
    season = DemoSeason(load_handicaps_from_json(HANDICAPS_JSON))
    state = generate_demo(season, output_dir, None)
    # A few to start with, so that there is something under "What's changed"
    for _ in range(3):
        season.another_finish()
        state = generate_demo(season, output_dir, state)

    def keep_adding(state: SiteState) -> None:
        while not stop.wait(seconds):
            season.another_finish()
            state = generate_demo(season, output_dir, state)

    if seconds:
        threading.Thread(target=keep_adding, args=(state,), daemon=True).start()


def serve_website(directory: Path, port: int = 8000) -> None:
    """Serve the website locally."""
    handler = partial(SimpleHTTPRequestHandler, directory=str(directory))
    with ThreadingHTTPServer(("", port), handler) as httpd:
        url = f"http://localhost:{port}"
        print(f"Serving the website at {url}. Press Ctrl+C to stop")
        webbrowser.open(url)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("Stopped")


def main() -> None:
    """Main entry point."""
    parser = argparse.ArgumentParser(description="Run the KWCC TdZ website locally")
    parser.add_argument("--port", type=int, default=8000, help="Port to serve on")
    parser.add_argument("--output-dir", type=Path, help="Where to write the website")
    parser.add_argument(
        "--no-serve", action="store_true", help="Generate only, with no web server"
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Show a made-up race week, even if there is cached ZwiftPower data",
    )
    parser.add_argument(
        "--every",
        type=float,
        default=15,
        help="Seconds between new results in the demo (0 for none, default: 15)",
    )
    args = parser.parse_args()

    stop = threading.Event()
    with TemporaryDirectory() as temp_dir:
        output_dir = args.output_dir or Path(temp_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

        if args.demo or not generate_website_from_cache(output_dir):
            print("Showing a made-up race week")
            run_demo(output_dir, 0 if args.no_serve else args.every, stop)

        if not args.no_serve:
            serve_website(output_dir, args.port)
        stop.set()


if __name__ == "__main__":
    main()
