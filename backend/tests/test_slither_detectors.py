"""
Tests that Slither's detectors run and that their results reach the scan
result.

``Slither(path)`` only compiles and parses a contract.  Until detectors are
registered and run it reports nothing, which is how the wrapper used to
behave: it read a ``detectors_results`` attribute that Slither does not
have.  The first group of tests checks the registration logic without a
compiler.  The second group compiles a vulnerable fixture contract with a
real ``solc`` and checks that Slither's finding comes back.

The second group needs a Solidity compiler.  It is skipped when none is
installed; CI installs one and sets REQUIRE_SOLC=1, which turns the skip
into a failure.
"""

import os
import pickle
import subprocess
from pathlib import Path

import pytest

from analysis.models import ScanRequest
from analysis.orchestrator import AnalysisOrchestrator, _hide_temp_path
from analysis.slither_wrapper import _REPORTED_IMPACTS, SlitherWrapper, _run_detectors

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "contracts"


def _solc_works() -> bool:
    try:
        completed = subprocess.run(
            ["solc", "--version"], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0 and "Version" in completed.stdout


@pytest.fixture(scope="module")
def solc():
    """Require a working Solidity compiler for the tests that compile contracts."""
    if _solc_works():
        return
    if os.getenv("REQUIRE_SOLC") == "1":
        pytest.fail("REQUIRE_SOLC=1 but `solc --version` does not work")
    pytest.skip("no working solc; Slither cannot compile contracts here")


@pytest.fixture(autouse=True)
def _fresh_parse_cache():
    SlitherWrapper.clear_parse_cache()


# ---------------------------------------------------------------------------
# Without a compiler
# ---------------------------------------------------------------------------


class RecordingSlither:
    """Stands in for a parsed Slither object and records what is registered."""

    def __init__(self):
        self.registered = []

    def register_detector(self, detector):
        self.registered.append(detector)

    def run_detectors(self):
        # One list per detector, as Slither returns it.
        return [
            [{"check": "reentrancy-eth", "impact": "High"}],
            [],
            [{"check": "tx-origin", "impact": "Medium"}, {"check": "tx-origin", "impact": "Medium"}],
        ]


class TestDetectorRegistration:
    def test_detectors_are_registered(self):
        fake = RecordingSlither()
        _run_detectors(fake)
        names = {detector.ARGUMENT for detector in fake.registered}
        assert {"reentrancy-eth", "tx-origin", "suicidal", "unchecked-lowlevel"} <= names

    def test_informational_and_optimization_detectors_are_not_registered(self):
        from slither.detectors.abstract_detector import classification_txt

        fake = RecordingSlither()
        _run_detectors(fake)
        impacts = {classification_txt[detector.IMPACT] for detector in fake.registered}
        assert impacts == set(_REPORTED_IMPACTS)

    def test_results_are_flattened(self):
        results = _run_detectors(RecordingSlither())
        assert [result["check"] for result in results] == [
            "reentrancy-eth",
            "tx-origin",
            "tx-origin",
        ]


class TestTempPathIsHidden:
    def test_relative_temp_path_is_replaced(self):
        text = "Reentrancy in Vault.withdraw(uint256) (../../tmp/tmpk3x9.sol#11-17):"
        assert _hide_temp_path(text, "/tmp/tmpk3x9.sol") == (
            "Reentrancy in Vault.withdraw(uint256) (contract.sol#11-17):"
        )

    def test_absolute_temp_path_is_replaced(self):
        text = "External calls:\n\t- (/var/folders/ab/T/tmpk3x9.sol#14)"
        assert "/var/folders" not in _hide_temp_path(text, "/var/folders/ab/T/tmpk3x9.sol")

    def test_other_text_is_unchanged(self):
        assert _hide_temp_path("nothing to hide", "/tmp/tmpk3x9.sol") == "nothing to hide"


class TestOrchestratorUsesDetectorResults:
    def test_detector_results_become_findings(self):
        """The orchestrator turns what the wrapper returns into findings."""

        class Parsed:
            contracts = None
            detectors_results = [
                {
                    "check": "reentrancy-eth",
                    "impact": "High",
                    "confidence": "Medium",
                    "description": "Reentrancy in Vault.withdraw (../tmp/x.sol#11-17)",
                    "elements": [{"source_mapping": {"lines": [11, 12, 13]}}],
                }
            ]

        orchestrator = AnalysisOrchestrator(rules=[])
        orchestrator.slither_wrapper._available = True
        orchestrator.slither_wrapper.parse_contract = lambda path: Parsed()

        result = orchestrator.analyze(
            ScanRequest(
                source_code="contract Vault { }", contract_name="Vault", file_path="Vault.sol"
            )
        )

        assert [(f.title, f.severity, f.line_number) for f in result.findings] == [
            ("reentrancy-eth", "critical", 11)
        ]
        assert result.overall_score == 90
        assert "Slither did not run" not in result.summary

    def test_summary_says_when_slither_did_not_run(self):
        """
        A contract that Slither could not analyse and that matches no
        pattern scores 100.  The summary must not read like a clean result.
        """

        def fail(path):
            raise RuntimeError("InvalidCompilation: Source \"missing.sol\" not found")

        orchestrator = AnalysisOrchestrator(rules=[])
        orchestrator.slither_wrapper._available = True
        orchestrator.slither_wrapper.parse_contract = fail

        result = orchestrator.analyze(
            ScanRequest(
                source_code='import "./missing.sol";\ncontract Vault { }',
                contract_name="Vault",
                file_path="Vault.sol",
            )
        )

        assert result.findings == []
        assert result.overall_score == 100
        assert result.summary == "No findings (Slither did not run; pattern checks only)"

    def test_summary_of_a_clean_result_when_slither_ran(self):
        class Parsed:
            contracts = None
            detectors_results = []

        orchestrator = AnalysisOrchestrator(rules=[])
        orchestrator.slither_wrapper._available = True
        orchestrator.slither_wrapper.parse_contract = lambda path: Parsed()

        result = orchestrator.analyze(
            ScanRequest(source_code="contract Vault { }", contract_name="Vault", file_path="V.sol")
        )

        assert result.summary == "No findings"


# ---------------------------------------------------------------------------
# With a compiler
# ---------------------------------------------------------------------------


@pytest.mark.slow
@pytest.mark.integration
class TestSlitherOnFixtureContracts:
    def test_wrapper_reports_reentrancy_in_vulnerable_vault(self, solc):
        wrapper = SlitherWrapper(timeout=180)
        assert wrapper.available, "slither-analyzer is not importable"

        parsed = wrapper.parse_contract(str(FIXTURES / "ReentrancyVault.sol"))

        checks = {result["check"] for result in parsed.detectors_results}
        assert "reentrancy-eth" in checks
        reentrancy = next(r for r in parsed.detectors_results if r["check"] == "reentrancy-eth")
        assert reentrancy["impact"] == "High"
        assert "withdraw" in reentrancy["description"]

    def test_scan_result_contains_the_slither_finding(self, solc):
        source = (FIXTURES / "ReentrancyVault.sol").read_text()
        orchestrator = AnalysisOrchestrator(rules=[])
        orchestrator.slither_wrapper.timeout = 180

        result = orchestrator.analyze(
            ScanRequest(
                source_code=source, contract_name="ReentrancyVault", file_path="ReentrancyVault.sol"
            )
        )

        by_title = {finding.title: finding for finding in result.findings}
        # From Slither's detector:
        assert "reentrancy-eth" in by_title
        assert by_title["reentrancy-eth"].severity == "critical"
        assert by_title["reentrancy-eth"].line_number is not None
        # From the source pattern check, which needs no compiler:
        assert "Potential Reentrancy" in by_title
        # The server's temp file name is not part of the report.
        assert "contract.sol" in by_title["reentrancy-eth"].description
        assert "/tmp" not in by_title["reentrancy-eth"].description
        assert "Slither did not run" not in result.summary

    def test_tx_origin_fixture(self, solc):
        wrapper = SlitherWrapper(timeout=180)
        parsed = wrapper.parse_contract(str(FIXTURES / "TxOriginAuth.sol"))
        assert "tx-origin" in {result["check"] for result in parsed.detectors_results}

    def test_clean_contract_has_no_slither_findings(self, solc, tmp_path):
        contract = tmp_path / "Clean.sol"
        contract.write_text(
            "// SPDX-License-Identifier: MIT\n"
            "pragma solidity ^0.8.0;\n"
            "contract Clean {\n"
            "    uint256 public value;\n"
            "    function set(uint256 newValue) external { value = newValue; }\n"
            "}\n"
        )
        parsed = SlitherWrapper(timeout=180).parse_contract(str(contract))
        assert parsed.detectors_results == []

    def test_result_larger_than_a_pipe_buffer_comes_back(self, solc, tmp_path):
        """
        80 functions that each use tx.origin and write state after a call
        give two findings each.  The result is larger than 64 KB, which is
        more than the pipe between the parse process and the server holds.
        """
        functions = "".join(
            f"""
    function withdraw{index}(uint256 amount) public {{
        require(tx.origin == owner);
        (bool ok, ) = msg.sender.call{{value: amount}}("");
        require(ok);
        balances[msg.sender] -= amount;
    }}
"""
            for index in range(80)
        )
        contract = tmp_path / "Many.sol"
        contract.write_text(
            "// SPDX-License-Identifier: MIT\n"
            "pragma solidity ^0.8.0;\n"
            "contract Many {\n"
            "    address owner;\n"
            "    mapping(address => uint256) balances;\n" + functions + "}\n"
        )

        parsed = SlitherWrapper(timeout=120).parse_contract(str(contract))

        checks = [result["check"] for result in parsed.detectors_results]
        assert checks.count("tx-origin") == 80
        assert len(checks) >= 160
        assert len(pickle.dumps(parsed)) > 64 * 1024
