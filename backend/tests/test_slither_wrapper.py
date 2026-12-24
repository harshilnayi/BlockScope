import multiprocessing
import os
import time

import pytest
from analysis.slither_wrapper import (
    _MAX_ERROR_CHARS,
    SlitherWrapper,
    _SlitherParseResult,
    _truncate_error,
)


@pytest.fixture(autouse=True)
def _fresh_slither_cache():
    """Clear the Slither parse cache before each test to prevent cross-test pollution."""
    SlitherWrapper.clear_parse_cache()


def test_valid_contract_analysis(tmp_path, monkeypatch):
    contract = tmp_path / "test.sol"
    contract.write_text("pragma solidity ^0.8.0; contract A {}")

    class DummySlither:
        def __init__(self, path):
            self.contracts = []
            self.detectors_results = []

    wrapper = SlitherWrapper()
    wrapper._available = True
    monkeypatch.setattr(wrapper, "Slither", DummySlither)

    result = wrapper.parse_contract(contract)
    assert result is not None


def test_invalid_contract_handling(tmp_path):
    wrapper = SlitherWrapper()
    if not wrapper.available:
        # When slither is not installed, parse_contract raises RuntimeError
        with pytest.raises(RuntimeError):
            wrapper.parse_contract(tmp_path / "missing.sol")
    else:
        with pytest.raises(FileNotFoundError):
            wrapper.parse_contract(tmp_path / "missing.sol")


def test_timeout_scenarios(monkeypatch, tmp_path):
    contract = tmp_path / "test.sol"
    contract.write_text("contract A{}")

    class DummySlither:
        def __init__(self, path):
            raise TimeoutError("timeout")

    wrapper = SlitherWrapper()
    wrapper._available = True
    monkeypatch.setattr(wrapper, "Slither", DummySlither)

    with pytest.raises(TimeoutError):
        wrapper.parse_contract(contract)


def test_json_parsing(monkeypatch, tmp_path):
    contract = tmp_path / "test.sol"
    contract.write_text("contract A{}")

    class DummySlither:
        def __init__(self, path):
            self.detectors_results = [{"check": "reentrancy"}]
            self.contracts = []

    wrapper = SlitherWrapper()
    wrapper._available = True
    monkeypatch.setattr(wrapper, "Slither", DummySlither)

    result = wrapper.parse_contract(contract)
    assert isinstance(result.detectors_results, list)


def test_vulnerability_mapping(monkeypatch, tmp_path):
    contract = tmp_path / "test.sol"
    contract.write_text("contract A{}")

    class DummySlither:
        def __init__(self, path):
            self.detectors_results = [{"impact": "high"}]
            self.contracts = []

    wrapper = SlitherWrapper()
    wrapper._available = True
    monkeypatch.setattr(wrapper, "Slither", DummySlither)

    result = wrapper.parse_contract(contract)
    assert result.detectors_results[0]["impact"] == "high"


def test_error_handling(monkeypatch, tmp_path):
    contract = tmp_path / "test.sol"
    contract.write_text("contract A{}")

    class DummySlither:
        def __init__(self, path):
            raise Exception("boom")

    wrapper = SlitherWrapper()
    wrapper._available = True
    monkeypatch.setattr(wrapper, "Slither", DummySlither)

    with pytest.raises(Exception):
        wrapper.parse_contract(contract)


def test_file_cleanup(tmp_path):
    f = tmp_path / "x.sol"
    f.write_text("x")
    assert f.exists()
    f.unlink()
    assert not f.exists()


# ---------------------------------------------------------------------------
# Handoff between the parse child process and the parent
# ---------------------------------------------------------------------------
#
# These functions stand in for ``_parse_contract_subprocess``.  They run in a
# spawned child process, so they have to be importable module-level functions.


def _child_sends_large_result(file_path, result_conn):
    """A result of about 400 KB, several times the size of a pipe buffer."""
    results = [
        {"check": "stub", "impact": "High", "description": f"{index}:" + "x" * 2000}
        for index in range(200)
    ]
    result_conn.send(("ok", _SlitherParseResult(detectors_results=results, contracts=None)))
    result_conn.close()


def _child_exits_without_result(file_path, result_conn):
    os._exit(3)


def _child_never_answers(file_path, result_conn):
    time.sleep(120)


def _child_reports_error(file_path, result_conn):
    result_conn.send(("err", "InvalidCompilation: stub"))
    result_conn.close()


class TestSubprocessHandoff:
    def _run(self, monkeypatch, tmp_path, child, timeout):
        monkeypatch.setattr("analysis.slither_wrapper._parse_contract_subprocess", child)
        wrapper = SlitherWrapper(timeout=timeout)
        started = time.monotonic()
        try:
            return wrapper._parse_contract_with_subprocess(tmp_path / "A.sol")
        finally:
            self.elapsed = time.monotonic() - started

    def test_result_larger_than_pipe_buffer_is_returned(self, monkeypatch, tmp_path):
        """
        A child that is still writing its result cannot exit.  The parent has
        to read first; waiting for the exit first turned every result above
        about 64 KB into a timeout.
        """
        timeout = 30
        result = self._run(monkeypatch, tmp_path, _child_sends_large_result, timeout)

        assert len(result.detectors_results) == 200
        assert result.detectors_results[199]["description"].startswith("199:")
        assert self.elapsed < timeout

    def test_child_that_dies_is_reported_without_waiting_for_the_timeout(
        self, monkeypatch, tmp_path
    ):
        timeout = 30
        with pytest.raises(RuntimeError, match=r"without producing a result \(exitcode=3\)"):
            self._run(monkeypatch, tmp_path, _child_exits_without_result, timeout)
        assert self.elapsed < timeout

    def test_child_that_never_answers_is_terminated(self, monkeypatch, tmp_path):
        with pytest.raises(TimeoutError):
            self._run(monkeypatch, tmp_path, _child_never_answers, 1)
        assert self.elapsed < 20
        assert multiprocessing.active_children() == []

    def test_error_from_child_is_raised(self, monkeypatch, tmp_path):
        with pytest.raises(RuntimeError, match="InvalidCompilation: stub"):
            self._run(monkeypatch, tmp_path, _child_reports_error, 30)


def test_error_text_is_truncated():
    text = _truncate_error("E" * (_MAX_ERROR_CHARS * 5))
    assert text.startswith("E" * _MAX_ERROR_CHARS + "...")
    assert len(text) < _MAX_ERROR_CHARS + 100
    assert _truncate_error("short") == "short"
