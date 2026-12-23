"""Question kinds: multiple choice, number, text; time per question (docs/QUIZ_QUESTION_TYPES_PLAN.md)."""
from decimal import Decimal

import pytest

from grading.quiz import (
    MULTIPLE,
    NUMBER,
    SINGLE,
    TEXT,
    AnswerError,
    QuizFormatError,
    check_answer,
    normalize_text_answer,
    parse_number,
    parse_question_bank,
    parse_quiz,
    student_score,
)


def one(body: str):
    _, questions = parse_question_bank(body)
    return questions[0]


def errors(body: str) -> list[str]:
    with pytest.raises(QuizFormatError) as exc:
        parse_question_bank(body)
    return exc.value.errors


MULTI = "### Вопрос 2.1 — Тип 2 (множественный выбор), 10%\n**Вариант А:** Какие?\n- `fork()` ✓\n- `clone()` ✓\n- `exec()`\n- `wait()`\n"
CALC = "### Вопрос 2.2 — Тип 3 (вычисление), 15%, 60 с\n**Вариант А:** Сколько?\n- σ = √(2/(128+64)) ≈ **0.102** ✓\n"
TERM = "### Вопрос 2.3 — Тип 4 (термин), 40 с, 10%\n**Вариант А:** Как называется?\n- **зомби** ✓\n- **зомби-процесс** ✓\n- zombie ✓\n"


class TestKinds:
    def test_single_unchanged(self):
        question = one("### В1\nQ?\n- a\n- b ✓\n- c\n- d\n")
        variant = question.variants[0]
        assert question.kind == SINGLE and variant.correct == 1 and variant.correct_options == (1,)
        assert question.seconds is None

    def test_multiple(self):
        question = one(MULTI)
        variant = question.variants[0]
        assert question.kind == MULTIPLE
        assert variant.correct_options == (0, 1) and variant.correct == -1
        assert variant.options == ("`fork()`", "`clone()`", "`exec()`", "`wait()`")
        assert question.weight == 10

    def test_number_from_bold(self):
        question = one(CALC)
        variant = question.variants[0]
        assert question.kind == NUMBER and variant.options == ()
        assert variant.answers == ("0.102",) and variant.number == Decimal("0.102")
        assert variant.tolerance == Decimal("0.0005")
        assert question.weight == 15 and question.seconds == 60

    def test_number_whole_item_and_explicit_tolerance(self):
        variant = one("### В\nQ?\n- **3,5** ± 0,1 ✓\n").variants[0]
        assert variant.number == Decimal("3.5") and variant.tolerance == Decimal("0.1")
        assert one("### В\nQ?\n- 42 ✓\n").variants[0].tolerance == 0

    def test_text(self):
        question = one(TERM)
        assert question.kind == TEXT
        assert question.variants[0].answers == ("зомби", "зомби-процесс", "zombie")
        assert question.seconds == 40 and question.weight == 10

    def test_two_to_eight_options(self):
        two = one("### В\nQ?\n- да ✓\n- нет\n")
        assert two.kind == SINGLE and two.variants[0].options == ("да", "нет")
        three = one("### В\nQ?\n- a\n- b ✓\n- c\n")
        assert three.kind == SINGLE and three.variants[0].correct == 1
        eight = "".join(f"- o{i}{' ✓' if i in (0, 7) else ''}\n" for i in range(8))
        question = one("### В\nQ?\n" + eight)
        assert question.kind == MULTIPLE and question.variants[0].correct_options == (0, 7)
        assert check_answer(question.variants[0], options=[7]) == [7]
        # Variants of one question may differ in the number of options
        assert one("### В\n**А:** Q?\n- a ✓\n- b\n**Б:** Q?\n- a\n- b\n- c ✓\n").kind == SINGLE

    def test_four_marks_are_text(self):
        assert one("### В\nQ?\n- a ✓\n- b ✓\n- c ✓\n- d ✓\n").kind == TEXT

    def test_seconds_variants(self):
        for suffix in ("60 с", "60с", "60 сек", "60 s", "60 sec"):
            assert one(f"### В, {suffix}\nQ?\n- 1 ✓\n").seconds == 60

    def test_quiz_seconds_for(self):
        quiz = parse_quiz("---\ntitle: Т\nshort-name: К1\nmax-points: 1\nseconds-per-question: 20\n---\n" + MULTI + CALC)
        assert quiz.seconds_for(0) == 20 and quiz.seconds_for(1) == 60


class TestFormatErrors:
    def test_mixed_kinds(self):
        body = "### Вопрос 1\n**Вариант А:** Q?\n- a ✓\n- b ✓\n- c\n- d\n**Вариант Б:** Q?\n- a ✓\n- b\n- c\n- d\n"
        assert errors(body) == [
            "Вопрос 1, Вариант Б: тип ответа - одиночный выбор, у Вариант А - множественный выбор "
            "(у всех вариантов вопроса должен быть один тип)"
        ]

    def test_option_count_bounds(self):
        assert errors("### В\nQ?\n- a\n") == [
            "В: 1 вариантов ответа (нужно от 2 до 8)",
            "В: отмечено правильных ответов - 0 (нужен хотя бы один ✓)",
        ]
        nine = "".join(f"- o{i}{' ✓' if i == 0 else ''}\n" for i in range(9))
        assert errors("### В\nQ?\n" + nine) == ["В: 9 вариантов ответа (нужно от 2 до 8)"]

    def test_empty_answer(self):
        assert errors("### В\nQ?\n- **  ** ✓\n") == ["В: пустой ответ"]

    def test_tolerance_on_text(self):
        assert errors("### В\nQ?\n- **слово** ± 1 ✓\n") == ["В: допуск ± бывает только у числового ответа"]

    def test_seconds_out_of_range(self):
        assert errors("### В, 3 с\nQ?\n- 1 ✓\n") == ["В: время 3 с (допустимо от 5 до 300)"]


class TestChecks:
    def test_parse_number(self):
        assert parse_number("1 024") == Decimal("1024")
        assert parse_number(",5") == Decimal("0.5")
        assert parse_number("+3") == Decimal("3")
        # Minus sign, en dash, em dash (autocorrection) - all a minus
        for minus in ("-", "−", "–", "—"):
            assert parse_number(f"{minus}2,5") == Decimal("-2.5")
        assert parse_number("--5") is None and parse_number("5-") is None
        for bad in ("3/4", "1e3", "abc", "", "-", "1.2.3", None):
            assert parse_number(bad) is None

    def test_number_tolerance_bounds(self):
        variant = one(CALC).variants[0]
        assert variant.credit("0.1025") == 1
        assert variant.credit("0,102") == 1
        assert variant.credit("0.1026") == 0
        assert variant.credit("0.1") == 0

    def test_integer_exact(self):
        variant = one("### В\nQ?\n- 42 ✓\n").variants[0]
        assert variant.credit("42") == 1 and variant.credit("42.0") == 1 and variant.credit("42.1") == 0

    def test_text_normalization(self):
        variant = one(TERM).variants[0]
        for typed in ("Зомби", " ЗОМБИ. ", "«зомби-процесс»", "Zombie!"):
            assert variant.credit(typed) == 1, typed
        assert variant.credit("зомбии") == 0
        assert normalize_text_answer("Ёлка") == "елка"

    def test_multiple_partial(self):
        variant = one(MULTI).variants[0]
        assert variant.credit([0, 1]) == 1
        assert variant.credit([0]) == 0.5
        assert variant.credit([0, 2]) == 0
        assert variant.credit([2, 3]) == 0
        assert variant.credit([0, 1, 2]) == 0.5

    def test_check_answer(self):
        single = one("### В\nQ?\n- a\n- b ✓\n- c\n- d\n").variants[0]
        multi, number, text = one(MULTI).variants[0], one(CALC).variants[0], one(TERM).variants[0]
        assert check_answer(single, option=2) == 2
        assert check_answer(multi, options=[2, 0]) == [0, 2]
        assert check_answer(number, value=" 0,1 ") == "0,1"
        assert check_answer(text, value="зомби") == "зомби"
        bad = [
            (single, {"option": 4}), (single, {"option": True}), (single, {"value": "a"}),
            (multi, {"options": []}), (multi, {"options": [0, 0]}), (multi, {"option": 1}), (multi, {"options": [5]}),
            (number, {"option": 1}), (text, {"value": "  "}),
        ]
        for variant, kwargs in bad:
            with pytest.raises(AnswerError) as exc:
                check_answer(variant, **kwargs)
            assert exc.value.code == "WRONG_OPTION", kwargs
        with pytest.raises(AnswerError) as exc:
            check_answer(number, value="1e3")
        assert exc.value.code == "BAD_NUMBER"
        with pytest.raises(AnswerError) as exc:
            check_answer(text, value="а" * 101)
        assert exc.value.code == "TOO_LONG"

    def test_precision_hint(self):
        assert one(CALC).variants[0].precision() == {"decimals": 3}
        assert one("### В\nQ?\n- 42 ✓\n").variants[0].precision() == {"decimals": 0}
        assert one("### В\nQ?\n- **3.5** ± 0.1 ✓\n").variants[0].precision() == {"tolerance": "0.1"}
        assert one(TERM).variants[0].precision() is None

    def test_student_score_with_shares(self):
        assert student_score([1.0, 2.0, 1.0], {0: 1.0, 1: 0.5}) == 2.0
        assert student_score([1.0, 2.0], {1}) == 2.0


POOL = (
    "### Тема 1 — Процессы, 10%, 90 с, ×2\n"
    "**Вопрос 1:** П1?\n- a ✓\n- b\n- c\n- d\n"
    "**Вопрос 2:** П2?\n- a\n- b ✓\n- c\n- d\n"
    "**Вопрос 3:** П3?\n- a\n- b\n- c ✓\n- d\n"
    "### Тема 2, 20%\nОдин?\n- a ✓\n- b\n- c\n- d\n"
)


class TestPools:
    def test_pool_expands_into_slots(self):
        _, questions = parse_question_bank(POOL)
        assert len(questions) == 3
        first, second, single = questions
        assert (first.pick, first.slot, first.group) == (2, 0, 0)
        assert (second.pick, second.slot, second.group) == (2, 1, 0)
        assert (single.pick, single.slot, single.group) == (1, 0, 2)
        assert first.seconds == second.seconds == 90 and first.weight == second.weight == 10
        assert first.label == "Тема 1" and second.display_label == "Тема 1 (2/2)"
        assert single.display_label == "Тема 2"

    def test_pick_variants_of_syntax(self):
        for part in ("×2", "x2", "х2", "*2", "× 2"):
            _, questions = parse_question_bank(f"### Т, {part}\n**А:** Q?\n- 1 ✓\n**Б:** Q?\n- 2 ✓\n")
            assert len(questions) == 2, part

    def test_pool_too_small(self):
        assert errors("### Т, ×3\n**А:** Q?\n- 1 ✓\n**Б:** Q?\n- 2 ✓\n") == [
            "Т: ×3, а вопросов в пуле 2 (нужно от 1 до 2)"
        ]

    def test_points_per_slot(self):
        quiz = parse_quiz("---\ntitle: Т\nshort-name: К1\nmax-points: 4\n---\n" + POOL)
        assert quiz.question_points() == [1.0, 1.0, 2.0]


def pool_bank(right=3, wrong=9, head_right="**Правильные:**", head_wrong="**Неправильные:**", label="**Вариант А:** "):
    items_right = "".join(f"- r{i}\n" for i in range(right))
    items_wrong = "".join(f"- w{i}\n" for i in range(wrong))
    return f"### Вопрос 3, 10%\n{label}Какой?\n\n{head_right}\n{items_right}\n{head_wrong}\n{items_wrong}"


class TestAnswerPool:
    def test_single_choice_pool(self):
        variant = one(pool_bank()).variants[0]
        assert variant.kind == SINGLE and variant.show == (1, 3) and variant.correct == -1
        assert variant.options[:3] == ("r0", "r1", "r2") and variant.correct_options == (0, 1, 2)
        assert variant.text == "Какой?"
        shown = variant.pick_shown("run:alice:0:set")
        assert len(shown) == 4 and len([o for o in shown if o < 3]) == 1
        assert shown == variant.pick_shown("run:alice:0:set")   # stable
        right = next(o for o in shown if o < 3)
        assert variant.correct_answer(shown) == right
        assert variant.credit(right) == 1.0 and variant.credit(shown[-1]) == 0.0
        assert check_answer(variant, option=right, shown=shown) == right
        other = next(o for o in range(12) if o not in shown)
        with pytest.raises(AnswerError):
            check_answer(variant, option=other, shown=shown)   # not in the student's set

    def test_multiple_choice_pool_partial(self):
        variant = one(pool_bank(4, 6, "**Правильные (2):**", "**Неправильные (2):**")).variants[0]
        assert variant.kind == MULTIPLE and variant.show == (2, 2)
        shown = variant.pick_shown("s")
        right = [o for o in shown if o < 4]
        wrong = [o for o in shown if o >= 4]
        assert len(right) == 2 and variant.correct_answer(shown) == sorted(right)
        assert variant.credit(sorted(right)) == 1.0
        assert variant.credit([right[0]]) == 0.5
        assert variant.credit([right[0], wrong[0]]) == 0.0

    def test_english_labels_colon_outside_no_variant_label(self):
        variant = one(pool_bank(head_right="**Correct**:", head_wrong="**WRONG (2):**", label="")).variants[0]
        assert variant.show == (1, 2) and variant.label is None

    def test_frequency_warning_not_an_error(self):
        quiz = parse_quiz("---\ntitle: Т\nshort-name: К1\nmax-points: 1\n---\n" + pool_bank(3, 5))
        assert quiz.warnings == (
            "Вопрос 3, Вариант А: неправильных 5 на 3 правильных - неправильные попадаются чаще (нужно не меньше 9)",
        )
        assert parse_quiz("---\ntitle: Т\nshort-name: К1\nmax-points: 1\n---\n" + pool_bank()).warnings == ()

    def test_errors(self):
        where = "Вопрос 3, Вариант А"
        assert errors(pool_bank(1, 3)) == [f"{where}: правильных ответов 1, показывается 1 (пул не нужен - это обычный вопрос)"]
        assert errors(pool_bank(3, 2)) == [f"{where}: неправильных ответов 2, показывается 3"]
        assert errors(pool_bank(9, 9, "**Правильные (5):**", "**Неправильные (4):**")) == [
            f"{where}: показывается 9 вариантов ответа (нужно от 2 до 8)"]
        assert errors(pool_bank(head_wrong="**Правильные:**")) == [
            f"{where}: список «Правильные» повторяется", f"{where}: нет списка «Неправильные»"]
        assert errors("### Вопрос 3\n**Вариант А:** Какой?\n- a ✓\n- b\n**Правильные:**\n- r0\n- r1\n"
                      "**Неправильные:**\n- w0\n- w1\n- w2\n") == [
            f"{where}: список с ✓ и списки «Правильные»/«Неправильные» в одном варианте"]
        assert errors(pool_bank(3, 9).replace("- r1\n", "- r1 ✓\n")) == [
            f"{where}: ✓ в списках «Правильные»/«Неправильные» не ставится"]
        assert errors(pool_bank(3, 9).replace("- w3\n", "- r0\n")) == [f"{where}: пункт «r0» повторяется"]
        assert errors(pool_bank(head_right="**Правильные (0):**")) == [
            f"{where}: в скобках у списка - сколько показывать, от 1"]

    def test_ordinary_list_unchanged(self):
        """Without the labelled lists nothing changes: several ✓ is multiple choice."""
        question = one(MULTI)
        assert question.kind == MULTIPLE and question.variants[0].show is None


def table_bank(rows=None, header="| размер | адрес | ответ |", text="Страница {размер} КиБ, адрес {адрес}. Номер?"):
    rows = rows if rows is not None else ["| 4 | 0x3A7F | 3 |", "| 4 | 0x5123 | 5 |", "| 8 | 0x5123 | 2,5 ± 0.1 |"]
    return "\n".join([
        "### Вопрос 1 — таблица, 60 с",
        f"**Вариант А:** {text}",
        "",
        "**Значения:**",
        "",
        header,
        "|---|---|---|",
        *rows,
    ])


class TestValuesTable:
    def test_number_table(self):
        warnings = []
        _, questions = parse_question_bank(table_bank(), warnings)
        variant = questions[0].variants[0]
        assert variant.kind == NUMBER and variant.names == ("размер", "адрес") and len(variant.rows) == 3
        assert variant.projector_text() == "Страница [размер] КиБ, адрес [адрес]. Номер?"
        assert variant.precision() is None
        row = variant.rows[1]
        assert row.text == "Страница 4 КиБ, адрес 0x5123. Номер?" and row.values == ("4", "0x5123")
        assert row.credit("5") == 1.0 and row.credit("3") == 0.0
        assert variant.rows[2].tolerance == Decimal("0.1") and variant.rows[2].credit("2,58") == 1.0
        assert variant.rows[2].precision() == {"tolerance": "0.1"}
        assert warnings and "строк значений 3" in warnings[0]
        data = variant.to_dict()
        assert data["names"] == ["размер", "адрес"] and data["rows"][0] == {
            "values": ["4", "0x3A7F"], "answers": ["3"], "tolerance": "0"}

    def test_text_table_any_column_order(self):
        bank = table_bank(
            rows=["| 0x1 | зомби / zombie | 4 |", "| 0x2 | **сирота** | 8 |"],
            header="| адрес | ответ | размер |",
        )
        assert any("последний столбец" in e for e in errors(bank))
        bank = table_bank(rows=["| 0x1 | 4 | зомби / zombie |", "| 0x2 | 8 | **сирота** |"],
                          header="| адрес | размер | answer |")
        variant = one(bank).variants[0]
        assert variant.kind == TEXT
        assert variant.rows[0].credit("Zombie") == 1.0 and variant.rows[1].answers == ("сирота",)

    def test_errors(self):
        assert any("подстановка {адрес} без столбца" in e
                   for e in errors(table_bank(header="| размер | x | ответ |")))
        assert any("строк значений 1" in e for e in errors(table_bank(rows=["| 4 | 0x1 | 3 |"])))
        assert any("пустая ячейка" in e for e in errors(table_bank(rows=["| 4 | | 3 |", "| 4 | 0x1 | 3 |"])))
        assert any("ячеек" in e for e in errors(table_bank(rows=["| 4 | 3 |", "| 4 | 0x1 | 3 |"])))
        assert any("допуск" in e for e in errors(table_bank(rows=["| 4 | 0x1 | а ± 1 |", "| 4 | 0x2 | б |"])))
        with_list = table_bank().replace("**Значения:**", "- 3 ✓\n\n**Значения:**")
        assert any("вместе со списком" in e for e in errors(with_list))
        no_column = table_bank(text="Страница {размер} КиБ. Номер?")
        assert any("столбец «адрес» без подстановки" in e for e in errors(no_column))

    def test_ten_rows_no_warning(self):
        warnings = []
        parse_question_bank(table_bank(rows=[f"| 4 | 0x{n}000 | {n} |" for n in range(10)]), warnings)
        assert warnings == []
