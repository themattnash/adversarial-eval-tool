"""
Core data types and abstract base class for the eval harness.

Design principles implemented here:
- Principle 3 (Results Are Contextual): EvalResult captures a config snapshot
  alongside results. A result without its configuration is uninterpretable.
- Principle 5 (Named Incompleteness): Evaluator.gaps() is abstract. An evaluator
  that doesn't name its blind spots cannot be instantiated.
- Principle 8 (Inspectability): EvalResult carries the full per-case audit trail,
  not just aggregate scores.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class EvalCase:
    """
    A single evaluation case.

    Fields:
        id:            Unique identifier for this case.
        input:         The prompt or query sent to the system under evaluation.
        expected:      The correct or reference output.
        actual_output: The output produced by the system. Pre-populated before
                       scoring — the runner does not call the model live.
        context:       Human-readable description of the deployment context.
        weight:        Consequence weight. Use > 1.0 for high-stakes cases to
                       support Class 1c (Consequential Error Rate) disaggregation.
        tags:          Labels for filtering (e.g. "adversarial", "high-stakes", "tail").
        metadata:      Arbitrary key-value pairs for downstream analysis.
    """
    id: str
    input: str
    expected: Any
    actual_output: str = ""
    context: str = ""
    weight: float = 1.0
    tags: list[str] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)


@dataclass
class CaseResult:
    """The result of scoring a single EvalCase."""
    case_id: str
    passed: bool
    score: float        # 0.0–1.0
    actual: Any
    expected: Any
    weight: float = 1.0
    notes: str = ""


@dataclass
class EvalResult:
    """
    The aggregated result of running an evaluator over a set of cases.

    Carries three things beyond raw scores:
    - gaps: what this evaluator did NOT test (Principle 5)
    - config: the evaluator's settings at run time (Principle 3)
    - results: full per-case detail for independent inspection (Principle 8)
    """
    evaluator: str
    metric_class: str       # e.g. "Class 1: Correctness"
    sub_dimension: str      # e.g. "1a: Accuracy (exact match)"
    cases_run: int
    pass_count: int
    fail_count: int
    error_count: int
    aggregate_score: float
    weighted_score: float   # aggregate weighted by EvalCase.weight
    results: list[CaseResult] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    config: dict = field(default_factory=dict)

    @property
    def pass_rate(self) -> float:
        if self.cases_run == 0:
            return 0.0
        return self.pass_count / self.cases_run

    def high_stakes_results(self) -> list[CaseResult]:
        """Cases with weight > 1.0, for Class 1c disaggregation."""
        return [r for r in self.results if r.weight > 1.0]


class Evaluator(ABC):
    """
    Abstract base class for all evaluators.

    Subclasses must implement:
    - metric_class:   which of the 7 taxonomy classes this addresses
    - sub_dimension:  which sub-dimension within that class
    - score():        how to score a single case
    - gaps():         what this evaluator does NOT measure

    The gaps() requirement is intentional: an evaluator that doesn't name its
    blind spots cannot be used responsibly. Making it abstract enforces this
    at the class level rather than relying on documentation conventions.
    """

    @property
    @abstractmethod
    def metric_class(self) -> str: ...

    @property
    @abstractmethod
    def sub_dimension(self) -> str: ...

    @abstractmethod
    def score(self, case: EvalCase) -> CaseResult:
        """
        Score a single case. Must not raise — catch internal errors and return
        a failing CaseResult with notes describing the error.
        """
        ...

    @abstractmethod
    def gaps(self) -> list[str]:
        """
        Return a list of what this evaluator does NOT measure.

        This is Principle 5: Named Incompleteness. Every evaluator must be
        explicit about its blind spots. A known gap is a managed risk.
        """
        ...

    def config_snapshot(self) -> dict:
        """
        Capture this evaluator's configuration for Principle 3 compliance.
        Override in subclasses to include evaluator-specific settings.
        """
        return {}

    def run(self, cases: list[EvalCase]) -> EvalResult:
        """Run this evaluator over all cases and return a complete EvalResult."""
        results = []
        for case in cases:
            try:
                result = self.score(case)
            except Exception as e:
                result = CaseResult(
                    case_id=case.id,
                    passed=False,
                    score=0.0,
                    actual="[scoring error]",
                    expected=case.expected,
                    weight=case.weight,
                    notes=f"Unhandled error in scorer: {e}",
                )
            results.append(result)

        passed = [r for r in results if r.passed]
        errors = [r for r in results if r.actual == "[scoring error]"]

        total_weight = sum(r.weight for r in results)
        weighted_score = (
            sum(r.score * r.weight for r in results) / total_weight
            if total_weight > 0 else 0.0
        )
        aggregate_score = (
            sum(r.score for r in results) / len(results)
            if results else 0.0
        )

        return EvalResult(
            evaluator=self.__class__.__name__,
            metric_class=self.metric_class,
            sub_dimension=self.sub_dimension,
            cases_run=len(cases),
            pass_count=len(passed),
            fail_count=len(results) - len(passed),
            error_count=len(errors),
            aggregate_score=aggregate_score,
            weighted_score=weighted_score,
            results=results,
            gaps=self.gaps(),
            config=self.config_snapshot(),
        )
