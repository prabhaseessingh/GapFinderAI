"""Past-paper segmentation (questions with marks/year) and mapping to approved topics.

Groq proposes; code verifies: every question text must be a quote of its cited chunk, every
mapped topic must be an approved topic of the same workspace, and student mappings always win.
A reply that is still partly wrong after a retry keeps its verified parts; the rest is dropped.
"""

from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.db.models import Document, PastPaperQuestion, PastPaperQuestionTopic, Topic
from app.providers.groq import UNTRUSTED_SOURCE_RULE, AiCallContext, GroqProvider, source_block
from app.schemas.topics import (
    PastPaperMapping,
    PastPaperQuestionOut,
    PastPaperSegmentation,
    QuestionTopicAssignment,
)
from app.services.retrieval import (
    EvidenceItem,
    normalize_text,
    quote_in_source,
    retrieve_role_evidence,
)
from app.services.topics import batch_evidence, recompute_importance
from app.services.workspaces import require_workspace_owner

SEGMENT_PROMPT_VERSION = "segment-past-paper-v1"
MAP_PROMPT_VERSION = "map-past-paper-v2"
SEGMENT_BATCH_CHARS = 12_000
MAP_BATCH_QUESTIONS = 40
MAX_TOPICS_PER_QUESTION = 3


class NoPastPaperQuestions(RuntimeError):
    """There is nothing to match: no past paper of the workspace has any questions."""


def validate_segmentation(
    result: PastPaperSegmentation, batch: Sequence[EvidenceItem], *, salvage: bool = False
) -> None:
    chunks = {item.chunk_id: item.original_quote for item in batch}
    quoted = []
    for question in result.questions:
        # Marks and year are optional: an impossible value (often 0) means "not printed".
        if question.marks is not None and not 0 < question.marks <= 1000:
            question.marks = None
        if question.year is not None and not 1900 <= question.year <= 2200:
            question.year = None
        source = chunks.get(question.chunk_id)
        if source is not None and quote_in_source(question.quote, source):
            quoted.append(question)
    if len(quoted) < len(result.questions) and not (salvage and quoted):
        raise ValueError("INVALID_QUESTION_QUOTE")
    result.questions = quoted


def segment_document(
    session: Session,
    provider: GroqProvider,
    student_id: UUID,
    workspace_id: UUID,
    document_id: UUID,
) -> int:
    document = session.scalar(
        select(Document).where(
            Document.id == document_id,
            Document.workspace_id == workspace_id,
            Document.student_id == student_id,
            Document.material_role == "past_paper",
        )
    )
    if not document:
        return 0
    evidence = retrieve_role_evidence(
        session,
        student_id,
        workspace_id,
        "past_paper",
        states=("mapping", "ready"),
        document_ids=[document_id],
    )
    seen: set[str] = set()
    rows: list[PastPaperQuestion] = []
    for batch in batch_evidence(evidence, SEGMENT_BATCH_CHARS):
        context = AiCallContext(
            "segment_past_paper",
            SEGMENT_PROMPT_VERSION,
            student_id,
            workspace_id,
            [item.chunk_id for item in batch],
        )
        result = provider.structured(
            context,
            output=PastPaperSegmentation,
            system=f"You segment exam papers into individual questions. {UNTRUSTED_SOURCE_RULE}",
            user=(
                "Split the exam paper excerpts below into individual questions. For each question "
                "return the chunk_id of the <source> it appears in, its label as printed (e.g. "
                "'Q3(b)') or null, `quote`: the question text copied EXACTLY from that source "
                "(do not paraphrase, do not merge text across sources), marks only if printed next "
                "to the question, and the exam year only if printed in the paper. Ignore cover "
                "pages, instructions and answer spaces. Return an empty list if there are no "
                "questions.\n\n"
                + source_block(
                    [
                        {
                            "chunk_id": str(i.chunk_id),
                            "page": i.page_start,
                            "text": i.original_quote,
                        }
                        for i in batch
                    ]
                )
            ),
            validate=lambda r, b=batch: validate_segmentation(r, b),  # type: ignore[misc]
            salvage=lambda r, b=batch: validate_segmentation(r, b, salvage=True),  # type: ignore[misc]
        )
        pages = {item.chunk_id: item.page_start for item in batch}
        for question in result.questions:
            key = normalize_text(question.quote).casefold()
            if key in seen:
                continue  # chunk overlap can surface the same question twice
            seen.add(key)
            rows.append(
                PastPaperQuestion(
                    workspace_id=workspace_id,
                    document_id=document.id,
                    document_version=document.version,
                    chunk_id=question.chunk_id,
                    position=len(rows),
                    question_label=question.label,
                    question_text=normalize_text(question.quote),
                    page=pages.get(question.chunk_id),
                    marks=question.marks,
                    year=question.year,
                )
            )
    session.execute(delete(PastPaperQuestion).where(PastPaperQuestion.document_id == document.id))
    session.add_all(rows)
    session.flush()
    return len(rows)


def validate_mapping(
    result: PastPaperMapping,
    question_ids: AbstractSet[str],
    topic_ids: AbstractSet[str],
    *,
    salvage: bool = False,
) -> None:
    """One assignment per question, known topics only, so no link can be stored twice."""
    unknown = False
    merged: dict[str, list[str]] = {}
    for assignment in result.assignments:
        if assignment.question_id not in question_ids:
            unknown = True
            continue
        topics = merged.setdefault(assignment.question_id, [])
        for topic_id in assignment.topic_ids:
            if topic_id not in topic_ids:
                unknown = True
            elif topic_id not in topics:
                topics.append(topic_id)
    if (unknown or merged.keys() != question_ids) and not (salvage and merged):
        raise ValueError("INCOMPLETE_MAPPING")
    result.assignments = [
        QuestionTopicAssignment(question_id=question, topic_ids=topics[:MAX_TOPICS_PER_QUESTION])
        for question, topics in merged.items()
    ]


def unread_past_papers(session: Session, workspace_id: UUID) -> list[UUID]:
    """Processed past papers without questions, e.g. because the AI was unavailable that day."""
    return list(
        session.scalars(
            select(Document.id)
            .where(
                Document.workspace_id == workspace_id,
                Document.material_role == "past_paper",
                Document.state == "ready",
                ~select(PastPaperQuestion.id)
                .where(PastPaperQuestion.document_id == Document.id)
                .exists(),
            )
            .order_by(Document.created_at)
        )
    )


def map_questions_to_topics(
    session: Session, provider: GroqProvider, student_id: UUID, workspace_id: UUID
) -> int:
    require_workspace_owner(session, student_id, workspace_id)
    topics = list(
        session.scalars(
            select(Topic).where(Topic.workspace_id == workspace_id, Topic.status == "approved")
        )
    )
    questions = list(
        session.scalars(
            select(PastPaperQuestion)
            .where(PastPaperQuestion.workspace_id == workspace_id)
            .order_by(PastPaperQuestion.document_id, PastPaperQuestion.position)
        )
    )
    if not questions:
        raise NoPastPaperQuestions
    question_ids = {q.id for q in questions}
    # Student mappings win: those questions are not re-mapped by the model.
    student_mapped = (
        set(
            session.scalars(
                select(PastPaperQuestionTopic.question_id).where(
                    PastPaperQuestionTopic.question_id.in_(question_ids),
                    PastPaperQuestionTopic.method == "student",
                )
            )
        )
        if question_ids
        else set()
    )
    session.execute(
        delete(PastPaperQuestionTopic).where(
            PastPaperQuestionTopic.question_id.in_(question_ids),
            PastPaperQuestionTopic.method == "model",
        )
    )
    pending = [q for q in questions if q.id not in student_mapped]
    linked = 0
    if topics and pending:
        # Short ids: the model copies "T7" reliably, long UUIDs less so, and they cost tokens.
        topic_ids = {f"T{n}": t.id for n, t in enumerate(topics, start=1)}
        topic_list = "\n".join(
            f"- id={key} title={t.title!r}" for key, t in zip(topic_ids, topics, strict=True)
        )
        for start in range(0, len(pending), MAP_BATCH_QUESTIONS):
            batch = pending[start : start + MAP_BATCH_QUESTIONS]
            batch_ids = {f"Q{n}": q.id for n, q in enumerate(batch, start=1)}
            result = provider.structured(
                AiCallContext(
                    "map_past_paper",
                    MAP_PROMPT_VERSION,
                    student_id,
                    workspace_id,
                    [q.chunk_id for q in batch],
                ),
                output=PastPaperMapping,
                system=f"You classify exam questions into a student's approved syllabus topics. {UNTRUSTED_SOURCE_RULE}",
                user=(
                    "Approved topics:\n" + topic_list + "\n\nAssign each question below to the 1–3 "
                    "topics it actually assesses, using only the ids listed above. Use an empty "
                    "list when no topic fits. Return one assignment per question_id.\n\n"
                    + source_block(
                        [
                            {"question_id": key, "text": q.question_text}
                            for key, q in zip(batch_ids, batch, strict=True)
                        ]
                    )
                ),
                validate=lambda r, ids=batch_ids: validate_mapping(  # type: ignore[misc]
                    r, ids.keys(), topic_ids.keys()
                ),
                salvage=lambda r, ids=batch_ids: validate_mapping(  # type: ignore[misc]
                    r, ids.keys(), topic_ids.keys(), salvage=True
                ),
            )
            for assignment in result.assignments:
                for topic_id in assignment.topic_ids:
                    session.add(
                        PastPaperQuestionTopic(
                            question_id=batch_ids[assignment.question_id],
                            topic_id=topic_ids[topic_id],
                            method="model",
                        )
                    )
                    linked += 1
    session.flush()
    recompute_importance(session, workspace_id)
    return linked


def list_questions(
    session: Session, student_id: UUID, workspace_id: UUID
) -> list[PastPaperQuestionOut]:
    require_workspace_owner(session, student_id, workspace_id)
    rows = session.execute(
        select(PastPaperQuestion, Document.filename)
        .join(Document, Document.id == PastPaperQuestion.document_id)
        .where(PastPaperQuestion.workspace_id == workspace_id, Document.student_id == student_id)
        .order_by(Document.created_at, PastPaperQuestion.position)
    ).all()
    links: dict[UUID, list[UUID]] = {}
    for question_id, topic_id in session.execute(
        select(PastPaperQuestionTopic.question_id, PastPaperQuestionTopic.topic_id).where(
            PastPaperQuestionTopic.question_id.in_([q.id for q, _ in rows])
        )
    ).all():
        links.setdefault(question_id, []).append(topic_id)
    return [
        PastPaperQuestionOut(
            id=q.id,
            document_id=q.document_id,
            document_name=name,
            label=q.question_label,
            question_text=q.question_text,
            page=q.page,
            marks=q.marks,
            year=q.year,
            topic_ids=links.get(q.id, []),
        )
        for q, name in rows
    ]
