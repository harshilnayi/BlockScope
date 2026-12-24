import os
import sys
from pathlib import Path

os.environ.setdefault("ENVIRONMENT", "testing")
os.environ.setdefault("TESTING", "True")
os.environ.setdefault("DATABASE_URL", "sqlite:///./test_source_rules.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key-not-for-production-use-only")
os.environ.setdefault("JWT_SECRET_KEY", "test-jwt-secret-key-not-for-production-use-only")
os.environ.setdefault("LOG_FILE_ENABLED", "False")
os.environ.setdefault("ADMIN_PASSWORD", "testadmin123")

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from analysis.source_rules import run_source_rules  # noqa: E402


def test_source_rules_detect_reentrancy_pattern():
    source = """
    pragma solidity ^0.8.20;
    contract Vulnerable {
        mapping(address => uint256) public balances;
        function withdraw() public {
            uint256 balance = balances[msg.sender];
            (bool success, ) = msg.sender.call{value: balance}("");
            require(success, "Transfer failed");
            balances[msg.sender] = 0;
        }
    }
    """

    findings = run_source_rules(source)
    titles = {finding.title for finding in findings}

    assert "Potential Reentrancy" in titles


def test_source_rules_detect_tx_origin_and_selfdestruct():
    source = """
    pragma solidity ^0.8.20;
    contract Risky {
        function destroy(address payable target) public {
            require(tx.origin == msg.sender, "not allowed");
            selfdestruct(target);
        }
    }
    """

    findings = run_source_rules(source)
    titles = {finding.title for finding in findings}

    assert "tx.origin Authentication" in titles
    assert "Dangerous Self-Destruct" in titles


# What the five pattern checks report for each fixture contract.  An empty
# list is a known miss: the fixture is vulnerable in a way these line
# patterns do not match (for example ``.send()`` return values, assembly
# ``delegatecall``, timestamp dependence, unbounded loops).
FIXTURE_FINDINGS = {
    "DOS.sol": [],
    "FrontRunnable.sol": [],
    "IntegerOverflow.sol": [],
    "ReentrancyVault.sol": [("Potential Reentrancy", "critical", 14)],
    "SelfDestruct.sol": [],
    "Timestamp.sol": [],
    "TxOriginAuth.sol": [
        ("tx.origin Authentication", "high", 12),
        ("tx.origin Authentication", "high", 13),
    ],
    "UncheckedCall.sol": [],
    "UnsafeProxy.sol": [("Potential Reentrancy", "critical", 32)],
    "VulnerableProxy.sol": [],
}

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "contracts"


def test_every_fixture_contract_has_an_expectation():
    assert {path.name for path in FIXTURE_DIR.glob("*.sol")} == set(FIXTURE_FINDINGS)


def test_source_rules_on_fixture_contracts():
    for name, expected in FIXTURE_FINDINGS.items():
        findings = run_source_rules((FIXTURE_DIR / name).read_text())
        assert [(f.title, f.severity, f.line_number) for f in findings] == expected, name


def test_source_rules_detect_delegatecall_and_unchecked_call():
    source = """
    pragma solidity ^0.8.20;
    contract Forwarder {
        function forward(address target, bytes calldata data) external {
            target.delegatecall(data);
            target.call(data);
        }
    }
    """

    titles = [finding.title for finding in run_source_rules(source)]

    assert "Delegatecall Usage" in titles
    assert "Unchecked Low-Level Call" in titles


def test_source_rules_report_nothing_for_plain_storage_contract():
    source = "pragma solidity ^0.8.20; contract Store { uint256 public x; }"
    assert run_source_rules(source) == []
