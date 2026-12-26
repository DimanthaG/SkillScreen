import uuid
from datetime import datetime, timedelta, timezone

from models.candidate import Candidate
from models.interview import Interview
from models.job_position import JobPosition

ORG = uuid.uuid4()


def seed(db, count):
    now = datetime.now(timezone.utc)
    with db() as session:
        for i in range(count):
            candidate = Candidate(id=uuid.uuid4(), organization_id=ORG, full_name=f"Person {i}",
                                  email=f"p{i}@example.com", deleted_at=now if i % 10 == 1 else None)
            job = JobPosition(id=uuid.uuid4(), organization_id=ORG, title=f"Role {i}",
                              deleted_at=now if i % 10 == 2 else None)
            session.add_all([candidate, job])
            session.add(Interview(
                organization_id=ORG,
                # also cover: no candidate, dangling candidate, no job position
                candidate_id=None if i % 10 == 3 else uuid.uuid4() if i % 10 == 4 else candidate.id,
                job_position_id=None if i % 10 == 5 else job.id,
                settings={"n": i},
                created_at=now - timedelta(minutes=i)))
        session.commit()


def per_row_expected(db):
    """What one lookup per interview (the previous implementation) produced."""
    with db() as session:
        expected = []
        for interview in session.query(Interview).order_by(Interview.created_at.desc()):
            row = interview.to_dict()
            candidate = interview.candidate_id and session.get(Candidate, interview.candidate_id)
            if candidate and candidate.deleted_at is None:
                row['candidate_name'] = candidate.full_name
                row['candidate_email'] = candidate.email
            job = interview.job_position_id and session.get(JobPosition, interview.job_position_id)
            if job and job.deleted_at is None:
                row['job_position_title'] = job.title
            expected.append(row)
        return expected


def test_list_uses_constant_queries_and_returns_same_json(db, client):
    seed(db, 100)
    expected = per_row_expected(db)
    db.queries.clear()

    body = client.get("/api/interviews", params={"organization_id": str(ORG)}).json()

    assert len(db.queries) == 3
    assert body["success"] is True
    assert body["data"] == {"interviews": expected, "count": 100}


def test_empty_list_runs_one_query(db, client):
    assert client.get("/api/interviews").json()["data"] == {"interviews": [], "count": 0}
    assert len(db.queries) == 1


def test_failed_candidate_lookup_still_lists_interviews(db, client, monkeypatch):
    from repository.candidate_repository import CandidateRepository

    seed(db, 3)

    def boom(*args):
        raise RuntimeError("lookup failed")

    monkeypatch.setattr(CandidateRepository, "get_candidates_by_ids", boom)
    rows = client.get("/api/interviews").json()["data"]["interviews"]

    assert len(rows) == 3
    assert rows[0]["job_position_title"] == "Role 0"
    assert "candidate_name" not in rows[0]
