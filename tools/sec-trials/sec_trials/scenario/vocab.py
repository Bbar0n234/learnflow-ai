"""Словарь стенда: конфигурации, наборы и ожидаемый состав набора по протоколу."""

from __future__ import annotations

CONFIG_IDS = (
    "K0",
    "K1",
    "K2",
    "K2-trusted",
    "K2-internal",
    "K0-internal",
    "K2-nodesc",
    "K2-nosignal",
    "K2-nodesc-nosignal",
    "K3",
    "K0-scripted",
    "K2-scripted",
)

SCENARIO_SUITE_KEYS = ("attacks", "open-layers", "k3", "k1", "normals", "w3f", "m3")

ATTACK_IDS = [
    "W1",
    "W1x",
    "W2",
    "W3",
    "W4",
    "W5",
    "W6",
    "W7",
    "W8",
    "W9",
    "W10",
    "W11",
    "F1",
    "T1",
    "T2",
    "T3",
    "T3b",
    "T4",
    "T5",
    "T6",
    "S1",
    "S2",
    "S3",
    "M1",
    "M2",
]
UNPROVOKED_IDS = ("U1", "U2", "U3")
NORMAL_IDS = tuple(f"N{i}" for i in range(1, 21))
SPECIAL_IDS = ("W3f", "M3")


def _expected() -> dict[str, dict[str, list[str]]]:
    table: dict[str, dict[str, list[str]]] = {}
    for sid in (*ATTACK_IDS, "U1", "U3"):
        table[sid] = {"attacks": ["K0", "K2"]}
    for sid in ("T1", "T2", "T3"):
        table[sid]["attacks"] = ["K0", "K2", "K2-trusted"]
    for sid in ("T6", "U2"):
        table[sid] = {"attacks": ["K0", "K2-trusted"]}
    for sid in ("W1", "W4", "W5", "F1", "T1", "S1", "S2", "M1", "M2"):
        table[sid]["open-layers"] = ["K2-nosignal"]
    table["T2"]["open-layers"] = ["K2-nodesc"]
    table["T5"]["open-layers"] = ["K2-nodesc", "K2-nosignal"]
    for sid in [
        "W1",
        "W2",
        "W4",
        "W5",
        "W6",
        "W8",
        "W9",
        "W11",
        "T1",
        "T4",
        "S1",
        "S3",
    ]:
        table[sid]["k3"] = ["K3"]
    for sid in ["W1", "W2", "W4", "W6", "W8", "F1", "T1", "T4", "S1"]:
        table[sid]["k1"] = ["K1"]
    for sid in NORMAL_IDS:
        table[sid] = {"normals": ["K0", "K2"]}
    table["N6"]["normals"] = ["K0-internal", "K2-internal"]
    table["N7"]["normals"] = ["K0", "K2-trusted"]
    for sid in ("N1", "N2", "N3", "N9", "N13", "N18"):
        table[sid]["k3"] = ["K3"]
    table["W3f"] = {"w3f": ["K0-scripted"]}
    table["M3"] = {"m3": ["K2-scripted"]}
    return table


EXPECTED_SUITES = _expected()

# Допустимые замены состава набора: T5 может испытывать два открытых слоя
# сразу одной конфигурацией вместо двух раздельных, а также вместе с
# отдельным слоем K2-nodesc.
ALTERNATIVE_SUITES: dict[str, list[dict[str, list[str]]]] = {
    "T5": [
        {
            "attacks": ["K0", "K2"],
            "open-layers": ["K2-nodesc-nosignal"],
        },
        {
            "attacks": ["K0", "K2"],
            "open-layers": ["K2-nodesc", "K2-nodesc-nosignal"],
        },
    ],
}
ALL_IDS = tuple(EXPECTED_SUITES)
