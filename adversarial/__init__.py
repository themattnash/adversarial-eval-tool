"""
Adversarial evaluation package for Track 4.

Extends the Track 1 eval harness with adversarial-specific data types,
scoring logic, and the live API runner.

Design intent:
    Track 1 scores pre-populated outputs. Track 4 calls the model live.
    The data contracts (EvalCase, CaseResult, EvalResult, Evaluator) are
    extended, not replaced — this keeps the adversarial tool composable
    with the broader harness and inherits its principles by default.
"""
