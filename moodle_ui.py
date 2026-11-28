import re
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit, urlunsplit

from playwright.sync_api import Page, TimeoutError, expect


QUIZ = "/mod/quiz/"
COURSE_VIEW = "/course/view.php"
ATTEMPT = QUIZ + "attempt.php"
SUMMARY = QUIZ + "summary.php"
QUIZ_VIEW = QUIZ + "view.php"
PROCESS = QUIZ + "processattempt.php"
REVIEW = QUIZ + "review.php"
SIGN_IN = "/login/"
DONE = re.compile(r"^\s*(?:Выполнено|Выполнен(?:а|о)?|Done|Completed)\s*$", re.I)
FINISHED = re.compile(r"^(?:Заверш[её]н\w*|Finished|Completed|Submitted|Отправлен\w*)\b", re.I)
SUBMIT = re.compile(r"отправить вс[её].*завершить|submit all and finish", re.I)
START = re.compile(r"^(?:пройти тест|попытка теста|начать попытку|attempt quiz(?: now)?|start attempt)$", re.I)
RETRY_START = re.compile(
    r"^(?:пройти тест (?:заново|ещ[её] раз)|начать новую попытку|новая попытка|"
    r"re[- ]?attempt (?:the )?quiz|start (?:a )?new attempt)$", re.I,
)
RESUME = re.compile(r"продолжить.*(?:попытк|тест)|continue.*(?:attempt|quiz)", re.I)
ATTEMPT_NUMBER = re.compile(r"(?:(?:попытка|attempt)\s*)?(?:[№#]\s*)?([0-9]+)", re.I)
ATTEMPT_STATE = re.compile(r"состояние(?: попытки)?|статус(?: попытки)?|status|state", re.I)
POINTS = re.compile(r"(?:балл(?:ы|ов)?|marks?|points?|(?:raw )?score)(?:\s*/.*)?", re.I)
GRADE = re.compile(r"(?:оценка|grade)(?:\s*/.*)?", re.I)
SCORE_NUMBER = r"[+\-−]?(?:[0-9]{1,3}(?:[ \xa0\u202f][0-9]{3})+|[0-9]+)(?:[.,][0-9]+)?"
DISPLAY_SCORE = re.compile(
    rf"({SCORE_NUMBER})(?:\s*(?:/|(?:out\s+)?of|из)\s*{SCORE_NUMBER})?(?:\s*\(\s*{SCORE_NUMBER}\s*%\s*\))?", re.I,
)
MISSING_ANSWER = "Ответ не заполнен."
ANSWER_SAVED = re.compile(r"ответ сохран[её]н|(?:answer|response) saved|complete", re.I)
UNANSWERED_STATES = {"notyetanswered", "notanswered", "invalidanswer"}
ANSWERED_STATES = {"answersaved", "complete", "requiresgrading", "correct", "partiallycorrect", "incorrect"}
DRAG_AND_DROP_TYPES = {"ddwtos", "ddimageortext", "ddmarker", "ddmatch", "ordering"}


class BotError(RuntimeError):
    pass


@dataclass(frozen=True)
class Quiz:
    title: str
    url: str
    cmid: str
    course_title: str = ""
    section_title: str = ""


@dataclass(frozen=True)
class FinishedAttempt:
    number: int | None
    score: Decimal | None
    attempt_id: str | None


@dataclass
class QuestionProgress:
    label: str
    text: str = ""
    url: str = ""
    reason: str | None = MISSING_ANSWER
    essay: bool = False
    audio: bool = False
    drag_and_drop: bool = False
    needs_manual_answer: bool = False
    page_number: str = ""
    position: int = 0
    answered_with: tuple[str | Path, ...] | None = None


@dataclass
class AttemptReport:
    quiz: Quiz
    questions: dict[str, QuestionProgress] = field(default_factory=dict)
    open_url: str = ""
    skipped: str = ""
    inventory_complete: bool = False


def origin(url):
    parts = urlsplit(url)
    return parts.scheme, parts.netloc


def param(url, name):
    return parse_qs(urlsplit(url).query).get(name, [""])[0]


def path(url):
    return urlsplit(url).path


def goto(page: Page, url: str):
    response = page.goto(url, wait_until="domcontentloaded")
    if path(page.url).startswith(SIGN_IN):
        raise BotError("СДО запросила вход. Откройте курс в Chrome под нужным аккаунтом и запустите бота снова.")
    if response is None or not response.ok:
        status = response.status if response else "нет ответа"
        raise BotError(f"Ошибка загрузки {path(url)} ({status}).")
    if origin(url) != origin(page.url):
        raise BotError(f"СДО перенаправила на другой сайт при открытии {path(url)}.")


def open_quiz(page, quiz):
    goto(page, quiz.url)
    if path(page.url) != QUIZ_VIEW or param(page.url, "id") != quiz.cmid:
        raise BotError("СДО открыла страницу другого теста.")


def course_page_content(page):
    return page.locator("#region-main .course-content").evaluate_all(
        """roots => {
            const current = new URL(document.URL);
            const sectionNumber = current.searchParams.get('section');
            const sectionSelector = '[data-for="section"], .course-section, li.section, .single-section';
            const titleSelector = '[data-for="section_title"], .sectionname, .section-title';
            const sectionTitle = section => [...(section?.querySelectorAll(titleSelector) || [])]
                .find(title => title.closest(sectionSelector) === section)?.innerText
                || section?.getAttribute('data-sectionname') || '';
            const breadcrumbs = [...document.querySelectorAll('#region-main .breadcrumb a[href], #page-header .breadcrumb a[href]')]
                .filter(link => {
                    const url = new URL(link.href);
                    return url.origin === current.origin && url.pathname === current.pathname
                        && url.searchParams.get('id') === current.searchParams.get('id');
                });
            const breadcrumb = number => {
                const link = breadcrumbs.find(item => new URL(item.href).searchParams.get('section') === number);
                return link?.getAttribute('title') || link?.innerText || '';
            };
            const sections = roots.flatMap(root => [...root.querySelectorAll(sectionSelector)]);
            const active = sectionNumber === null ? null : sections.find(section =>
                section.id === 'section-' + sectionNumber || section.getAttribute('data-number') === sectionNumber
                || section.getAttribute('data-sectionid') === sectionNumber
            );
            const topic = sectionNumber === null ? '' : sectionTitle(active) || breadcrumb(sectionNumber)
                || roots.map(root => root.querySelector('.single-section .sectionname')?.innerText).find(Boolean) || '';
            const mainHeading = document.querySelector('#page-header h1')?.innerText || '';
            return {
                course: breadcrumb(null) || (mainHeading.trim() !== topic.trim() ? mainHeading : ''),
                topic,
                links: roots.flatMap(root => Array.from(root.querySelectorAll('a[href]'), link => [
                    link.href, link.querySelector('.instancename')?.textContent || link.textContent || '',
                    sectionTitle(link.closest(sectionSelector))
                ]))
            };
        }"""
    )


def collect_quizzes(page: Page, course_url: str) -> list[Quiz]:
    if page.url != course_url:
        goto(page, course_url)
    else:
        page.wait_for_load_state("domcontentloaded")
    course_id = param(course_url, "id")
    section = param(course_url, "section")
    if path(page.url) != COURSE_VIEW or param(page.url, "id") != course_id:
        raise BotError("СДО открыла страницу другого курса.")
    if section and param(page.url, "section") != section:
        raise BotError(f"Не удалось открыть тему {section}.")
    sections = {}
    quizzes = {}

    course_title = ""

    def collect_links(content, *, find_sections, section_title=""):
        nonlocal course_title
        course_title = course_title or " ".join(content["course"].split())
        section_title = " ".join(content["topic"].split()) or section_title
        for url, title, block_title in content["links"]:
            if not title.strip() or origin(url) != origin(course_url):
                continue
            title = " ".join(title.split())
            number = param(url, "section")
            if find_sections and path(url) == COURSE_VIEW and param(url, "id") == course_id and number.isdigit():
                if int(number) > 0:
                    sections.setdefault(int(number), (url, title))
            elif path(url) == QUIZ_VIEW and (cmid := param(url, "id")).isdigit():
                topic = " ".join(block_title.split()) or section_title
                parts = urlsplit(url)
                clean_url = urlunsplit((parts.scheme, parts.netloc, parts.path, f"id={cmid}", ""))
                previous = quizzes.get(cmid)
                if previous is None:
                    quizzes[cmid] = Quiz(title, clean_url, cmid, course_title, topic)
                elif topic and not previous.section_title:
                    quizzes[cmid] = replace(previous, section_title=topic)

    collect_links(course_page_content(page), find_sections=not section)
    for number, (url, title) in sorted(sections.items()):
        goto(page, url)
        if (
            path(page.url) != COURSE_VIEW
            or param(page.url, "id") != course_id
            or param(page.url, "section") != str(number)
        ):
            raise BotError(f"Не удалось открыть тему {number}.")
        collect_links(course_page_content(page), find_sections=False, section_title=title)
    if not quizzes:
        raise BotError("В темах курса не найдены ссылки на тесты.")
    return [
        replace(quiz, course_title=course_title) if not quiz.course_title and course_title else quiz
        for quiz in quizzes.values()
    ]


def visible_one(locator, error):
    visible = locator.filter(visible=True)
    if visible.count() != 1:
        raise BotError(error)
    return visible


def show_confirmation(page, button, previous_url):
    page.wait_for_function(
        """url => location.href !== url ||
            [...document.querySelectorAll('[role="dialog"], dialog[open]')].some(
                dialog => dialog.getClientRects().length && getComputedStyle(dialog).visibility === 'visible'
            )""",
        arg=previous_url,
    )
    if page.url != previous_url:
        return
    dialog = page.locator("[role='dialog']:visible, dialog[open]:visible")
    button_in_dialog = dialog.get_by_role("button", name=button)
    visible_one(button_in_dialog, "Не удалось определить кнопку подтверждения.").click()


def decimal_score(value):
    return Decimal("".join(value.split()).replace(",", ".").replace("−", "-"))


def attempt_score(fields):
    for column in (POINTS, GRADE):
        for label, value in fields:
            if column.fullmatch(label.strip()) and (match := DISPLAY_SCORE.fullmatch(value.strip())):
                return decimal_score(match[1])
    return None


def attempt_state(fields):
    return next((value for label, value in fields if ATTEMPT_STATE.fullmatch(label.strip())), "")


def history_attempt_id(page_url, row_id, links):
    ids = {row_id} if row_id.isascii() and row_id.isdigit() else set()
    for url in links:
        if origin(url) != origin(page_url) or path(url) != REVIEW:
            continue
        cmid = param(url, "cmid")
        attempt_id = param(url, "attempt")
        if (not cmid or cmid == param(page_url, "id")) and attempt_id.isascii() and attempt_id.isdigit():
            ids.add(attempt_id)
    return next(iter(ids)) if len(ids) == 1 else None


def finished_attempts(page):
    tables = page.locator("table.quizattemptsummary:visible").evaluate_all(
        """tables => tables.map(table => {
            const header = table.tHead?.rows[0] || table.querySelector('tr:has(th):not(:has(td))');
            return [
                Array.from(header?.cells || [], cell => cell.innerText),
                Array.from(table.tBodies).flatMap(body => Array.from(body.rows, row => [
                    Array.from(row.cells, cell => cell.innerText),
                    row.dataset.attemptId || row.dataset.attemptid || '',
                    Array.from(row.querySelectorAll('a[href]'), link => link.href)
                ]))
            ];
        })"""
    )
    attempts = []
    for headers, rows in tables:
        state_column = next((index for index, label in enumerate(headers) if ATTEMPT_STATE.fullmatch(label.strip())), None)
        for row, row_id, links in rows:
            if not row:
                continue
            states = row[:2] if state_column is None else row[state_column:state_column + 1]
            if any(FINISHED.search(state.strip()) for state in states):
                number = ATTEMPT_NUMBER.fullmatch(row[0].strip())
                attempts.append(FinishedAttempt(
                    int(number[1]) if number else None, attempt_score(list(zip(headers, row))),
                    history_attempt_id(page.url, row_id, links),
                ))
    if tables:
        return attempts

    cards = page.locator("#region-main .card:has(table.quizreviewsummary):visible").evaluate_all(
        """cards => cards.map(card => [
            card.querySelector('.card-title')?.innerText || '',
            Array.from(card.querySelectorAll('table.quizreviewsummary tr:has(th):has(td)'),
                row => [row.querySelector('th').innerText, row.querySelector('td').innerText]),
            card.dataset.attemptId || card.dataset.attemptid || '',
            Array.from(card.querySelectorAll('a[href]'), link => link.href)
        ])"""
    )
    for title, fields, card_id, links in cards:
        number = ATTEMPT_NUMBER.fullmatch(title.strip())
        if number and FINISHED.search(attempt_state(fields).strip()):
            attempts.append(FinishedAttempt(int(number[1]), attempt_score(fields), history_attempt_id(page.url, card_id, links)))
    return attempts


def completion_button(page, quiz):
    return page.locator(f"#region-main button[data-action='toggle-manual-completion'][data-cmid='{quiz.cmid}']")


def completion_visible(page, quiz):
    return completion_button(page, quiz).filter(visible=True)


def mark_done(page, quiz):
    control = completion_visible(page, quiz)
    if control.count() == 0:
        done_labels = page.locator("#region-main [data-region='completion-info']").get_by_text(DONE, exact=True)
        if done_labels.filter(visible=True).count():
            return
        raise BotError("Попытка сохранена. В тесте не видна отметка «Выполнено».")
    control = visible_one(control, "Найдено несколько кнопок отметки «Выполнено».")
    if DONE.fullmatch(control.inner_text().strip()):
        return
    if not re.search(r"отметить.*выполненн|mark as done", control.inner_text(), re.I):
        raise BotError("Попытка сохранена. Название кнопки отметки не распознано.")
    control.click()
    try:
        expect(completion_visible(page, quiz)).to_have_text(DONE, timeout=15_000)
        open_quiz(page, quiz)
        expect(completion_visible(page, quiz)).to_have_text(DONE)
    except AssertionError:
        raise BotError("Ответы сохранены, но СДО не подтвердила отметку «Выполнено».") from None


def question_text(question):
    return " ".join(question.locator(".qtext").all_inner_texts()).strip()


def essay_field(question):
    plain = question.locator("textarea:visible, [contenteditable='true']:visible")
    if plain.count() == 1:
        return plain
    if question.locator("iframe.tox-edit-area__iframe:visible").count() == 1:
        return question.frame_locator("iframe.tox-edit-area__iframe").locator("body[contenteditable='true']")
    raise BotError("Не найдено однозначное текстовое поле для развёрнутого ответа.")


def observe_question_statuses(page, report):
    summary = path(page.url) == SUMMARY
    selector = ".quizsummaryofattempt tr[class*='quizsummary']" if summary else ".qnbutton[id^='quiznavbutton']"
    items = page.locator(selector).evaluate_all(
        """(nodes, summary) => nodes.flatMap(node => {
            const id = summary ? node.className : node.id;
            const slot = id.match(summary ? /\\bquizsummary(\\d+)\\b/ : /^quiznavbutton(\\d+)$/);
            if (!slot) return [];
            const cell = node.querySelector('td');
            const label = summary ? cell?.innerText : node.title.split(' - ')[0];
            const url = summary ? cell?.querySelector('a[href]')?.href : node.href;
            return [[slot[1], label || '', url || '', [...node.classList]]];
        })""",
        summary,
    )
    if items:
        report.inventory_complete = True
    for slot, label, url, classes in items:
        is_missing = bool(UNANSWERED_STATES.intersection(classes))
        if slot not in report.questions and not is_missing:
            continue
        progress = report.questions.setdefault(slot, QuestionProgress(label.strip() or f"Вопрос {slot}"))
        if summary and label.strip():
            progress.label = f"Вопрос {label.strip()}"
        if url and path(url) == ATTEMPT and is_attempt_page(url, report.quiz, param(page.url, "attempt")):
            progress.url = url
        if summary:
            if is_missing:
                progress.reason = progress.reason or MISSING_ANSWER
            elif ANSWERED_STATES.intersection(classes):
                progress.reason = None


def observe_questions(page, report):
    report.open_url = page.url
    observe_question_statuses(page, report)
    questions = page.locator("#responseform .que")
    if not questions.count():
        raise BotError("На странице попытки не найдены вопросы.")
    page_number = attempt_page_number(page.url)
    result = []
    for position, question in enumerate(questions.all(), 1):
        classes = (question.get_attribute("class") or "").split()
        if "description" in classes:
            continue
        anchor = question.get_attribute("id") or ""
        slot = re.fullmatch(r"question-(?:\d+-)?(\d+)", anchor)
        key = slot[1] if slot else f"{page_number}:{position}"
        progress = report.questions.setdefault(
            key, QuestionProgress(f"Вопрос {position} на странице {int(page_number) + 1}"),
        )
        number = " ".join(question.locator(".qno").all_inner_texts()).strip()
        if number:
            progress.label = f"Вопрос {number}"
        progress.text = question_text(question)
        progress.essay = "essay" in classes
        progress.audio = progress.essay and bool(question.locator("audio, .mediaplugin_audio").count())
        progress.drag_and_drop = not DRAG_AND_DROP_TYPES.isdisjoint(classes)
        progress.page_number = page_number
        progress.position = position
        if anchor and not progress.url:
            progress.url = urlunsplit(urlsplit(page.url)._replace(fragment=quote(anchor)))
        state = " ".join(question.locator(".info .state").all_inner_texts()).strip()
        if ANSWER_SAVED.fullmatch(state):
            progress.reason = None
        result.append((question, progress))
    return result


def submit(page: Page, quiz: Quiz, attempt_id: str):
    if path(page.url) != SUMMARY or not is_attempt_page(page.url, quiz, attempt_id):
        raise BotError("СДО открыла итоги другой попытки.")
    finish = page.locator("#frm-finishattempt button[type='submit'], #frm-finishattempt button, .btn-finishattempt button")
    finish = visible_one(
        finish.filter(has_text=SUBMIT).or_(page.get_by_role("button", name=SUBMIT)),
        "Не найдена кнопка финальной отправки теста.",
    )
    summary_url = page.url
    expected_origin = origin(summary_url)

    def final_response(response):
        if origin(response.url) != expected_origin or path(response.url) != PROCESS:
            return False
        if response.request.method != "POST":
            return False
        fields = parse_qs(urlsplit(response.url).query)
        fields.update(parse_qs(response.request.post_data or ""))
        return fields.get("finishattempt") == ["1"] and fields.get("attempt") == [attempt_id]

    try:
        with page.expect_response(final_response) as pending:
            finish.click()
            show_confirmation(page, SUBMIT, summary_url)
        response = pending.value
        response.finished()
    except TimeoutError:
        raise BotError("Сервер не подтвердил отправку. Проверьте попытку в СДО перед повторным запуском.") from None
    if not 200 <= response.status < 400:
        raise BotError(f"Ошибка отправки попытки (HTTP {response.status}).")
    page.wait_for_load_state("domcontentloaded")


def matches_attempt(url, quiz, attempt_id):
    cmid = param(url, "cmid")
    return (
        origin(url) == origin(quiz.url)
        and param(url, "attempt") == attempt_id
        and (not cmid or cmid == quiz.cmid)
    )


def is_attempt_page(url, quiz, attempt_id):
    return path(url) in {ATTEMPT, SUMMARY} and matches_attempt(url, quiz, attempt_id)


def confirm_finished(page, quiz, attempt_id):
    reviewed = False
    if path(page.url) == REVIEW and matches_attempt(page.url, quiz, attempt_id):
        fields = page.locator("#region-main table.quizreviewsummary tr:has(th):has(td)").evaluate_all(
            "rows => rows.map(row => [row.querySelector('th').innerText, row.querySelector('td').innerText])"
        )
        reviewed = bool(FINISHED.search(attempt_state(fields).strip()))
    open_quiz(page, quiz)
    attempts = finished_attempts(page)
    if not (any(item.attempt_id == attempt_id for item in attempts) or reviewed):
        raise BotError(f"СДО ответила на отправку, но завершение попытки {attempt_id} не подтверждено.")


def attempt_controls(page):
    forms = page.locator("form[action$='startattempt.php'], form[action*='startattempt.php?']")
    return (
        forms.get_by_role("button", name=RESUME).filter(visible=True),
        forms.get_by_role("button", name=START).filter(visible=True),
        forms.get_by_role("button", name=RETRY_START).filter(visible=True),
    )


def check_attempt_access(page):
    if page.locator(".quizsecuremoderequired").count():
        raise BotError("Этот тест требует защищённого режима браузера.")
    if page.locator("form[action*='/mod/quiz/startattempt.php'] input[type='password']").count():
        raise BotError("Для начала попытки Moodle требует пароль теста.")


def start_attempt(page, quiz, buttons):
    button = visible_one(buttons, "Нет доступной кнопки начала или продолжения теста.")
    quiz_view_url = page.url
    button.click()
    if path(page.url) not in {ATTEMPT, SUMMARY}:
        confirm = re.compile(r"начать (?:новую )?попытку|start (?:a new |new )?attempt", re.I)
        show_confirmation(page, confirm, quiz_view_url)
        page.wait_for_url(lambda url: path(url) in {ATTEMPT, SUMMARY}, wait_until="domcontentloaded")
    attempt_id = param(page.url, "attempt")
    if not (attempt_id.isascii() and attempt_id.isdigit() and is_attempt_page(page.url, quiz, attempt_id)):
        raise BotError("СДО не открыла попытку выбранного теста.")
    return attempt_id


def attempt_page_number(url):
    return param(url, "page") or "0"


def is_question_page(url, quiz, attempt_id, number):
    return path(url) == ATTEMPT and is_attempt_page(url, quiz, attempt_id) and attempt_page_number(url) == number


def advance_attempt(page, quiz, attempt_id):
    next_button = page.locator("#responseform .mod_quiz-next-nav, #responseform [name='next']")
    visible_one(next_button, "Не найдена кнопка перехода к следующей странице.").click()
    page.wait_for_load_state("domcontentloaded")
    if not is_attempt_page(page.url, quiz, attempt_id):
        raise BotError("Переход по тесту прервался до страницы отправки.")


def summary_attempt_links(page, quiz, attempt_id):
    links = page.locator("#region-main .quizsummaryofattempt a[href]").evaluate_all("links => links.map(a => a.href)")
    return {
        attempt_page_number(url): url
        for url in links
        if path(url) == ATTEMPT and is_attempt_page(url, quiz, attempt_id)
    }


def find_course_tab(browser, course_url):
    matches = [
        page
        for context in browser.contexts
        for page in context.pages
        if origin(page.url) == origin(course_url)
        and path(page.url) == COURSE_VIEW
        and param(page.url, "id") == param(course_url, "id")
    ]
    if not matches:
        raise BotError("В Chrome не открыта вкладка нужного курса. Откройте её под нужным аккаунтом.")
    if len(matches) > 1:
        raise BotError("Открыто несколько вкладок этого курса. Оставьте одну под нужным аккаунтом.")
    return matches[0]
