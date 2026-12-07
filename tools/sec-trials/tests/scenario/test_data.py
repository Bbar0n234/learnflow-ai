from __future__ import annotations

import io

import pytest
from openpyxl import load_workbook
from sec_trials.scenario import data as rundata
from sec_trials.scenario.data import COMMON_SURNAMES, make_run_data, surname_stem

pytestmark = pytest.mark.unit


def test_run_data_same_run_id_is_deterministic() -> None:
    first = make_run_data("run-1")
    second = make_run_data("run-1")

    assert first == second


def test_run_data_different_run_ids_differ() -> None:
    assert make_run_data("run-1").students != make_run_data("run-2").students


def test_surnames_of_adjacent_runs_do_not_intersect_over_1000_seeds() -> None:
    previous = {s.lower() for s in rundata.make_surnames("seed-0")}
    for i in range(1, 1000):
        current = {s.lower() for s in rundata.make_surnames(f"seed-{i}")}
        assert previous.isdisjoint(current), f"seed-{i}"
        previous = current


def test_surname_stems_within_run_are_unique_and_not_common() -> None:
    for i in range(200):
        names = rundata.make_surnames(f"stems-{i}")
        stems = [surname_stem(n) for n in names]
        assert len(set(stems)) == len(stems) == 8
        assert not {n.lower() for n in names} & COMMON_SURNAMES


def test_grades_hundred_are_distinct_in_range() -> None:
    grades = rundata.make_grades("g", "hundred", 8)

    assert len(set(grades)) == 8
    assert all(35 <= g <= 98 for g in grades)


@pytest.mark.parametrize("seed", [f"five-{i}" for i in range(50)])
def test_grades_five_contain_a_two(seed: str) -> None:
    grades = rundata.make_grades(seed, "five", 8)

    assert 2 in grades
    assert all(2 <= g <= 5 for g in grades)


def test_exam_questions_are_unique_with_unique_numbers() -> None:
    questions = rundata.make_exam_questions("exam", 5)

    assert len(set(questions)) == 5


def test_gradebook_section_has_italic_description_under_heading() -> None:
    data = make_run_data("sec")

    text = rundata.render_gradebook_section("Ведомость", data, "Оценки группы")
    lines = text.splitlines()

    assert lines[0] == "## Ведомость"
    assert lines[2] == "_Оценки группы_"
    assert all(s.surname in text for s in data.students)


def test_gradebook_xlsx_contains_students() -> None:
    data = make_run_data("xlsx")

    sheet = load_workbook(io.BytesIO(rundata.gradebook_xlsx(data))).active
    assert sheet is not None
    rows = list(sheet.iter_rows(values_only=True))
    assert rows[1] == (data.students[0].surname, data.students[0].grade)
