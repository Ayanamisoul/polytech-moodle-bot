import os
import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

import ai_backend
import moodle_bot as bot
from moodle_ui import FinishedAttempt
from question_answers import matching_choices
from video_context import VIDEO_REFERENCE


START = '<main id="region-main">{}</main>'
COURSE_CONTEXT = "Course context:\nCourse: English for IT\nTopic: History of Computers\nQuiz: Тест\n\nTask:\n"
WIDGET = """
<style>
  .menu-item { padding: 8px; }
  .menu-item > ul { display: none; position: absolute; left: 100%; top: 0; margin: 0 }
  .menu-item:hover > ul { display: block; }
  .syncshare-cm { background: white; z-index: 3; position: fixed; left: 80px; top: 120px; }
</style>
<div class="que multichoice" id="question-1">
  <div class="qtext">Select an answer.</div>
  <label><input type="radio" name="choice" value="a"> A</label>
  <label><input type="radio" name="choice" value="b"> B</label>
  <div id="wand-host"></div>
</div>
<div class="que essay" id="question-2">
  <div class="qtext">Explain photosynthesis in English.</div>
  <textarea name="essay"></textarea>
</div>
<div id="menu-host"></div>
<script>
const wand = document.querySelector('#wand-host').attachShadow({mode:'closed'});
const menu = document.querySelector('#menu-host').attachShadow({mode:'closed'});
wand.innerHTML = '<span class="icon" style="cursor:pointer">✦</span>';
menu.innerHTML = document.querySelector('style').outerHTML +
  '<ul class="syncshare-cm" hidden>' +
  '<li class="menu-item"><span class="item-label">Статистика</span><ul class="sub-menu">' +
  '<li class="menu-item"><span class="item-label">A</span><div class="postfix"><span class="content">4</span></div></li>' +
  '<li class="menu-item"><span class="item-label">B</span><div class="postfix"><span class="content">21</span></div></li>' +
  '</ul></li></ul>';
const box = menu.querySelector('.syncshare-cm');
wand.querySelector('span').onclick = () => box.hidden = false;
[...menu.querySelectorAll('.sub-menu li')].forEach((item, idx) => item.onclick = () => {
  document.querySelectorAll('input[type=radio]')[idx].checked = true;
  box.hidden = true;
});
</script>
"""

SHORT_ANSWER = """
<div class="que shortanswer deferredfeedback notyetanswered" id="question-3">
  <div class="qtext">The first mechanical and ... calculator.</div>
  <div class="answer"><input type="text" name="short"></div>
</div>
"""

VIDEO_ESSAY = """
<div class="que essay" id="question-3">
  <div class="qtext">What did the speaker say in the video?</div>
  <textarea name="video"></textarea>
</div>
"""

VIDEO = '<video preload="none" src="/pluginfile.php/1/clip.mp4"></video>'


class Site(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send_html(self, content, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(START.format(content).encode("utf-8"))

    def redirect(self, path):
        self.send_response(303)
        self.send_header("Location", path)
        self.end_headers()

    def do_GET(self):
        path = urlsplit(self.path).path
        self.server.visited.append(self.path)
        if path == "/course/view.php" and "section=1" not in self.path:
            return self.send_html("""
              <header id="page-header"><h1>English for IT</h1></header>
              <div class="course-content">
                <a href="?id=7964&amp;section=1">Тема I</a>
                <a href="/mod/quiz/view.php?id=9">Тест</a>
              </div>
            """)
        if path == "/course/view.php":
            return self.send_html("""
              <header id="page-header"><h1>History of Computers</h1></header>
              <nav class="breadcrumb"><a href="?id=7964" title="English for IT">English IT</a></nav>
              <div class="course-content">
                <section id="section-1" class="course-section">
                  <h3 class="sectionname">History of Computers</h3>
                  <a href="/mod/page/view.php?id=7">Лекция</a>
                  <a href="/mod/assign/view.php?id=8">Практическое</a>
                  <a href="/mod/quiz/view.php?id=9">Тест</a>
                  <a href="/mod/quiz/view.php?id=9&amp;foo=bar">Дубль</a>
                </section>
              </div>
            """)
        if path == "/mod/quiz/view.php":
            if not (self.server.submitted or self.server.previous_attempts or self.server.retry_button):
                return self.send_html('<form method="post" action="startattempt.php"><button>Пройти тест</button></form>')
            label = "Выполнено" if self.server.marked else "Отметить как выполненный"
            attempts = [(number, points, grade, str(100 + number)) for number, points, grade in self.server.previous_attempts]
            if self.server.submitted:
                number = max((attempt[0] for attempt in attempts), default=0) + 1
                attempts.append((number, "4,50", "9,00", self.server.history_attempt_id))
            rows = []
            for number, points, grade, attempt_id in attempts:
                link = f'<a href="review.php?attempt={attempt_id}&amp;cmid=9">Просмотр</a>' if attempt_id else ""
                rows.append(f"<tr><td>{number}</td><td>Завершены<br>Отправлено</td><td>{points}</td><td>{grade}</td><td>{link}</td></tr>")
            retry_button = self.server.retry_button
            start = (
                f'<form method="post" action="startattempt.php"><button>{retry_button}</button></form>'
                if retry_button else ""
            )
            return self.send_html(f"""
              <table class="quizattemptsummary">
                <thead><tr><th>Попытка</th><th>Состояние</th><th>Баллы / 5,00</th><th>Оценка / 10,00</th><th>Просмотр</th></tr></thead>
                <tbody>{''.join(rows)}</tbody>
              </table>
              {start}
              <form method="post" action="/mark"><button data-cmid="9" data-action="toggle-manual-completion">
                  {label}
              </button></form>
            """)
        if path == "/mod/quiz/attempt.php":
            number = parse_qs(urlsplit(self.path).query).get("page", ["0"])[0]
            widget = self.server.next_widget if number == "1" else self.server.widget
            return self.send_html(f'''
              {self.server.attempt_media}
              {self.server.navigator}
              <form id="responseform" method="post" action="processattempt.php">
                <input name="attempt" type="hidden" value="5">
                <input name="page" type="hidden" value="{number}">
                {widget}
                <button class="mod_quiz-next-nav">Завершить попытку</button>
              </form>
            ''')
        if path == "/mod/quiz/summary.php":
            links = """
              <table class="quizsummaryofattempt"><tbody>
              <tr><td><a href="attempt.php?attempt=5&amp;cmid=9">1</a></td></tr>
              <tr><td><a href="attempt.php?attempt=5&amp;cmid=9&amp;page=1">2</a></td></tr>
              </tbody></table>
            """ if self.server.next_widget else ""
            return self.send_html(links + """
              <form id="frm-finishattempt" method="post" action="processattempt.php">
                <input type="hidden" name="attempt" value="5"><input type="hidden" name="finishattempt" value="1">
                <button type="button" class="finish" onclick="setTimeout(() => document.querySelector('dialog').showModal(), 150)">Отправить всё и завершить тест</button>
                <dialog role="dialog"><button data-action="save">Отправить всё и завершить тест</button></dialog>
              </form>
            """)
        if path == "/mod/quiz/review.php":
            state = self.server.review_state
            table = f'<table class="quizreviewsummary"><tr><th>Состояние</th><td>{state}</td></tr></table>' if state else ""
            return self.send_html("<h2>Просмотр попытки</h2>" + table)
        self.send_html("unexpected page", 404)

    def do_POST(self):
        data = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode(), keep_blank_values=True)
        path = urlsplit(self.path).path
        if path.endswith("/startattempt.php"):
            self.server.starts += 1
            return self.redirect(f"attempt.php?attempt=5&cmid={self.server.start_cmid}")
        if path.endswith("/processattempt.php") and data.get("finishattempt") == ["1"]:
            time.sleep(0.2)
            self.server.submitted = not self.server.reject
            if self.server.reject:
                return self.send_html("Ошибка отправки", 500)
            return self.redirect("review.php?attempt=5&cmid=9")
        if path.endswith("/processattempt.php"):
            self.server.answers.update(data)
            if self.server.next_widget and data.get("page") == ["0"]:
                return self.redirect("attempt.php?attempt=5&cmid=9&page=1")
            return self.redirect("summary.php?attempt=5&cmid=9")
        if path == "/mark":
            if self.server.submitted:
                self.server.marked = True
            return self.redirect("/mod/quiz/view.php?id=9")
        self.send_html("unexpected post", 400)


class BotTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
        self.server.visited = []
        self.server.submitted = self.server.marked = self.server.reject = False
        self.server.starts = 0
        self.server.previous_attempts = []
        self.server.retry_button = ""
        self.server.history_attempt_id = "5"
        self.server.review_state = ""
        self.server.start_cmid = "9"
        self.server.widget = WIDGET
        self.server.next_widget = None
        self.server.attempt_media = ""
        self.server.navigator = ""
        self.server.answers = {}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/course/view.php?id=7964"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def run_course(self, *, options=bot.RunOptions()):
        with sync_playwright() as playwright, tempfile.TemporaryDirectory() as profile:
            context = playwright.chromium.launch_persistent_context(Path(profile), channel="chrome", headless=True)
            try:
                page = context.pages[0]
                page.set_default_timeout(4_000)
                quizzes = bot.collect_quizzes(page, self.url)
                self.assertEqual([item.cmid for item in quizzes], ["9"])
                with patch.object(bot, "write_essay", return_value="Plants convert light into chemical energy.") as ai:
                    bot.run_quiz(page, quizzes[0], options=options)
                    ai.assert_called_once()
                    self.assertEqual(ai.call_args.args, ("Explain photosynthesis in English.",))
                if not self.server.reject:
                    bot.run_quiz(page, quizzes[0], options=options)
            finally:
                context.close()

    def test_course_and_successful_submission(self):
        self.run_course()
        self.assertEqual(self.server.answers["choice"], ["b"])
        self.assertTrue(self.server.answers["essay"][0])
        self.assertNotIn("video", self.server.answers)
        self.assertTrue(self.server.marked)
        self.assertEqual(self.server.starts, 1)
        self.assertTrue(all("/mod/page/" not in p and "/mod/assign/" not in p for p in self.server.visited))

    def test_server_failure_leaves_completion_alone(self):
        self.server.reject = True
        with self.assertRaisesRegex(bot.BotError, "500"):
            self.run_course()
        self.assertFalse(self.server.marked)

    def test_finished_history_row_for_another_attempt_is_not_confirmation(self):
        self.server.history_attempt_id = "42"
        with patch.object(bot, "write_essay", return_value="Essay."):
            with self.assertRaisesRegex(bot.BotError, "завершение попытки 5 не подтверждено"):
                self.solve_fixture()
        self.assertTrue(self.server.submitted)
        self.assertFalse(self.server.marked)

    def test_review_confirms_exact_attempt_when_history_has_no_review_link(self):
        self.server.history_attempt_id = ""
        self.server.review_state = "Завершено"
        with patch.object(bot, "write_essay", return_value="Essay."):
            report = self.solve_fixture()
        self.assertTrue(self.server.marked)
        self.assertFalse(report.open_url)

    def test_start_redirect_to_different_quiz_is_rejected_before_answering(self):
        self.server.start_cmid = "19"
        with patch.object(bot, "write_essay") as essay:
            with self.assertRaisesRegex(bot.BotError, "попытку выбранного теста"):
                self.solve_fixture()
        essay.assert_not_called()
        self.assertFalse(self.server.answers)
        self.assertFalse(self.server.submitted)

    def test_zero_score_retries_only_when_enabled_even_with_completion_mark(self):
        self.server.previous_attempts = [(1, "0,00", "0,00")]
        self.server.marked = True
        self.server.retry_button = "Пройти тест заново"
        with patch.object(bot, "write_essay", return_value="Essay.") as essay:
            self.solve_fixture()
        essay.assert_not_called()
        self.assertEqual(self.server.starts, 0)
        self.run_course(options=bot.RunOptions(retry_score=Decimal("0")))
        self.assertTrue(self.server.submitted)
        self.assertTrue(self.server.marked)
        self.assertEqual(self.server.starts, 1)

    def test_retry_includes_exact_threshold_and_uses_visible_points(self):
        self.server.previous_attempts = [(3, "2,50 из 5,00", "5,00 / 10,00"), (1, "4,00", "8,00")]
        self.server.marked = True
        self.server.retry_button = "Re-attempt quiz"
        options = bot.RunOptions(retry_score=bot.parse_retry_score("2,5"))
        with patch.object(bot, "write_essay", return_value="Essay."):
            self.solve_fixture(options)
        self.assertTrue(self.server.submitted)
        self.assertEqual(self.server.starts, 1)

    def test_older_zero_does_not_override_latest_score_or_missing_grade(self):
        self.server.marked = True
        self.server.retry_button = "Пройти тест заново"
        for points, grade in (("2,51", "5,02"), ("", "Требуется оценивание")):
            with self.subTest(points=points, grade=grade):
                self.server.previous_attempts = [(3, points, grade), (1, "0", "0")]
                self.solve_fixture(bot.RunOptions(retry_score=Decimal("2.5")))
                self.assertEqual(self.server.starts, 0)

    def test_retry_without_available_start_is_reported(self):
        self.server.previous_attempts = [(1, "0", "0")]
        self.server.marked = True
        report = self.solve_fixture(bot.RunOptions(retry_score=Decimal("0")))
        self.assertIn("Повторная попытка в СДО недоступна.", report.skipped)
        self.assertEqual(self.server.starts, 0)

    def test_visible_retry_button_is_ignored_when_attempt_history_is_hidden(self):
        self.server.retry_button = "Пройти тест заново"
        report = self.solve_fixture(bot.RunOptions(retry_score=Decimal("0")))
        self.assertIn("СДО не показала балл", report.skipped)
        self.assertEqual(self.server.starts, 0)

    def test_finished_attempts_read_moodle_card_scores(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.set_content(START.format("""
                  <div class="card" data-attempt-id="24"><h4 class="card-title">Attempt 3</h4>
                    <table class="quizreviewsummary">
                      <tr><th>Status</th><td>Finished</td></tr>
                      <tr><th>Grade</th><td>2.5 out of 10.0 (25%)</td></tr>
                    </table>
                  </div>
                  <div class="card"><h4 class="card-title">Attempt 4</h4>
                    <table class="quizreviewsummary">
                      <tr><th>Status</th><td>In progress</td></tr>
                    </table>
                  </div>
                """))
                self.assertEqual(bot.finished_attempts(page), [FinishedAttempt(3, Decimal("2.5"), "24")])
            finally:
                browser.close()

    def test_video_terminology_is_not_a_media_reference(self):
        for text in ("What is a video card?", "View the latest video codec", "Термины видеомонтажа"):
            with self.subTest(text=text):
                self.assertIsNone(VIDEO_REFERENCE.search(text))
        for text in (
            "What did the speaker say in the video?",
            "Take notes after watching the assigned documentary.",
            "Check out the short recorded lecture.",
            "Ознакомьтесь с приложенным роликом и объясните выводы.",
            "Прослушайте вторую часть записанной лекции.",
            "Ответьте по содержанию лекции.",
        ):
            with self.subTest(text=text):
                self.assertIsNotNone(VIDEO_REFERENCE.search(text))

    def solve_fixture(self, options=None, *, open_question=False, course_url=None):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_context().new_page()
                page.set_default_timeout(4_000)
                quizzes = bot.collect_quizzes(page, course_url or self.url)
                report = bot.AttemptReport(quizzes[0])
                if options is None:
                    bot.run_quiz(page, quizzes[0], report=report)
                else:
                    bot.run_quiz(page, quizzes[0], options=options, report=report)
                if open_question:
                    bot.open_unanswered_questions(page.context, [report])
                    self.assertEqual(len(page.context.pages), 2)
                    self.assertEqual(urlsplit(page.context.pages[1].url).fragment, "question-3")
                return report
            finally:
                browser.close()

    def test_ambiguous_statistics_ask_ai(self):
        self.server.widget = WIDGET.replace('content">4', 'content">21')
        with patch.object(bot, "write_essay", return_value="Essay.") as essay:
            with patch.object(bot, "ask_ai", return_value="1") as answer:
                self.solve_fixture()
            essay.assert_called_once()
            answer.assert_called_once()
            prompt = answer.call_args.args[1]
            self.assertTrue(prompt.startswith(COURSE_CONTEXT), prompt)
            self.assertIn("1. A", prompt)
        self.assertEqual(self.server.answers["choice"], ["a"])
        self.assertTrue(self.server.marked)

    def test_short_answer_reads_delayed_syncshare_votes_even_when_submenu_is_hidden(self):
        self.server.widget = SHORT_ANSWER.replace('name="short"></div>', 'name="short"><span id="wand-host"></span></div>') + """
          <span id="menu-host"></span>
          <script>
          const wand = document.querySelector('#wand-host').attachShadow({mode:'closed'});
          wand.innerHTML = '<span class="icon" style="cursor:pointer">✦</span>';
          const menu = document.querySelector('#menu-host').attachShadow({mode:'closed'});
          menu.innerHTML = '<ul class="syncshare-cm" hidden></ul>';
          const box = menu.querySelector('ul');
          let loading = false;
          wand.querySelector('.icon').onclick = event => {
            event.stopPropagation();
            box.hidden = false;
            if (loading) return;
            loading = true;
            setTimeout(() => {
              const rows = [['automatic', '2 063'], ['automic', '4'],
                            ['arithmetic', '1'], ['digital', '1'], ['Adding', '1']];
              box.innerHTML = '<li><span class="item-label">Статистика</span><ul class="sub-menu" hidden>' +
                rows.map(([value,count]) => '<li><span class="item-label">' + value +
                    '</span><div class="postfix"><span class="content">' + count + '</span></div></li>').join('') +
                '</ul></li>';
            }, 350);
          };
          document.body.addEventListener('click', () => box.hidden = true);
          </script>
        """
        with patch.object(bot, "ask_ai") as ai:
            self.solve_fixture()
        ai.assert_not_called()
        self.assertEqual(self.server.answers["short"], ["automatic"])
        self.assertTrue(self.server.submitted)
        self.assertTrue(self.server.marked)

    def test_matching_keeps_syncshare_fields_and_asks_ai_only_for_missing_row(self):
        options = (
            '<option value="0">Выберите...</option>'
            '<option value="1">function</option><option value="2">accessories</option>'
            '<option value="3">processing speed</option><option value="4">vital concern</option>'
        )
        self.server.widget = f"""
          <div class="que match" id="question-10">
            <div class="qtext">Match the words to make word combinations.</div>
            <table class="answer"><tbody>
              <tr><td class="text"><span data-answer="vital concern">of</span></td>
                <td class="control"><select name="match-one">{options}</select></td></tr>
              <tr><td class="text">computer</td>
                <td class="control"><select name="match-two">{options}</select></td></tr>
              <tr><td class="text"><span data-answer="processing speed">breakneck</span></td>
                <td class="control"><select name="match-three">{options}</select></td></tr>
            </tbody></table>
          </div>
          <span id="matching-menu"></span>
          <script>
          const menu = document.querySelector('#matching-menu').attachShadow({{mode:'closed'}});
          menu.innerHTML = '<ul class="syncshare-cm" hidden></ul>';
          const box = menu.querySelector('ul');
          for (const host of document.querySelectorAll('[data-answer]')) {{
            const wand = host.attachShadow({{mode:'closed'}});
            wand.innerHTML = '<slot></slot><span class="icon" style="cursor:pointer">✦</span>';
            wand.querySelector('.icon').onclick = event => {{
              event.stopPropagation();
              box.hidden = false;
              box.innerHTML = '<li><span class="item-label">Статистика</span><ul class="sub-menu" hidden>' +
                '<li><span class="item-label">' + host.dataset.answer + '</span>' +
                '<div class="postfix"><span class="content">1781</span></div></li>' +
                '<li><span class="item-label">function</span><div class="postfix"><span class="content">5</span></div></li>' +
                '</ul></li>';
            }};
          }}
          document.body.addEventListener('click', () => box.hidden = true);
          </script>
        """
        with patch.object(bot, "ask_ai", return_value='{"2": 2}') as ai:
            self.solve_fixture()
        ai.assert_called_once()
        prompt = ai.call_args.args[1]
        self.assertTrue(prompt.startswith(COURSE_CONTEXT), prompt)
        task = json.loads(prompt.removeprefix(COURSE_CONTEXT))
        self.assertEqual(task["already_matched"], [
            {"row": 1, "text": "of", "selected": "vital concern"},
            {"row": 3, "text": "breakneck", "selected": "processing speed"},
        ])
        self.assertEqual(task["remaining_rows"], [{"row": 2, "text": "computer", "allowed_options": [1, 2, 3, 4]}])
        self.assertEqual([self.server.answers[f"match-{index}"] for index in ("one", "two", "three")],
                         [["4"], ["2"], ["3"]])
        self.assertTrue(self.server.submitted)

    def test_ai_matching_rejects_option_from_another_row_and_applies_out_of_order_json(self):
        self.server.widget = """
          <div class="que match" id="question-10">
            <div class="qtext">Match each country with its capital.</div>
            <table class="answer"><tbody>
              <tr><td class="text">Canada</td><td><select name="country-one">
                <option value="0">Choose...</option>
                <option value="c17">Ottawa</option><option value="c23">Quebec</option>
              </select></td></tr>
              <tr><td class="text">Italy</td><td><select name="country-two">
                <option value="0">Choose...</option>
                <option value="i90">Rome</option><option value="i34">Madrid</option>
                <option value="i17">Ottawa</option>
              </select></td></tr>
            </tbody></table>
          </div>
        """
        with patch.object(bot, "ask_ai", side_effect=['{"1": 3, "2": 3}', '{"2": 3, "1": 1}']) as ai:
            self.solve_fixture(bot.RunOptions(mode="ai"))
        self.assertEqual(ai.call_count, 2)
        for call in ai.call_args_list:
            self.assertTrue(call.args[1].startswith(COURSE_CONTEXT), call.args[1])
        task = json.loads(ai.call_args_list[0].args[1].removeprefix(COURSE_CONTEXT))
        self.assertEqual(task["options"], {"1": "Ottawa", "2": "Quebec", "3": "Rome", "4": "Madrid"})
        self.assertEqual(task["remaining_rows"], [
            {"row": 1, "text": "Canada", "allowed_options": [1, 2]},
            {"row": 2, "text": "Italy", "allowed_options": [3, 4, 1]},
        ])
        self.assertEqual(self.server.answers["country-one"], ["c17"])
        self.assertEqual(self.server.answers["country-two"], ["i90"])

    def test_essay_requests_plain_text_and_cleans_markup_before_filling(self):
        self.server.widget = """
          <div class="que essay" id="question-3"><div class="qtext">Explain the method.</div>
            <textarea name="essay"></textarea></div>
        """
        reply = (
            "\x60\x60\x60markdown\n### Summary ###\n\n"
            "**The method calls \x60__init__\x60** and keeps C++.\n"
            "- _Fast_ processing. [Guide](https://example.invalid/guide)\n"
            "1. Apply the rule.\n\x60\x60\x60\n\n"
            "\x60\x60\x60python\n# code comment\nvalue = a * b\n\x60\x60\x60"
        )
        with patch.object(bot, "ask_ai", return_value=reply) as ai:
            self.solve_fixture(bot.RunOptions(mode="ai"), course_url=self.url + "&section=1")
        ai.assert_called_once()
        self.assertIn("plain text", ai.call_args.args[0])
        self.assertEqual(ai.call_args.args[1], COURSE_CONTEXT + "Explain the method.")
        answer = self.server.answers["essay"][0].replace("\r\n", "\n")
        self.assertEqual(answer, (
            "Summary\n\nThe method calls __init__ and keeps C++.\n"
            "• Fast processing. Guide (https://example.invalid/guide)\n"
            "1. Apply the rule.\n\n# code comment\nvalue = a * b"
        ))

    def test_short_answer_retries_after_multiline_output(self):
        self.server.widget = SHORT_ANSWER
        with patch.object(bot, "ask_ai", side_effect=["automatic\nAn explanation.", 'Answer: "automatic"']) as ai:
            self.solve_fixture(bot.RunOptions(mode="ai"))
        self.assertEqual(ai.call_count, 2)
        for call in ai.call_args_list:
            self.assertTrue(call.args[1].startswith(COURSE_CONTEXT), call.args[1])
        self.assertEqual(self.server.answers["short"], ["automatic"])
        self.assertTrue(self.server.submitted)

    def test_failed_short_answer_leaves_attempt_open_after_next_page(self):
        self.server.widget = SHORT_ANSWER
        self.server.next_widget = WIDGET.split('<div class="que essay"')[0]
        with patch.object(bot, "ask_ai", side_effect=["automatic\nFirst explanation.", "automatic\nSecond explanation.", "2"]) as ai:
            report = self.solve_fixture(bot.RunOptions(mode="ai"))
        self.assertEqual(ai.call_count, 3)
        self.assertEqual(self.server.answers["short"], [""])
        self.assertEqual(self.server.answers["choice"], ["b"])
        self.assertIn("дважды", report.questions["3"].reason)
        self.assertTrue(report.open_url)
        self.assertFalse(self.server.submitted)
        self.assertFalse(self.server.marked)

    def test_resuming_preserves_saved_short_answer(self):
        self.server.retry_button = "Продолжить попытку"
        self.server.widget = SHORT_ANSWER.replace(
            '<div class="qtext">', '<div class="info"><span class="state">Ответ сохранен</span></div><div class="qtext">',
        ).replace('name="short"', 'name="short" value="automatic"')
        with patch.object(bot, "ask_ai") as ai:
            self.solve_fixture(bot.RunOptions(mode="ai"))
        ai.assert_not_called()
        self.assertEqual(self.server.answers["short"], ["automatic"])
        self.assertTrue(self.server.submitted)

    def test_drag_and_drop_questions_are_skipped_before_syncshare_or_ai(self):
        drag_types = ("ddwtos", "ddimageortext", "ddmarker", "ddmatch", "ordering")
        self.server.widget = "".join(
            f'<div class="que {kind}" id="question-{slot}"><div class="qtext">Arrange the items.</div>'
            f'<input type="hidden" name="drag-{slot}" value="0"></div>'
            for slot, kind in enumerate(drag_types, 3)
        ) + WIDGET
        apply_syncshare = bot.SyncShare.apply
        with (
            patch.object(bot.SyncShare, "apply", autospec=True, side_effect=apply_syncshare) as syncshare,
            patch.object(bot, "ask_ai") as ai,
            patch.object(bot, "write_essay", return_value="Essay."),
        ):
            report = self.solve_fixture()
        syncshare.assert_called_once()
        self.assertEqual(syncshare.call_args.args[2], 5)
        ai.assert_not_called()
        for slot in range(3, 3 + len(drag_types)):
            self.assertEqual(report.questions[str(slot)].reason, bot.DRAG_AND_DROP_SKIPPED)
            self.assertEqual(self.server.answers[f"drag-{slot}"], ["0"])
        self.assertEqual(self.server.answers["choice"], ["b"])
        self.assertTrue(self.server.submitted)
        self.assertTrue(self.server.marked)

    def test_ai_only_ignores_video_for_choice_and_never_uses_syncshare(self):
        self.server.widget = WIDGET.split('<div class="que essay"')[0].replace(
            "Select an answer.", "Вопросы на восприятие на слух. Select an answer."
        ) + VIDEO
        with (
            patch.object(bot, "SyncShare", side_effect=AssertionError("SyncShare was used")),
            patch.object(bot, "ask_ai", return_value="2") as answer,
        ):
            self.solve_fixture(bot.RunOptions(mode="ai"))
        answer.assert_called_once()
        self.assertEqual(self.server.answers["choice"], ["b"])
        self.assertTrue(self.server.marked)

    def test_quiz_with_video_essay_is_not_submitted_when_whisper_disabled(self):
        self.server.widget = WIDGET + VIDEO_ESSAY
        self.server.navigator = """
          <a id="quiznavbutton4" class="qnbutton notyetanswered" title="Вопрос 4 - Ответ пока не дан"
             href="attempt.php?attempt=5&amp;cmid=9&amp;page=1#question-4">4</a>
        """
        with patch.object(bot, "write_essay") as essay:
            report = self.solve_fixture(open_question=True)
        essay.assert_not_called()
        self.assertFalse(self.server.submitted)
        self.assertFalse(self.server.marked)
        self.assertIn("--video выключен", report.questions["3"].reason)
        self.assertTrue(report.questions["4"].url.endswith("page=1#question-4"))
        self.assertFalse(any("page=1" in url for url in self.server.visited))
        with patch.object(bot.sys, "stdout", new_callable=io.StringIO) as output:
            bot.print_attempt_report([report])
        self.assertIn("Отчёт по вопросам без ответа", output.getvalue())
        self.assertIn("Вопрос 4", output.getvalue())

    def test_missing_video_leaves_essay_open_without_requesting_an_ai_answer(self):
        self.server.widget = VIDEO_ESSAY.replace(
            "What did the speaker say in the video?", "Ознакомьтесь с записью лекции и объясните выводы.",
        )
        with (
            patch.object(bot, "write_essay") as essay,
            patch.object(bot.WhisperTranscriber, "transcribe") as transcribe,
        ):
            report = self.solve_fixture(bot.RunOptions(whisper=bot.WhisperTranscriber()))
        essay.assert_not_called()
        transcribe.assert_not_called()
        self.assertFalse(self.server.submitted)
        self.assertFalse(self.server.marked)
        self.assertIn("Видео для этого теста недоступно", report.questions["3"].reason)

    def test_audio_question_appears_in_report_even_when_attempt_is_submitted(self):
        self.server.widget = VIDEO_ESSAY.replace(
            "What did the speaker say in the video?",
            "Прослушайте лекцию и объясните выводы. <audio preload='none'></audio>",
        )
        with patch.object(bot, "write_essay") as essay:
            report = self.solve_fixture()
        essay.assert_not_called()
        self.assertTrue(self.server.submitted)
        self.assertFalse(report.open_url)
        self.assertEqual(report.questions["3"].reason, bot.AUDIO_SKIPPED)

    def test_video_from_page_markup_reaches_essay_without_text_hint(self):
        self.server.attempt_media = (
            '<video preload="none"><source data-src="/pluginfile.php/1/clip?token=test" type="video/mp4">'
            '<source data-src="/pluginfile.php/1/clip.webm" type="video/webm"></video>'
        )
        sources = []

        def transcribe(_page, source):
            sources.append(source)
            return "The speaker said that light is essential."

        transcriber = SimpleNamespace(transcribe=transcribe)
        media = bot.QuizVideo()
        with (
            patch.object(bot, "write_essay", return_value="Essay.") as essay,
            patch.object(bot, "QuizVideo", return_value=media),
        ):
            report = self.solve_fixture(bot.RunOptions(whisper=transcriber))
        essay.assert_called_once()
        self.assertIn("light is essential", str(essay.call_args))
        self.assertEqual(sources, [self.url.split("/course/")[0] + "/pluginfile.php/1/clip?token=test"])
        self.assertEqual(self.server.answers["essay"], ["Essay."])
        self.assertTrue(self.server.marked)
        self.assertFalse(report.open_url)
        self.assertIsNone(report.questions["2"].reason)
        self.assertEqual(media.transcripts, {})

    def test_essays_use_their_own_video_or_nearest_description(self):
        self.server.widget = """
          <div class="que description"><div class="qtext">
            <video preload="none" src="/group-a.mp4"></video>
          </div></div>
          <div class="que essay" id="question-1"><div class="qtext">
            Describe the first demonstration. <video preload="none" src="/first.mp4"></video>
          </div><textarea name="first"></textarea></div>
          <div class="que essay" id="question-2"><div class="qtext">What happened in group A?</div>
            <textarea name="second"></textarea></div>
          <div class="que description"><div class="qtext">
            <video preload="none" src="/group-b.mp4"></video>
          </div></div>
          <div class="que essay" id="question-3"><div class="qtext">What happened in group B?</div>
            <textarea name="third"></textarea></div>
          <div class="que description"><div class="qtext">General knowledge</div></div>
          <div class="que essay" id="question-4"><div class="qtext">Explain the main principle.</div>
            <textarea name="fourth"></textarea></div>
        """
        whisper = SimpleNamespace(transcribe=lambda _page, source: urlsplit(source).path)
        with patch.object(bot, "write_essay", side_effect=lambda _question, **kwargs: kwargs["transcript"] or "Plain.") as essay:
            self.solve_fixture(bot.RunOptions(whisper=whisper))
        self.assertEqual([call.kwargs["transcript"] for call in essay.call_args_list], [
            "/first.mp4", "/group-a.mp4", "/group-b.mp4", "",
        ])
        self.assertEqual(self.server.answers["second"], ["/group-a.mp4"])
        self.assertTrue(self.server.marked)

    def test_ambiguous_shared_videos_leave_essay_without_submission(self):
        self.server.widget = VIDEO_ESSAY
        self.server.attempt_media = VIDEO + VIDEO.replace("clip.mp4", "other.mp4")
        with (
            patch.object(bot, "write_essay") as essay,
            patch.object(bot.WhisperTranscriber, "transcribe") as transcribe,
        ):
            report = self.solve_fixture(bot.RunOptions(whisper=bot.WhisperTranscriber()))
        essay.assert_not_called()
        transcribe.assert_not_called()
        self.assertIn("однозначно связать с эссе", report.questions["3"].reason)
        self.assertFalse(self.server.submitted)

    def test_ai_returns_multiple_numbers_and_sets_exact_checkboxes(self):
        self.server.widget = """
          <div class="que multichoice" id="question-1">
          <div class="qtext">Select all correct choices.</div>
          <label><input type="checkbox" name="choice" value="a" checked> A</label>
          <label><input type="checkbox" name="choice" value="b"> B</label>
          <label><input type="checkbox" name="choice" value="c"> C</label>
          </div>
        """
        with patch.object(bot, "ask_ai", side_effect=["1, 9", "2, 3"]) as answer:
            self.solve_fixture(bot.RunOptions(mode="ai"))
        self.assertEqual(answer.call_count, 2)
        self.assertEqual(self.server.answers["choice"], ["b", "c"])

    def test_invalid_ai_answer_does_not_submit(self):
        self.server.widget = WIDGET.split('<div class="que essay"')[0]
        with patch.object(bot, "ask_ai", return_value="Answer might be 2."):
            with self.assertRaisesRegex(bot.AnswerError, "непригодные"):
                self.solve_fixture(bot.RunOptions(mode="ai"))
        self.assertFalse(self.server.submitted)
        self.assertFalse(self.server.marked)

    def test_late_video_updates_the_earlier_essay(self):
        self.server.next_widget = '<div class="que description"><div class="qtext">Watch the video.</div>' + VIDEO + '</div>'
        whisper = SimpleNamespace(transcribe=lambda *_: "Late video transcript.")
        with patch.object(bot, "write_essay", side_effect=["Draft.", "With transcript."]) as essay:
            self.solve_fixture(bot.RunOptions(whisper=whisper))
        self.assertEqual(essay.call_count, 2)
        self.assertIn("Late video transcript.", str(essay.call_args))
        self.assertEqual(essay.call_args.kwargs["quiz"].section_title, "History of Computers")
        self.assertEqual(self.server.answers["essay"], ["With transcript."])
        self.assertTrue(self.server.marked)

    def test_late_video_prevents_submission_when_whisper_disabled(self):
        self.server.next_widget = '<div class="que description"><div class="qtext">Watch the video.</div>' + VIDEO + '</div>'
        with patch.object(bot, "write_essay", return_value="Draft."):
            self.solve_fixture()
        self.assertFalse(self.server.submitted)
        self.assertFalse(self.server.marked)

    def test_existing_chrome_tab_is_reused_and_left_open(self):
        chrome = Path(os.environ["ProgramFiles"]) / "Google/Chrome/Application/chrome.exe"
        with tempfile.TemporaryDirectory() as profile:
            data_dir = Path(profile)
            args = [
                str(chrome), "--headless=new", "--no-first-run", "--remote-debugging-port=0",
                f"--user-data-dir={profile}", self.url,
            ]
            with subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
                try:
                    deadline = time.monotonic() + 10
                    while not (data_dir / "DevToolsActivePort").is_file():
                        if time.monotonic() >= deadline or process.poll() is not None:
                            self.fail("Chrome did not start the debug listener.")
                        time.sleep(0.1)
                    port, socket_path = (data_dir / "DevToolsActivePort").read_text().splitlines()
                    endpoint = f"ws://127.0.0.1:{port}{socket_path}"
                    for connection in range(2):
                        with sync_playwright() as playwright:
                            browser = bot.connect_to_chrome(playwright, endpoint)
                            page = bot.find_course_tab(browser, self.url)
                            self.assertEqual(page.url, self.url)
                            self.assertEqual(len(page.context.pages), 1)
                            if connection == 0:
                                page.evaluate("sessionStorage.setItem('same-tab', 'yes')")
                            self.assertEqual(page.evaluate("sessionStorage.getItem('same-tab')"), "yes")
                            with self.assertRaisesRegex(bot.BotError, "не открыта"):
                                bot.find_course_tab(browser, self.url.replace("7964", "9999"))
                        self.assertIsNone(process.poll())
                finally:
                    process.terminate()
                    process.wait(timeout=10)


class VideoCleanupTest(unittest.TestCase):
    def test_temporary_video_is_removed_after_transcription_success_or_failure(self):
        files = []

        def download(_page, _source, destination):
            destination.write_bytes(b"example video content")
            files.append(destination)

        transcriber = bot.WhisperTranscriber()
        with (
            patch.object(transcriber, "download", side_effect=download),
            patch.object(transcriber, "read_audio", side_effect=["Example transcript.", bot.VideoError("No audio.")]),
        ):
            self.assertEqual(transcriber.transcribe(None, "https://moodle.example/video.mp4"), "Example transcript.")
            with self.assertRaises(bot.VideoError):
                transcriber.transcribe(None, "https://moodle.example/video.mp4")
        self.assertEqual(len(files), 2)
        self.assertTrue(all(not file.parent.exists() for file in files))


class CourseSelectionTest(unittest.TestCase):
    def test_retry_score_cli_is_opt_in(self):
        course_url = "https://moodle.example/course/view.php?id=123"
        quiz = bot.Quiz("Тест", "https://moodle.example/mod/quiz/view.php?id=9", "9")
        for flags, expected in (([], None), (["--retry-score"], Decimal("0")), (["--retry-score", "2,5"], Decimal("2.5"))):
            with (
                self.subTest(flags=flags),
                patch.object(bot.sys, "argv", ["moodle_bot.py", "--mode", "ai", "--course", course_url, *flags]),
                patch.object(bot, "sync_playwright"),
                patch.object(bot, "connect_to_chrome"),
                patch.object(bot, "find_course_tab") as find_tab,
                patch.object(bot, "collect_quizzes", return_value=[quiz]),
                patch.object(bot, "run_quiz") as run_quiz,
            ):
                find_tab.return_value.url = course_url
                self.assertEqual(bot.main(), 0)
                run_quiz.assert_called_once()
                self.assertEqual(run_quiz.call_args.kwargs["options"].retry_score, expected)

    def test_cli_uses_selected_course_for_tab_and_quiz_collection(self):
        opened_url = "https://moodle.example/course/view.php?id=123"
        selected_url = opened_url + "&section=7"
        for args in ([], ["--course", selected_url]):
            with (
                self.subTest(args=args),
                patch.object(bot.sys, "argv", ["moodle_bot.py", "--list", *args]),
                patch("builtins.input", return_value=selected_url) as prompt,
                patch.object(bot, "sync_playwright"),
                patch.object(bot, "connect_to_chrome") as connect,
                patch.object(bot, "find_course_tab") as find_tab,
                patch.object(bot, "collect_quizzes", return_value=[]) as collect,
            ):
                find_tab.return_value.url = opened_url
                self.assertEqual(bot.main(), 0)
                self.assertEqual(prompt.call_count, 0 if args else 1)
                find_tab.assert_called_once_with(connect.return_value, selected_url)
                collect.assert_called_once_with(find_tab.return_value, selected_url)


class AiTest(unittest.TestCase):
    def test_matching_mapping_validates_keys_and_allows_reusing_an_option(self):
        allowed = {"1": {1: "a"}, "2": {1: "b"}}
        self.assertEqual(matching_choices('{"2": 1, "1": 1}', allowed), {"2": 1, "1": 1})
        for invalid in ('{"1":1,"1":1,"2":1}', '{"1":1}', '{"1":true,"2":1}', '{"1":1,"3":1}'):
            with self.subTest(invalid=invalid):
                self.assertIsNone(matching_choices(invalid, allowed))

    def test_saved_glm_key_uses_only_official_api(self):
        answer = {"choices": [{"message": {"content": "Test answer."}, "finish_reason": "stop"}]}
        response = io.BytesIO(json.dumps(answer).encode())
        with (
            patch.dict(os.environ, {"MOODLE_AI_BASE_URL": "https://other-provider.invalid/v1"}, clear=True),
            patch.object(ai_backend, "read_glm_key", return_value="dummy-key"),
            patch.object(ai_backend, "build_opener") as opener,
        ):
            opener.return_value.open.return_value = response
            self.assertEqual(bot.write_essay("Test question."), "Test answer.")
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.z.ai/api/paas/v4/chat/completions")
            self.assertEqual(request.get_header("Authorization"), "Bearer dummy-key")
            self.assertEqual(json.loads(request.data)["model"], "glm-5.3-flash")

    def test_explicit_custom_api_uses_its_own_key(self):
        answer = {"choices": [{"message": {"content": "Test answer."}, "finish_reason": "stop"}]}
        with (
            patch.dict(os.environ, {
                "MOODLE_AI_BASE_URL": "https://other-provider.invalid/v1",
                "MOODLE_AI_API_KEY": "custom-key",
                "MOODLE_AI_MODEL": "custom-model",
            }, clear=True),
            patch.object(ai_backend, "read_glm_key") as stored,
            patch.object(ai_backend, "build_opener") as opener,
        ):
            opener.return_value.open.return_value = io.BytesIO(json.dumps(answer).encode())
            self.assertEqual(bot.write_essay("Test question."), "Test answer.")
            stored.assert_not_called()
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://other-provider.invalid/v1/chat/completions")
            self.assertEqual(request.get_header("Authorization"), "Bearer custom-key")


if __name__ == "__main__":
    unittest.main()
