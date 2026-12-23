"""Speed numbers are measured and printed at the end of the run. They never fail a test."""

MEASURED = []


def record(name, value_ms):
    MEASURED.append((name, round(float(value_ms), 3)))
