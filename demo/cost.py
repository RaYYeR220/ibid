"""A rough spend guard for the demo runs. The numbers are deliberately pessimistic round figures, not metering."""

import os

DEFAULT_MAX_USD = 1.50
ENV_VAR = "IBID_DEMO_MAX_USD"
SIM_TURN_USD = 0.01  # one persona reply plus one brain reply (with recall and steering)
INGEST_USD = 0.08  # split, retell, claims, privacy, two-versions per transcript
DRAIN_USD = 0.08  # research, chapter and book work that follows each transcript


class OverBudget(SystemExit):
    pass


def cap() -> float:
    raw = os.environ.get(ENV_VAR, "").strip()
    try:
        return float(raw) if raw else DEFAULT_MAX_USD
    except ValueError:
        raise OverBudget(f"{ENV_VAR} must be a number, got {raw!r}") from None


def simulate_estimate(turns: int) -> float:
    return turns * SIM_TURN_USD


def seed_estimate(transcripts: int) -> float:
    return transcripts * (INGEST_USD + DRAIN_USD)


def guard(estimate: float, what: str) -> None:
    """Refuse to start when the rough estimate is over the cap."""
    limit = cap()
    if estimate > limit:
        raise OverBudget(
            f"refusing to run {what}: rough estimate ${estimate:.2f} is over {ENV_VAR}=${limit:.2f}. "
            f"Raise {ENV_VAR} to go ahead."
        )
