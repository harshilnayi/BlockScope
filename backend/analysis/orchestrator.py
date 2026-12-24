"""
Analysis Orchestrator — Coordinates all vulnerability detection tools.

This module orchestrates the complete security analysis pipeline:

1. Runs Slither's detectors via :class:`SlitherWrapper`.  This needs a
   Solidity compiler; when it is missing or the contract does not compile,
   the step is logged and skipped.
2. Executes registered :class:`VulnerabilityRule` objects (none are
   registered by the API or the CLI today).
3. Runs the source pattern checks in ``analysis/source_rules.py``.
4. Aggregates and deduplicates findings.
5. Calculates the score.
6. Returns a :class:`~analysis.models.ScanResult`.

Notes:
  - Slither analysis and rule detection share a single temp file and run
    on a shared ``ThreadPoolExecutor``.
  - Result caching is done by the scan router, not here.
"""

import logging
import os
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from .models import Finding as PydanticFinding
from .models import ScanRequest, ScanResult
from .rules.base import Finding as RuleFinding
from .rules.base import VulnerabilityRule
from .slither_wrapper import SlitherWrapper
from .source_rules import run_source_rules

logger = logging.getLogger("blockscope.analysis")

_ANALYSIS_WORKERS: int = max(2, min(os.cpu_count() or 2, 4))
_ANALYSIS_POOL = ThreadPoolExecutor(
    max_workers=_ANALYSIS_WORKERS,
    thread_name_prefix="blockscope-analysis",
)

# Severity ordering used for deduplication sorting
_SEVERITY_ORDER: Dict[str, int] = {
    "critical": 0,
    "high": 1,
    "medium": 2,
    "low": 3,
    "info": 4,
}

# Scoring weights per severity level
_SEVERITY_WEIGHTS: Dict[str, int] = {
    "critical": 10,
    "high": 5,
    "medium": 2,
    "low": 1,
    "info": 0,
}

# Appended to the summary when Slither produced no result for a scan: it is
# not installed, there is no matching compiler, the contract does not
# compile, or the run timed out.  Without it a caller cannot tell a contract
# that Slither found nothing in from one that Slither never analysed.
SLITHER_DID_NOT_RUN = "Slither did not run; pattern checks only"

# Slither impact → internal severity mapping
_SLITHER_IMPACT_MAP: Dict[str, str] = {
    "High": "critical",
    "Medium": "high",
    "Low": "medium",
    "Informational": "low",
}


class AnalysisOrchestrator:
    """
    Orchestrates the complete smart contract security analysis pipeline.

    Coordinates multiple analysis tools (Slither + custom rules) and
    aggregates their findings into a unified security report with
    calculated risk scores.

    Attributes:
        rules: Registered :class:`~analysis.rules.base.VulnerabilityRule` instances.
        slither_wrapper: Configured :class:`SlitherWrapper` instance.
    """

    def __init__(self, rules: List[VulnerabilityRule]) -> None:
        """
        Initialise the orchestrator with vulnerability detection rules.

        Args:
            rules: List of ``VulnerabilityRule`` instances to run during analysis.
        """
        self.rules: List[VulnerabilityRule] = rules
        self.slither_wrapper: SlitherWrapper = SlitherWrapper()
        logger.debug(
            "AnalysisOrchestrator initialised",
            extra={"rule_count": len(rules), "slither_available": self.slither_wrapper.available},
        )

    # ----------------------------------------------
    # Public interface
    # ----------------------------------------------

    def analyze(self, request: ScanRequest) -> ScanResult:
        """
        Perform complete security analysis on a smart contract.

        Steps:

        1. Write a single shared temp file for both Slither and rule passes.
        2. Run Slither and custom rules concurrently via a thread pool.
        3. Run lightweight source-based rules (no compiler dependency).
        4. Deduplicate findings.
        5. Calculate severity breakdown and security score.
        6. Generate a human-readable summary and return a :class:`ScanResult`.

        Args:
            request: ``ScanRequest`` containing source code and metadata.

        Returns:
            ``ScanResult`` with all findings, scores, and summary.
        """
        logger.info(
            "Starting analysis",
            extra={"file_path": request.file_path, "contract_name": request.contract_name},
        )

        # -- 1. Write shared temp file ------------------------------------
        tmp_file_path: Optional[str] = None
        slither_findings: List[PydanticFinding] = []
        slither_ran = False
        rule_findings: List[PydanticFinding] = []

        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".sol", delete=False, encoding="utf-8"
            ) as tmp_file:
                tmp_file.write(request.source_code)
                tmp_file_path = tmp_file.name

            # -- 2. Concurrent analysis -----------------------------------
            future_slither = _ANALYSIS_POOL.submit(
                self._slither_pass,
                tmp_file_path,
            )
            future_rules = _ANALYSIS_POOL.submit(
                self._run_rule_analysis_from_file,
                tmp_file_path,
                request,
            )

            for future in as_completed([future_slither, future_rules]):
                try:
                    result_findings = future.result()
                    if future is future_slither:
                        slither_findings, slither_ran = result_findings
                        logger.info(
                            "Slither scan complete",
                            extra={"finding_count": len(slither_findings)},
                        )
                    else:
                        rule_findings = result_findings
                        logger.info(
                            "Rule scan complete",
                            extra={"finding_count": len(rule_findings)},
                        )
                except Exception as exc:
                    logger.warning(
                        "A concurrent analysis pass failed — continuing",
                        exc_info=exc,
                    )

        finally:
            _remove_temp_file(tmp_file_path)

        # -- 3. Source-based rules (no compiler required) -----------------
        source_rule_findings = self._run_source_rule_analysis(request)
        logger.info(
            "Source rule scan complete",
            extra={"finding_count": len(source_rule_findings)},
        )

        # -- 4-6. Aggregate, score, summarise -----------------------------
        all_findings = self._merge_and_deduplicate(
            slither_findings, rule_findings + source_rule_findings
        )
        severity_breakdown = self._calculate_severity_breakdown(all_findings)
        overall_score = self._calculate_score(all_findings)
        summary = self._generate_summary(severity_breakdown, overall_score)
        if not slither_ran:
            summary = f"{summary} ({SLITHER_DID_NOT_RUN})"
        contract_name = request.contract_name or self._extract_contract_name(request.source_code)

        result = ScanResult(
            contract_name=contract_name,
            source_code=request.source_code,
            findings=all_findings,
            vulnerabilities_count=len(all_findings),
            severity_breakdown=severity_breakdown,
            overall_score=overall_score,
            summary=summary,
            timestamp=datetime.now(timezone.utc),
        )

        logger.info(
            "Analysis complete",
            extra={
                "contract_name": contract_name,
                "total_findings": len(all_findings),
                "score": overall_score,
                "summary": summary,
            },
        )
        return result

    # ----------------------------------------------
    # Private helpers — concurrent analysis passes
    # ----------------------------------------------

    def _run_slither_analysis_from_file(
        self, tmp_file_path: str
    ) -> List[PydanticFinding]:
        """
        Run Slither on an already-written temp file.

        Designed to be called from a thread pool alongside
        :meth:`_run_rule_analysis_from_file`.

        Args:
            tmp_file_path: Absolute path to the ``.sol`` temp file.

        Returns:
            List of :class:`PydanticFinding` from Slither detectors.
        """
        return self._slither_pass(tmp_file_path)[0]

    def _slither_pass(self, tmp_file_path: str) -> Tuple[List[PydanticFinding], bool]:
        """
        Run Slither and report whether it produced a result.

        Returns:
            The findings, and ``True`` if Slither compiled the contract and
            its detectors ran.  ``False`` means there is no Slither result
            for this contract, which is different from "no findings".
        """
        if not self.slither_wrapper.available:
            logger.warning("Slither not available — skipping static analysis")
            return [], False

        findings: List[PydanticFinding] = []
        ran = False
        try:
            slither_obj = self.slither_wrapper.parse_contract(tmp_file_path)
            if slither_obj and hasattr(slither_obj, "detectors_results"):
                for detector_result in slither_obj.detectors_results:
                    finding = self._convert_slither_finding(detector_result)
                    if finding:
                        finding.description = _hide_temp_path(
                            finding.description, tmp_file_path
                        )
                        findings.append(finding)
            ran = bool(slither_obj)
        except Exception as exc:
            logger.warning(
                "Slither analysis failed — continuing without static findings",
                exc_info=exc,
            )
        return findings, ran

    def _run_rule_analysis_from_file(
        self, tmp_file_path: str, request: ScanRequest
    ) -> List[PydanticFinding]:
        """
        Execute all registered vulnerability rules against the temp file.

        Designed to be called from a thread pool alongside
        :meth:`_run_slither_analysis_from_file`.

        Args:
            tmp_file_path: Absolute path to the ``.sol`` temp file.
            request: Original scan request (for context metadata).

        Returns:
            Aggregated list of :class:`PydanticFinding` from all rules.
        """
        if not self.rules:
            return []

        findings: List[PydanticFinding] = []
        try:
            ast = None
            if self.slither_wrapper.available:
                try:
                    # Leverages parse cache — likely already parsed by Slither thread
                    slither_obj = self.slither_wrapper.parse_contract(tmp_file_path)
                    ast = self.slither_wrapper.get_ast_nodes(slither_obj)
                except Exception as exc:
                    logger.warning("AST parsing failed — rules will be skipped", exc_info=exc)

            for rule in self.rules:
                try:
                    rule_findings: List[RuleFinding] = rule.detect(ast) if ast else []
                    for rf in rule_findings:
                        findings.append(self._convert_rule_finding(rf))
                except Exception as exc:
                    logger.warning(
                        "Rule '%s' raised an exception — skipping",
                        rule.rule_id,
                        exc_info=exc,
                    )
        except Exception as exc:
            logger.warning("Rule analysis setup failed", exc_info=exc)
        return findings

    def _run_source_rule_analysis(self, request: ScanRequest) -> List[PydanticFinding]:
        """
        Run lightweight source-based rules that do not depend on Slither.

        These rules provide a meaningful fallback when compiler setup is
        unavailable and also complement Slither for a few high-signal patterns.
        """
        try:
            return run_source_rules(request.source_code)
        except Exception as exc:
            logger.warning("Source rule analysis failed", exc_info=exc)
            return []

    # ----------------------------------------------
    # Private helpers — conversion
    # ----------------------------------------------

    def _convert_slither_finding(self, detector_result: Dict) -> Optional[PydanticFinding]:
        """
        Convert a raw Slither detector result dict to a :class:`PydanticFinding`.

        Args:
            detector_result: Dictionary produced by Slither's detector.

        Returns:
            Converted :class:`PydanticFinding`, or ``None`` if conversion fails.
        """
        try:
            severity = _SLITHER_IMPACT_MAP.get(detector_result.get("impact", "Low"), "low")

            line_number: Optional[int] = None
            elements = detector_result.get("elements", [])
            if elements:
                source_mapping = elements[0].get("source_mapping", {})
                lines: List[int] = source_mapping.get("lines", [])
                line_number = lines[0] if lines else None

            return PydanticFinding(
                title=detector_result.get("check", "Unknown Slither Issue"),
                severity=severity,
                description=detector_result.get("description", "Issue detected by Slither"),
                line_number=line_number,
                code_snippet=None,
                recommendation=detector_result.get(
                    "recommendation", "Review the Slither documentation for details."
                ),
            )
        except Exception as exc:
            logger.warning("Failed to convert Slither finding", exc_info=exc)
            return None

    def _convert_rule_finding(self, rule_finding: RuleFinding) -> PydanticFinding:
        """
        Convert a :class:`RuleFinding` dataclass to a :class:`PydanticFinding`.

        Args:
            rule_finding: Finding emitted by a custom vulnerability rule.

        Returns:
            Equivalent :class:`PydanticFinding` Pydantic model.
        """
        return PydanticFinding(
            title=rule_finding.name,
            severity=rule_finding.severity.value,
            description=rule_finding.description,
            line_number=rule_finding.line_number,
            code_snippet=rule_finding.code_snippet,
            recommendation=rule_finding.remediation,
        )

    # ----------------------------------------------
    # Private helpers — aggregation & scoring
    # ----------------------------------------------

    def _merge_and_deduplicate(
        self,
        slither_findings: List[PydanticFinding],
        rule_findings: List[PydanticFinding],
    ) -> List[PydanticFinding]:
        """
        Merge findings from Slither and rules, removing duplicates.

        Deduplication key: ``(severity, title, line_number)``.  Only findings
        that represent the exact same issue (same check name, same severity, same
        source line) are merged; when two entries share the key, the one with the
        longer description is kept (heuristic for richer detail).

        Args:
            slither_findings: Findings from Slither static analysis.
            rule_findings: Findings from custom vulnerability rules.

        Returns:
            Deduplicated and severity-sorted list of findings
            (critical → high → medium → low → info).
        """
        # BUG-007 fix: the original key was (severity, line_number).  When two
        # *different* issues share the same severity and line_number=None (e.g. two
        # Slither informational detectors with no source mapping), they collapsed to
        # a single entry whose content depended on description-length ordering.
        # Because as_completed() delivers futures in non-deterministic wall-clock
        # order, the winner changed between runs — producing an intermittent false
        # positive or false negative on the same input.
        #
        # Fix: include the normalised title in the key so only genuinely duplicate
        # findings (same issue, same severity, same line) are merged.  Two findings
        # are only considered duplicates when all three fields match.
        unique: Dict[Tuple[str, str, Optional[int]], PydanticFinding] = {}

        for finding in slither_findings + rule_findings:
            key: Tuple[str, str, Optional[int]] = (
                finding.severity,
                finding.title.strip().lower(),
                finding.line_number,
            )
            existing = unique.get(key)
            if existing is None or len(finding.description) > len(existing.description):
                unique[key] = finding

        return sorted(
            unique.values(),
            key=lambda f: (
                _SEVERITY_ORDER.get(f.severity, 5),
                f.title,  # stable secondary sort so output is deterministic
                f.line_number if f.line_number is not None else 9999,
            ),
        )

    def _calculate_severity_breakdown(self, findings: List[PydanticFinding]) -> Dict[str, int]:
        """
        Count findings grouped by severity level.

        Args:
            findings: All deduplicated findings.

        Returns:
            Dict mapping severity to count, e.g.
            ``{"critical": 2, "high": 1, "medium": 0, "low": 3, "info": 0}``.
        """
        breakdown: Dict[str, int] = {
            "critical": 0,
            "high": 0,
            "medium": 0,
            "low": 0,
            "info": 0,
        }
        for finding in findings:
            severity = finding.severity.lower()
            if severity in breakdown:
                breakdown[severity] += 1
        return breakdown

    def _calculate_score(self, findings: List[PydanticFinding]) -> int:
        """
        Compute an overall security score (0–100).

        Algorithm::

            score = 100
            score -= 10 × (# critical)
            score -= 5  × (# high)
            score -= 2  × (# medium)
            score -= 1  × (# low)
            score = max(0, score)

        Args:
            findings: All deduplicated findings.

        Returns:
            Integer score in the range [0, 100].
        """
        score = 100
        for finding in findings:
            score -= _SEVERITY_WEIGHTS.get(finding.severity.lower(), 0)
        return max(0, score)

    def _generate_summary(self, severity_breakdown: Dict[str, int], score: int) -> str:
        """
        Build a one-line human-readable scan summary.

        Args:
            severity_breakdown: Count of findings per severity level.
            score: Overall security score.

        Returns:
            String such as ``"2 critical, 1 high — UNSAFE [FAIL]"``, or
            ``"No findings"`` when nothing matched.  "No findings" is a
            statement about the checks that ran, not about the contract.
        """
        parts: List[str] = []
        for level in ("critical", "high", "medium", "low"):
            count = severity_breakdown.get(level, 0)
            if count > 0:
                parts.append(f"{count} {level}")

        if not parts:
            return "No findings"

        if score >= 80:
            status = "GOOD [OK]"
        elif score >= 60:
            status = "MODERATE [WARNING]"
        elif score >= 40:
            status = "RISKY [WARNING]"
        else:
            status = "UNSAFE [FAIL]"

        return f"{', '.join(parts)} — {status}"

    def _extract_contract_name(self, source_code: str) -> str:
        """
        Extract the primary contract name from Solidity source code.

        Uses a simple regex matching ``contract <Name>``.

        Args:
            source_code: Solidity source code string.

        Returns:
            Extracted contract name, or ``"Unknown"`` if none found.
        """
        match = re.search(r"\bcontract\s+(\w+)", source_code)
        return match.group(1) if match else "Unknown"

    # ----------------------------------------------
    # Dunder methods
    # ----------------------------------------------

    def __repr__(self) -> str:
        """Return a concise debug representation of this orchestrator."""
        return (
            f"AnalysisOrchestrator("
            f"rules={len(self.rules)}, "
            f"slither_available={self.slither_wrapper.available})"
        )


# ----------------------------------------------
# Module-level utilities
# ----------------------------------------------


def _hide_temp_path(text: str, tmp_file_path: str) -> str:
    """
    Replace references to the server-side temp file in a Slither message.

    Slither descriptions name the analysed file (``../tmp/tmpab12.sol#5-9``).
    That path is an implementation detail of the server, so it is replaced
    with a fixed name before the text is returned to the caller.
    """
    basename = os.path.basename(tmp_file_path)
    if not basename:
        return text
    return re.sub(r"[^\s()]*" + re.escape(basename), "contract.sol", text)


def _remove_temp_file(path: Optional[str]) -> None:
    """
    Delete a temporary file, suppressing errors if removal fails.

    Args:
        path: Absolute path to the file to remove, or ``None`` (no-op).
    """
    if path is None:
        return
    try:
        if os.path.exists(path):
            os.unlink(path)
    except OSError as exc:
        logger.debug("Could not remove temp file '%s': %s", path, exc)
