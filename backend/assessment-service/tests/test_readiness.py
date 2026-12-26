import pytest
from db import UnitOfWork
from repositories.assessment_repository import AssessmentRepository


def check(interview_id):
    with UnitOfWork() as uow:
        repo = AssessmentRepository(uow)
        return repo.check_sessions_with_timeout(interview_id), repo.all_services_completed(interview_id)


@pytest.mark.parametrize("method", ["check_sessions_with_timeout", "all_services_completed"])
def test_query_count_does_not_grow_with_sessions(database, method):
    counts = []
    for sessions in (1, 12):
        interview_id, _ = database.add_interview(sessions=sessions, coding=True,
                                                 settings={"requires_coding": True})
        with UnitOfWork() as uow:
            getattr(AssessmentRepository(uow), method)(interview_id)
        counts.append(len(database.statements))
    assert counts[0] == counts[1] <= 3
    assert not any("raw_results" in s for s in database.statements)


def test_complete(database):
    interview_id, _ = database.add_interview()
    result, completed = check(interview_id)
    assert result["all_complete"] and completed


@pytest.mark.parametrize("age,bucket", [(10, "missing_sessions"), (60, "stuck_sessions")])
def test_missing_service(database, age, bucket):
    interview_id, session_ids = database.add_interview(
        services=("audio-ai-service", "text-service"), age_minutes=age)
    result, completed = check(interview_id)
    assert not result["all_complete"] and not completed
    assert sorted(result[bucket]) == sorted(session_ids)


def test_analysis_of_one_session_does_not_cover_another(database):
    interview_id, _ = database.add_interview(sessions=1)
    other_id, _ = database.add_interview(sessions=1, services=())
    assert check(interview_id)[1] and not check(other_id)[1]


@pytest.mark.parametrize("coding,expected", [(True, True), (False, False)])
def test_required_coding_without_session_id(database, coding, expected):
    interview_id, _ = database.add_interview(settings={"requires_coding": True}, coding=coding)
    result, completed = check(interview_id)
    assert result["all_complete"] is completed is expected


@pytest.mark.parametrize("questions,expected", [
    (["a", "b"], True), (["a", "b", "c"], False), ([], True), ({"not": "a list"}, True),
])
def test_template_question_count(database, questions, expected):
    interview_id, _ = database.add_interview(sessions=2, template_questions=questions)
    result, completed = check(interview_id)
    assert completed is expected
    assert result["template_mismatch"] is not expected


def test_no_sessions_and_unfinished_session(database):
    empty_id, _ = database.add_interview(sessions=0)
    open_id, session_ids = database.add_interview(sessions=1, session_done=False, age_minutes=60)
    assert not check(empty_id)[0]["all_complete"]
    assert check(open_id)[0]["missing_sessions"] == session_ids
