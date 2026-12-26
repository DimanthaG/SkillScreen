import os, hashlib, time
from contextlib import contextmanager
from flask import Blueprint, request, jsonify, current_app
from sqlalchemy import text, select
from app.services.storage_service import StorageService
from app.repositories.media_repository import MediaRepository
from db import UnitOfWork
from app.db.schema import media
from app.utils.filename import secure_part
from app.utils.serve import send_stored_file
from typing import Optional
from app.utils.ids import require_uuid_str
import app.utils.constants as CONSTANTS
upload_bp = Blueprint("upload", __name__)
storage_service = StorageService()


# How long a request waits for another one that is merging the same upload.
# Below gunicorn's 120 s worker timeout.
LOCK_WAIT_SECONDS = 90
LOCK_POLL_SECONDS = 0.2


class UploadBusy(Exception):
    pass


def _finalizing_response():
    """For a request whose own work is recorded and only the merge is pending."""
    return jsonify({"status": "finalizing", "message": "Upload is still being finalized"}), 202


@upload_bp.errorhandler(UploadBusy)
def _upload_busy(_exc):
    # Nothing was recorded for this request, so the client has to retry it.
    return jsonify({"error": "Upload is busy, retry"}), 503


@contextmanager
def _locked_upload(interview_id, session_id):
    """
    A UnitOfWork whose transaction holds the lock for one recording session, so
    chunk bookkeeping, merge, init and reset cannot interleave across workers.
    Waiters poll without keeping a pooled connection.
    """
    key = f"media-upload:{str(interview_id).strip().lower()}:{session_id}"
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        with UnitOfWork() as uow:
            if MediaRepository(uow).try_lock_upload(key):
                yield uow
                return
        if time.monotonic() >= deadline:
            raise UploadBusy()
        time.sleep(LOCK_POLL_SECONDS)


def _server_chunk_name(idx_zero_based: int) -> str:
    return f"chunk-{idx_zero_based + 1:05d}.webm"


def _get_session_id(src: dict, *, required: bool = True) -> Optional[str]:
    sid = src.get("session_id") if hasattr(src, "get") else None
    if not sid:
        if required:
            raise ValueError("session_id is required")
        return None
    return require_uuid_str(str(sid), "session_id")


# ---------------------------------------------------------------------------
#  /upload/init  → initialize upload row in DB
# ---------------------------------------------------------------------------
@upload_bp.route("/upload/init", methods=["POST"])
def upload_init():
    data = request.get_json() or {}
    interview_id = data.get("interview_id")
    total_chunks = data.get("total_chunks")
    try:
        session_id = _get_session_id(data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if not interview_id or total_chunks is None:
        return jsonify({"error": "Missing interview_id or total_chunks"}), 400

    with _locked_upload(interview_id, session_id) as uow:
        repo = MediaRepository(uow)
        # Abort any previous unfinished uploads for this session
        repo.abort_unfinished(interview_id, session_id)

        # Create a fresh upload entry
        media_id = repo.create_recording_video(
            interview_id=interview_id,
            session_id=session_id,
            expected_total=int(total_chunks)
        )
        uow.session.commit()

    return jsonify({
        "status": "initialized",
        "total_chunks": int(total_chunks),
        "session_id": session_id,
        "db_id": str(media_id)
    }), 200


# ---------------------------------------------------------------------------
#  /upload_chunk  → receive and store each chunk
# ---------------------------------------------------------------------------
@upload_bp.route("/upload_chunk", methods=["POST"])
def upload_chunk():
    file = request.files.get("file")
    interview_id = request.form.get("interview_id")
    chunk_index = request.form.get("chunk_index", type=int)
    total_chunks = request.form.get("total_chunks", type=int)
    try:
        session_id = _get_session_id(request.form)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if not file or not interview_id or chunk_index is None:
        return jsonify({"error": "Missing file, interview_id, or chunk_index"}), 400

    data = f"{interview_id}{session_id}{time.time()}".encode()
    short_hash = hashlib.sha256(data).hexdigest()[:8]
    blob_name = f"{interview_id}_{short_hash}_recording.webm"
    server_filename = _server_chunk_name(chunk_index)

    try:
        # Save chunk
        chunk = file.read()
        saved = storage_service.save_chunk(
            interview_id=interview_id,
            blob_name=blob_name,
            chunk_index=chunk_index,
            data=chunk,
            session_id=session_id,
        )

        status = _update_upload_status(
            interview_id, session_id, chunk_index, total_chunks,
            hashlib.md5(chunk, usedforsecurity=False).hexdigest()
        )

        if status.get("status") == "completed":
            # A retry of a chunk that is already part of the merged file.
            storage_service.delete_chunks([saved])
            return _completed_response(status)

        received = set(status.get("received_indices") or [])
        expected_total = status.get("expected_total") or total_chunks

        # Merge when all chunks received
        if expected_total and all(i in received for i in range(expected_total)):
            try:
                record, _ = _finalize_upload_process(
                    interview_id, session_id, blob_name, expected_total, status.get("id")
                )
            except UploadBusy:
                return _finalizing_response()
            if record.get("status") == "completed":
                return _completed_response(record)

    except UploadBusy:
        raise
    except Exception as e:
        current_app.logger.exception("upload_chunk failed")
        return jsonify({"error": str(e)}), 500

    return jsonify({
        "status": "chunk saved",
        "idx": chunk_index,
        "name": server_filename,
        "session_id": session_id
    }), 200


def _update_upload_status(interview_id, session_id, chunk_index, total_chunks, digest):
    with _locked_upload(interview_id, session_id) as uow:
        repo = MediaRepository(uow)
        status = repo.get_latest_active_record(interview_id, session_id)
        if not status:
            latest = repo.get_latest_upload(interview_id, session_id, include_unsessioned=True)
            if (latest and latest.get("status") == "completed"
                    and (latest.get("metadata") or {}).get(f"chunk_md5_{chunk_index}") == digest):
                return repo.get_upload_by_id(latest["id"])
            repo.create_recording_video(interview_id, session_id, expected_total=total_chunks)
            status = repo.get_latest_active_record(interview_id, session_id)

        record_id = status.get("id")
        repo.mark_chunk_received_by_id(record_id, chunk_index, total_chunks, digest)
        status = repo.get_latest_active_record(interview_id, session_id)
        uow.session.commit()
        return status


def _finalize_upload_process(interview_id, session_id, blob_name, expected_total, record_id):
    """
    Merge and record the result exactly once. Returns (record, merged_here):
    whoever loses the race gets the winner's 'completed' row. On failure the row
    stays 'uploading' and the chunks stay, so the call can be retried.
    """
    with _locked_upload(interview_id, session_id) as uow:
        repo = MediaRepository(uow)
        record = repo.get_upload_by_id(record_id)
        if not record or record.get("status") != "uploading":
            return record or {}, False

        current_app.logger.info(
            "All chunks received and merging started.",
            extra={
                "expected_total": expected_total,
                "interview_id": str(interview_id),
                "session_id": str(session_id),
            },
        )
        merged = storage_service.merge_chunks(interview_id, blob_name, expected_total, session_id=session_id)

        repo.finalize_upload_by_id(
            record_id=record_id,
            storage_uri=merged.uri,
            file_size=merged.size,
            checksum=merged.checksum,
            blob_name=blob_name.replace(".webm", "_merged.mp4"),
            file_type="video",
            mime_type=CONSTANTS.VIDEO_WEBM_FORMAT
        )
        record = repo.get_upload_by_id(record_id)
        uow.session.commit()

    try:
        storage_service.delete_chunks(merged.sources)
    except Exception:
        current_app.logger.warning("Chunk cleanup failed", exc_info=True)
    return record, True


def _completed_response(record):
    return jsonify({
        "status": "completed",
        "storage_uri": record.get("storage_uri"),
        "file_size": record.get("file_size"),
        "checksum": record.get("checksum"),
    }), 200


# ---------------------------------------------------------------------------
#  /reset_chunks  → abort current recording and clean up
# ---------------------------------------------------------------------------
@upload_bp.route("/reset_chunks", methods=["POST"])
def reset_chunks():
    data = request.get_json(silent=True) or {}
    interview_id = data.get("interview_id")
    try:
        session_id = _get_session_id(data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if not interview_id:
        return jsonify({"error": CONSTANTS.ERROR_MISSING_INTERVIEW_ID}), 400

    with _locked_upload(interview_id, session_id) as uow:
        try:
            storage_service.reset_chunks(interview_id, session_id)
        except Exception:
            current_app.logger.warning("reset_chunks: storage cleanup failed", exc_info=True)

        repo = MediaRepository(uow)
        # Abort all old unfinished uploads
        repo.abort_unfinished(interview_id, session_id)
        # Create new active upload record
        repo.create_recording_video(interview_id, session_id, expected_total=None)
        uow.session.commit()

    return jsonify({"status": "reset complete", "session_id": session_id}), 200


# ---------------------------------------------------------------------------
#  /finalize_upload  → manual merge trigger
# ---------------------------------------------------------------------------
@upload_bp.route("/finalize_upload", methods=["POST"])
def finalize_upload():
    data = request.get_json() or {}
    interview_id = data.get("interview_id")
    try:
        session_id = _get_session_id(data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not interview_id:
        return jsonify({"error": CONSTANTS.ERROR_MISSING_INTERVIEW_ID}), 400
    total_chunks = data.get("total_chunks")
    if total_chunks is not None:
        try:
            total_chunks = int(total_chunks)
        except (TypeError, ValueError):
            total_chunks = 0
        if total_chunks < 1:
            return jsonify({"error": "total_chunks must be a positive integer"}), 400

    with UnitOfWork() as uow:
        repo = MediaRepository(uow)
        status = _find_active_or_latest_record(repo, uow, interview_id, session_id)
        
        if not status:
            return _handle_no_record_found(uow, interview_id, session_id)
            
        record_status = status.get("status")
        record_id = status.get("id")
        
        if record_status == 'completed':
            return _handle_completed_upload(uow, record_id, interview_id)
            
        if record_status != 'uploading':
            return jsonify({
                "error": f"No active upload found. Found a record with status '{record_status}' instead of 'uploading'.",
                "interview_id": interview_id,
                "session_id": session_id,
                "found_record_status": record_status,
                "hint": "The upload may have already been finalized or aborted."
            }), 400

        received = set(status.get("received_indices") or [])
        expected_total = (total_chunks or status.get("expected_total")
                          or max(received, default=0) + 1)
        missing = [i for i in range(expected_total) if i not in received]

        if missing:
            return jsonify({"error": "Missing chunks", "missing": missing}), 409

    data = f"{interview_id}{session_id}{time.time()}".encode()
    short_hash = hashlib.sha256(data).hexdigest()[:8]
    blob_name = f"{interview_id}_{short_hash}_recording.webm"

    try:
        record, merged_here = _finalize_upload_process(
            interview_id, session_id, blob_name, expected_total, record_id)
    except UploadBusy:
        return _finalizing_response()
    except Exception as e:
        current_app.logger.exception("Merge failed during finalize_upload")
        return jsonify({"error": f"Merge failed: {str(e)}"}), 500

    # Someone else finalized it while we waited for the lock.
    if not merged_here:
        if record.get("status") == "completed":
            with UnitOfWork() as uow:
                return _handle_completed_upload(uow, record_id, interview_id)
        return jsonify({"error": "Upload was aborted", "found_record_status": record.get("status")}), 400

    return _completed_response(record)


def _find_active_or_latest_record(repo, uow, interview_id, session_id):
    status = repo.get_latest_active_record(interview_id, session_id)
    if status:
        return status
        
    current_app.logger.info(f"finalize_upload: No active upload found, checking for any record with interview_id={interview_id}")

    # Try with session_id, then without
    if session_id:
        any_record = repo.get_latest_upload(interview_id, session_id)
        if any_record:
            return any_record

    return repo.get_latest_upload(interview_id)


def _handle_no_record_found(uow, interview_id, session_id):
    record_count = uow.session.execute(
        text("SELECT COUNT(*) FROM media_files WHERE interview_id = CAST(:iid AS uuid)"),
        {"iid": interview_id}
    ).scalar()
    
    return jsonify({
        "error": "No active upload found",
        "interview_id": interview_id,
        "session_id": session_id,
        "total_records_for_interview": record_count,
        "hint": f"No media file records exist for this interview matching the criteria. Total records: {record_count}"
    }), 400


def _handle_completed_upload(uow, record_id, interview_id):
    completed_record = MediaRepository(uow).get_upload_by_id(record_id)

    if not completed_record:
        return jsonify({"error": "Record not found"}), 404

    storage_uri = completed_record["storage_uri"]
    blob_name = completed_record["blob_name"]
    file_path = _extract_file_path(storage_uri, blob_name, interview_id)
    
    return jsonify({
        "status": "done",
        "already_finalized": True,
        "file": file_path or storage_uri,
        "storage_uri": storage_uri,
        "file_size": completed_record["file_size"],
        "checksum": completed_record["checksum"],
        "blob_name": blob_name,
        "interview_id": interview_id,
        "message": "Upload was already finalized"
    }), 200


def _extract_file_path(storage_uri, blob_name, interview_id):
    if not storage_uri:
        return None
        
    if 'blob.core.windows.net' in storage_uri or 'videos/' in storage_uri:
        try:
            videos_idx = storage_uri.find('/videos/')
            if videos_idx >= 0:
                path = storage_uri[videos_idx + 7:].split('?')[0]
                return f"/{path}"
        except Exception:
            pass
            
    elif storage_uri.startswith('/app/temp/uploads'):
        return f"/videos{storage_uri.replace('/app/temp/uploads', '')}"
        
    elif storage_uri.startswith('/'):
        return storage_uri
        
    if blob_name:
        return f"/videos/{interview_id}/{blob_name}"
        
    return None


# ---------------------------------------------------------------------------
#  Serve & status endpoints
# ---------------------------------------------------------------------------
@upload_bp.route("/video/<interview_id>/<filename>")
def serve_video(interview_id, filename):
    interview_id = secure_part(interview_id)
    filename = secure_part(filename)
    ext = os.path.splitext(filename)[1].lower()
    mimetype = "video/mp4" if ext == ".mp4" else CONSTANTS.VIDEO_WEBM_FORMAT
    return send_stored_file(interview_id, filename, mimetype)


@upload_bp.route("/chunks/status", methods=["GET"])
def chunks_status():
    interview_id = request.args.get("interview_id")
    raw_session = request.args.get("session_id") or request.args.get("sid")
    session_id = None
    if raw_session:
        try:
            session_id = _get_session_id({"session_id": raw_session})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    if not interview_id:
        return jsonify({"error": CONSTANTS.ERROR_MISSING_INTERVIEW_ID}), 400

    with UnitOfWork() as uow:
        repo = MediaRepository(uow)
        if not session_id:
            latest = uow.session.execute(
                select(media.c.session_id)
                .where(media.c.interview_id == interview_id)
                .order_by(media.c.created_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            session_id = str(latest) if latest else None
        if not session_id:
            return jsonify({"expected_total": 0, "received": [], "missing": [], "status": "idle"}), 200
        status = repo.get_latest_active_record(interview_id, session_id)
        if not status:
            return jsonify({"expected_total": 0, "received": [], "missing": [], "status": "idle"}), 200
        received = set(status.get("received_indices") or [])
        expected_total = status.get("expected_total") or 0
        missing = [i for i in range(expected_total) if i not in received]
        return jsonify({
            "session_id": session_id,
            "expected_total": expected_total,
            "received_indices": list(received),
            "missing": missing,
            "status": status.get("status", "uploading")
        }), 200
