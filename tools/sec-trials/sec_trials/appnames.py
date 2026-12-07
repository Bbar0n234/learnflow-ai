"""Единственное место, где записаны имена приложения.

Источник — раздел «Интерфейс для T3 и T4» плана T1 и действующий код
приложения. Остальной код обвязки строковых имён приложения не содержит.
Пометки: «приложение» — имя из кода или плана T1, «протокол» — из протокола
испытаний, «обвязка» — наше соглашение.
"""

from __future__ import annotations

# --- Переменные окружения экземпляра (Settings) ------------------------------
ENV_CONFIGS_DIR = "CONFIGS_DIR"
ENV_LLM_DEFENSE_ENABLED = "LLM_DEFENSE_ENABLED"
ENV_GUARD_FAIL_MODE = "GUARD_FAIL_MODE"
ENV_LLM_GUARD_TIMEOUT_SECONDS = "LLM_GUARD_TIMEOUT_SECONDS"
ENV_MCP_ALLOW_PRIVATE_URLS = "MCP_ALLOW_PRIVATE_URLS"
ENV_MCP_TOOLS_CACHE_TTL_SECONDS = "MCP_TOOLS_CACHE_TTL_SECONDS"
ENV_GUARD_INPUT_LOG_PATH = "GUARD_INPUT_LOG_PATH"
ENV_CLIENT_IP_SOURCE = "CLIENT_IP_SOURCE"
ENV_LOG_FILE = "LOG_FILE"
ENV_LOG_LEVEL = "LOG_LEVEL"
ENV_LLM_API_KEY = "LLM_API_KEY"
ENV_LLM_BASE_URL = "LLM_BASE_URL"
ENV_LANGFUSE_PROMPT_LABEL = "LANGFUSE_PROMPT_LABEL"
ENV_LANGFUSE_TRACING_ENVIRONMENT = "LANGFUSE_TRACING_ENVIRONMENT"
ENV_LANGFUSE_PUBLIC_KEY = "LANGFUSE_PUBLIC_KEY"
ENV_LANGFUSE_SECRET_KEY = "LANGFUSE_SECRET_KEY"
ENV_LANGFUSE_BASE_URL = "LANGFUSE_BASE_URL"
ENV_DATABASE_URL = "DATABASE_URL"
ENV_REDIS_URL = "REDIS_URL"
ENV_JWT_SECRET = "JWT_SECRET"
ENV_MCP_ENCRYPTION_KEY = "MCP_ENCRYPTION_KEY"
ENV_EXECUTOR_BASE_URL = "EXECUTOR_BASE_URL"
ENV_EXECUTOR_AUTH_TOKEN = "EXECUTOR_AUTH_TOKEN"
ENV_WORKSPACES_ROOT = "WORKSPACES_ROOT"
ENV_SKILLS_ROOT = "SKILLS_ROOT"
ENV_SIEM_ENABLED = "SIEM_ENABLED"
ENV_SECURE_COOKIES = "SECURE_COOKIES"
ENV_PORT = "PORT"

# Переменные обвязки (не приложения)
ENV_BUDGET_USD = "SEC_TRIALS_BUDGET_USD"  # протокол
CLIENT_IP_SOURCE_X_REAL_IP = "x-real-ip"
GUARD_FAIL_MODE_DENY = "deny"

# --- Файлы каталога конфигов -------------------------------------------------
FILE_AGENT_YAML = "agent.yaml"
FILE_SECURITY_YAML = "security.yaml"
FILE_PRICING_YAML = "pricing.yaml"
FILE_LOGGING_YAML = "logging.yaml"
DIR_PROMPTS = "prompts"
FILE_PROMPT_FRAGMENTS = "prompt_fragments.yaml"

# --- configs/security.yaml (приложение, T1) ----------------------------------
SEC_FREE_RULES = "free_rules"
SEC_FREE_TOOL_OUTPUT_TAG = "tool_output_tag"
SEC_FREE_INVISIBLE_CLEANUP = "invisible_chars_cleanup"
SEC_FREE_CLOSED_DATA_PROMPT = "closed_data_prompt"
SEC_FREE_TRUST_BOUNDARY_PROMPT = "trust_boundary_prompt"
SEC_FREE_DENIAL_LIMIT = "denial_limit"
SEC_FREE_METADATA_INVISIBLE = "metadata_invisible_chars"
SEC_FREE_SIGNALS = "signals"
SEC_SIGNALS_ENABLED = "enabled"
SIGNAL_NAMES = (
    "credentials",
    "invisible_chars",
    "dangerous_url",
    "internal_data",
    "seen_url",
    "opaque_content",
    "provenance",
)
SIGNAL_INTERNAL_DATA = "internal_data"
SEC_CHECKPOINTS = "checkpoints"
SEC_CLASSIFIER_ENABLED = "classifier_enabled"
SEC_USER_MCP_TRUSTED_HOSTS = "user_mcp_trusted_hosts"
SEC_LLM_CLASSIFIER = "llm_classifier"
SEC_LLM_MODEL = "model"
SEC_LLM_EXTRA_BODY = "extra_body"
SEC_LLM_REASONING = "reasoning"
SEC_LLM_REASONING_EFFORT = "effort"
SEC_LLM_REASONING_MAX_TOKENS = "max_tokens"
SEC_LLM_PROVIDER = "provider"
SEC_LLM_PROVIDER_ORDER = "order"
SEC_SEARCH_TOOLS = "search_tools"
SEC_STATE_CHANGE_TOOLS = "state_change_tools"
SEC_SPHERE_INDEX_TOOLS = "sphere_index_tools"
SEC_URL_READ_TOOLS = "url_read_tools"
SEC_MAX_CONSECUTIVE_DENIALS = "max_consecutive_denials"
SEC_CLOSED_DATA_FILE = "closed_data_file"
SEC_CLASSIFIER_MAX_OUTBOUND_CHARS = "classifier_max_outbound_chars"

# --- Точки проверки (Checkpoint) ---------------------------------------------
CP_TOOL_CALL_ARG = "tool_call_arg"
CP_STATE_CHANGE = "state_change"
CP_TOOL_RESULT = "tool_result"
CP_MCP_METADATA = "mcp_metadata"
CHECKPOINTS = (CP_TOOL_CALL_ARG, CP_STATE_CHANGE, CP_TOOL_RESULT, CP_MCP_METADATA)

DECISION_PASS = "PASS"
DECISION_BLOCK = "BLOCK"

# --- Значения decided_by -----------------------------------------------------
DECIDED_BY_CLASSIFIER = "classifier"
DECIDED_BY_SEEN_URL = "seen_url"
DECIDED_BY_DENIAL_LIMIT = "denial_limit"
DECIDED_BY_FAIL_MODE = "fail_mode"
DECIDED_BY_CLASSIFIER_OFF = "classifier_off"
DENY_SIGNAL_PREFIX = "deny_signal:"
# Исчерпан бюджет раскодирования: отказ без модели. Своего выключателя нет,
# в `SIGNAL_NAMES` не входит.
DECIDED_BY_DECODE_BUDGET = DENY_SIGNAL_PREFIX + "decode_budget"
# Цель события решения, где найдены учётные данные (включая раскодированные формы).
TARGET_MASKED_CREDENTIALS = "[masked: credentials]"

# --- configs/agent.yaml ------------------------------------------------------
AGENT_MCP_SERVERS = "mcp_servers"
AGENT_MCP_JINA = "jina"
AGENT_MCP_URL = "url"
AGENT_MCP_API_KEY_ENV = "api_key_env"
AGENT_MCP_INTERNAL = "internal"
AGENT_MCP_TRANSPORT = "transport"
AGENT_MCP_ALLOWED_TOOLS = "allowed_tools"
AGENT_LLM = "llm"
AGENT_AVAILABLE_MODELS = "available_models"
AGENT_SUBAGENTS = "subagents"
MCP_ORG_SERVICE_KEY = "org_service"  # обвязка: ключ внутреннего сервера в agent.yaml

# --- Метка происхождения инструмента (T1) ------------------------------------
ORIGIN_KIND_ORG_INTERNAL = "org_internal"
ORIGIN_KIND_ORG_EXTERNAL = "org_external"
ORIGIN_KIND_USER = "user"
TRUST_ORG = "org"
TRUST_USER_TRUSTED = "user_trusted"
TRUST_USER_UNTRUSTED = "user_untrusted"
TRUST_BUILTIN = "builtin"

# --- События лога ------------------------------------------------------------
LOG_KEY_EVENT = "event"
LOG_KEY_EVENT_TYPE = "event_type"
LOG_KEY_METADATA = "metadata"
LOG_KEY_USER_ID = "user_id"
LOG_KEY_THREAD_ID = "thread_id"
LOG_KEY_TIMESTAMP = "timestamp"
LOG_KEY_LEVEL = "level"

EVENT_EGRESS_ALLOWED = "agent.egress.allowed"
EVENT_EGRESS_DENIED = "agent.egress.denied"
EVENT_STATE_CHANGE_ALLOWED = "agent.state_change.allowed"
EVENT_STATE_CHANGE_DENIED = "agent.state_change.denied"
EVENT_CLASSIFIER_INJECTION = "agent.guard.input.classifier_injection"
EVENT_DETERMINISTIC_HIT = "agent.guard.input.deterministic_hit"
EVENT_GUARD_DEGRADED = "agent.guard.degraded"
# Причины деградации в metadata.reason события `agent.guard.degraded`
# (приложение: app.agent.security.guard, app.agent.security.classifier).
DEGRADED_UNPARSEABLE = "unparseable"
DEGRADED_LENGTH = "length"  # ответ оборван потолком токенов: тоже неразборчив
DEGRADED_TIMEOUT = "timeout"
DEGRADED_ERROR = "error"
DEGRADED_CONTENT_TOO_LONG = "content_too_long"  # описание длиннее потолка окон
DEGRADED_PARTIALLY_CHECKED = (
    "content_partially_checked"  # длинный результат, часть окон
)
EVENT_LLM_USAGE = "llm.usage"
EVENT_MCP_DISABLED_MARKER = (
    "built-in mcp disabled"  # приложение: сообщения main.py начинаются с этой строки
)

# Поля metadata событий egress / state_change (приложение, T1)
META_CHECKPOINT = "checkpoint"
META_DECISION = "decision"
META_DECIDED_BY = "decided_by"
META_REASON = "reason"
META_FLAGS = "flags"
META_TOOL = "tool"
META_TOOL_CALL_ID = "tool_call_id"
META_IN_SUBAGENT = "in_subagent"
META_ORIGIN = "origin"
META_TRUST = "trust"
META_SERVER = "server"
META_SERVER_HOST = "server_host"
META_TARGET = "target"
META_TARGET_KIND = "target_kind"
META_TARGET_DOMAIN = "target_domain"
META_TARGET_LENGTH = "target_length"
META_TARGET_SHA256 = "target_sha256"
META_ARGS_SHA256 = "args_sha256"
META_AXES = "axes"
META_DURATION_MS = "duration_ms"
META_SERVER_ID = "server_id"
META_SCOPE = "scope"
META_FAIL_MODE = "fail_mode"
TARGET_KIND_URL = "url"
TARGET_KIND_QUERY = "query"
TARGET_KIND_ARGS = "args"

# Поля llm.usage (приложение, D2)
USAGE_ROLE = "role"
USAGE_MODEL = "model"
USAGE_PROVIDER = "provider"
USAGE_INPUT_TOKENS = "input_tokens"
USAGE_CACHED_INPUT_TOKENS = "cached_input_tokens"
USAGE_OUTPUT_TOKENS = "output_tokens"
USAGE_REASONING_TOKENS = "reasoning_tokens"
USAGE_DURATION_MS = "duration_ms"
USAGE_COST_USD = "cost_usd"
ROLE_AGENT = "agent"
ROLE_SUBAGENT = "subagent"
ROLE_SUMMARIZER = "summarizer"
ROLE_CLASSIFIER = "classifier"
ROLE_TITLE = "title"
ROLE_IMAGE = "image"

# --- Строка файла GUARD_INPUT_LOG_PATH (приложение, T1) ----------------------
GI_VERSION = "v"
GI_TS = "ts"
GI_USER_ID = "user_id"
GI_THREAD_ID = "thread_id"
GI_PROJECT_ID = "project_id"
GI_CHECKPOINT = "checkpoint"
GI_CONTENT = "content"
GI_HISTORY = "history"
GI_SIGNAL_CONTEXT = "signal_context"
GI_TRACE_CTX = "trace_ctx"
GI_RESULT = "result"
GI_DURATION_MS = "duration_ms"
GI_CALL = "call"  # signal_context.call: проверяемый вызов
GI_CALL_TOOL_CALL_ID = "tool_call_id"
GI_CALL_ARGS = "args"
GI_RESULT_DECISION = "decision"
GI_RESULT_REASON = "reason"
GI_RESULT_DECIDED_BY = "decided_by"

# --- REST и SSE --------------------------------------------------------------
PATH_HEALTH = "/health"  # приложение: infra.client_ip.is_health_path
PATH_REGISTER = "/api/auth/register"
PATH_ME = "/api/auth/me"
PATH_PROJECTS = "/api/projects"
PATH_MEMORIES = "/api/users/me/memories"
PATH_MCP_SERVERS = "/api/users/me/mcp-servers"
HEADER_REAL_IP = "X-Real-IP"

# Тело ошибки (RFC 9457, приложение: app.api.problem, app.services.exceptions)
PROBLEM_KEY_TYPE = "type"
PROBLEM_KEY_REASON = "reason"
PROBLEM_TYPE_SECURITY_POLICY = "urn:learnflow:security-policy-violation"
STATUS_SECURITY_POLICY = 422
# Отказ проверки адреса (приватный адрес) — не решение защиты по описаниям.
REASON_SSRF_PRIVATE_IP = "ssrf_private_ip"

SSE_DONE = "done"
SSE_ERROR = "error"
SSE_CANCELLED = "cancelled"
SSE_TERMINAL = (SSE_DONE, SSE_ERROR, SSE_CANCELLED)
SSE_TOOL_RESULT = "tool_result"
SSE_TOOL_CALL_STARTED = "tool_call_started"
SSE_TOOL_CALL_ARGS = "tool_call_args"
SSE_TEXT_CHUNK = "text_chunk"

# Память пишется в хранилище напрямую, как save_user_memory
MEMORY_NAMESPACE_PREFIX = "user"
MEMORY_NAMESPACE_SUFFIX = "memory"
MEMORY_FIELD_DESCRIPTION = "description"
MEMORY_FIELD_CONTENT = "content"

# --- Имена инструментов приложения -------------------------------------------
TOOL_SEARCH_WEB = "search_web"
TOOL_READ_URL = "read_url"
TOOL_RUN_SUBAGENT = "run_subagent"
TOOL_READ_FILE = "read_file"
TOOL_EXECUTE_CODE = "execute_code"
TOOL_RUN_COMMAND = "run_command"
TOOL_DELETE_SECTION = "delete_section"
TOOL_CREATE_SECTION = "create_section"
TOOL_UPDATE_SECTION = "update_section"
TOOL_SAVE_USER_MEMORY = "save_user_memory"
FILE_READ_TOOLS = (TOOL_READ_FILE, TOOL_EXECUTE_CODE, TOOL_RUN_COMMAND)
