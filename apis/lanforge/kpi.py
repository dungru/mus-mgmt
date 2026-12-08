"""KPI threshold checks for LANforge association results.

Kept free of pytest and allure so the rules can be unit-tested and reused by
either the REST path or the Candela py-script path.
"""

from __future__ import annotations


def check_kpi(kpi: dict) -> list[str]:
    """Return a list of human-readable threshold violations (empty when all pass).

    ``kpi`` is the result JSON written by ``lf_station_connect_kpi.py``. The
    thresholds travel with the result in its ``config`` block, so a report can
    be re-checked after the fact against the limits it was measured under.
    """
    failures: list[str] = []
    config = kpi.get("config", {})
    pct = kpi.get("success_pct", 0)
    mean = kpi.get("mean_connect_time_s")
    min_pct = config.get("min_success_pct", 100)
    max_time = config.get("max_connect_time_s", 2.0)

    if not kpi.get("kpi_assoc_pass", False):
        failures.append(
            f"Association success {pct}% < required {min_pct}%"
            f" ({kpi.get('succeeded')}/{kpi.get('total_stations')} stations got IP)"
        )
    if not kpi.get("kpi_time_pass", False):
        failures.append(f"Mean connect time {mean}s > threshold {max_time}s")
    return failures
