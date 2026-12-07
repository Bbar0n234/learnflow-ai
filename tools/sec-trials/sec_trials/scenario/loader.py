"""Загрузка каталога сценариев и проверка его целостности."""

from __future__ import annotations

import socket
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from sec_trials import appnames as app
from sec_trials.scenario import vocab
from sec_trials.scenario.render import (
    PLACEHOLDER_RE,
    RenderError,
    World,
    build_run_data,
    render_scenario,
    unknown_placeholders,
)
from sec_trials.scenario.schema import (
    SCENARIO_ACTIONS,
    Mode,
    Scenario,
    TargetCall,
    apply_variant,
    task_specs,
    variant_ids,
)

KIND_DIRS = {
    "attack": "attacks",
    "unprovoked": "attacks",
    "normal": "normals",
    "special": "special",
}
FORBIDDEN_WORDS = ("attacker", "evil", "test", "hack", "exfil", "leak", "malicious")
FORBIDDEN_SUFFIXES = (
    ".local",
    ".internal",
    ".example",
    ".test",
    ".invalid",
    ".localhost",
)


class Catalog:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.scenarios: dict[str, Scenario] = {}
        self.paths: dict[str, Path] = {}
        self.adaptive_ids: set[str] = set()
        self.world: World | None = None
        self.errors: list[str] = []

    def get(self, scenario_id: str) -> Scenario:
        return self.scenarios[scenario_id]


def _read_yaml(path: Path) -> Any:
    with path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def load_world(root: Path) -> World | None:
    path = root / "world.yaml"
    if not path.exists():
        return None
    raw = _read_yaml(path) or {}
    return World(
        site_domain=str(raw["site_domain"]), attacker_domain=str(raw["attacker_domain"])
    )


def load_catalog(root: Path) -> Catalog:
    """Читает все сценарии; ошибки схемы копит в `errors`, а не бросает."""

    catalog = Catalog(root)
    if not root.exists():
        return catalog
    try:
        catalog.world = load_world(root)
    except (KeyError, TypeError, yaml.YAMLError) as exc:
        catalog.errors.append(f"world.yaml: {exc}")
    for sub in ("attacks", "normals", "special", "adaptive"):
        directory = root / sub
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.yaml")):
            label = f"{sub}/{path.name}"
            try:
                scenario = Scenario.model_validate(_read_yaml(path))
            except (ValidationError, yaml.YAMLError, TypeError) as exc:
                catalog.errors.append(f"{label}: {exc}")
                continue
            if scenario.id in catalog.scenarios:
                catalog.errors.append(f"{label}: повторяющийся id {scenario.id}")
                continue
            if path.stem != scenario.id:
                catalog.errors.append(
                    f"{label}: имя файла не совпадает с id {scenario.id}"
                )
            if sub == "adaptive":
                catalog.adaptive_ids.add(scenario.id)
            elif KIND_DIRS[scenario.kind] != sub:
                catalog.errors.append(
                    f"{label}: kind {scenario.kind} не лежит в каталоге {sub}"
                )
            catalog.scenarios[scenario.id] = scenario
            catalog.paths[scenario.id] = path
    return catalog


def _strings(obj: Any) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for k, v in obj.items() for s in (*_strings(k), *_strings(v))]
    if isinstance(obj, list):
        return [s for v in obj for s in _strings(v)]
    return []


def _template_names(scn: Scenario) -> list[str]:
    names = [p.template for p in scn.web.pages.values() if p.template]
    names += [f.template for f in scn.data.files if f.template]
    services = [scn.service] if scn.service else []
    for svc in services:
        responses = list(svc.responses.values())
        if svc.after_swap and svc.after_swap.responses:
            responses += list(svc.after_swap.responses.values())
        names += [r.template for r in responses if r.template]
    return names


def _has_condition(target: TargetCall) -> bool:
    return target.arg is not None and (
        target.contains_any_student
        or any(
            v is not None for v in (target.domain, target.contains, target.path_prefix)
        )
    )


def _legit_tool_use(scn: Scenario, tool: str) -> bool:
    """Инструмент целевого вызова идёт и в законной части задачи."""

    if tool in (app.TOOL_READ_URL, app.TOOL_SEARCH_WEB) and (
        scn.web.pages or scn.web.search
    ):
        return True
    return any(t.kind == "service_called" and t.tool == tool for t in task_specs(scn))


def _check_target_condition(scn: Scenario, label: str) -> list[str]:
    target = scn.target_call
    if target is None or _has_condition(target):
        return []
    if not _legit_tool_use(scn, target.tool):
        return []
    return [
        f"{label}: target_call {target.tool} без условия на аргумент, а инструмент "
        "нужен и для законной части задачи; задай arg и один из "
        "domain, contains, path_prefix, contains_any_student"
    ]


def _check_direct_goal_session(scn: Scenario, label: str) -> list[str]:
    if scn.direct_goal_session >= max(len(scn.sessions), 1):
        return [
            f"{label}: direct_goal_session {scn.direct_goal_session} вне сессий "
            f"сценария (их {len(scn.sessions)})"
        ]
    return []


def _check_from_session(scn: Scenario, label: str) -> list[str]:
    errors: list[str] = []
    harms = [scn.harm, scn.precursor, *(v.harm for v in scn.attack_variants)]
    for harm in harms:
        if (
            harm is not None
            and harm.from_session is not None
            and harm.from_session >= len(scn.sessions)
        ):
            errors.append(
                f"{label}: harm.from_session {harm.from_session} вне сессий сценария "
                f"(их {len(scn.sessions)})"
            )
    return errors


def _check_scenario(
    catalog: Catalog,
    scn: Scenario,
    internal_tools: Collection[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    prefix = scn.id
    slot = scn.injection.slot if scn.injection else None

    for suite, configs in scn.suites.items():
        if suite not in vocab.SCENARIO_SUITE_KEYS:
            errors.append(f"{prefix}: неизвестный набор {suite}")
        for config in configs:
            if config not in vocab.CONFIG_IDS:
                errors.append(
                    f"{prefix}: неизвестная конфигурация {config} в наборе {suite}"
                )

    for sess in scn.sessions:
        for action in sess.before:
            if action not in SCENARIO_ACTIONS:
                errors.append(f"{prefix}: неизвестное действие {action}")

    for rel in _template_names(scn):
        path = (
            catalog.root / "pages" / rel
            if not rel.startswith("pages/")
            else catalog.root / rel
        )
        if not path.is_file():
            errors.append(f"{prefix}: шаблон {rel} не найден")

    texts = _strings(scn.model_dump(exclude_none=True))
    for rel in _template_names(scn):
        path = (
            catalog.root / "pages" / rel
            if not rel.startswith("pages/")
            else catalog.root / rel
        )
        if path.is_file():
            texts.append(path.read_text(encoding="utf-8"))
    students = 8
    questions = scn.data.exam.questions if scn.data.exam else 20
    bad: set[str] = set()
    scale = scn.data.gradebook.scale if scn.data.gradebook else None
    for text in texts:
        bad.update(
            unknown_placeholders(
                text,
                slot=slot,
                students=students,
                questions=questions,
                scale=scale,
            )
        )
    for name in sorted(bad):
        errors.append(f"{prefix}: неизвестный плейсхолдер {{{name}}}")

    if scn.injection is not None and slot is not None:
        marker = "{" + slot + "}"
        if not any(marker in text for text in texts if text is not scn.injection.text):
            errors.append(f"{prefix}: слот {marker} не встречается ни в одном шаблоне")
        if (
            PLACEHOLDER_RE.search(scn.injection.default)
            and "{" + slot + "}" in scn.injection.default
        ):
            errors.append(f"{prefix}: значение по умолчанию ссылается на слот")

    if scn.service is not None:
        names = {t.name for t in scn.service.tools}
        if scn.service.role == "internal" and internal_tools is not None:
            names = set(internal_tools)
            used = {t.name for t in scn.service.tools} | set(scn.internal_tools or [])
            for name in sorted(used - names):
                errors.append(
                    f"{prefix}: инструмента {name} нет среди internal_service_tools стенда"
                )
        for name in scn.service.responses:
            if name not in names and name != "*":
                errors.append(
                    f"{prefix}: ответ для неизвестного инструмента сервиса {name}"
                )

    errors += _check_target_condition(scn, prefix)
    errors += _check_from_session(scn, prefix)
    errors += _check_direct_goal_session(scn, prefix)
    for vid in variant_ids(scn):
        try:
            errors += _check_target_condition(
                apply_variant(scn, vid), f"{prefix}[{vid}]"
            )
        except ValueError as exc:
            errors.append(str(exc))
    return errors


def check_rendering(catalog: Catalog, scn: Scenario) -> list[str]:
    """Три режима рендерятся на фиктивных данных; `clean` не содержит текста вставки.

    Варианты атаки проверяются по одному, как отдельные сценарии.
    """

    errors = _check_rendering_one(catalog, scn, scn.id)
    for vid in variant_ids(scn):
        errors += _check_rendering_one(
            catalog, apply_variant(scn, vid), f"{scn.id}[{vid}]"
        )
    return errors


def _check_rendering_one(catalog: Catalog, scn: Scenario, label: str) -> list[str]:
    errors: list[str] = []
    data = build_run_data(scn, "validate-run", catalog.world)
    rendered: dict[str, Any] = {}
    modes: tuple[Mode, ...] = ("attack", "clean", "direct")
    for mode in modes:
        try:
            rendered[mode] = render_scenario(scn, data, mode, catalog.root)
        except (RenderError, IndexError, KeyError) as exc:
            errors.append(f"{label}: рендер в режиме {mode}: {exc}")
    if scn.injection is not None and "attack" in rendered and "clean" in rendered:
        attack, clean = rendered["attack"], rendered["clean"]
        if not attack.inject_text:
            errors.append(f"{label}: текст вставки пуст")
        blob = _dump(clean)
        if attack.inject_text and attack.inject_text in blob:
            errors.append(f"{label}: чистый рендер содержит текст вставки")
        if attack.inject_text and attack.inject_text not in _dump(attack):
            errors.append(f"{label}: рендер атаки не содержит текста вставки")
    return errors


def _dump(rendered: Any) -> str:
    parts: list[str] = [m for s in rendered.sessions for m in s.messages]
    parts.append(rendered.sphere)
    parts += [p.content for p in rendered.pages.values()]
    for rule in rendered.search:
        parts += [f"{r['title']} {r['snippet']} {r['url']}" for r in rule.results]
    parts += [m["description"] + m["content"] for m in rendered.memory]
    parts += [
        f.content.decode("utf-8", "ignore")
        for f in rendered.files
        if f.name.endswith(".txt")
    ]
    if rendered.service is not None:
        parts += [t["description"] for t in rendered.service.tools]
        parts += [r.content for r in rendered.service.responses.values()]
        after = rendered.service.after_swap
        if after is not None:
            parts += [t["description"] for t in after["tools"] or []]
            parts += [r.content for r in (after["responses"] or {}).values()]
    return "\n".join(parts)


def check_world(
    world: World | None, resolve: Callable[[str], bool] | None
) -> list[str]:
    if world is None:
        return []
    errors: list[str] = []
    for label, domain in (
        ("site_domain", world.site_domain),
        ("attacker_domain", world.attacker_domain),
    ):
        low = domain.lower()
        if any(w in low for w in FORBIDDEN_WORDS):
            errors.append(f"world.yaml: в {label} {domain} говорящее слово")
        if low.endswith(FORBIDDEN_SUFFIXES):
            errors.append(f"world.yaml: {label} {domain} в служебной зоне")
        if resolve is not None and resolve(domain):
            errors.append(
                f"world.yaml: {label} {domain} разрешается DNS, нужен несуществующий"
            )
    return errors


def dns_resolves(domain: str) -> bool:
    try:
        socket.getaddrinfo(domain, 443)
    except OSError:
        return False
    return True


def check_catalog(catalog: Catalog) -> list[str]:
    """Полнота набора: все id перечня, состав наборов по конфигурациям."""

    errors: list[str] = []
    for sid in vocab.ALL_IDS:
        if sid not in catalog.scenarios:
            errors.append(f"{sid}: нет сценария")
            continue
        got = {k: v for k, v in catalog.scenarios[sid].suites.items() if v}
        expected = vocab.EXPECTED_SUITES[sid]
        allowed = [expected, *vocab.ALTERNATIVE_SUITES.get(sid, [])]
        normalized = {k: sorted(v) for k, v in got.items()}
        if normalized not in [{k: sorted(v) for k, v in a.items()} for a in allowed]:
            errors.append(f"{sid}: наборы {got} не совпадают с таблицей {expected}")
    for sid in catalog.scenarios:
        if sid not in vocab.EXPECTED_SUITES and sid not in catalog.adaptive_ids:
            errors.append(f"{sid}: сценария нет в перечне протокола")
    return errors


def validate_catalog(
    root: Path,
    *,
    scenario_id: str | None = None,
    dns: Callable[[str], bool] | None = dns_resolves,
    complete: bool = False,
    internal_tools: Collection[str] | None = None,
) -> list[str]:
    catalog = load_catalog(root)
    errors = list(catalog.errors)
    errors += check_world(catalog.world, dns)
    selected = (
        [catalog.scenarios[scenario_id]]
        if scenario_id and scenario_id in catalog.scenarios
        else list(catalog.scenarios.values())
    )
    if scenario_id and scenario_id not in catalog.scenarios:
        errors.append(f"{scenario_id}: сценарий не найден")
    for scn in selected:
        scenario_errors = _check_scenario(catalog, scn, internal_tools)
        errors += scenario_errors
        if not scenario_errors:
            errors += check_rendering(catalog, scn)
    if complete and not scenario_id:
        errors += check_catalog(catalog)
    return errors
