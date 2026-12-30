"""Durable, service-controlled wiki discovery, inventory, and work selection."""

# Stable boundary diagnostics are intentionally explicit.
# ruff: noqa: TRY003

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import zlib
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.kernel.decisions.source_strategy import (
    SourceStrategyInputs,
    decide_source_strategy,
)
from app.kernel.decisions.wiki_selection import (
    WikiPageView,
    WikiQuestionView,
    WikiSelectionInputs,
    match_score,
    select_wiki_pages,
)
from app.kernel.ml.bands import DecisionBand
from app.kernel.ml.types import RerankCandidate
from app.v2.acquisition import AcquisitionPolicy, canonicalize_url
from app.v2.models import WikiInventoryPage, WikiPageQueue, WikiProfile

_TERMINAL_QUEUE_STATUSES = frozenset(
    {"ACQUIRED", "NO_RELEVANT_PASSAGE", "ACQUISITION_FAILED"}
)
_MAX_SITEMAP_INDEXES = 8
_MAX_SITEMAP_XML_BYTES = 50_000_000
_MAX_INVENTORY_PAGES = 5_000
_TERM_PATTERN = re.compile(r"[a-z0-9]{3,}")


@dataclass(frozen=True, slots=True)
class SitemapEntry:
    canonical_url: str
    last_modified: str | None


@dataclass(frozen=True, slots=True)
class SitemapDocument:
    page_entries: tuple[SitemapEntry, ...]
    sitemap_urls: tuple[str, ...]

    @property
    def page_urls(self) -> tuple[str, ...]:
        return tuple(entry.canonical_url for entry in self.page_entries)


@dataclass(frozen=True, slots=True)
class QualifiedWikiProfile:
    id: str
    world_id: str
    continuity: str
    era_or_timepoint: str
    branch_id: str
    conditions_key: str
    canonical_url: str
    sitemap_url: str
    source_class: str
    publisher: str | None
    lineage_id: str | None
    qualified_at: datetime
    inventory_fetched_at: datetime | None


@dataclass(frozen=True, slots=True)
class WikiInventoryRefresh:
    profile: QualifiedWikiProfile
    cache_hit: bool
    page_count: int


@dataclass(frozen=True, slots=True)
class WikiQueueSelection:
    queue_id: str
    inventory_page_id: str
    canonical_url: str
    title: str
    question_ids: tuple[str, ...]
    priority: int
    score: int


def _local_name(value: str) -> str:
    return value.rsplit("}", 1)[-1]


def _child_text(element: ElementTree.Element, name: str) -> str | None:
    for child in element:
        if _local_name(child.tag) == name and child.text:
            value = child.text.strip()
            if value:
                return value
    return None


def parse_sitemap_xml(body: bytes, sitemap_url: str) -> SitemapDocument:
    """Parse a bounded sitemap without resolving entities or accepting other hosts."""

    upper = body.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        return SitemapDocument((), ())
    try:
        canonical_sitemap = canonicalize_url(sitemap_url)
        root = ElementTree.fromstring(body)
    except (DefusedXmlException, ElementTree.ParseError, TypeError, ValueError):
        return SitemapDocument((), ())
    sitemap_host = urlsplit(canonical_sitemap).hostname
    if sitemap_host is None:
        return SitemapDocument((), ())
    root_kind = _local_name(root.tag)
    if root_kind not in {"urlset", "sitemapindex"}:
        return SitemapDocument((), ())
    entries: dict[str, SitemapEntry] = {}
    sitemap_urls: set[str] = set()
    for item in root:
        if _local_name(item.tag) != ("url" if root_kind == "urlset" else "sitemap"):
            continue
        raw_location = _child_text(item, "loc")
        if raw_location is None:
            continue
        try:
            canonical = canonicalize_url(raw_location)
        except (TypeError, ValueError):
            continue
        if urlsplit(canonical).hostname != sitemap_host:
            continue
        if root_kind == "urlset":
            entries.setdefault(
                canonical,
                SitemapEntry(canonical, _child_text(item, "lastmod")),
            )
        else:
            sitemap_urls.add(canonical)
    return SitemapDocument(
        tuple(entries[url] for url in sorted(entries)), tuple(sorted(sitemap_urls))
    )


def _scope_key(scope: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(scope.get("continuity", "unspecified")),
        str(scope.get("era_or_timepoint", "unspecified")),
        str(scope.get("branch_id", "main")),
        json.dumps(sorted(scope.get("conditions", ())), separators=(",", ":")),
    )


def _stable_id(prefix: str, *parts: object) -> str:
    encoded = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return f"{prefix}-{hashlib.sha256(encoded.encode()).hexdigest()[:24]}"


def _profile_record(profile: WikiProfile) -> QualifiedWikiProfile:
    return QualifiedWikiProfile(
        id=profile.id,
        world_id=profile.world_id,
        continuity=profile.continuity,
        era_or_timepoint=profile.era_or_timepoint,
        branch_id=profile.branch_id,
        conditions_key=profile.conditions_key,
        canonical_url=profile.canonical_url,
        sitemap_url=profile.sitemap_url,
        source_class=profile.source_class,
        publisher=profile.publisher,
        lineage_id=profile.lineage_id,
        qualified_at=profile.qualified_at,
        inventory_fetched_at=profile.inventory_fetched_at,
    )


def _bounded_inventory_entries(
    entries: list[SitemapEntry],
) -> tuple[SitemapEntry, ...]:
    unique: list[SitemapEntry] = []
    seen: set[str] = set()
    for entry in entries:
        if entry.canonical_url in seen:
            continue
        seen.add(entry.canonical_url)
        unique.append(entry)
    if len(unique) <= _MAX_INVENTORY_PAGES:
        return tuple(unique)
    ranked = sorted(
        unique,
        key=lambda item: hashlib.sha256(item.canonical_url.encode()).hexdigest(),
    )
    return tuple(ranked[:_MAX_INVENTORY_PAGES])


def _inventory_metadata(canonical_url: str) -> tuple[str, list[str], list[str]]:
    path = unquote(urlsplit(canonical_url).path).rstrip("/")
    leaf = path.rsplit("/", 1)[-1] or "Wiki page"
    title = re.sub(r"[_-]+", " ", leaf).strip() or "Wiki page"
    title = re.sub(r"\s+", " ", title)
    aliases = [title]
    terms = sorted(set(_TERM_PATTERN.findall(title.casefold())))
    return title, aliases, terms


class WikiResearchFoundation:
    """Owns URL validation, cached sitemap ingestion, and deterministic page queues."""

    def __init__(
        self, engine, acquisition, *, clock=None, decision_models=None
    ) -> None:
        self.engine = engine
        self.acquisition = acquisition
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.decision_models = decision_models

    def profile_for_scope(
        self, world_id: str, scope: dict[str, Any]
    ) -> QualifiedWikiProfile | None:
        continuity, era_or_timepoint, branch_id, conditions_key = _scope_key(scope)
        with Session(self.engine) as session:
            profile = session.scalar(
                select(WikiProfile).where(
                    WikiProfile.world_id == world_id,
                    WikiProfile.continuity == continuity,
                    WikiProfile.era_or_timepoint == era_or_timepoint,
                    WikiProfile.branch_id == branch_id,
                    WikiProfile.conditions_key == conditions_key,
                )
            )
            return _profile_record(profile) if profile is not None else None

    @staticmethod
    def _is_fresh(profile: WikiProfile, now: datetime, freshness_seconds: int) -> bool:
        if profile.inventory_fetched_at is None:
            return False
        fetched_at = profile.inventory_fetched_at
        if fetched_at.tzinfo is None:
            now = now.replace(tzinfo=None)
        return fetched_at + timedelta(seconds=freshness_seconds) > now

    async def qualify_candidate(
        self,
        *,
        world_id: str,
        scope: dict[str, Any],
        candidate,
        policy: AcquisitionPolicy,
    ) -> QualifiedWikiProfile | None:
        """Persist a profile only after its same-host sitemap yields usable pages."""

        if self.acquisition is None:
            raise RuntimeError("wiki qualification requires an acquisition service")
        try:
            discovered_url = canonicalize_url(str(candidate.canonical_url))
            parsed = urlsplit(discovered_url)
            root = urlunsplit((parsed.scheme, parsed.netloc, "/", "", ""))
            canonical_root = await self.acquisition.validate_url(root, policy)
            sitemap_url = canonicalize_url(f"{canonical_root.rstrip('/')}/sitemap.xml")
            await self.acquisition.validate_url(sitemap_url, policy)
        except (TypeError, ValueError):
            return None
        continuity, era_or_timepoint, branch_id, conditions_key = _scope_key(scope)
        created = False
        with Session(self.engine) as session, session.begin():
            profile = session.scalar(
                select(WikiProfile).where(
                    WikiProfile.world_id == world_id,
                    WikiProfile.continuity == continuity,
                    WikiProfile.era_or_timepoint == era_or_timepoint,
                    WikiProfile.branch_id == branch_id,
                    WikiProfile.conditions_key == conditions_key,
                )
            )
            if profile is None:
                profile = WikiProfile(
                    id=_stable_id(
                        "wiki-profile",
                        world_id,
                        continuity,
                        era_or_timepoint,
                        branch_id,
                        conditions_key,
                    ),
                    world_id=world_id,
                    continuity=continuity,
                    era_or_timepoint=era_or_timepoint,
                    branch_id=branch_id,
                    conditions_key=conditions_key,
                    canonical_url=canonical_root,
                    sitemap_url=sitemap_url,
                    source_class=str(
                        getattr(candidate, "source_class", "SECONDARY") or "SECONDARY"
                    ).upper(),
                    publisher=getattr(candidate, "publisher", None),
                    lineage_id=getattr(candidate, "lineage_id", None),
                    qualified_at=self.clock(),
                    inventory_fetched_at=None,
                )
                session.add(profile)
                created = True
            profile_id = profile.id
        try:
            refreshed = await self.refresh_inventory(profile_id, policy)
        except (ConnectionError, OSError, TimeoutError, ValueError):
            refreshed = None
        if refreshed is not None and refreshed.page_count:
            return refreshed.profile
        if created:
            with Session(self.engine) as session, session.begin():
                profile = session.get(WikiProfile, profile_id)
                if profile is not None:
                    session.delete(profile)
        return None

    async def _fetch_sitemap(
        self, sitemap_url: str, policy: AcquisitionPolicy
    ) -> SitemapDocument:
        if self.acquisition is None:
            raise RuntimeError("wiki inventory requires an acquisition service")
        sitemap_policy = replace(
            policy,
            allowed_content_types=(
                *policy.allowed_content_types,
                "application/gzip",
                "application/x-gzip",
            ),
        )
        final_url, response = await self.acquisition.fetch_http(
            sitemap_url, sitemap_policy
        )
        body = response.body
        # The transport may already have decoded HTTP Content-Encoding: gzip.
        if body.startswith(b"\x1f\x8b"):
            try:
                with (
                    io.BytesIO(body) as source,
                    gzip.GzipFile(fileobj=source) as stream,
                ):
                    body = stream.read(_MAX_SITEMAP_XML_BYTES + 1)
            except (OSError, EOFError, zlib.error):
                return SitemapDocument((), ())
        if len(body) > _MAX_SITEMAP_XML_BYTES:
            return SitemapDocument((), ())
        return parse_sitemap_xml(body, final_url)

    async def refresh_inventory(
        self, profile_id: str, policy: AcquisitionPolicy
    ) -> WikiInventoryRefresh:
        """Reuse a fresh cache or safely replace the profile's same-host inventory."""

        now = self.clock()
        with Session(self.engine) as session:
            profile = session.get(WikiProfile, profile_id)
            if profile is None:
                raise LookupError(profile_id)
            fresh = self._is_fresh(profile, now, policy.freshness_seconds)
            page_count = session.scalar(
                select(func.count())
                .select_from(WikiInventoryPage)
                .where(
                    WikiInventoryPage.profile_id == profile_id,
                    WikiInventoryPage.active.is_(True),
                )
            )
            if fresh and page_count:
                return WikiInventoryRefresh(
                    _profile_record(profile), True, int(page_count)
                )
            sitemap_url = profile.sitemap_url
        document = await self._fetch_sitemap(sitemap_url, policy)
        entries = list(document.page_entries)
        for index_url in document.sitemap_urls[:_MAX_SITEMAP_INDEXES]:
            child = await self._fetch_sitemap(index_url, policy)
            entries.extend(child.page_entries)
        same_host = urlsplit(sitemap_url).hostname
        validated: dict[str, SitemapEntry] = {}
        if self.acquisition is None:
            raise RuntimeError("wiki inventory requires an acquisition service")
        same_host_entries = [
            entry
            for entry in entries
            if urlsplit(entry.canonical_url).hostname == same_host
        ]
        for entry in _bounded_inventory_entries(same_host_entries):
            try:
                canonical = await self.acquisition.validate_url(
                    entry.canonical_url, policy
                )
            except (TypeError, ValueError):
                continue
            if urlsplit(canonical).hostname == same_host:
                validated.setdefault(
                    canonical, SitemapEntry(canonical, entry.last_modified)
                )
        with Session(self.engine) as session, session.begin():
            profile = session.get(WikiProfile, profile_id)
            if profile is None:
                raise LookupError(profile_id)
            session.execute(
                update(WikiInventoryPage)
                .where(WikiInventoryPage.profile_id == profile_id)
                .values(active=False)
            )
            for entry in validated.values():
                page = session.scalar(
                    select(WikiInventoryPage).where(
                        WikiInventoryPage.profile_id == profile_id,
                        WikiInventoryPage.canonical_url == entry.canonical_url,
                    )
                )
                if page is None:
                    title, aliases, section_terms = _inventory_metadata(
                        entry.canonical_url
                    )
                    page = WikiInventoryPage(
                        id=_stable_id("wiki-page", profile_id, entry.canonical_url),
                        profile_id=profile_id,
                        canonical_url=entry.canonical_url,
                        title=title,
                        aliases_json=aliases,
                        section_terms_json=section_terms,
                        active=True,
                        last_modified=entry.last_modified,
                        indexed_at=now,
                    )
                    session.add(page)
                else:
                    page.active = True
                    page.last_modified = entry.last_modified
                    page.indexed_at = now
            profile.inventory_fetched_at = now
            return WikiInventoryRefresh(
                _profile_record(profile), False, len(validated)
            )

    async def rerank_scores_for_questions(
        self,
        *,
        profile_id: str,
        questions: tuple[dict[str, Any], ...],
    ) -> dict[tuple[str, str], float]:
        """Rerank recalled wiki pages against each research question."""

        if self.decision_models is None:
            return {}
        with Session(self.engine) as session:
            pages = session.scalars(
                select(WikiInventoryPage)
                .where(
                    WikiInventoryPage.profile_id == profile_id,
                    WikiInventoryPage.active.is_(True),
                )
                .order_by(WikiInventoryPage.canonical_url)
            ).all()
        scores: dict[tuple[str, str], float] = {}
        for question in questions:
            view = WikiQuestionView(
                question_id=str(question["id"]),
                question=str(question.get("question", "")),
                queries=tuple(question.get("queries", ())),
                priority=int(question["priority"]),
                source_budget=int(question["source_budget"]),
            )
            candidates = tuple(
                RerankCandidate(
                    page.id,
                    " ".join(
                        (
                            page.title,
                            *page.aliases_json,
                            *page.section_terms_json,
                            page.canonical_url,
                        )
                    ),
                )
                for page in pages
            )
            if not candidates:
                continue
            query = " ".join((view.question, *view.queries))
            recalled = candidates
            embedder = getattr(self.decision_models, "embedder", None)
            if embedder is not None:
                recalled_ids = set(await embedder.recall(query, candidates))
                shortened = tuple(
                    candidate
                    for candidate in candidates
                    if candidate.candidate_id in recalled_ids
                )
                if shortened:
                    recalled = shortened
            else:
                recalled = tuple(
                    candidate
                    for page, candidate in zip(pages, candidates, strict=True)
                    if match_score(
                        WikiPageView(
                            page_id=page.id,
                            canonical_url=page.canonical_url,
                            title=page.title,
                            aliases=tuple(page.aliases_json),
                            section_terms=tuple(page.section_terms_json),
                        ),
                        view,
                    )
                )
            if not recalled:
                continue
            ranked = await self.decision_models.reranker.rerank(query, recalled)
            for item in ranked:
                if item.band is not DecisionBand.REJECT:
                    scores[(item.candidate_id, view.question_id)] = item.score
        return scores

    def select_and_enqueue(
        self,
        *,
        profile_id: str,
        workspace_id: str,
        questions: tuple[dict[str, Any], ...],
        rerank_scores: dict[tuple[str, str], float] | None = None,
    ) -> tuple[WikiQueueSelection, ...]:
        """Match title, alias, and section terms with stable URL queue ordering."""

        question_priorities = {
            str(question["id"]): int(question["priority"]) for question in questions
        }
        with Session(self.engine) as session:
            pages = session.scalars(
                select(WikiInventoryPage)
                .where(
                    WikiInventoryPage.profile_id == profile_id,
                    WikiInventoryPage.active.is_(True),
                )
                .order_by(WikiInventoryPage.canonical_url)
            ).all()
            existing = {
                item.inventory_page_id: item
                for item in session.scalars(
                    select(WikiPageQueue).where(
                        WikiPageQueue.workspace_id == workspace_id
                    )
                ).all()
            }
            pages_by_id = {page.id: page for page in pages}
            terminal_page_ids = frozenset(
                page_id
                for page_id, item in existing.items()
                if item.status in _TERMINAL_QUEUE_STATUSES
            )
        selection_inputs = WikiSelectionInputs(
            pages=tuple(
                WikiPageView(
                    page_id=page.id,
                    canonical_url=page.canonical_url,
                    title=page.title,
                    aliases=tuple(page.aliases_json),
                    section_terms=tuple(page.section_terms_json),
                )
                for page in pages
            ),
            questions=tuple(
                WikiQuestionView(
                    question_id=str(question["id"]),
                    question=str(question.get("question", "")),
                    queries=tuple(question.get("queries", ())),
                    priority=int(question["priority"]),
                    source_budget=int(question["source_budget"]),
                )
                for question in questions
            ),
            terminal_page_ids=terminal_page_ids,
        )
        assignments = tuple(
            WikiQueueSelection(
                queue_id="",
                inventory_page_id=assignment.page_id,
                canonical_url=assignment.canonical_url,
                title=pages_by_id[assignment.page_id].title,
                question_ids=assignment.question_ids,
                priority=assignment.priority,
                score=assignment.score,
            )
            for assignment in select_wiki_pages(selection_inputs, rerank_scores)
        )
        output: list[WikiQueueSelection] = []
        with Session(self.engine) as session, session.begin():
            for assignment in assignments:
                page = pages_by_id[assignment.inventory_page_id]
                question_ids = assignment.question_ids
                queue = session.scalar(
                    select(WikiPageQueue).where(
                        WikiPageQueue.workspace_id == workspace_id,
                        WikiPageQueue.inventory_page_id == page.id,
                    )
                )
                if queue is None:
                    queue = WikiPageQueue(
                        id=_stable_id("wiki-queue", workspace_id, page.id),
                        workspace_id=workspace_id,
                        inventory_page_id=page.id,
                        question_ids_json=list(question_ids),
                        priority=assignment.priority,
                        score=assignment.score,
                        status="PENDING",
                        selected_at=self.clock(),
                    )
                    session.add(queue)
                elif queue.status not in _TERMINAL_QUEUE_STATUSES:
                    queue.question_ids_json = sorted(
                        {*queue.question_ids_json, *question_ids},
                        key=lambda question_id: (
                            question_priorities.get(question_id, 2**31 - 1),
                            question_id,
                        ),
                    )
                    queue.priority = min(queue.priority, assignment.priority)
                    queue.score = max(queue.score, assignment.score)
                output.append(
                    WikiQueueSelection(
                        queue_id=queue.id,
                        inventory_page_id=page.id,
                        canonical_url=page.canonical_url,
                        title=page.title,
                        question_ids=tuple(queue.question_ids_json),
                        priority=queue.priority,
                        score=queue.score,
                    )
                )
        return tuple(output)

    def pending_queue_count(self, workspace_id: str) -> int:
        with Session(self.engine) as session:
            pending = session.scalar(
                select(func.count())
                .select_from(WikiPageQueue)
                .where(
                    WikiPageQueue.workspace_id == workspace_id,
                    WikiPageQueue.status.not_in(_TERMINAL_QUEUE_STATUSES),
                )
            )
        return int(pending or 0)

    def should_defer_external_work(
        self,
        workspace_id: str,
        *,
        wiki_qualified: bool,
        wiki_discovery_attempted: bool,
        external_recovery_allowed: bool = False,
    ) -> bool:
        decision = decide_source_strategy(
            SourceStrategyInputs(
                wiki_qualified=wiki_qualified,
                pending_wiki_pages=self.pending_queue_count(workspace_id),
                wiki_discovery_attempted=wiki_discovery_attempted,
                external_recovery_allowed=external_recovery_allowed,
            )
        )
        return decision.outcome == "USE_WIKI_INVENTORY"

    def approved_inventory(
        self, profile_id: str | None, *, limit: int = 50
    ) -> list[dict[str, object]]:
        if profile_id is None:
            return []
        with Session(self.engine) as session:
            pages = session.scalars(
                select(WikiInventoryPage)
                .where(
                    WikiInventoryPage.profile_id == profile_id,
                    WikiInventoryPage.active.is_(True),
                )
                .order_by(WikiInventoryPage.title, WikiInventoryPage.canonical_url)
                .limit(limit)
            ).all()
            return [
                {
                    "page_id": page.id,
                    "title": page.title,
                    "aliases": list(page.aliases_json),
                    "section_terms": list(page.section_terms_json),
                }
                for page in pages
            ]

    def mark_queue_terminal(self, statuses: dict[str, str]) -> None:
        invalid = set(statuses.values()) - _TERMINAL_QUEUE_STATUSES
        if invalid:
            raise ValueError("wiki queue status must be terminal")
        with Session(self.engine) as session, session.begin():
            for queue_id, status in statuses.items():
                queue = session.get(WikiPageQueue, queue_id)
                if queue is not None:
                    queue.status = status
