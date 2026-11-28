import re
import time
from dataclasses import dataclass

from playwright.sync_api import Error, Locator, Page

from question_answers import SELECT_OPTIONS, select_fields, single_text_field


NO_STATISTICS = "статистика SyncShare недоступна"
WEAK_STATISTICS = "статистика SyncShare ниже заданных порогов"
APPLY_FAILED = "SyncShare показал ответ, но его не удалось установить"


@dataclass(frozen=True)
class Confidence:
    min_votes: int = 5
    min_share: float = 0.60
    min_lead: int = 2


@dataclass(frozen=True)
class SyncShareResult:
    reason: str | None = None
    assigned_selects: frozenset[str] = frozenset()


def attributes(node):
    pairs = iter(node.get("attributes", []))
    return dict(zip(pairs, pairs))


def has_class(node, class_name):
    return class_name in attributes(node).get("class", "").split()


def walk(node):
    yield node
    for child in node.get("children", []) + node.get("shadowRoots", []):
        yield from walk(child)


def node_text(node):
    return "".join(item.get("nodeValue", "") for item in walk(node) if item["nodeType"] == 3)


def row_label(row):
    label = next((child for child in row.get("children", []) if has_class(child, "item-label")), None)
    return node_text(label).strip() if label else ""


def widget_nodes(container):
    return [
        item
        for node in walk(container)
        for root in node.get("shadowRoots", [])
        for item in root.get("children", [])
        if has_class(item, "icon")
        and re.search(r"cursor:\s*pointer", attributes(item).get("style", ""))
        and not re.search(r"visibility:\s*hidden", attributes(item).get("style", ""))
    ]


def best_row(statistics, confidence=Confidence()):
    submenu = next((child for child in statistics.get("children", []) if has_class(child, "sub-menu")), {})
    ranked = []
    for row in submenu.get("children", []):
        for child in row.get("children", []):
            if not has_class(child, "postfix"):
                continue
            for counter in child.get("children", []):
                if has_class(counter, "content"):
                    count = node_text(counter).strip()
                    if re.fullmatch(r"[0-9]+|[0-9]{1,3}(?:[ \xa0\u202f][0-9]{3})+", count):
                        votes = int("".join(count.split()))
                        if votes > 0:
                            ranked.append((votes, row))
    ranked.sort(key=lambda entry: entry[0], reverse=True)
    if not ranked:
        return None, NO_STATISTICS
    votes = sum(count for count, _ in ranked)
    top_votes, row = ranked[0]
    next_votes = ranked[1][0] if len(ranked) > 1 else 0
    if (
        votes < confidence.min_votes
        or top_votes / votes < confidence.min_share
        or top_votes - next_votes < max(1, confidence.min_lead)
    ):
        return None, WEAK_STATISTICS
    return row, None


class SyncShare:
    def __init__(self, page: Page):
        self.page = page
        self.cdp = page.context.new_cdp_session(page)

    def close(self):
        self.cdp.detach()

    def document(self):
        # Chrome DevTools exposes the DOM for the menu visible in the browser.
        return self.cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})["root"]

    def point(self, node, *, scroll=False):
        target = {"backendNodeId": node["backendNodeId"]}
        try:
            if scroll:
                self.cdp.send("DOM.scrollIntoViewIfNeeded", target)
            quads = self.cdp.send("DOM.getContentQuads", target)["quads"]
        except Error:
            return None
        if not quads:
            return None
        quad = quads[0]
        if max(quad[::2]) - min(quad[::2]) < 1 or max(quad[1::2]) - min(quad[1::2]) < 1:
            return None
        return sum(quad[::2]) / 4, sum(quad[1::2]) / 4

    def question_node(self, question_id):
        return next(
            (node for node in walk(self.document()) if attributes(node).get("id") == question_id), None
        )

    def widgets(self, question_id):
        question = self.question_node(question_id)
        return widget_nodes(question) if question else []

    def matching_widgets(self, question_id):
        question = self.question_node(question_id)
        if question is None:
            return {}
        result = {}
        for node in walk(question):
            if node.get("nodeName") != "TR":
                continue
            selects = [attributes(child) for child in walk(node) if child.get("nodeName") == "SELECT"]
            if len(selects) == 1:
                key = selects[0].get("id") or selects[0].get("name")
                if key:
                    result[key] = widget_nodes(node)
        return result

    def open_statistics(self):
        for menu in walk(self.document()):
            if not has_class(menu, "syncshare-cm") or "hidden" in attributes(menu):
                continue
            for row in menu.get("children", []):
                for cell in row.get("children", []):
                    if has_class(cell, "item-label") and node_text(cell).strip().casefold() in {
                        "статистика", "statistics", "submissions",
                    }:
                        return row
        return None

    def dismiss_menu(self):
        self.page.locator("body").dispatch_event("click")

    def widget_statistics(self, widget, confidence):
        self.dismiss_menu()
        button = self.point(widget, scroll=True)
        if button is None:
            return None, None, NO_STATISTICS
        self.page.mouse.click(*button)
        statistics = self.open_statistics()
        if statistics is None:
            return None, None, NO_STATISTICS
        row, reason = best_row(statistics, confidence)
        return statistics, row, reason

    def apply_to_short_answer(self, question_id, field, deadline, confidence):
        while True:
            reason = NO_STATISTICS
            for widget in self.widgets(question_id):
                _, row, failure = self.widget_statistics(widget, confidence)
                if row is not None:
                    answer = row_label(row)
                    self.dismiss_menu()
                    if not answer or len(answer.splitlines()) != 1:
                        return APPLY_FAILED
                    try:
                        previous = field.input_value()
                        field.fill(answer)
                        if field.input_value() != answer:
                            field.fill(previous)
                            return APPLY_FAILED
                        field.press("Tab")
                    except Error:
                        return APPLY_FAILED
                    return None
                if failure == WEAK_STATISTICS:
                    reason = failure
            remaining = deadline - time.monotonic()
            if reason == WEAK_STATISTICS or remaining <= 0:
                self.dismiss_menu()
                return reason
            time.sleep(min(0.2, remaining))

    def apply_matching_field(self, question_id, field, group, deadline, confidence):
        if not group["key"]:
            return NO_STATISTICS
        while True:
            reason = NO_STATISTICS
            for widget in self.matching_widgets(question_id).get(group["key"], ()):
                _, row, failure = self.widget_statistics(widget, confidence)
                if row is not None:
                    answer = " ".join(row_label(row).split())
                    values = [value for value, label in group["options"] if label == answer]
                    if not values:
                        values = [value for value, label in group["options"] if label.casefold() == answer.casefold()]
                    self.dismiss_menu()
                    if answer and len(values) == 1:
                        try:
                            if field.select_option(value=values[0]) == values:
                                return None
                        except Error:
                            pass
                    reason = APPLY_FAILED
                elif failure == WEAK_STATISTICS and reason == NO_STATISTICS:
                    reason = failure
            remaining = deadline - time.monotonic()
            if reason != NO_STATISTICS or remaining <= 0:
                self.dismiss_menu()
                return reason
            time.sleep(min(0.2, remaining))

    def apply_matching(self, question_id, selects, deadline, confidence):
        assigned = set()
        issues = {}
        for position, group in enumerate(selects.evaluate_all(SELECT_OPTIONS)):
            reason = self.apply_matching_field(question_id, selects.nth(position), group, deadline, confidence)
            if reason is None:
                assigned.add(group["key"])
            else:
                issues[reason] = None
        return SyncShareResult(", ".join(issues) or None, frozenset(assigned))

    def apply(self, question: Locator, wait_seconds: float, confidence=Confidence()) -> SyncShareResult:
        question_id = question.get_attribute("id")
        if not question_id:
            return SyncShareResult(NO_STATISTICS)
        deadline = time.monotonic() + wait_seconds
        classes = (question.get_attribute("class") or "").split()
        if "match" in classes:
            selects = select_fields(question)
            if selects.count():
                return self.apply_matching(question_id, selects, deadline, confidence)
        if not {"shortanswer", "numerical"}.isdisjoint(classes):
            field = single_text_field(question)
            if field is not None:
                return SyncShareResult(self.apply_to_short_answer(question_id, field, deadline, confidence))
        return SyncShareResult(self.apply_widgets(question, question_id, deadline, confidence))

    def apply_widgets(self, question, question_id, deadline, confidence):
        widgets = self.widgets(question_id)
        while not widgets and time.monotonic() < deadline:
            time.sleep(0.2)
            widgets = self.widgets(question_id)
        checkboxes = question.locator("input[type=checkbox]:visible").count()
        selects = question.locator("select:visible").count()
        if not widgets or ((checkboxes or selects > 1) and len(widgets) != max(checkboxes, selects)):
            return NO_STATISTICS
        for widget in widgets:
            statistics, row, reason = self.widget_statistics(widget, confidence)
            if row is None:
                self.dismiss_menu()
                return reason
            heading = self.point(statistics)
            if heading is None:
                self.dismiss_menu()
                return APPLY_FAILED
            self.page.mouse.move(*heading)
            choice = self.point(row)
            if choice is None:
                self.dismiss_menu()
                return APPLY_FAILED
            self.page.mouse.click(*choice)
            if self.open_statistics() is not None:
                self.dismiss_menu()
                return APPLY_FAILED
        return None
