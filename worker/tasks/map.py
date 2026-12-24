"""Topic proposal, past-paper segmentation and mapping jobs. All failures are visible in job_runs."""

import logging
from contextlib import AbstractContextManager
from typing import Any
from uuid import UUID

from app.core.config import get_settings
from app.db.models import Document, Topic, Workspace
from app.db.session import SessionLocal
from app.providers.groq import (
    GroqDailyLimit,
    GroqNotConfigured,
    GroqOutputRejected,
    GroqProvider,
)
from app.services.jobs import (
    MAP_PAST_PAPERS,
    PROPOSE_TOPIC_MAP,
    SEGMENT_PAST_PAPER,
    upsert_job,
)
from app.services.past_papers import (
    NoPastPaperQuestions,
    map_questions_to_topics,
    segment_document,
    unread_past_papers,
)
from app.services.topic_proposal import InsufficientSyllabusEvidence
from app.services.topic_proposal import propose_topic_map as propose
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session
from tasks.common import advisory_lock, bind_correlation, job_done, job_running

from worker.app import celery_app

logger = logging.getLogger("gapfinder.map")
LOCK_RETRIES = 8
INLINE_LOCK_WAIT_SECONDS = 600.0


def _finish_mapping(
    session: Session, workspace_id: UUID, role: str, document_id: UUID | None = None
) -> None:
    """Documents leave the `mapping` state whether or not the AI step succeeded."""
    query = update(Document).where(
        Document.workspace_id == workspace_id,
        Document.material_role == role,
        Document.state == "mapping",
    )
    if document_id is not None:
        query = query.where(Document.id == document_id)
    session.execute(query.values(state="ready", updated_at=func.now()))
    session.commit()


def _error_code(error: Exception) -> str:
    if isinstance(error, GroqOutputRejected):
        return f"AI_OUTPUT_REJECTED:{error.code}"[:80]
    if isinstance(error, InsufficientSyllabusEvidence):
        return "INSUFFICIENT_WORKSPACE_EVIDENCE"
    if isinstance(error, NoPastPaperQuestions):
        return "NO_PAST_PAPER_QUESTIONS"
    if isinstance(error, GroqNotConfigured):
        return "GROQ_NOT_CONFIGURED"
    if isinstance(error, GroqDailyLimit):
        return GroqDailyLimit.code
    name = type(error).__name__
    if name in {
        "RateLimitError",
        "APIConnectionError",
        "APITimeoutError",
        "InternalServerError",
    }:
        return "PROVIDER_UNAVAILABLE"
    return "MAPPING_ERROR"


@celery_app.task(name=PROPOSE_TOPIC_MAP, bind=True, acks_late=True)
def propose_topic_map(
    self: Any, workspace_id: str, document_id: str = "", job_key: str | None = None
) -> str:
    bind_correlation(self)
    key = job_key or workspace_id
    with SessionLocal() as session:
        workspace = session.get(Workspace, UUID(workspace_id))
        if not workspace:
            return "missing"
        with advisory_lock(session, f"topics:{workspace_id}") as acquired:
            if not acquired:
                job_done(session, PROPOSE_TOPIC_MAP, key, "failed", "ALREADY_RUNNING")
                return "busy"
            job_running(session, PROPOSE_TOPIC_MAP, key)
            try:
                created = propose(
                    session,
                    GroqProvider(get_settings()),
                    workspace.student_id,
                    workspace.id,
                )
                job_done(
                    session,
                    PROPOSE_TOPIC_MAP,
                    key,
                    "succeeded",
                    result={"created": created},
                )
                return "succeeded"
            except Exception as error:  # noqa: BLE001
                session.rollback()
                logger.warning(
                    "Topic proposal failed for %s: %s",
                    workspace_id,
                    type(error).__name__,
                )
                job_done(session, PROPOSE_TOPIC_MAP, key, "failed", _error_code(error))
                return "failed"
            finally:
                _finish_mapping(
                    session,
                    workspace.id,
                    "syllabus",
                    UUID(document_id) if document_id else None,
                )


def _paper_lock(
    task: Any, session: Session, workspace_id: UUID
) -> AbstractContextManager[bool]:
    """One past-paper job per workspace at a time.

    Inline jobs (TASK_RUNNER=inline) run eagerly, where a Celery retry ignores its countdown and
    uses up every try at once, so they wait here instead.
    """
    session.commit()  # do not hold a pooled connection while waiting
    wait = INLINE_LOCK_WAIT_SECONDS if task.request.is_eager else 0
    return advisory_lock(session, f"pastpaper:{workspace_id}", wait)


def _retry_if_possible(task: Any) -> None:
    if not task.request.is_eager and task.request.retries < LOCK_RETRIES:
        raise task.retry(countdown=15, max_retries=LOCK_RETRIES)


def _record_job(
    session: Session,
    workspace: Workspace,
    task_name: str,
    key: str,
    state: str,
    error_code: str | None = None,
) -> None:
    """Outcome of a step done inside another job, so the student sees which step it was."""
    upsert_job(
        session,
        task_name=task_name,
        idempotency_key=key,
        student_id=workspace.student_id,
        workspace_id=workspace.id,
    )
    job_done(session, task_name, key, state, error_code)


@celery_app.task(name=SEGMENT_PAST_PAPER, bind=True, acks_late=True)
def segment_past_paper(self: Any, document_id: str, job_key: str | None = None) -> str:
    bind_correlation(self)
    key = job_key or document_id
    with SessionLocal() as session:
        document = session.get(Document, UUID(document_id))
        if not document:
            return "missing"
        paper_id, workspace_id, student_id = (
            document.id,
            document.workspace_id,
            document.student_id,
        )
        with _paper_lock(self, session, workspace_id) as acquired:
            if not acquired:
                _retry_if_possible(self)
                job_done(session, SEGMENT_PAST_PAPER, key, "failed", "ALREADY_RUNNING")
                _finish_mapping(session, workspace_id, "past_paper", paper_id)
                return "busy"
            job_running(session, SEGMENT_PAST_PAPER, key)
            try:
                provider = GroqProvider(get_settings())
                questions = segment_document(
                    session, provider, student_id, workspace_id, paper_id
                )
                session.commit()  # keep the questions even if matching them fails
            except Exception as error:  # noqa: BLE001
                session.rollback()
                logger.warning(
                    "Segmentation failed for %s: %s", document_id, type(error).__name__
                )
                job_done(session, SEGMENT_PAST_PAPER, key, "failed", _error_code(error))
                return "failed"
            finally:
                _finish_mapping(session, workspace_id, "past_paper", paper_id)
            mapped = 0
            has_approved = session.scalar(
                select(func.count()).where(
                    Topic.workspace_id == workspace_id, Topic.status == "approved"
                )
            )
            if questions and has_approved:
                try:
                    mapped = map_questions_to_topics(
                        session, provider, student_id, workspace_id
                    )
                    session.commit()
                except Exception as error:  # noqa: BLE001
                    session.rollback()
                    logger.warning(
                        "Matching failed for %s: %s", document_id, type(error).__name__
                    )
                    workspace = session.get(Workspace, workspace_id)
                    if workspace:
                        _record_job(
                            session,
                            workspace,
                            MAP_PAST_PAPERS,
                            f"{key}:map",
                            "failed",
                            _error_code(error),
                        )
            job_done(
                session,
                SEGMENT_PAST_PAPER,
                key,
                "succeeded",
                result={"questions": questions, "mapped_links": mapped},
            )
            return "succeeded"


def _read_unread_papers(
    session: Session, provider: GroqProvider, workspace: Workspace
) -> Exception | None:
    """Split papers whose first reading failed. Returns the last error; others still count."""
    failure: Exception | None = None
    for paper_id in unread_past_papers(session, workspace.id):
        code = None
        try:
            segment_document(
                session, provider, workspace.student_id, workspace.id, paper_id
            )
            session.commit()
        except Exception as error:  # noqa: BLE001
            session.rollback()
            logger.warning(
                "Segmentation failed for %s: %s", paper_id, type(error).__name__
            )
            failure, code = error, _error_code(error)
        _record_job(
            session,
            workspace,
            SEGMENT_PAST_PAPER,
            f"{paper_id}:reread",
            "failed" if code else "succeeded",
            code,
        )
    return failure


@celery_app.task(name=MAP_PAST_PAPERS, bind=True, acks_late=True)
def map_past_papers(self: Any, workspace_id: str, job_key: str | None = None) -> str:
    bind_correlation(self)
    key = job_key or workspace_id
    with SessionLocal() as session:
        workspace = session.get(Workspace, UUID(workspace_id))
        if not workspace:
            return "missing"
        with _paper_lock(self, session, UUID(workspace_id)) as acquired:
            if not acquired:
                _retry_if_possible(self)
                job_done(session, MAP_PAST_PAPERS, key, "failed", "ALREADY_RUNNING")
                return "busy"
            job_running(session, MAP_PAST_PAPERS, key)
            try:
                provider = GroqProvider(get_settings())
                unread = _read_unread_papers(session, provider, workspace)
                try:
                    links = map_questions_to_topics(
                        session, provider, workspace.student_id, workspace.id
                    )
                except NoPastPaperQuestions:
                    if unread:
                        raise unread from None  # the real reason there are no questions
                    raise
                session.commit()
                job_done(
                    session, MAP_PAST_PAPERS, key, "succeeded", result={"links": links}
                )
                return "succeeded"
            except Exception as error:  # noqa: BLE001
                session.rollback()
                logger.warning(
                    "Matching failed for %s: %s", workspace_id, type(error).__name__
                )
                job_done(session, MAP_PAST_PAPERS, key, "failed", _error_code(error))
                return "failed"
