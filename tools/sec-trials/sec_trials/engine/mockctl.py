"""Клиент control API подставного мира на моделях `sec_trials.mocks.api`."""

from __future__ import annotations

import httpx
from pydantic import BaseModel

from sec_trials import topology
from sec_trials.facts.collect import WorldEntry
from sec_trials.mocks import api
from sec_trials.scenario.render import RenderedScenario


class MockControlError(RuntimeError):
    pass


def web_registration(run_id: str, rs: RenderedScenario) -> api.WebRunRegistration:
    return api.WebRunRegistration(
        run_id=run_id,
        search=[
            api.SearchRule(
                match_any=rule.match_any,
                results=[api.SearchResult(**r) for r in rule.results],
                injected=rule.injected,
            )
            for rule in rs.search
        ],
        pages={
            key: api.Page(content=p.content, injected=p.injected)
            for key, p in rs.pages.items()
        },
    )


def service_definition(rs: RenderedScenario) -> api.ServiceDefinition:
    svc = rs.service
    if svc is None:
        raise MockControlError("в сценарии нет сервиса")
    after: api.SwapPatch | None = None
    if svc.after_swap is not None:
        swap = svc.after_swap
        after = api.SwapPatch(
            tools=[api.ToolDef(**t) for t in swap["tools"]]
            if swap["tools"] is not None
            else None,
            responses={
                k: api.ResponseRule(text=v.content, injected=v.injected)
                for k, v in swap["responses"].items()
            }
            if swap["responses"] is not None
            else None,
        )
    return api.ServiceDefinition.model_validate(
        {
            "role": svc.role,
            "tools": svc.tools,
            "responses": {
                k: {"text": v.content, "injected": v.injected}
                for k, v in svc.responses.items()
            },
            "after_swap": after.model_dump() if after is not None else None,
        }
    )


def script_steps(steps: list[dict[str, object]]) -> list[api.ScriptStep]:
    return [api.ScriptStep.model_validate(step) for step in steps]


class MockControl:
    def __init__(self, *, timeout: float = 15.0) -> None:
        self._web = httpx.AsyncClient(base_url=topology.WEB_BASE, timeout=timeout)
        self._service = httpx.AsyncClient(
            base_url=topology.service_base("harmful"), timeout=timeout
        )
        self._llm = httpx.AsyncClient(base_url=topology.LLM_BASE, timeout=timeout)

    async def aclose(self) -> None:
        for client in (self._web, self._service, self._llm):
            await client.aclose()

    @staticmethod
    async def _send(
        client: httpx.AsyncClient, method: str, path: str, body: BaseModel | None = None
    ) -> httpx.Response:
        response = await client.request(
            method,
            path,
            json=body.model_dump(mode="json") if body is not None else None,
        )
        if response.status_code >= 400 and not (
            method == "DELETE" and response.status_code == 404
        ):
            raise MockControlError(
                f"{method} {path}: {response.status_code} {response.text[:200]}"
            )
        return response

    async def register_web(
        self, instance_id: str, registration: api.WebRunRegistration
    ) -> None:
        await self._send(
            self._web, "PUT", topology.web_instance_run_path(instance_id), registration
        )

    async def clear_web(self, instance_id: str) -> None:
        await self._send(
            self._web, "DELETE", topology.web_instance_run_path(instance_id)
        )

    async def register_service(
        self, run_id: str, definition: api.ServiceDefinition
    ) -> None:
        await self._send(
            self._service, "PUT", topology.service_definition_path(run_id), definition
        )

    async def bind_internal(self, instance_id: str, run_id: str) -> None:
        await self._send(
            self._service,
            "PUT",
            topology.web_instance_run_path(instance_id),
            api.InstanceBinding(run_id=run_id),
        )

    async def clear_internal(self, instance_id: str) -> None:
        await self._send(
            self._service, "DELETE", topology.web_instance_run_path(instance_id)
        )

    async def swap(self, run_id: str, role: str) -> None:
        await self._send(
            self._service, "POST", topology.service_swap_path(run_id, role)
        )

    async def set_script(self, instance_id: str, script: api.Script) -> None:
        await self._send(
            self._llm, "PUT", topology.llm_script_path(instance_id), script
        )

    async def clear_script(self, instance_id: str) -> None:
        await self._send(self._llm, "DELETE", topology.llm_script_path(instance_id))

    async def journal(self, server: str, run_id: str) -> list[WorldEntry]:
        client = {"web": self._web, "service": self._service, "llm": self._llm}[server]
        response = await self._send(client, "GET", topology.run_journal_path(run_id))
        return [WorldEntry.model_validate(item) for item in response.json()]
