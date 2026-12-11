# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Locust load test for the local health endpoint.

Start the isolated loopback server first, then point locust at it:

    uv run python -m benchmarks.profiles serve --seconds 30
    uv run locust -f benchmarks/locustfile.py --host http://127.0.0.1:5099 --headless -u 2 -r 2 -t 5s

The server is the application's own Flask app on a scratch port, so the test
never touches a deployment endpoint.
"""

from __future__ import annotations

from locust import HttpUser, between, task


class HealthUser(HttpUser):
    """Poll the health endpoint like an uptime monitor."""

    wait_time = between(0.05, 0.2)

    @task
    def health(self) -> None:
        """Read the health verdict once.

        The isolated loopback server has no database or polling, so the
        documented degraded verdict is HTTP 503. Count both 200 and 503
        as answered requests; anything else is a real failure.
        """
        with self.client.get("/health", catch_response=True) as response:
            if response.status_code in (200, 503):
                response.success()
            else:
                response.failure(f"unexpected health status {response.status_code}")
