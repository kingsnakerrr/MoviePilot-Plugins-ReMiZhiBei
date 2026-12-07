"""Bounded search scheduling shared by the annual and random movie paths."""

SCAN_RUNTIME_BUDGET_SECONDS = 8 * 60
TRANSIENT_PT_COOLDOWN_SECONDS = 5 * 60


def scan_budget_exhausted(started_at: float, now: float) -> bool:
    """Stop starting new PT searches once a scheduled scan used its time slice."""
    return now - started_at >= SCAN_RUNTIME_BUDGET_SECONDS


def rotated_plans(plans: list, interval_minutes: int, timestamp: float) -> list:
    """Give each candidate category the first search slot on successive runs."""
    if not plans:
        return []
    period = max(30, interval_minutes) * 60
    first = int(timestamp // period) % len(plans)
    return plans[first:] + plans[:first]


def transient_cooldown_until(previous: float, now: float) -> float:
    """Never shorten an existing (possibly rate-limit) cooldown."""
    return max(previous, now + TRANSIENT_PT_COOLDOWN_SECONDS)


def interleave_candidates(annual: list, random_movies: list, annual_first: bool) -> list:
    """Alternate the first source so one slow PT query cannot starve the other."""
    primary, secondary = (annual, random_movies) if annual_first else (random_movies, annual)
    ordered = []
    for index in range(max(len(primary), len(secondary))):
        if index < len(primary):
            ordered.append(primary[index])
        if index < len(secondary):
            ordered.append(secondary[index])
    return ordered
