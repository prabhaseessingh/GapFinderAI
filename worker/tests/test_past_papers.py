"""Matching past papers to topics, through the real jobs. Only the AI's reply is faked."""

import json
import re
import threading
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from app.db.models import (
    Chunk,
    Document,
    JobRun,
    PastPaperQuestion,
    PastPaperQuestionTopic,
    Topic,
    Workspace,
)
from app.db.session import SessionLocal
from app.providers.groq import GroqProvider
from sqlalchemy import select, text
from tasks import map as jobs
from tasks.common import advisory_lock

pytestmark = pytest.mark.usefixtures("migrated")
QUESTIONS = ["Q1 Explain osmosis in plant cells.", "Q2 State Ohm's law."]
Reply = Callable[[str], dict[str, Any]]


@pytest.fixture()
def workspace() -> uuid.UUID:
    with SessionLocal() as session:
        student = uuid.uuid4()
        session.execute(text("INSERT INTO auth.users (id) VALUES (:i)"), {"i": student})
        session.execute(
            text("INSERT INTO profiles (id) VALUES (:i) ON CONFLICT DO NOTHING"),
            {"i": student},
        )
        ws = Workspace(student_id=student, title="W", selected_locale="en")
        session.add(ws)
        session.flush()
        for title in ("Osmosis", "Ohm's law"):
            session.add(Topic(workspace_id=ws.id, title=title, status="approved"))
        session.commit()
        return ws.id


def _paper(workspace_id: uuid.UUID, state: str = "ready") -> uuid.UUID:
    with SessionLocal() as session:
        ws = session.get(Workspace, workspace_id)
        assert ws
        body = "\n".join(QUESTIONS)
        paper = Document(
            workspace_id=ws.id,
            student_id=ws.student_id,
            material_role="past_paper",
            filename="p.txt",
            storage_key=f"k/{uuid.uuid4()}",
            mime_type="text/plain",
            byte_size=len(body),
            checksum_sha256=uuid.uuid4().hex * 2,
            state=state,
        )
        session.add(paper)
        session.flush()
        session.add(
            Chunk(
                document_id=paper.id,
                workspace_id=ws.id,
                chunk_index=0,
                text_content=body,
                source_language="en",
                heading_path=[],
                page_start=1,
                page_end=1,
                char_start=0,
                char_end=len(body),
                content_hash=uuid.uuid4().hex * 2,
            )
        )
        session.commit()
        return paper.id


def _split(user: str, *extra: dict[str, Any]) -> dict[str, Any]:
    chunk = re.findall(r'chunk_id="([^"]+)"', user)[0]
    base = {"chunk_id": chunk, "label": None, "marks": None, "year": None}
    return {
        "questions": [base | {"quote": q} for q in QUESTIONS]
        + [base | e for e in extra]
    }


def _match(user: str) -> dict[str, Any]:
    questions = re.findall(r'question_id="([^"]+)"', user)
    topics = re.findall(r"^- id=(\S+)", user, re.MULTILINE)
    return {
        "assignments": [{"question_id": q, "topic_ids": [topics[0]]} for q in questions]
    }


@pytest.fixture()
def ai(monkeypatch: pytest.MonkeyPatch) -> dict[str, Reply]:
    replies: dict[str, Reply] = {"split": _split, "match": _match}

    def complete(
        _self: Any, _model: str, _system: str, user: str, name: str, _schema: Any
    ) -> Any:
        reply = replies["split" if name == "pastpapersegmentation" else "match"](user)
        return json.dumps(reply), {}

    monkeypatch.setattr(GroqProvider, "_complete", complete)
    monkeypatch.setattr(jobs.get_settings(), "groq_api_key", "k")
    monkeypatch.setattr(jobs.get_settings(), "groq_model", "m")
    return replies


def _run(
    task: Any, workspace_id: uuid.UUID, target: uuid.UUID
) -> tuple[str, str | None]:
    key = str(uuid.uuid4())
    with SessionLocal() as session:
        ws = session.get(Workspace, workspace_id)
        assert ws
        session.add(
            JobRun(
                student_id=ws.student_id,
                workspace_id=ws.id,
                task_name=task.name,
                idempotency_key=key,
                state="queued",
                correlation_id="test",
            )
        )
        session.commit()
    task.apply(args=[str(target)], kwargs={"job_key": key})
    with SessionLocal() as session:
        job = session.scalar(select(JobRun).where(JobRun.idempotency_key == key))
        assert job
        return job.state, job.error_code


def _saved(workspace_id: uuid.UUID) -> tuple[list[str], int]:
    with SessionLocal() as session:
        questions = session.scalars(
            select(PastPaperQuestion)
            .where(PastPaperQuestion.workspace_id == workspace_id)
            .order_by(PastPaperQuestion.position)
        ).all()
        links = session.scalars(
            select(PastPaperQuestionTopic).where(
                PastPaperQuestionTopic.question_id.in_([q.id for q in questions])
            )
        ).all()
        return [q.question_text for q in questions], len(links)


def test_match_survives_repeated_questions_and_unknown_topics(
    workspace: uuid.UUID, ai: dict[str, Reply]
) -> None:
    paper = _paper(workspace, "mapping")
    assert _run(jobs.segment_past_paper, workspace, paper)[0] == "succeeded"

    def sloppy(user: str) -> dict[str, Any]:
        rows = _match(user)["assignments"]
        rows[1]["topic_ids"].append(str(uuid.uuid4()))  # a topic that does not exist
        return {"assignments": [*rows, rows[0]]}  # and the first question twice

    ai["match"] = sloppy
    assert _run(jobs.map_past_papers, workspace, workspace) == ("succeeded", None)
    assert _saved(workspace) == (QUESTIONS, 2)


def test_one_bad_quote_does_not_lose_the_whole_paper(
    workspace: uuid.UUID, ai: dict[str, Reply]
) -> None:
    paper = _paper(workspace, "mapping")
    ai["split"] = lambda user: _split(
        user, {"quote": "An invented question", "marks": 0, "year": 0}
    )
    assert _run(jobs.segment_past_paper, workspace, paper) == ("succeeded", None)
    assert _saved(workspace) == (QUESTIONS, 2)  # the invented one is never stored


def test_match_reads_a_paper_that_could_not_be_read_before(
    workspace: uuid.UUID, ai: dict[str, Reply]
) -> None:
    paper = _paper(workspace, "mapping")
    ai["split"] = lambda user: _split(user, {"quote": "x"})  # breaks the reply schema
    assert _run(jobs.segment_past_paper, workspace, paper)[0] == "failed"
    ai["split"] = _split
    assert _run(jobs.map_past_papers, workspace, workspace) == ("succeeded", None)
    assert _saved(workspace) == (QUESTIONS, 2)


def test_match_says_so_when_there_are_no_questions(
    workspace: uuid.UUID, ai: dict[str, Reply]
) -> None:
    _paper(workspace)
    ai["split"] = lambda _user: {"questions": []}
    assert _run(jobs.map_past_papers, workspace, workspace) == (
        "failed",
        "NO_PAST_PAPER_QUESTIONS",
    )


def test_questions_are_kept_when_only_the_matching_fails(
    workspace: uuid.UUID, ai: dict[str, Reply]
) -> None:
    paper = _paper(workspace, "mapping")
    ai["match"] = lambda _user: {"wrong": True}
    assert _run(jobs.segment_past_paper, workspace, paper)[0] == "succeeded"
    assert _saved(workspace) == (QUESTIONS, 0)
    with SessionLocal() as session:  # and the student is told which step failed
        job = session.scalar(
            select(JobRun).where(
                JobRun.workspace_id == workspace,
                JobRun.task_name == jobs.MAP_PAST_PAPERS,
            )
        )
        assert job and job.state == "failed"


@pytest.mark.parametrize("button", [False, True])
def test_a_second_paper_waits_for_the_first(
    workspace: uuid.UUID, ai: dict[str, Reply], button: bool
) -> None:
    """On Render jobs run on threads in the API, so two papers uploaded together overlap."""
    paper = _paper(workspace, "ready" if button else "mapping")
    held, release = threading.Event(), threading.Event()

    def first_paper() -> None:
        with (
            SessionLocal() as session,
            advisory_lock(session, f"pastpaper:{workspace}"),
        ):
            held.set()
            release.wait(20)

    thread = threading.Thread(target=first_paper)
    thread.start()
    assert held.wait(10)
    threading.Timer(1.5, release.set).start()
    if button:
        assert _run(jobs.map_past_papers, workspace, workspace) == ("succeeded", None)
    else:
        assert _run(jobs.segment_past_paper, workspace, paper) == ("succeeded", None)
    release.set()
    thread.join()
    with SessionLocal() as session:
        document = session.get(Document, paper)
        assert document and document.state == "ready"
    assert _saved(workspace) == (QUESTIONS, 2)
