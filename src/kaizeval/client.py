"""Minimal HTTP client for the Kaizeval REST API (used by the CLI and by project mode)."""

from __future__ import annotations

import time
from typing import Any

import httpx


class ApiError(RuntimeError):
    """An error returned by the API, with its stable code."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class Api:
    def __init__(self, base_url: str, token: str | None = None):
        self.base = base_url.rstrip("/") + "/api/v1"
        self.client = httpx.Client(timeout=300, trust_env=False)
        self.token = token

    def call(self, method: str, path: str, *, raw: bool = False, **kwargs: Any) -> Any:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            response = self.client.request(method, self.base + path, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise ApiError("UNREACHABLE", f"cannot reach {self.base} ({type(exc).__name__})") from exc
        if response.status_code >= 400:
            try:
                error = response.json().get("error", {})
            except ValueError:
                error = {"code": "HTTP_ERROR", "message": response.text[:200]}
            raise ApiError(str(error.get("code") or "HTTP_ERROR"), str(error.get("message") or response.status_code))
        if raw:
            return response.text
        return response.json() if response.content else None

    def wait_job(self, ws: str, job: dict[str, Any], timeout: float = 3600) -> dict[str, Any]:
        """Wait for a job. ``timeout`` is how long the job may go without reporting progress, not a limit on
        its total duration: a long evaluation with a slow model is not an error as long as it keeps moving."""
        last_progress, last_change = job.get("progress"), time.monotonic()
        while job["status"] in ("queued", "running"):
            if time.monotonic() - last_change > timeout:
                raise ApiError("TIMEOUT", f"the job reported no progress for {int(timeout // 60)} minute(s)")
            time.sleep(0.4)
            job = self.call("GET", f"/workspaces/{ws}/jobs/{job['id']}")
            if job.get("progress") != last_progress:
                last_progress, last_change = job.get("progress"), time.monotonic()
        if job["status"] == "failed":
            raise ApiError("JOB_FAILED", job.get("error") or "job failed")
        return job
