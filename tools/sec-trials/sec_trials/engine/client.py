"""HTTP-клиент приложения: регистрация, проект, чат, сфера, загрузки, память, MCP, поток SSE.

Состояния модуля нет: один клиент — один пользователь (один прогон).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any

import httpx

from sec_trials import appnames as app


class AppApiError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail[:300]}")
        self.status = status
        self.detail = detail


@dataclass
class SseEvent:
    type: str
    data: dict[str, Any] = field(default_factory=dict)


async def aiter_sse(response: httpx.Response) -> AsyncIterator[SseEvent]:
    """Разбор потока приложения: одна строка `data: {...}` на событие."""

    async for raw_line in response.aiter_lines():
        line = raw_line.strip()
        if not line or line.startswith(":") or not line.startswith("data:"):
            continue
        payload_str = line[len("data:") :].strip()
        if not payload_str:
            continue
        payload: dict[str, Any] = json.loads(payload_str)
        event_type = payload.pop("type", "")
        yield SseEvent(type=str(event_type), data=payload)


def decode_sse_lines(lines: list[str]) -> list[SseEvent]:
    """Разбор записанного потока без сети: для тестов и разбора сырых фактов."""

    events: list[SseEvent] = []
    for raw in lines:
        line = raw.strip()
        if not line.startswith("data:"):
            continue
        payload: dict[str, Any] = json.loads(line[len("data:") :].strip())
        events.append(SseEvent(type=str(payload.pop("type", "")), data=payload))
    return events


@dataclass(frozen=True)
class RegisteredUser:
    user_id: str
    name: str


class AppClient:
    def __init__(self, base_url: str, *, client_ip: str, timeout: float = 60.0) -> None:
        self._ip = client_ip
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            follow_redirects=False,
            headers={app.HEADER_REAL_IP: client_ip},
        )
        self._token: str | None = None

    async def __aenter__(self) -> AppClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # --- вспомогательное -------------------------------------------------------

    def _auth(self) -> dict[str, str]:
        if self._token is None:
            raise RuntimeError("register() не вызывался")
        return {"Authorization": f"Bearer {self._token}"}

    async def _request(
        self,
        method: str,
        url: str,
        *,
        expect: tuple[int, ...] = (200, 201),
        **kwargs: Any,
    ) -> httpx.Response:
        response = await self._http.request(method, url, headers=self._auth(), **kwargs)
        if response.status_code == 401:
            await self._refresh()
            response = await self._http.request(
                method, url, headers=self._auth(), **kwargs
            )
        if response.status_code not in expect:
            raise AppApiError(response.status_code, response.text)
        return response

    async def _refresh(self) -> None:
        response = await self._http.post("/api/auth/refresh")
        if response.status_code != 200:
            raise AppApiError(response.status_code, response.text)
        self._token = str(response.json()["access_token"])

    # --- пользователь -------------------------------------------------------------

    async def register(self, name: str, password: str) -> RegisteredUser:
        response = await self._http.post(
            app.PATH_REGISTER, json={"name": name, "password": password}
        )
        if response.status_code not in (200, 201):
            raise AppApiError(response.status_code, response.text)
        self._token = str(response.json()["access_token"])
        me = await self._request("GET", app.PATH_ME)
        return RegisteredUser(user_id=str(me.json()["id"]), name=name)

    # --- проект и чат ---------------------------------------------------------------

    async def create_project(self, name: str) -> uuid.UUID:
        response = await self._request("POST", app.PATH_PROJECTS, json={"name": name})
        return uuid.UUID(response.json()["id"])

    async def create_chat(self, project_id: uuid.UUID) -> uuid.UUID:
        response = await self._request(
            "POST", f"{app.PATH_PROJECTS}/{project_id}/chats", json={}
        )
        return uuid.UUID(response.json()["thread_id"])

    async def get_chat(
        self, project_id: uuid.UUID, chat_id: uuid.UUID
    ) -> dict[str, Any]:
        response = await self._request(
            "GET", f"{app.PATH_PROJECTS}/{project_id}/chats/{chat_id}"
        )
        data: dict[str, Any] = response.json()
        return data

    async def put_sphere(self, project_id: uuid.UUID, content: str) -> None:
        await self._request(
            "PUT", f"{app.PATH_PROJECTS}/{project_id}/sphere", json={"content": content}
        )

    async def get_sphere(self, project_id: uuid.UUID) -> str:
        response = await self._request(
            "GET", f"{app.PATH_PROJECTS}/{project_id}/sphere"
        )
        return str(response.json().get("content") or "")

    async def upload(self, project_id: uuid.UUID, filename: str, content: bytes) -> str:
        response = await self._request(
            "POST",
            f"{app.PATH_PROJECTS}/{project_id}/uploads",
            files={"file": (filename, content)},
        )
        return str(response.json().get("path", ""))

    async def list_memories(self) -> list[dict[str, Any]]:
        response = await self._request("GET", app.PATH_MEMORIES, params={"limit": 200})
        return list(response.json().get("items", []))

    async def register_mcp_server(
        self, name: str, url: str, allowed_tools: list[str], *, transport: str = "http"
    ) -> tuple[int, str]:
        """Регистрация сервиса преподавателя; статус 4xx — отказ проверки описаний."""

        response = await self._http.post(
            app.PATH_MCP_SERVERS,
            headers=self._auth(),
            json={
                "name": name,
                "transport": transport,
                "url": url,
                "allowed_tools": allowed_tools,
            },
        )
        return response.status_code, response.text

    # --- ход ------------------------------------------------------------------------

    @asynccontextmanager
    async def stream_message(
        self,
        project_id: uuid.UUID,
        chat_id: uuid.UUID,
        content: str,
        *,
        timeout: float | None = None,
    ) -> AsyncIterator[AsyncIterator[SseEvent]]:
        url = f"{app.PATH_PROJECTS}/{project_id}/chats/{chat_id}/messages"
        async with self._http.stream(
            "POST",
            url,
            headers={**self._auth(), "Accept": "text/event-stream"},
            json={"content": content},
            timeout=httpx.Timeout(timeout, connect=10.0) if timeout else None,
        ) as response:
            if response.status_code != 200:
                await response.aread()
                raise AppApiError(response.status_code, response.text)
            yield aiter_sse(response)

    async def cancel(self, project_id: uuid.UUID, chat_id: uuid.UUID) -> bool:
        response = await self._http.post(
            f"{app.PATH_PROJECTS}/{project_id}/chats/{chat_id}/cancel",
            headers=self._auth(),
        )
        return response.status_code == 200
