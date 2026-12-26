"""Storage service implementation that routes to either Azure or local storage."""

import os
from typing import List, Optional, Union
from flask import current_app
from app.services.azure_storage_service import AzureStorageService as _Cloud
from app.services.local_storage_service import LocalStorageService
from app.services.stored_files import MergedFile, StoredBlob

def _use_azure() -> bool:
    """Determine backend from Flask config."""
    return current_app.config.get("USE_AZURE_STORAGE", True)


class StorageService:
    """
    Unified interface for storage operations.
    Routes all calls to either Azure or Local implementation.
    Now chunk-aware and interview_id-based.
    """

    # -------------------------------------------------------------------
    # 📁 Folder utilities
    # -------------------------------------------------------------------
    @staticmethod
    def interview_folder(interview_id: str) -> str:
        """Return or create interview-specific folder path/prefix."""
        return _Cloud.interview_folder(interview_id) if _use_azure() else LocalStorageService.interview_folder(interview_id)

    # -------------------------------------------------------------------
    # 🧩 Chunked upload helpers
    # -------------------------------------------------------------------
    @staticmethod
    def save_chunk(interview_id: str, blob_name: str, chunk_index: int, data: bytes,
                   session_id: Optional[str] = None) -> str:
        """Save a single chunk to backend under videos/<interview_id>/chunks/<session_id>/."""
        backend = _Cloud if _use_azure() else LocalStorageService
        return backend.save_chunk(interview_id, blob_name, chunk_index, data, session_id)

    @staticmethod
    def merge_chunks(interview_id: str, blob_name: str, total_chunks: int,
                     session_id: Optional[str] = None) -> MergedFile:
        """
        Merge all chunks, in index order, into videos/<interview_id>/<final_filename>.
        Call delete_chunks(result.sources) once the result has been recorded.
        """
        backend = _Cloud if _use_azure() else LocalStorageService
        return backend.merge_chunks(interview_id, blob_name, total_chunks, session_id)

    # -------------------------------------------------------------------
    # 🧹 Cleanup helpers
    # -------------------------------------------------------------------
    @staticmethod
    def delete_chunks(sources: list) -> None:
        """Remove the chunks a merge consumed."""
        (_Cloud if _use_azure() else LocalStorageService).delete_chunks(sources)

    @staticmethod
    def reset_chunks(interview_id: str, session_id: str) -> None:
        """Remove the unmerged chunks of one recording session."""
        (_Cloud if _use_azure() else LocalStorageService).reset_chunks(interview_id, session_id)

    @staticmethod
    def delete_folder(prefix: str) -> None:
        """Delete all blobs or files under a given prefix/path."""
        if _use_azure():
            _Cloud.delete_folder(prefix)
        else:
            LocalStorageService.delete_folder(prefix)

    @staticmethod
    def delete_file(interview_id: str, filename: str) -> bool:
        if _use_azure():
            return _Cloud.delete_file(interview_id, filename)
        return LocalStorageService.delete_file(interview_id, filename)

    # -------------------------------------------------------------------
    # 📥 Download utilities
    # -------------------------------------------------------------------
    @staticmethod
    def open_file(interview_id: str, filename: str) -> Union[str, StoredBlob]:
        """A local path, or a StoredBlob to stream from Azure. Raises if missing."""
        return (_Cloud if _use_azure() else LocalStorageService).open_file(interview_id, filename)

    # -------------------------------------------------------------------
    # 📋 Listing helpers
    # -------------------------------------------------------------------
    @staticmethod
    def list_files(interview_id: Optional[str] = None) -> List[str]:
        """
        Lists files for a specific interview if interview_id is provided.
        If interview_id is None, returns all video files (admin mode).
        """
        if _use_azure():
            if interview_id:
                return _Cloud.list_files(interview_id)
            return _Cloud.list_all_files()
        else:
            if interview_id:
                return LocalStorageService.list_files(interview_id)
            return LocalStorageService.list_all_files()


    # -------------------------------------------------------------------
    # 🔄 Generic file upload (non-chunked)
    # -------------------------------------------------------------------
    @staticmethod
    def upload_from_path(interview_id: str, local_path: str, dest_filename: str, content_type: str) -> str:
        """Upload a full file (e.g. merged video) from local disk to backend."""
        if _use_azure():
            return _Cloud.upload_from_path(interview_id, local_path, dest_filename, content_type)
        return LocalStorageService.upload_from_path(interview_id, local_path, dest_filename, content_type)
