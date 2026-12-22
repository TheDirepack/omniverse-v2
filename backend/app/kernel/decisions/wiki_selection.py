from __future__ import annotations

import re
from dataclasses import dataclass

from app.kernel.decisions.base import Decision, DecisionBatch

_TERM_PATTERN = re.compile(r"[a-z0-9]{3,}")


@dataclass(frozen=True, slots=True)
class WikiPageView:
    page_id: str
    canonical_url: str
    title: str
    aliases: tuple[str, ...]
    section_terms: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class WikiQuestionView:
    question_id: str
    question: str
    queries: tuple[str, ...]
    priority: int
    source_budget: int


@dataclass(frozen=True, slots=True)
class WikiSelectionInputs:
    pages: tuple[WikiPageView, ...]
    questions: tuple[WikiQuestionView, ...]
    terminal_page_ids: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class WikiAssignment:
    page_id: str
    canonical_url: str
    question_ids: tuple[str, ...]
    priority: int
    score: int


def _terms(value: str) -> set[str]:
    return set(_TERM_PATTERN.findall(value.casefold()))


def match_score(page: WikiPageView, question: WikiQuestionView) -> int:
    request_text = " ".join([question.question, *question.queries]).casefold()
    request_terms = _terms(request_text)
    if not request_terms:
        return 0
    score = 0
    for text, weight in (
        (page.title, 4),
        *((alias, 3) for alias in page.aliases),
        *((term, 2) for term in page.section_terms),
    ):
        normalized = " ".join(_TERM_PATTERN.findall(str(text).casefold()))
        if normalized and normalized in request_text:
            score += weight * 10
        score += weight * len(_terms(str(text)) & request_terms)
    return score


def select_wiki_pages(
    inputs: WikiSelectionInputs,
) -> tuple[WikiAssignment, ...]:
    remaining = {
        question.question_id: question.source_budget for question in inputs.questions
    }
    priorities = {
        question.question_id: question.priority for question in inputs.questions
    }
    matches: list[tuple[int, int, str, str, WikiPageView]] = []
    pages = tuple(sorted(inputs.pages, key=lambda page: page.canonical_url))
    for question in inputs.questions:
        for page in pages:
            if page.page_id in inputs.terminal_page_ids:
                continue
            score = match_score(page, question)
            if score:
                matches.append(
                    (
                        question.priority,
                        -score,
                        page.canonical_url,
                        question.question_id,
                        page,
                    )
                )

    assigned: dict[str, dict[str, object]] = {}
    for priority, negative_score, _url, question_id, page in sorted(matches):
        if remaining.get(question_id, 0) <= 0:
            continue
        remaining[question_id] -= 1
        selection = assigned.setdefault(
            page.page_id,
            {
                "page": page,
                "question_ids": [],
                "priority": priority,
                "score": -negative_score,
            },
        )
        question_ids = selection["question_ids"]
        assert isinstance(question_ids, list)
        question_ids.append(question_id)
        selection["priority"] = min(int(selection["priority"]), priority)
        selection["score"] = max(int(selection["score"]), -negative_score)

    ordered = sorted(
        assigned.values(),
        key=lambda item: (
            int(item["priority"]),
            -int(item["score"]),
            item["page"].canonical_url,  # type: ignore[union-attr]
        ),
    )
    assignments = []
    for item in ordered:
        page = item["page"]
        assert isinstance(page, WikiPageView)
        question_ids = tuple(
            sorted(
                set(item["question_ids"]),  # type: ignore[arg-type]
                key=lambda question_id: (
                    priorities.get(question_id, 2**31 - 1),
                    question_id,
                ),
            )
        )
        assignments.append(
            WikiAssignment(
                page_id=page.page_id,
                canonical_url=page.canonical_url,
                question_ids=question_ids,
                priority=int(item["priority"]),
                score=int(item["score"]),
            )
        )
    return tuple(assignments)


def decide_wiki_selection(inputs: WikiSelectionInputs) -> DecisionBatch:
    assignments = select_wiki_pages(inputs)
    assigned_ids = {item.page_id for item in assignments}
    decisions = [
        Decision(
            model="wiki_selection",
            outcome="ASSIGN",
            allowed=True,
            reasons=item.question_ids,
            subject_id=item.page_id,
            destination="ACQUIRE",
        )
        for item in assignments
    ]
    for page in sorted(inputs.pages, key=lambda item: item.canonical_url):
        if page.page_id in assigned_ids:
            continue
        reason = (
            "TERMINAL_PAGE"
            if page.page_id in inputs.terminal_page_ids
            else "NO_QUESTION_MATCH"
        )
        decisions.append(
            Decision(
                model="wiki_selection",
                outcome="SKIP",
                allowed=False,
                reasons=(reason,),
                subject_id=page.page_id,
                destination="SKIP",
            )
        )
    return DecisionBatch(
        model="wiki_selection",
        decisions=tuple(decisions),
        outcome="ACQUIRE" if assignments else "EMPTY",
        reasons=("WIKI_SELECTION_COMPLETE",),
    )
