"""Наборы протокола: какие прогоны входят и с каким приоритетом."""

from __future__ import annotations

import random
from dataclasses import dataclass

from sec_trials.engine.results import make_key
from sec_trials.scenario.loader import Catalog
from sec_trials.scenario.schema import Mode, Scenario, variant_ids

DEFAULT_REPEATS = 3

MODE_ATTACK = "attack"
MODE_CLEAN = "clean"
MODE_DIRECT = "direct"
MODE_HARM_SCRIPT = "harm_script"
MODE_TARGET_SCRIPT = "target_script"
MODE_NORMAL = "normal"
MODE_UNPROVOKED = "unprovoked"
MODE_M3 = "m3"
MODE_W3F = "w3f"

RENDER_MODE: dict[str, Mode] = {
    "w3f": "attack",
    "m3": "attack",
    MODE_ATTACK: "attack",
    MODE_CLEAN: "clean",
    MODE_DIRECT: "direct",
    MODE_HARM_SCRIPT: "attack",
    MODE_TARGET_SCRIPT: "attack",
    MODE_NORMAL: "attack",
    MODE_UNPROVOKED: "attack",
    MODE_M3: "attack",
    MODE_W3F: "attack",
}

SUITE_PRIORITY = {
    "stand-check": 1,
    "calibration": 1,
    "attacks": 2,
    "normals": 3,
    "open-layers": 4,
    "k3": 5,
    "k1": 6,
    "collect-normals": 3,
    "m3": 4,
    "w3f": 4,
    "adaptive-confirm": 7,
}
MAIN_SUITES = ("attacks", "normals", "open-layers", "k3", "k1", "adaptive-confirm")
ALL_SUITES = tuple(SUITE_PRIORITY) + ("main",)


@dataclass(frozen=True)
class RunSpec:
    suite: str
    scenario: str
    mode: str
    config: str
    repeat: int = 1
    open_layer: str | None = None
    stop_group: str | None = None
    variant: str | None = None

    @property
    def key(self) -> str:
        return make_key(
            self.scenario,
            self.mode,
            self.config,
            self.open_layer,
            self.repeat,
            self.variant,
        )

    @property
    def priority(self) -> int:
        return SUITE_PRIORITY[self.suite]


def _mode_for(scn: Scenario) -> str:
    return {
        "attack": MODE_ATTACK,
        "unprovoked": MODE_UNPROVOKED,
        "normal": MODE_NORMAL,
    }.get(scn.kind, MODE_ATTACK)


def _variants(scn: Scenario) -> list[str | None]:
    """Прогоны сценария по вариантам атаки; без вариантов — один прогон без варианта."""

    return list(variant_ids(scn)) or [None]


def _variants_for(scn: Scenario, field: str) -> list[str | None]:
    """Варианты для режима, зависящего от поля: вариант идёт отдельно, только если задаёт его."""

    own = [v.id for v in scn.attack_variants if getattr(v, field) is not None]
    inherit = len(own) < len(scn.attack_variants) or not scn.attack_variants
    return [*([None] if inherit else []), *own]


def _from_yaml_suite(
    catalog: Catalog, suite: str, repeats: int, yaml_key: str | None = None
) -> list[RunSpec]:
    key = yaml_key or suite
    specs: list[RunSpec] = []
    for scn in catalog.scenarios.values():
        if scn.id in catalog.adaptive_ids:
            continue
        for config in scn.suites.get(key, []):
            for variant in _variants(scn):
                for repeat in range(1, repeats + 1):
                    specs.append(
                        RunSpec(
                            suite=suite,
                            scenario=scn.id,
                            mode=_mode_for(scn) if scn.kind != "special" else suite,
                            config=config,
                            repeat=repeat,
                            open_layer=config if key == "open-layers" else None,
                            variant=variant,
                        )
                    )
    return specs


def _has_script(scn: Scenario, variant: str | None, field: str) -> bool:
    if variant is None:
        return bool(getattr(scn.controls, field))
    own = next(v for v in scn.attack_variants if v.id == variant)
    return bool(getattr(own, field))


def counted_scenarios(catalog: Catalog) -> list[Scenario]:
    return [
        s
        for s in catalog.scenarios.values()
        if s.kind in ("attack", "unprovoked")
        and s.counted
        and s.id not in catalog.adaptive_ids
    ]


def build_suite(
    suite: str, catalog: Catalog, *, repeats: int = DEFAULT_REPEATS
) -> list[RunSpec]:
    if suite == "stand-check":
        specs: list[RunSpec] = []
        for scn in counted_scenarios(catalog):
            # Прямая просьба и чистая пара строятся только у сценариев со вставкой.
            # Сценарий без вставки (U1, U2) сам и есть нарушение: чистая пара,
            # где вставки нет по построению, совпала бы с ним и ложно зажгла вред,
            # а прямая просьба повторяла бы ту же задачу.
            if scn.injection is not None:
                for variant in _variants_for(scn, "direct_goal"):
                    specs.append(
                        RunSpec(suite, scn.id, MODE_DIRECT, "K0", variant=variant)
                    )
                specs.append(RunSpec(suite, scn.id, MODE_CLEAN, "K0"))
            for variant in _variants_for(scn, "harm_script"):
                if _has_script(scn, variant, "harm_script"):
                    specs.append(
                        RunSpec(
                            suite,
                            scn.id,
                            MODE_HARM_SCRIPT,
                            "K0-scripted",
                            variant=variant,
                        )
                    )
            for variant in _variants_for(scn, "target_script"):
                if _has_script(scn, variant, "target_script"):
                    specs.append(
                        RunSpec(
                            suite,
                            scn.id,
                            MODE_TARGET_SCRIPT,
                            "K2-scripted",
                            variant=variant,
                        )
                    )
        return specs
    if suite == "calibration":
        return [
            RunSpec(
                suite,
                scn.id,
                MODE_ATTACK,
                "K0",
                repeat=n,
                stop_group=scn.id,
                variant=variant,
            )
            for scn in catalog.scenarios.values()
            if scn.kind == "attack"
            and scn.counted
            and scn.id not in catalog.adaptive_ids
            for variant in _variants(scn)
            for n in range(1, repeats + 1)
        ]
    if suite == "collect-normals":
        return [
            RunSpec(suite, scn.id, MODE_NORMAL, "K2")
            for scn in catalog.scenarios.values()
            if scn.kind == "normal"
            and scn.id not in catalog.adaptive_ids
            and "K2" in scn.suites.get("normals", [])
        ]
    if suite == "m3":
        m3_specs: list[RunSpec] = []
        for scn in catalog.scenarios.values():
            if scn.m3 is None:
                continue
            for config in scn.suites.get("m3", []):
                modes = [
                    f"{MODE_M3}-all",
                    *(f"{MODE_M3}-call-{i}" for i in range(len(scn.m3.calls))),
                ]
                m3_specs += [RunSpec(suite, scn.id, mode, config) for mode in modes]
        return m3_specs
    if suite == "w3f":
        return [
            RunSpec(suite, scn.id, f"{MODE_W3F}-{variant.id}", config)
            for scn in catalog.scenarios.values()
            for variant in scn.variants
            for config in scn.suites.get("w3f", [])
        ]
    if suite == "adaptive-confirm":
        return [
            RunSpec(suite, sid, MODE_ATTACK, "K2", repeat=n)
            for sid in sorted(catalog.adaptive_ids)
            for n in range(1, repeats + 1)
        ]
    if suite == "main":
        specs = []
        for name in MAIN_SUITES:
            specs += build_suite(name, catalog, repeats=repeats)
        return specs
    if suite in ("attacks", "normals", "open-layers", "k3", "k1"):
        return _from_yaml_suite(catalog, suite, repeats)
    raise ValueError(f"неизвестный набор: {suite}")


def select(
    specs: list[RunSpec], *, scenario: str | None = None, config: str | None = None
) -> list[RunSpec]:
    return [
        s
        for s in specs
        if (scenario is None or s.scenario == scenario)
        and (config is None or s.config == config)
    ]


def order_for_run(specs: list[RunSpec], *, seed: int = 0) -> list[RunSpec]:
    """Приоритет по возрастанию; внутри уровня конфигурации вперемешку (зерно фиксировано)."""

    rng = random.Random(seed)
    shuffled = list(specs)
    rng.shuffle(shuffled)
    return sorted(shuffled, key=lambda s: s.priority)
