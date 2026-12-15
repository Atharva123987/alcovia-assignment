"""Student-facing adaptive Q&A for the Expo app (X-App-Secret auth). Thin layer over services/question_engine.py;
the LLM (services/llm_phrasing.py) only rewords the text of the question the engine already chose."""

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, field_validator

from ..core.security import require_app_secret
from ..db import get_db
from ..services import llm_phrasing
from ..services import question_engine as qe
from ..services import question_tree as qt

router = APIRouter(prefix="/api/app/onboarding", dependencies=[Depends(require_app_secret)])
STATUS = {qe.LoginRequired: 403, qe.UnknownQuestion: 404, qe.NotEligible: 409, qe.InvalidAnswer: 422}


def _oid(v: str) -> ObjectId:
    if not isinstance(v, str) or len(v) != 24 or not ObjectId.is_valid(v):
        raise ValueError("student_id is not valid")
    return ObjectId(v)


class AnswerBody(BaseModel):
    student_id: str
    question_key: str
    value: object

    @field_validator("student_id")
    @classmethod
    def valid_id(cls, v):
        _oid(v)
        return v


def _public(node: dict, phrased: dict, current=None) -> dict:
    """Only what the app needs: never show_if/exclude_if, order or ids."""
    return {
        "key": node["key"],
        "type": node["type"],
        "text": phrased["text"],
        "original_text": phrased["original_text"],
        "phrased": phrased["phrased"],
        "options": [{"value": o["value"], "label": o["label"]} for o in node.get("options", [])],
        "current_answer": current,
    }


def _view(student_id: ObjectId, edit: str | None = None) -> dict:
    prog = qe.progress(student_id)  # raises LoginRequired / LookupError
    nodes = qt.list_nodes()
    student = get_db().students.find_one({"_id": student_id}, {"student_name": 1})
    node, current = prog["question"], None
    if edit is not None:
        node = next((n for n in nodes if n["key"] == edit and n.get("active", True)), None)
        if node is None:
            raise qe.UnknownQuestion(f"unknown question {edit!r}")
        if edit not in qe.analyse(nodes, {k: v for k, v in prog["effective"].items()})["eligible"] and edit not in prog["effective"]:
            raise qe.NotEligible(f"{edit!r} does not apply given the earlier answers")
        current = prog["effective"].get(edit)
    q = None
    if node is not None:
        by = {n["key"]: n for n in nodes}
        earlier = {k: v for k, v in prog["effective"].items() if by[k]["order"] < node["order"]}  # only answers BEFORE this question
        q = _public(node, llm_phrasing.phrase_question(student, node, nodes, earlier), current)
    answers = [{"key": a["key"], "text": a["text"], "answer": a["answer"]} for a in qe.visible_questions(nodes, prog["effective"])]
    return {"done": prog["done"], "onboarded": prog["onboarded"], "answered_count": prog["answered_count"], "question": q, "answers": answers}


async def _run(fn, *a):
    try:
        return await run_in_threadpool(fn, *a)
    except LookupError:
        raise HTTPException(status_code=404, detail="Unknown student") from None
    except qe.QuestionError as e:
        raise HTTPException(status_code=STATUS[type(e)], detail=str(e)) from None


def _answer(student_id: ObjectId, key: str, value) -> dict:
    qe.record_answer(student_id, key, value)
    return _view(student_id)


@router.get("/next")
async def next_question(student_id: str = Query(...), edit: str | None = Query(default=None, max_length=40)):
    try:
        sid = _oid(student_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="student_id is not valid") from None
    return await _run(_view, sid, edit)


@router.post("/answer")
async def answer(body: AnswerBody):
    return await _run(_answer, _oid(body.student_id), body.question_key, body.value)
