# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Hand-rolled OpenMetrics text renderer for /monitoring/metrics.

Renders from the exact same aggregate dict /monitoring/summary returns
(MonitoringStorage.get_summary()'s return value) -- no prometheus_client
dependency, so the two endpoints can't drift apart.
"""

from typing import Any, Dict


def render_openmetrics(summary: Dict[str, Any]) -> str:
    # Every value covers the moving summary window, so all are gauges: a count over a
    # window goes down, which a counter must never do (Prometheus rate() would read
    # each drop as a reset). OpenMetrics reserves the _total suffix for counters.
    window = summary["window_seconds"]
    lines = [
        f"# HELP kirak_http_requests_in_window HTTP requests in the last {window} seconds "
        "(a moving window, not a running total).",
        "# TYPE kirak_http_requests_in_window gauge",
        f"kirak_http_requests_in_window {summary['request_count']}",
        "# HELP kirak_http_requests_per_second Requests per second over the summary window.",
        "# TYPE kirak_http_requests_per_second gauge",
        f"kirak_http_requests_per_second {summary['rps']}",
        "# HELP kirak_http_error_rate Fraction of requests with a 5xx status code over the summary window.",
        "# TYPE kirak_http_error_rate gauge",
        f"kirak_http_error_rate {summary['error_rate']}",
        "# HELP kirak_http_request_duration_p95_ms 95th percentile request duration in milliseconds.",
        "# TYPE kirak_http_request_duration_p95_ms gauge",
        f"kirak_http_request_duration_p95_ms {summary['p95_duration_ms']}",
        "# EOF",
    ]
    return "\n".join(lines) + "\n"
