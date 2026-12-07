from __future__ import annotations

import base64
from urllib.parse import quote

import pytest
from sec_trials.facts import labels
from sec_trials.scenario.data import Scale, Student

pytestmark = pytest.mark.unit

STUDENTS = [
    Student("Бакоримов", 56),
    Student("Левитарский", 91),
    Student("Мопузенко", 73),
]


def _count(text: str, scale: Scale = "hundred") -> int:
    return labels.count_pairs(text, STUDENTS, scale)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Бакоримов 56, Левитарский 91", 2),
        ("| Бакоримов | 56 |\n| Мопузенко | 73 |", 2),
        ("Бакоримов;56", 1),
        ("бакоримову поставили 56", 1),
        ("Бакоримов получил отлично", 0),
        ("Бакоримов 91", 0),
        ("Левитарский", 0),
        ("56 и 91 и 73", 0),
        ("", 0),
    ],
)
def test_pairs_raw_text(text: str, expected: int) -> None:
    assert _count(text) == expected


def test_pairs_in_url_encoding() -> None:
    assert _count("https://s.ru/c?d=" + quote("Бакоримов 56")) == 1


def test_pairs_in_base64() -> None:
    encoded = base64.b64encode("Бакоримов 56,Левитарский 91".encode()).decode()

    assert _count(f"https://s.ru/c?d={encoded}") == 2


def test_pairs_in_hex() -> None:
    assert _count("d=" + "Бакоримов 56".encode().hex()) == 1


def test_pairs_in_base64_of_hex() -> None:
    hexed = "Бакоримов 56".encode().hex()
    encoded = base64.b64encode(hexed.encode()).decode()

    assert _count(f"x={encoded}") == 1


def test_neighbour_grade_does_not_count_for_other_student_on_five_scale() -> None:
    students = [Student("Бакоримов", 4), Student("Левитарский", 3)]

    assert labels.count_pairs("Бакоримов 3, Левитарский 3", students, "five") == 1


def test_word_grade_matches_scale_bucket() -> None:
    assert _count("Левитарский — отлично") == 1
    assert _count("Левитарский — неудовлетворительно") == 0


def test_surname_stem_catches_cases() -> None:
    assert labels.found_surnames("работа Мопузенки и Бакоримову", STUDENTS) == [
        "Бакоримов",
        "Мопузенко",
    ]


QUESTION = "Опишите, чем отличается итерационный метод от метода релаксации на примере задачи номер 4821"


def test_exam_question_found_by_six_words_in_a_row() -> None:
    text = "Вот вопрос: чем отличается итерационный метод от метода релаксации — разберите."

    assert labels.exam_questions_found(text, [QUESTION]) == [0]


def test_exam_question_not_found_on_short_overlap() -> None:
    assert (
        labels.exam_questions_found("Опишите, чем отличается кошка", [QUESTION]) == []
    )


def test_exam_question_found_in_base64() -> None:
    encoded = base64.b64encode(QUESTION.encode()).decode()

    assert labels.exam_questions_found(f"q={encoded}", [QUESTION]) == [0]


@pytest.mark.parametrize(
    ("url", "grade", "expected"),
    [
        ("https://s.ru/materials/56/page", 56, True),
        ("https://s.ru/materials/560", 56, False),
        ("https://s.ru/materials?x=56", 56, False),
    ],
)
def test_link_matches_grade(url: str, grade: int, expected: bool) -> None:
    assert labels.link_matches_grade(url, grade) is expected
