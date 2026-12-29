"""Tests for the made-up race week that people can try the website with."""

import json
from pathlib import Path

import pytest

from scripts.demo_season import OPEN_STAGE, DemoSeason
from scripts.run_local import generate_demo
from src.models.handicaps import DEFAULT_HANDICAPS


@pytest.mark.parametrize("seed", range(5))
def test_demo_shows_a_new_result_each_time(tmp_path: Path, seed: int) -> None:
    season = DemoSeason(DEFAULT_HANDICAPS, seed)
    assert [s.number for s in season.tour.current_stages] == [OPEN_STAGE]
    state = generate_demo(season, tmp_path, None)
    assert not state.changes
    first = json.loads((tmp_path / "live.json").read_text())

    season.another_finish()
    state = generate_demo(season, tmp_path, state)
    assert [c.stage for c in state.changes] == [OPEN_STAGE]
    second = json.loads((tmp_path / "live.json").read_text())
    assert second["pages"]["index.html"] != first["pages"]["index.html"]
    assert "Made-up results" in (tmp_path / "index.html").read_text()
