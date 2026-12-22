"""Typed HTTP client for the surveillance API (used by the Streamlit dashboard).

The dashboard never touches the database: everything goes through the API, so the same
authentication, property isolation, and audit logging apply.
"""

from __future__ import annotations

from typing import Any

import httpx

DEFAULT_TIMEOUT_SEC = 15.0
# The assistant runs a multi-step agent with LLM calls, which can take well over 15 s.
ASSISTANT_TIMEOUT_SEC = 180.0
UNREACHABLE = 503  # status used for ApiError when the API cannot be reached at all


class ApiError(RuntimeError):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(f"{status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


class DashboardClient:
    def __init__(
        self,
        base_url: str = "http://localhost:8000",
        token: str | None = None,
        http: httpx.Client | None = None,
    ) -> None:
        self._http = http or httpx.Client(base_url=base_url, timeout=DEFAULT_TIMEOUT_SEC)
        self.token = token

    # ------------------------------------------------------------------ transport

    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Send a request; network failures become ApiError so callers handle one error type."""
        try:
            return self._http.request(method, url, **kwargs)
        except httpx.TimeoutException as exc:
            raise ApiError(
                UNREACHABLE, f"The API at {self._http.base_url} took too long to respond."
            ) from exc
        except httpx.TransportError as exc:
            raise ApiError(
                UNREACHABLE,
                f"Cannot reach the API at {self._http.base_url}. Is the API server running? "
                f"({exc})",
            ) from exc

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        resp = self._send(method, f"/api/v1{path}", headers=headers, **kwargs)
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail", resp.text)
            except ValueError:
                detail = resp.text
            raise ApiError(resp.status_code, detail if isinstance(detail, str) else str(detail))
        if resp.status_code == 204:
            return None
        content_type = resp.headers.get("content-type", "")
        if content_type.startswith("application/json"):
            return resp.json()
        if content_type.startswith("text/"):
            return resp.text
        return resp.content

    def _get(self, path: str, **params: Any) -> Any:
        return self._request("GET", path, params={k: v for k, v in params.items() if v is not None})

    def _post(self, path: str, body: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        return self._request("POST", path, json=body or {}, **kwargs)

    # ------------------------------------------------------------------ auth

    def login(self, username: str, password: str) -> dict[str, Any]:
        data = self._post("/auth/token", {"username": username, "password": password})
        self.token = data["access_token"]
        return data["user"]

    # ------------------------------------------------------------------ properties & events

    def properties(self) -> list[dict[str, Any]]:
        return self._get("/properties")

    def property(self, pid: str) -> dict[str, Any]:
        return self._get(f"/properties/{pid}")

    def overview(self, pid: str) -> dict[str, Any]:
        return self._get(f"/properties/{pid}/overview")

    def events(self, pid: str, **filters: Any) -> list[dict[str, Any]]:
        return self._get(f"/properties/{pid}/events", **filters)

    def review_classification(self, pid: str, cid: str, label: str | None) -> dict[str, Any]:
        return self._post(
            f"/properties/{pid}/classifications/{cid}/review", {"corrected_label": label}
        )

    def media(self, url_path: str) -> bytes:
        return self._request("GET", url_path.removeprefix("/api/v1"))

    # ------------------------------------------------------------------ alerts

    def alerts(self, pid: str, **filters: Any) -> list[dict[str, Any]]:
        return self._get(f"/properties/{pid}/alerts", **filters)

    def alert(self, pid: str, aid: str) -> dict[str, Any]:
        return self._get(f"/properties/{pid}/alerts/{aid}")

    def alert_action(self, pid: str, aid: str, action: str, **body: Any) -> dict[str, Any]:
        if action not in {"acknowledge", "resolve", "suppress", "escalate"}:
            raise ValueError(f"Unknown alert action '{action}'.")
        return self._post(f"/properties/{pid}/alerts/{aid}/{action}", body)

    # ------------------------------------------------------------------ drones & missions

    def drones(self, pid: str) -> list[dict[str, Any]]:
        return self._get(f"/properties/{pid}/drones")

    def missions(self, pid: str, status: str | None = None) -> list[dict[str, Any]]:
        return self._get(f"/properties/{pid}/missions", status=status)

    def mission(self, pid: str, mid: str) -> dict[str, Any]:
        return self._get(f"/properties/{pid}/missions/{mid}")

    def plan_mission(
        self, pid: str, drone_id: str, trigger: str, zone_ids: list[str] | None
    ) -> dict[str, Any]:
        body = {"drone_id": drone_id, "trigger_type": trigger, "zone_ids": zone_ids or None}
        return self._post(f"/properties/{pid}/missions", body)

    def mission_action(self, pid: str, mid: str, action: str, **body: Any) -> dict[str, Any]:
        if action not in {"approve", "abort", "resume", "start"}:
            raise ValueError(f"Unknown mission action '{action}'.")
        return self._post(f"/properties/{pid}/missions/{mid}/{action}", body)

    # ------------------------------------------------------------------ reports (Phase 8)

    def report(self, pid: str, fmt: str = "json", **range_args: Any) -> Any:
        """``range_args``: period / on / start / end."""
        return self._get(f"/properties/{pid}/reports", format=fmt, **range_args)

    def compare(self, pid: str, fmt: str = "json", **range_args: Any) -> Any:
        return self._get(f"/properties/{pid}/reports/compare", format=fmt, **range_args)

    def activity_summary(self, pid: str, group_by: list[str], **range_args: Any) -> dict[str, Any]:
        return self._get(f"/properties/{pid}/activity/summary", group_by=group_by, **range_args)

    def mission_flight(self, pid: str, mid: str) -> dict[str, Any]:
        return self._get(f"/properties/{pid}/missions/{mid}/flight")

    # ------------------------------------------------------------------ assistant (Phase 8)

    def health(self) -> dict[str, Any]:
        resp = self._send("GET", "/health")
        if resp.status_code >= 400:
            raise ApiError(resp.status_code, resp.text)
        return resp.json()

    def ask(self, pid: str, question: str, conversation_id: str | None = None) -> dict[str, Any]:
        body = {"question": question, "conversation_id": conversation_id}
        return self._post(f"/properties/{pid}/assistant/ask", body, timeout=ASSISTANT_TIMEOUT_SEC)

    def decide(self, pid: str, cid: str, approve: bool, note: str | None = None) -> dict[str, Any]:
        body = {"approve": approve, "note": note}
        return self._post(
            f"/properties/{pid}/assistant/{cid}/decision", body, timeout=ASSISTANT_TIMEOUT_SEC
        )

    # ------------------------------------------------------------------ notifications

    def notifications(self, unread_only: bool = False) -> list[dict[str, Any]]:
        return self._get("/notifications", unread_only=unread_only)

    def mark_read(self, nid: str) -> None:
        self._request("POST", f"/notifications/{nid}/read")

    def preferences(self) -> list[dict[str, Any]]:
        return self._get("/notification-preferences")

    def save_preferences(self, prefs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return self._request("PUT", "/notification-preferences", json=prefs)
