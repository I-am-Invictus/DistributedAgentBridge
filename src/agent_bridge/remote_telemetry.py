"""Client for an optional authenticated read-only host telemetry collector.

This is deployment preparation for hosts such as thor128-2. The client does
not fall back to SSH or arbitrary remote commands and does not install a
service. A collector must be explicitly deployed and configured by an
operator.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


def collect_remote_host(url: str, token: str, *, timeout: float = 2.0) -> dict[str, Any]:
    if not url or not token:
        return {"status": "unconfigured", "reason": "authenticated collector is not configured"}
    request = urllib.request.Request(
        url.rstrip("/") + "/v1/telemetry",
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read(256_000))
        if not isinstance(payload, dict):
            return {"status": "unavailable", "reason": "collector returned non-object JSON"}
        payload["status"] = "online"
        return payload
    except (OSError, urllib.error.URLError, TimeoutError, ValueError) as exc:
        return {"status": "unavailable", "reason": str(exc)[:200]}
