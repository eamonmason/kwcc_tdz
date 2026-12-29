"""Tests for the command line scripts."""

import json
import sys
from pathlib import Path

import httpx
import pytest

import scripts.aws_setup as aws_setup
import scripts.fetch_zwiftpower as fetch_zwiftpower
from src.fetcher.client import ZwiftPowerClient
from tests.unit.conftest import FakeZwiftPower, utc

HEADINGS = "Name,ZwiftPower ID,Handicap Group\n"
OLD_LIST = HEADINGS + "Ann,1,B1\n"
NEW_LIST = HEADINGS + "Ann,1,B3\n"
ROOT_CSV = "KW TDZ sign on 2027 - Sheet1.csv"


class TestUploadRiders:
    @pytest.fixture(autouse=True)
    def _project(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "data").mkdir()
        monkeypatch.chdir(tmp_path)
        self.uploads: list[list[str]] = []

        def run(cmd: list[str], capture: bool = False) -> str:
            self.uploads.append(cmd)
            return ""

        monkeypatch.setattr(aws_setup, "run_command", run)

    def _upload(self, monkeypatch: pytest.MonkeyPatch, *options: str) -> int | str:
        monkeypatch.setattr(sys, "argv", ["aws_setup.py", "upload-riders", *options])
        with pytest.raises(SystemExit) as stopped:
            aws_setup.main()
        return stopped.value.code or 0

    def _uploaded_group(self) -> str:
        ((_, _, _, source, target, *_),) = self.uploads
        assert target.endswith("/config/tdz-2027/riders.json")
        (rider,) = json.loads(Path(source).read_text())["riders"]
        return str(rider["handicap_group"])

    @pytest.mark.parametrize("name", ["data/riders.csv", ROOT_CSV])
    def test_only_list_is_uploaded(
        self, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        Path(name).write_text(NEW_LIST)
        assert self._upload(monkeypatch) == 0
        assert self._uploaded_group() == "B3"

    def test_two_different_lists_are_refused(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        Path(ROOT_CSV).write_text(OLD_LIST)
        Path("data/riders.csv").write_text(NEW_LIST)
        assert self._upload(monkeypatch) == 1
        assert self.uploads == []
        assert ROOT_CSV in caplog.text
        assert "data/riders.csv" in caplog.text

    def test_two_copies_of_one_list_are_accepted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in (ROOT_CSV, "data/riders.csv"):
            Path(name).write_text(NEW_LIST)
        assert self._upload(monkeypatch) == 0
        assert self._uploaded_group() == "B3"

    def test_list_can_be_chosen(self, monkeypatch: pytest.MonkeyPatch) -> None:
        Path(ROOT_CSV).write_text(OLD_LIST)
        Path("data/riders.csv").write_text(NEW_LIST)
        assert self._upload(monkeypatch, "--file", "data/riders.csv") == 0
        assert self._uploaded_group() == "B3"

    @pytest.mark.parametrize("options", [(), ("--file", "missing.csv")])
    def test_missing_list(
        self, monkeypatch: pytest.MonkeyPatch, options: tuple[str, ...]
    ) -> None:
        assert self._upload(monkeypatch, *options) == 1
        assert self.uploads == []


class TestLocalFetch:
    @pytest.fixture(autouse=True)
    def _project(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        riders = tmp_path / "riders.csv"
        riders.write_text(HEADINGS + "Ann,1,A3\nBob,2,B4\n")
        for name, path in {
            "DATA_DIR": tmp_path,
            "CACHE_DIR": tmp_path / "cache",
            "RIDERS_CSV": riders,
            "EVENT_IDS_FILE": tmp_path / "event_ids.json",
            "CACHE_METADATA_FILE": tmp_path / "cache/cache_metadata.json",
        }.items():
            monkeypatch.setattr(fetch_zwiftpower, name, path)
        monkeypatch.setattr(fetch_zwiftpower, "load_dotenv", lambda: None)
        for name in ("ZWIFTPOWER_USERNAME", "ZWIFTPOWER_PASSWORD"):
            monkeypatch.delenv(name, raising=False)

        zwiftpower = FakeZwiftPower()
        start = utc(2027, 1, 5, 19)
        zwiftpower.add("77", "Stage 1", start, ("1", "B", 2700), ("2", "C", 1500))
        zwiftpower.add("78", "Stage 2", start, ("1", "B", 2000))

        def enter(client: ZwiftPowerClient) -> ZwiftPowerClient:
            client._client = httpx.Client(
                base_url="https://zwiftpower.test",
                transport=httpx.MockTransport(zwiftpower.respond),
            )
            return client

        monkeypatch.setattr(ZwiftPowerClient, "__enter__", enter)
        self.cache = tmp_path / "cache"
        self.monkeypatch = monkeypatch

    def _run(self, *options: str) -> None:
        self.monkeypatch.setattr(sys, "argv", ["fetch_zwiftpower.py", *options])
        fetch_zwiftpower.main()

    def _results(self) -> dict[str, dict[str, int]]:
        """Get {stage: {rider: raw seconds}} from the local results."""
        return {
            path.stem.split("_")[1]: {
                r["rider_id"]: r["raw_time_seconds"]
                for r in json.loads(path.read_text())
            }
            for path in self.cache.glob("stage_*_raw.json")
        }

    def test_documented_commands_fetch_both_parts_of_stage_1(self) -> None:
        self._run("--add-event", "1", "77")
        self._run("--add-event", "2", "78")
        self._run("--stages", "1", "2")
        assert self._results() == {
            "1a": {"1": 2700},
            "1b": {"2": 1500},
            "2": {"1": 2000},
        }

    @pytest.mark.parametrize("added_to", ["1", "1a"])
    def test_one_part_of_stage_1(self, added_to: str) -> None:
        self._run("--add-event", added_to, "77")
        self._run("--stages", "1a")
        assert self._results() == {"1a": {"1": 2700}}

    def test_show_config(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._run("--add-event", "1", "77")
        self._run("--show-config")
        shown = capsys.readouterr().out
        assert "Stage 1a: 77\nStage 1b: 77\nStage 2: (not configured)" in shown

    def test_unknown_stage_is_reported(self, caplog: pytest.LogCaptureFixture) -> None:
        self._run("--add-event", "1", "77")
        self._run("--stages", "1", "9")
        assert "No such stage: 9" in caplog.text
        assert self._results() == {}
