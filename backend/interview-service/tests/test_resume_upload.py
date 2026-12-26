import asyncio
import functools
import io
import threading
import time
import uuid
import zipfile

import email_validator
import pytest
from docx import Document

import services.resume_service as resume_service
from models.candidate import Candidate
from models.interview import Interview

ORG = str(uuid.uuid4())


def resume(first, email=None):
    doc = Document()
    for line in (f"{first} Tester", f"Email: {email or first.lower() + '@example.com'}", "Python, Docker"):
        doc.add_paragraph(line)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def make_zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, content in members:
            archive.writestr(name, content)
    return buf.getvalue()


class FakeStorage:
    instances = []

    def __init__(self):
        self.lock = threading.Lock()
        self.uploads = []
        self.active = self.peak = 0
        self.on_event_loop = False
        self.delays = {}
        FakeStorage.instances.append(self)

    def upload_resume(self, file_content, candidate_id, filename):
        try:
            asyncio.get_running_loop()
            self.on_event_loop = True
        except RuntimeError:
            pass
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(self.delays.get(filename, 0.05))
        with self.lock:
            self.active -= 1
            self.uploads.append((filename, file_content))
        return f"https://fake.invalid/{candidate_id}/{filename}"


@pytest.fixture
def upload(client, tmp_path, monkeypatch):
    import controllers.resume_controller as controller
    import services.email_extractor as email_extractor

    monkeypatch.chdir(tmp_path)
    # validate_email does a DNS deliverability lookup by default
    monkeypatch.setattr(email_extractor, "validate_email",
                        functools.partial(email_validator.validate_email, check_deliverability=False))
    monkeypatch.setattr(resume_service, "AzureResumeStorage", FakeStorage)
    FakeStorage.instances = []
    cache = getattr(controller, "get_resume_service", None)
    if cache:
        cache.cache_clear()

    def post(*files):
        response = client.post("/resumes/upload", data={"organization_id": ORG},
                               files=[("files", f) for f in files])
        assert response.status_code == 200, response.text
        return response.json()["data"]

    yield post
    if cache:
        cache.cache_clear()


def test_zip_returns_and_saves_every_candidate(db, upload):
    data = upload(("batch.zip", make_zip([
        ("ada.docx", resume("Ada")),
        ("nested/dir/grace.docx", resume("Grace")),
        ("nested/notes.txt", b"ignored"),
        ("../evil.docx", resume("Evil")),
        ("/abs.docx", resume("Absolute")),
        ("__MACOSX/._ada.docx", b"junk"),
    ])))

    assert [f["filename"] for f in data["files"]] == ["ada.docx", "grace.docx"]
    assert [f["extracted_name"] for f in data["files"]] == ["Ada Tester", "Grace Tester"]
    assert all(f["status"] == "processed" and f["id"] for f in data["files"])
    assert (data["files_received"], data["files_processed"], data["candidates_saved"]) == (1, 2, 2)
    assert not any("file_content" in f or "file_path" in f for f in data["files"])
    with db() as session:
        assert session.query(Candidate).count() == 2
        assert session.query(Interview).count() == 2
        assert all(c.resume_url.startswith("https://fake.invalid/") for c in session.query(Candidate))


def test_same_name_members_do_not_overwrite_each_other(upload):
    data = upload(("batch.zip", make_zip([("a/cv.docx", resume("Ada")), ("b/cv.docx", resume("Grace"))])))

    assert [f["extracted_name"] for f in data["files"]] == ["Ada Tester", "Grace Tester"]
    assert len({f["url"] for f in data["files"]}) == 2


def test_upload_filename_cannot_leave_upload_directory(upload, tmp_path):
    upload(("../../../escape.docx", resume("Ada")))

    assert not list(tmp_path.glob("escape.docx"))
    assert len(list((tmp_path / "temp" / "resumes").glob("upload_*/escape.docx"))) == 1
    assert [name for name, _ in FakeStorage.instances[-1].uploads] == ["escape.docx"]


@pytest.mark.parametrize("limit, members", [
    ("MAX_ZIP_ENTRIES", [("a.docx", b"x"), ("b.docx", b"x"), ("c.txt", b"x")]),
    ("MAX_ZIP_SIZE", [("a.docx", b"x" * 10)]),
])
def test_zip_over_limit_fails_without_affecting_other_files(upload, monkeypatch, limit, members):
    from services.file_processor import FileProcessor

    content = resume("Ada")
    monkeypatch.setattr(FileProcessor, limit, 2, raising=False)
    data = upload(("big.zip", make_zip(members)), ("ada.docx", content))

    assert [f["status"] for f in data["files"]] == ["failed", "processed"]
    assert data["candidates_saved"] == 1


def test_bad_files_do_not_fail_the_others_and_order_is_kept(upload):
    names = ["Ada", "Grace", "Alan", "Edsger", "Barbara", "Donald"]
    files = [(f"{n}.docx", resume(n)) for n in names]
    files.insert(2, ("broken.pdf", b"not a pdf"))
    files.insert(4, ("notes.txt", b"text"))

    data = upload(*files)

    assert [f["filename"] for f in data["files"]] == [name for name, _ in files]
    assert [f["filename"] for f in data["files"] if f["status"] == "failed"] == ["broken.pdf", "notes.txt"]
    assert all(f["error"] for f in data["files"] if f["status"] == "failed")
    assert data["candidates_saved"] == 6


def test_azure_failure_for_one_file_leaves_the_rest(db, upload, monkeypatch):
    original = FakeStorage.upload_resume

    def flaky(self, file_content, candidate_id, filename):
        if filename == "Grace.docx":
            raise IOError("storage down")
        return original(self, file_content, candidate_id, filename)

    monkeypatch.setattr(FakeStorage, "upload_resume", flaky)
    data = upload(*[(f"{n}.docx", resume(n)) for n in ("Ada", "Grace", "Alan")])

    assert data["candidates_saved"] == 3
    with db() as session:
        uploaded = {c.full_name for c in session.query(Candidate) if c.resume_url.startswith("https://fake")}
        assert uploaded == {"Ada Tester", "Alan Tester"}
        assert session.query(Interview).count() == 3


def test_first_of_two_resumes_with_one_email_wins(upload, monkeypatch):
    from repository.candidate_repository import CandidateRepository

    original = CandidateRepository.create_candidate

    def unique_email(self, data):
        if self.get_candidate_by_email(uuid.UUID(data["organization_id"]), data["email"]):
            raise Exception('duplicate key value violates unique constraint "uq_candidates_org_email"')
        return original(self, data)

    monkeypatch.setattr(CandidateRepository, "create_candidate", unique_email)
    data = upload(("first.docx", resume("Ada", "same@example.com")),
                  ("second.docx", resume("Grace", "same@example.com")))

    assert [f["status"] for f in data["files"]] == ["processed", "duplicate_email"]


def test_azure_uploads_run_concurrently_off_the_event_loop(upload):
    upload(*[(f"{n}.docx", resume(n)) for n in ("Ada", "Grace", "Alan", "Edsger", "Barbara", "Donald")])
    upload(("Ken.docx", resume("Ken")))

    assert len(FakeStorage.instances) == 1  # one client, reused across requests
    storage = FakeStorage.instances[0]
    assert not storage.on_event_loop
    assert 1 < storage.peak <= resume_service.UPLOAD_WORKERS


def test_sas_token_is_stored_but_never_logged(db, upload, monkeypatch, caplog):
    def with_token(self, file_content, candidate_id, filename):
        url = f"https://fake.invalid/{candidate_id}/{filename}?sv=1&sig=FAKETOKEN"
        if filename == "Grace.docx":
            raise IOError(f"Max retries exceeded with url: {url}")
        return url

    monkeypatch.setattr(FakeStorage, "upload_resume", with_token)
    caplog.set_level("INFO")
    upload(("Ada.docx", resume("Ada")), ("Grace.docx", resume("Grace")))

    assert "FAKETOKEN" not in caplog.text
    assert "?<redacted>" in caplog.text
    with db() as session:
        ada = session.query(Candidate).filter(Candidate.full_name == "Ada Tester").one()
        assert ada.resume_url.endswith("sig=FAKETOKEN")  # downloads rely on it
