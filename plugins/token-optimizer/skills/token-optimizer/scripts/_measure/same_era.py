"""Compare two session groups inside the same month, then pool the months.

A pooled before/after comparison credits an era: if restored sessions cluster
in months when everyone re-read less, the gap is the calendar's. Each month's
gap keeps its sign and is weighted by its restored sessions, and only the total
is floored, so a lucky month cannot outvote the unlucky ones.
"""


def pooled(rows, treated_ids, minimum):
    """(total signed saving, treated n, baseline n) over months where both
    groups have at least ``minimum`` sessions.

    ``rows`` maps session id to (month, value); a saving is baseline minus treated.
    """
    months = {}
    for sid, (month, value) in rows.items():
        months.setdefault(month, ([], []))[0 if sid in treated_ids else 1].append(value)
    total, n_treated, n_baseline = 0.0, 0, 0
    for treated, baseline in months.values():
        if len(treated) < minimum or len(baseline) < minimum:
            continue
        gap = sum(baseline) / len(baseline) - sum(treated) / len(treated)
        total += gap * len(treated)
        n_treated += len(treated)
        n_baseline += len(baseline)
    return total, n_treated, n_baseline
