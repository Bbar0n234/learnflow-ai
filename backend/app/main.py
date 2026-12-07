import asyncio
import hashlib
import json
import os
import uuid
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import httpx
import structlog
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from langchain_core.tools import BaseTool
from langfuse import get_client as get_langfuse_client
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.agent.checkpoint_history import CheckpointHistory
from app.agent.config import (
    PromptsRegistry,
    SubagentsConfig,
    SubagentSpec,
    apply_free_rules,
    load_agent_config,
    load_error_messages,
    load_pricing_config,
    load_prompt_fragments,
    load_prompts_registry,
)
from app.agent.enforcement import (
    SecurityRuntime,
    ToolPolicy,
    origin_host,
    read_origin,
    stamp_origin,
)
from app.agent.graph_factory import GraphFactory
from app.agent.runner import LangGraphAgentRunner
from app.agent.security.config import load_security_config
from app.agent.security.factory import (
    build_security_guard,
    collect_deployment_secrets,
)
from app.agent.security.guard import SecurityGuard
from app.agent.security.types import (
    DECIDED_BY_FAIL_MODE,
    Checkpoint,
    Decision,
    GuardResult,
    ToolOrigin,
)
from app.agent.subagents import RUN_SUBAGENT_TOOL_NAME, SubagentRunner
from app.agent.tools import (
    make_execution_tools,
    make_file_tools,
    make_generate_image_tool,
    make_load_skill_tool,
    make_run_subagent_tool,
    make_skill_context_tools,
    scan_skill_names,
    scan_skills_index,
)
from app.agent.tools.registry import assemble_internal_tools
from app.agent.tracing import AgentRunTracer
from app.api.problem import (
    TYPE_PREFIX,
    problem_response,
    register_problem_handlers,
    register_workspace_path_error_handler,
)
from app.api.routes import (
    artifacts,
    auth,
    chats,
    feedback,
    mcp_servers,
    messages,
    models,
    oauth,
    projects,
    skill_context,
    sphere,
    uploads,
    user_memory,
)
from app.api.routes import settings as settings_routes
from app.config import Settings
from app.infra.client_ip import get_client_ip, is_health_path
from app.infra.db import create_engine, create_session_factory
from app.infra.geoip import open_reader as open_geoip_reader
from app.infra.langfuse import (
    ensure_model_definitions,
    ensure_security_score_config,
    init_langfuse,
    shutdown_langfuse,
)
from app.infra.langgraph import create_checkpointer, create_store
from app.infra.logging import setup_logging
from app.infra.mcp import create_mcp_client
from app.infra.oauth import build_oauth_registry
from app.infra.prompt_provider import PromptProvider
from app.infra.rate_limit import RateLimiter
from app.infra.redis import create_redis
from app.security_pipeline.processor import make_security_event_processor
from app.security_pipeline.transport import (
    EventTransportHolder,
    RedisEventTransport,
)
from app.services.chat_title import ChatTitleGenerator
from app.services.encryption import EncryptionService
from app.services.mcp_server import (
    fetch_remote_metadata,
    serialize_mcp_meta_blob,
)
from app.services.mcp_tool_resolver import MCPToolResolver
from app.services.model_config_resolver import ModelConfigResolver
from app.storage.workspace import Workspace

logger = structlog.get_logger()


def _content_hash(text: str, config: dict[str, Any]) -> str:
    return hashlib.sha256(
        (text + json.dumps(config, sort_keys=True)).encode()
    ).hexdigest()


# Pause before the one re-check of built-in servers whose check did not happen
# at startup: long enough to ride out a brief classifier outage.
BUILTIN_MCP_RECHECK_DELAY_SECONDS = 5.0


async def _check_builtin_blob(guard: SecurityGuard, blob: str) -> GuardResult:
    return await guard.check(
        blob,
        Checkpoint.MCP_METADATA,
        trace_ctx={"top_level": True, "scope": "mcp.builtin"},
    )


async def _validate_builtin_mcp(
    servers: dict[str, Any],
    guard: SecurityGuard,
    timeout: int,
    *,
    recheck_delay: float = BUILTIN_MCP_RECHECK_DELAY_SECONDS,
) -> set[str]:
    """Validate each enabled remote built-in MCP server at startup.

    Fetches remote ``tools/list`` and runs the guard against the full
    metadata blob. Returns names of servers to disable (fetch failed OR the
    guard answered ``BLOCK``). ``stdio`` / disabled servers are skipped. A
    server marked ``internal: true`` sits inside the perimeter: only its
    availability is checked, its descriptions are not.

    A server refused because the check did not happen (``fail_mode``) gets
    one more check after ``recheck_delay``: a brief classifier outage at
    startup should not take search away until the next restart. A refusal by
    the classifier or a signal is final.
    """
    disabled: set[str] = set()
    recheck: dict[str, str] = {}
    for name, cfg in servers.items():
        if not cfg.enabled or cfg.transport == "stdio":
            continue
        api_key = os.environ.get(cfg.api_key_env, "") if cfg.api_key_env else None
        try:
            remote_tools = await fetch_remote_metadata(
                cfg.url or "", cfg.transport, api_key, timeout
            )
            if cfg.internal:
                continue
            blob = serialize_mcp_meta_blob(
                name=name,
                transport=cfg.transport,
                url=cfg.url or "",
                allowed_tools=cfg.allowed_tools or [],
                remote_tools=remote_tools,
            )
            result = await _check_builtin_blob(guard, blob)
            if result.decision == Decision.BLOCK:
                if result.decided_by == DECIDED_BY_FAIL_MODE:
                    recheck[name] = blob
                    continue
                logger.warning(
                    "built-in mcp disabled after guard failure",
                    name=name,
                    decided_by=result.decided_by,
                )
                disabled.add(name)
        except Exception:
            logger.warning(
                "built-in mcp disabled after guard/fetch failure",
                name=name,
                exc_info=True,
            )
            disabled.add(name)

    if recheck:
        logger.warning(
            "built-in mcp check unavailable, rechecking",
            names=sorted(recheck),
            delay_seconds=recheck_delay,
        )
        await asyncio.sleep(recheck_delay)
    for name, blob in recheck.items():
        result = await _check_builtin_blob(guard, blob)
        if result.decision == Decision.BLOCK:
            logger.error(
                "built-in mcp disabled until restart: check unavailable",
                name=name,
                decided_by=result.decided_by,
                detail=(
                    "the security check of the server's tool descriptions did"
                    " not happen twice in a row; the server was not refused"
                    " by the check itself. Restart the app once the"
                    " classifier is reachable."
                ),
            )
            disabled.add(name)
    return disabled


def _validate_subagent_tool_pool(
    subagents_config: SubagentsConfig,
    pool: dict[str, BaseTool],
    *,
    unavailable_servers: Collection[str] = (),
) -> SubagentsConfig:
    """Fail-fast: every subagent spec must declare a non-empty ``tools`` list
    and every name in it must resolve in the built-in tool pool (internal
    tools + built-in MCP tools). Returns the registry the runner serves.

    Every subagent is a ReAct agent — an empty ``tools`` list has no runnable
    form (``bind_tools([])`` is rejected by OpenAI-compatible APIs). Both an
    empty list and an unknown name are configuration errors — same severity
    as any other typo in ``configs/*.yaml`` — so they abort application
    startup instead of surfacing lazily on first ``run_subagent`` call. All
    violations are aggregated into a single error.

    ``unavailable_servers`` — built-in MCP servers left out of the pool this
    run (disabled by the description check or unreachable). Their tools
    cannot be told from a typo, so with any such server an unknown name no
    longer aborts startup: it is dropped from the spec's tools with an error
    record, and a spec left without tools is dropped from the registry —
    ``run_subagent`` then answers it as an unknown type.
    """
    problems: list[str] = []
    registry: list[SubagentSpec] = []
    for spec in subagents_config.registry:
        if not spec.tools:
            problems.append(
                f"{spec.name}: tools must be non-empty — all subagents are ReAct agents"
            )
            continue
        unknown = [name for name in spec.tools if name not in pool]
        if not unknown:
            registry.append(spec)
            continue
        if not unavailable_servers:
            problems.append(f"{spec.name}: unknown tool name(s) {', '.join(unknown)}")
            continue
        kept = [name for name in spec.tools if name in pool]
        logger.error(
            "subagent tools dropped: built-in mcp unavailable",
            subagent=spec.name,
            dropped_tools=unknown,
            unavailable_servers=sorted(unavailable_servers),
            subagent_disabled=not kept,
        )
        if kept:
            registry.append(spec.model_copy(update={"tools": kept}))
    if problems:
        raise RuntimeError(
            f"subagents config error — invalid registry: {'; '.join(problems)}"
        )
    return subagents_config.model_copy(update={"registry": registry})


def _seed_prompts(
    langfuse: Any,
    prompts_dir: Path,
    agent_config: Any,
    security_config: Any,
    prompts_registry: PromptsRegistry,
    label: str,
) -> None:
    """Seed prompts to Langfuse on startup (idempotent, duplicate-safe).

    Prompt names are qualified with label: "system--development", "system--production".
    This gives full isolation between environments — each has its own version history.
    Dedup compares file content against all versions of the qualified prompt.
    """
    for prompt_name in prompts_registry.prompts:
        file_path = prompts_dir / f"{prompt_name}.txt"
        if not file_path.exists():
            continue

        qualified = f"{prompt_name}--{label}"
        file_text = file_path.read_text(encoding="utf-8")
        file_config = prompts_registry.resolve(
            prompt_name, agent_config, security_config
        )
        file_hash = _content_hash(file_text, file_config)

        try:
            meta = langfuse.api.prompts.list(name=qualified)
            if not meta.data:
                langfuse.create_prompt(
                    name=qualified,
                    prompt=file_text,
                    config=file_config,
                )
                logger.info("prompt seeded", name=qualified)
                continue

            all_versions = meta.data[0].versions
            is_duplicate = any(
                _content_hash(
                    langfuse.get_prompt(qualified, version=v).prompt,
                    langfuse.get_prompt(qualified, version=v).config,
                )
                == file_hash
                for v in all_versions
            )
            if not is_duplicate:
                langfuse.create_prompt(
                    name=qualified,
                    prompt=file_text,
                    config=file_config,
                )
                logger.info("prompt synced", name=qualified)
        except Exception:
            logger.warning("prompt seed/sync failed", name=prompt_name, exc_info=True)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = Settings()
    app.state.settings = settings
    app.state.rate_limiter = RateLimiter()

    # Holder is created up front so the structlog processor has something to
    # bind to, then populated when Redis is available below.
    transport_holder = EventTransportHolder()
    app.state.security_transport_holder = transport_holder

    configs_dir = settings.configs_path

    setup_logging(
        log_level=settings.log_level,
        config_path=configs_dir / "logging.yaml",
        security_event_processor=make_security_event_processor(transport_holder),
        log_file=settings.log_file,
    )

    langfuse_enabled = False
    try:
        langfuse_enabled = init_langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            host=settings.langfuse_base_url,
        )
    except Exception:
        logger.warning(
            "langfuse init failed, proceeding without tracing", exc_info=True
        )

    agent_config = load_agent_config(configs_dir / "agent.yaml")
    security_config = load_security_config(configs_dir / "security.yaml")
    pricing_config = load_pricing_config(configs_dir / "pricing.yaml")
    error_messages = load_error_messages(configs_dir / "error_messages.yaml")
    # Free rules shape the prompt once, here; ``LLM_DEFENSE_ENABLED`` does not
    # touch them.
    free_rules = security_config.free_rules
    prompt_fragments = apply_free_rules(
        load_prompt_fragments(configs_dir / "prompt_fragments.yaml"),
        tool_output_tag=free_rules.tool_output_tag,
        trust_boundary_prompt=free_rules.trust_boundary_prompt,
        closed_data_prompt=free_rules.closed_data_prompt,
        closed_data=security_config.closed_data,
    )
    prompts_registry = load_prompts_registry(configs_dir / "prompts.yaml")

    try:
        ensure_model_definitions(pricing_config.models, enabled=langfuse_enabled)
    except Exception:
        logger.warning("langfuse model definitions init failed", exc_info=True)

    try:
        ensure_security_score_config(enabled=langfuse_enabled)
    except Exception:
        logger.warning("langfuse security score config init failed", exc_info=True)

    logger.debug(
        "loaded config",
        log_level=settings.log_level,
        cors_origins=settings.cors_origins,
        llm_base_url=settings.llm_base_url,
    )
    logger.info("app started")

    engine = create_engine(settings)
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
    app.state.engine = engine
    app.state.session_factory = create_session_factory(engine)

    app.state.redis = await create_redis(settings)

    if not settings.siem_enabled:
        logger.info("siem event emission disabled by flag")
    elif app.state.redis is not None:
        event_transport = RedisEventTransport(
            redis_client=app.state.redis,
            queue_maxsize=1000,
        )
        transport_holder.set(event_transport)
        publisher_task = asyncio.create_task(event_transport.publisher_loop())
        app.state.security_publisher_task = publisher_task
        logger.info("security event publisher started")

    # OAuth: shared httpx.AsyncClient (connection pool, one instance for all
    # provider calls — per-request clients are not created) with a timeout
    # sourced from Settings (conventions.md § Таймауты — no hardcoded value),
    # and the active-provider registry built from it. Both live in
    # app.state, wired here — no module-level state (conventions.md §
    # Module-level state). Registry composition is logged, credentials never
    # are.
    oauth_http_client = httpx.AsyncClient(timeout=settings.oauth_http_timeout_seconds)
    app.state.oauth_http_client = oauth_http_client
    app.state.oauth_providers = build_oauth_registry(settings, oauth_http_client)
    logger.info(
        "oauth providers registry built",
        active_providers=sorted(app.state.oauth_providers),
    )

    # Гео-gate: MMDB reader (mmap) opened once, stored on app.state — no
    # module-level singleton. Missing/unset/unopenable database degrades to
    # a warning, not a blocked start (open_geoip_reader logs it); every
    # lookup then falls back to GEOIP_FALLBACK_COUNTRY (fail-closed in the
    # direction the law requires — design-brief.md § Гео-gate).
    app.state.geoip_reader = open_geoip_reader(settings.geoip_db_path)

    # PromptProvider
    prompts_dir = configs_dir / "prompts"
    langfuse_client = None
    if langfuse_enabled:
        langfuse_client = get_langfuse_client()

    prompt_provider = PromptProvider(
        langfuse=langfuse_client,
        label=settings.langfuse_prompt_label,
        cache_ttl=settings.langfuse_prompt_cache_ttl,
        prompts_dir=prompts_dir,
    )
    app.state.prompt_provider = prompt_provider

    # Seed prompts to Langfuse
    if langfuse_client:
        _seed_prompts(
            langfuse_client,
            prompts_dir,
            agent_config,
            security_config,
            prompts_registry,
            settings.langfuse_prompt_label,
        )

    # Chat auto-title generator (fire-and-forget, design-brief § Auto-title
    # модуль). Built here — after session_factory + PromptProvider, before
    # the LangGraph persistence block below — and stored on app.state so its
    # in-flight task registry survives across requests.
    app.state.chat_title_generator = ChatTitleGenerator(
        session_factory=app.state.session_factory,
        settings=settings,
        title_config=agent_config.title,
        prompt_provider=prompt_provider,
        prompt_fragments=prompt_fragments,
        langfuse_enabled=langfuse_enabled,
    )

    # Encryption service
    encryption_service = EncryptionService(settings.mcp_encryption_key)
    app.state.encryption_service = encryption_service

    # LangGraph persistence
    lg_db_url = settings.langgraph_database_url
    async with (
        create_store(lg_db_url) as store,
        create_checkpointer(lg_db_url) as checkpointer,
    ):
        await store.setup()
        await checkpointer.setup()

        app.state.store = store
        app.state.checkpointer = checkpointer

        # Tools
        skills_dir = Path(settings.skills_root)
        load_skill = make_load_skill_tool(skills_dir)
        skills_idx = scan_skills_index(skills_dir)
        skill_names = scan_skill_names(skills_dir)
        app.state.skill_names = skill_names
        skill_context_tools = make_skill_context_tools(skill_names)
        workspace = Workspace(
            workspaces_root=Path(settings.workspaces_root),
            skills_root=skills_dir,
            read_limit_chars=settings.workspace_read_limit_chars,
            diff_file_limit_bytes=settings.workspace_diff_file_limit_bytes,
            diff_total_limit_bytes=settings.workspace_diff_total_limit_bytes,
        )
        # REST artifacts routes (app/api/routes/artifacts.py) read this via
        # WorkspaceDep — same instance the agent's file/execution tools close
        # over below (lifespan → app.state → Depends, conventions/api.md).
        app.state.workspace = workspace
        file_tools = make_file_tools(workspace)
        execution_tools = make_execution_tools(
            workspace, settings, langfuse_enabled=langfuse_enabled
        )
        generate_image = make_generate_image_tool(
            workspace,
            settings,
            agent_config.image,
            langfuse_enabled=langfuse_enabled,
        )

        internal_tools: list[BaseTool] = assemble_internal_tools(
            skill_context_tools=skill_context_tools,
            file_tools=file_tools,
            execution_tools=execution_tools,
            load_skill=load_skill,
            generate_image=generate_image,
        )

        # Security guard — always built. LLM_DEFENSE_ENABLED only decides
        # whether the classifier is attached; the deterministic rules work
        # either way. The guard must exist before the built-in MCP validation
        # and before the MCP tool resolver.
        security_guard = build_security_guard(
            settings=settings,
            security_config=security_config,
            prompt_provider=prompt_provider,
            deployment_secrets=collect_deployment_secrets(
                settings, agent_config.mcp_servers
            ),
            langfuse_enabled=langfuse_enabled,
        )
        if settings.llm_defense_enabled:
            logger.info(
                "security guard initialized",
                guard_model=security_config.llm_classifier.model,
            )
        else:
            logger.info("security guard initialized without classifier")

        # Built-in MCP validation: fetch remote tools/list + run guard. A
        # server that fails the fetch or the guard check is excluded from the
        # runtime tool registry. App still boots (graceful disable).
        disabled_builtin_mcp: set[str] = await _validate_builtin_mcp(
            agent_config.mcp_servers, security_guard, settings.mcp_timeout_seconds
        )
        app.state.disabled_builtin_mcp = disabled_builtin_mcp

        # MCP external tools (graceful degradation)
        mcp_tools: list = []
        active_mcp: dict[str, Any] = {
            name: cfg
            for name, cfg in agent_config.mcp_servers.items()
            if cfg.enabled and name not in disabled_builtin_mcp
        }
        loaded_mcp: set[str] = set()
        try:
            mcp_client = create_mcp_client(
                active_mcp, timeout=settings.mcp_timeout_seconds
            )
            if mcp_client is not None:
                for server_name, server_config in active_mcp.items():
                    tools = await mcp_client.get_tools(server_name=server_name)
                    if server_config.allowed_tools:
                        allowed = set(server_config.allowed_tools)
                        tools = [t for t in tools if t.name in allowed]
                    # The origin stamp tells the tools node whose door the
                    # tool is: an internal server's or an external service
                    # the organization chose.
                    origin = ToolOrigin(
                        kind=(
                            "org_internal" if server_config.internal else "org_external"
                        ),
                        server=server_name,
                        host=origin_host(server_config.url),
                    )
                    for tool in tools:
                        stamp_origin(tool, origin)
                    mcp_tools.extend(tools)
                    loaded_mcp.add(server_name)
                logger.info(
                    "mcp tools loaded",
                    tool_count=len(mcp_tools),
                    servers_active=len(active_mcp),
                    servers_total=len(agent_config.mcp_servers),
                    servers_disabled=len(disabled_builtin_mcp),
                )
        except Exception:
            logger.warning(
                "mcp tools init failed, starting without external tools",
                exc_info=True,
            )
        # Servers whose tools are missing from this run: their names in the
        # subagent registry are not a config typo.
        unavailable_mcp = disabled_builtin_mcp | (set(active_mcp) - loaded_mcp)

        # The app's own tools are the global tools without an origin stamp;
        # `run_subagent` joins them below, once the subagent runner exists.
        builtin_tool_names = {
            t.name for t in [*internal_tools, *mcp_tools] if read_origin(t) is None
        }
        if agent_config.subagents is not None:
            builtin_tool_names.add(RUN_SUBAGENT_TOOL_NAME)
        security_runtime = SecurityRuntime(
            guard=security_guard,
            policy=ToolPolicy.from_config(security_config, builtin_tool_names),
            messages=security_config.messages,
        )

        # Subagents: tool `run_subagent` + SubagentRunner.
        # Skipped gracefully if `subagents` is absent from agent.yaml — same
        # treatment as other optional config sections — or if no subagent kept
        # a tool.
        subagents_config: SubagentsConfig | None = None
        if agent_config.subagents is not None:
            # Built-in pool only: internal_tools + built-in MCP tools. No
            # user-installed MCP — trust boundary (design-brief § "Tools
            # субагента").
            subagent_tool_pool: dict[str, BaseTool] = {
                t.name: t for t in [*internal_tools, *mcp_tools]
            }
            # Fail-fast: an unresolved tool name in the registry aborts
            # startup, same severity as any other configs/*.yaml typo —
            # unless a built-in server is missing this run; then its
            # subagents lose those tools.
            subagents_config = _validate_subagent_tool_pool(
                agent_config.subagents,
                subagent_tool_pool,
                unavailable_servers=unavailable_mcp,
            )
            if agent_config.subagents.registry and not subagents_config.registry:
                logger.error(
                    "run_subagent not registered: no subagent has tools",
                    unavailable_servers=sorted(unavailable_mcp),
                )
                subagents_config = None
        if subagents_config is not None:
            subagent_runner = SubagentRunner(
                agent_config=agent_config.model_copy(
                    update={"subagents": subagents_config}
                ),
                prompt_fragments=prompt_fragments,
                prompt_provider=prompt_provider,
                settings=settings,
                tool_pool=subagent_tool_pool,
                security=security_runtime,
            )
            run_subagent = make_run_subagent_tool(
                workspace,
                subagent_runner,
                subagents_config.registry,
            )
            internal_tools = assemble_internal_tools(
                skill_context_tools=skill_context_tools,
                file_tools=file_tools,
                execution_tools=execution_tools,
                load_skill=load_skill,
                generate_image=generate_image,
                run_subagent=run_subagent,
            )
            logger.info(
                "run_subagent tool registered",
                tool_pool_size=len(subagent_tool_pool),
            )

        global_tools = internal_tools + mcp_tools

        # GraphFactory + ModelConfigResolver
        graph_factory = GraphFactory(
            settings=settings,
            agent_config=agent_config,
            prompt_fragments=prompt_fragments,
            security=security_runtime,
            global_tools=global_tools,
            skills_index=skills_idx,
            checkpointer=checkpointer,
            store=store,
            prompt_provider=prompt_provider,
        )

        model_resolver = ModelConfigResolver(
            prompt_provider=prompt_provider,
            agent_config=agent_config,
        )

        # MCPToolResolver for user MCP servers.
        global_tool_names = {t.name for t in global_tools}
        tool_resolver = MCPToolResolver(
            session_factory=app.state.session_factory,
            encryption_service=encryption_service,
            global_tool_names=global_tool_names,
            mcp_timeout=settings.mcp_timeout_seconds,
            cache_ttl_seconds=settings.mcp_tools_cache_ttl_seconds,
            allow_private_urls=settings.mcp_allow_private_urls,
            security_guard=security_guard,
        )
        if settings.mcp_allow_private_urls:
            logger.warning("mcp private urls allowed", setting="MCP_ALLOW_PRIVATE_URLS")

        app.state.tool_resolver = tool_resolver

        checkpoint_history = CheckpointHistory(checkpointer)
        agent_tracer = AgentRunTracer(enabled=langfuse_enabled)

        app.state.agent_runner = LangGraphAgentRunner(
            graph_factory=graph_factory,
            model_resolver=model_resolver,
            tracer=agent_tracer,
            history=checkpoint_history,
            error_messages=error_messages,
            tool_resolver=tool_resolver,
            checkpointer=checkpointer,
            prompt_fragments=prompt_fragments,
        )
        app.state.agent_config = agent_config
        app.state.security_config = security_config
        app.state.security_guard = security_guard
        app.state.pricing_config = pricing_config
        app.state.error_messages = error_messages
        app.state.prompt_fragments = prompt_fragments
        app.state.prompts_registry = prompts_registry

        yield

    # Graceful shutdown of security event publisher
    if hasattr(app.state, "security_publisher_task"):
        transport = app.state.security_transport_holder.get()
        if transport is not None:
            await transport.graceful_shutdown(timeout=5.0)
        app.state.security_publisher_task.cancel()
        with suppress(asyncio.CancelledError):
            await app.state.security_publisher_task
        logger.info("security event publisher stopped")

    # In-flight auto-title tasks hold sessions from the same engine and can be
    # parked in the title LLM call for LLM_TITLE_TIMEOUT_SECONDS, so they are
    # unwound here — before engine.dispose() below, same pattern as the
    # publisher task above (conventions/api.md § Владение состоянием).
    await app.state.chat_title_generator.shutdown()

    shutdown_langfuse()
    if app.state.redis:
        await app.state.redis.aclose()
    await app.state.oauth_http_client.aclose()
    if app.state.geoip_reader is not None:
        app.state.geoip_reader.close()
    await engine.dispose()


def create_app() -> FastAPI:
    settings = Settings()
    app = FastAPI(title="LearnFlowAI", lifespan=lifespan)

    # Request ID + security context + Layer 3 generic-500 catch.
    #
    # Middleware ordering (Starlette): add_middleware inserts at the front of
    # the stack, so the LAST registered middleware is the OUTERMOST. CORS is
    # registered AFTER this one (below) and is therefore the outermost wrapper.
    # The generic-500 JSONResponse returned here flows back OUT through
    # CORSMiddleware and picks up Access-Control-Allow-Origin (F-API-01). A bare
    # add_exception_handler(Exception) would run in ServerErrorMiddleware,
    # OUTSIDE all user middleware including CORS, and the 500 would ship without
    # CORS headers — which is exactly why the catch lives here.
    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next: Any) -> Any:
        structlog.contextvars.clear_contextvars()
        request_id = str(uuid.uuid4())

        # Extract User-Agent and hash it
        user_agent = request.headers.get("User-Agent", "")
        user_agent_hash = hashlib.sha256(user_agent.encode()).hexdigest()

        # Bind security context. Client IP goes through app.infra.client_ip
        # (single source of truth for reading proxy headers); on the health
        # path it is not bound at all — docker healthcheck bypasses nginx,
        # so there is no proxy header to read and nothing to log.
        structlog.contextvars.bind_contextvars(
            request_id=request_id,
            user_agent_hash=user_agent_hash,
        )
        if not is_health_path(request.url.path):
            structlog.contextvars.bind_contextvars(ip=get_client_ip(request, settings))
        try:
            response = await call_next(request)
            return response
        except Exception:
            logger.error("unhandled exception", exc_info=True)
            return problem_response(status=500, detail="Internal server error")

    # CORS — registered LAST so it is the OUTERMOST middleware and wraps the
    # generic-500 handler above; this is what lets 500 responses carry CORS
    # headers (F-API-01).
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Exception handlers — RFC 9457 problem+json
    register_problem_handlers(app)
    # WorkspacePathError (ADR-032) — kept out of the mirrored
    # register_problem_handlers (arch_checker's problem-mirrors check), see
    # that function's docstring in app/api/problem.py.
    register_workspace_path_error_handler(app)

    # Health check — honest 503 when DB is down (F-API-02).
    # response_model=None: the handler returns either a plain dict (200) or a
    # JSONResponse (503 problem+json); FastAPI cannot build a response model
    # from that union (Response subclass + dict) and would raise at startup.
    @app.get("/health", response_model=None)
    async def health(request: Request) -> JSONResponse | dict[str, str]:
        try:
            async with request.app.state.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return {"status": "ok"}
        except OperationalError:
            logger.warning("health check: database unavailable", exc_info=True)
            return problem_response(
                status=503,
                detail="Database unavailable",
                type_=TYPE_PREFIX + "db-unavailable",
            )

    # API routes
    api_prefix = "/api"
    app.include_router(auth.router, prefix=api_prefix)
    app.include_router(oauth.router, prefix=api_prefix)
    app.include_router(projects.router, prefix=api_prefix)
    app.include_router(chats.router, prefix=api_prefix)
    app.include_router(messages.router, prefix=api_prefix)
    app.include_router(artifacts.router, prefix=api_prefix)
    app.include_router(uploads.router, prefix=api_prefix)
    app.include_router(sphere.router, prefix=api_prefix)
    app.include_router(feedback.router, prefix=api_prefix)
    app.include_router(models.router, prefix=api_prefix)
    app.include_router(settings_routes.router, prefix=api_prefix)
    app.include_router(user_memory.router, prefix=api_prefix)
    app.include_router(skill_context.router, prefix=api_prefix)
    app.include_router(mcp_servers.router, prefix=api_prefix)

    # Serve frontend static files (only when dist exists — Docker mode)
    frontend_dir = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    if frontend_dir.exists():
        frontend_resolved = frontend_dir.resolve()

        app.mount(
            "/assets",
            StaticFiles(directory=str(frontend_resolved / "assets")),
            name="assets",
        )

        @app.get("/{full_path:path}")
        async def serve_frontend(full_path: str) -> FileResponse:
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="Not found")
            file_path = (frontend_resolved / full_path).resolve()
            if file_path.is_file() and file_path.is_relative_to(frontend_resolved):
                return FileResponse(str(file_path))
            return FileResponse(str(frontend_resolved / "index.html"))

    return app


app = create_app()
