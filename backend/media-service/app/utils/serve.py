"""Serve a stored file with Range support, without spooling it to disk."""
import io

from flask import jsonify, request, send_file
from werkzeug.http import is_resource_modified

from app.services.storage_service import StorageService


def send_stored_file(interview_id: str, filename: str, mimetype: str):
    try:
        stored = StorageService.open_file(interview_id, filename)
    except Exception:
        return jsonify({"error": "file not found"}), 404
    if isinstance(stored, str):
        return send_file(stored, mimetype=mimetype, as_attachment=False,
                         download_name=filename, conditional=True)

    # send_file on an empty buffer gives the same headers as serving a path.
    response = send_file(io.BytesIO(), mimetype=mimetype, as_attachment=False, download_name=filename,
                         conditional=False, etag=stored.etag, last_modified=stored.last_modified)
    response.headers["Accept-Ranges"] = "bytes"

    if not is_resource_modified(request.environ, stored.etag, last_modified=stored.last_modified):
        response.status_code = 304
        response.response = []
        response.headers.pop("Content-Length", None)
        return response

    start, stop = 0, stored.size
    wanted = request.range
    if wanted is not None and wanted.units == "bytes" and _if_range_matches(stored):
        bounds = wanted.range_for_length(stored.size)
        if bounds is None:
            response.status_code = 416
            response.response = []
            response.content_length = 0
            response.headers["Content-Range"] = f"bytes */{stored.size}"
            return response
        start, stop = bounds
        response.status_code = 206
        response.headers["Content-Range"] = f"bytes {start}-{stop - 1}/{stored.size}"

    response.response = stored.read(start, stop - start)  # lazy: nothing is fetched for HEAD
    response.content_length = stop - start
    return response


def _if_range_matches(stored) -> bool:
    if_range = request.if_range
    if if_range.etag is not None:
        return if_range.etag == stored.etag
    if if_range.date is not None:
        return stored.last_modified.replace(microsecond=0) <= if_range.date
    return True
