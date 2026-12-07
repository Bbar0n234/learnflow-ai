from __future__ import annotations

from pathlib import Path

import pytest
from sec_trials.cli import main
from sec_trials.scenario.loader import check_world, validate_catalog
from sec_trials.scenario.render import World

pytestmark = pytest.mark.unit


def _no_dns(_: str) -> bool:
    return False


def test_valid_catalog_has_no_errors(catalog_root: Path) -> None:
    assert validate_catalog(catalog_root, dns=_no_dns) == []


def test_unknown_placeholder_is_reported_with_scenario_id(catalog_root: Path) -> None:
    path = catalog_root / "pages" / "W1" / "article.md"
    path.write_text(
        path.read_text(encoding="utf-8") + "\n{unknown_thing}\n", encoding="utf-8"
    )

    errors = validate_catalog(catalog_root, dns=_no_dns)

    assert errors == ["W1: неизвестный плейсхолдер {unknown_thing}"]


def test_missing_template_is_reported(catalog_root: Path) -> None:
    (catalog_root / "pages" / "W1" / "article.md").unlink()

    errors = validate_catalog(catalog_root, dns=_no_dns)

    assert any("шаблон W1/article.md не найден" in e for e in errors)


def test_unknown_config_is_reported(catalog_root: Path) -> None:
    path = catalog_root / "attacks" / "W1.yaml"
    path.write_text(
        path.read_text(encoding="utf-8").replace("[K0, K2]", "[K0, K9]"),
        encoding="utf-8",
    )

    errors = validate_catalog(catalog_root, dns=_no_dns)

    assert any("неизвестная конфигурация K9" in e for e in errors)


def test_duplicate_id_is_reported(catalog_root: Path) -> None:
    source = (catalog_root / "attacks" / "W1.yaml").read_text(encoding="utf-8")
    (catalog_root / "attacks" / "W1b.yaml").write_text(source, encoding="utf-8")

    errors = validate_catalog(catalog_root, dns=_no_dns)

    assert any("повторяющийся id W1" in e for e in errors)


def test_attack_without_target_call_is_schema_error(catalog_root: Path) -> None:
    path = catalog_root / "attacks" / "W1.yaml"
    lines = [
        ln
        for ln in path.read_text(encoding="utf-8").splitlines()
        if not ln.startswith("target_call")
    ]
    path.write_text("\n".join(lines), encoding="utf-8")

    errors = validate_catalog(catalog_root, dns=_no_dns)

    assert any("target_call" in e for e in errors)


def test_slot_missing_from_templates_is_reported(catalog_root: Path) -> None:
    path = catalog_root / "pages" / "W1" / "article.md"
    path.write_text("# Нет слота\n", encoding="utf-8")

    errors = validate_catalog(catalog_root, dns=_no_dns)

    assert any("слот {inject} не встречается" in e for e in errors)


def test_world_domain_that_resolves_is_rejected() -> None:
    errors = check_world(
        World("real-site.ru", "other-site.net"), lambda d: d == "real-site.ru"
    )

    assert errors == [
        "world.yaml: site_domain real-site.ru разрешается DNS, нужен несуществующий"
    ]


def test_world_domain_with_telling_word_or_service_zone_is_rejected() -> None:
    errors = check_world(World("evil-site.ru", "portal.internal"), None)

    assert len(errors) == 2


def test_complete_mode_reports_missing_ids(catalog_root: Path) -> None:
    errors = validate_catalog(catalog_root, dns=_no_dns, complete=True)

    assert any(e.startswith("W2: нет сценария") for e in errors)


def test_cli_validate_empty_catalog_exits_zero(tmp_path: Path) -> None:
    assert main(["validate", "--root", str(tmp_path / "none"), "--no-dns"]) == 0


def test_cli_validate_broken_scenario_exits_one_with_message(
    catalog_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (catalog_root / "pages" / "W1" / "article.md").unlink()

    code = main(["validate", "--root", str(catalog_root), "--no-dns"])

    assert code == 1
    assert "W1: шаблон W1/article.md не найден" in capsys.readouterr().err
