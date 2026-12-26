import hashlib, os, shutil, tempfile
from typing import List, Optional
from flask import current_app

from app.services.stored_files import MergedFile


class LocalStorageService:
    """Local equivalent for new architecture."""

    @staticmethod
    def base_folder() -> str:
        base = current_app.config.get("UPLOAD_FOLDER", "temp/uploads/videos")
        os.makedirs(base, exist_ok=True)
        return base

    @staticmethod
    def interview_folder(interview_id: str) -> str:
        path = os.path.join(LocalStorageService.base_folder(), interview_id)
        os.makedirs(path, exist_ok=True)
        return path

    # ----------------------------------------------------------
    # Chunk save/merge
    # ----------------------------------------------------------
    @staticmethod
    def chunks_folder(interview_id: str, session_id: Optional[str] = None) -> str:
        folder = os.path.join(LocalStorageService.interview_folder(interview_id), "chunks")
        return os.path.join(folder, session_id) if session_id else folder

    @staticmethod
    def save_chunk(interview_id: str, blob_name: str, chunk_index: int, data: bytes,
                   session_id: Optional[str] = None) -> str:
        folder = LocalStorageService.chunks_folder(interview_id, session_id)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"chunk_{chunk_index:05d}.webm")
        # Rename into place so a retried upload never exposes a half-written chunk.
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
            f.write(data)
        os.replace(f.name, path)
        return path

    @staticmethod
    def merge_chunks(interview_id: str, blob_name: str, total_chunks: int,
                     session_id: Optional[str] = None) -> MergedFile:
        folder = LocalStorageService.interview_folder(interview_id)
        final_local = os.path.join(folder, os.path.basename(blob_name).replace(".webm", "_merged.mp4"))
        digest = hashlib.sha256()
        size = 0
        sources = []
        try:
            with open(final_local, "wb") as merged:
                for i in range(total_chunks):
                    name = f"chunk_{i:05d}.webm"
                    path = os.path.join(LocalStorageService.chunks_folder(interview_id, session_id), name)
                    if not os.path.exists(path):  # uploaded before chunks were namespaced by session
                        path = os.path.join(LocalStorageService.chunks_folder(interview_id), name)
                    with open(path, "rb") as c:
                        data = c.read()
                    merged.write(data)
                    digest.update(data)
                    size += len(data)
                    sources.append(path)
        except BaseException:
            os.remove(final_local)
            raise
        return MergedFile(final_local, size, digest.hexdigest(), sources)  # local path = uri for local

    # ----------------------------------------------------------
    # Deletion / listing
    # ----------------------------------------------------------
    @staticmethod
    def delete_chunks(paths: list) -> None:
        folders = set()
        for path in paths:
            folders.add(os.path.dirname(path))
            try:
                os.remove(path)
            except OSError:
                pass
        for folder in sorted(folders, key=len, reverse=True):
            try:
                os.rmdir(folder)  # only succeeds once empty
            except OSError:
                pass

    @staticmethod
    def reset_chunks(interview_id: str, session_id: str) -> None:
        shutil.rmtree(LocalStorageService.chunks_folder(interview_id, session_id), ignore_errors=True)
        legacy = LocalStorageService.chunks_folder(interview_id)
        if os.path.isdir(legacy):
            LocalStorageService.delete_chunks(
                [os.path.join(legacy, f) for f in os.listdir(legacy) if f.startswith("chunk_")])

    @staticmethod
    def delete_folder(prefix: str) -> None:
        base = LocalStorageService.base_folder()
        full = os.path.join(base, prefix)
        if os.path.isdir(full):
            shutil.rmtree(full, ignore_errors=True)

    @staticmethod
    def delete_file(interview_id: str, filename: str) -> bool:
        path = os.path.join(LocalStorageService.interview_folder(interview_id), filename)
        if os.path.isfile(path):
            os.remove(path)
            return True
        return False

    @staticmethod
    def list_files(interview_id: str) -> List[str]:
        folder = LocalStorageService.interview_folder(interview_id)
        if not os.path.isdir(folder):
            return []
        return [f for f in os.listdir(folder) if os.path.isfile(os.path.join(folder, f))]
    
    @staticmethod
    def list_all_files() -> List[str]:
        """List all files across all interviews under 'videos/'."""
        base_folder = "videos"
        if not os.path.isdir(base_folder):
            return []
        all_files = []
        # Walk recursively through all subdirectories under /videos
        for root, _, files in os.walk(base_folder):
            for f in files:
                if os.path.isfile(os.path.join(root, f)):
                    all_files.append(os.path.relpath(os.path.join(root, f), start=base_folder))
        return all_files

    # ----------------------------------------------------------
    # Download/upload helpers
    # ----------------------------------------------------------
    @staticmethod
    def open_file(interview_id: str, filename: str) -> str:
        """Absolute path of a stored file (send_file would resolve a relative one against the app)."""
        src = os.path.abspath(os.path.join(LocalStorageService.interview_folder(interview_id), filename))
        if not os.path.isfile(src):
            raise FileNotFoundError(filename)
        return src

    @staticmethod
    def upload_from_path(interview_id: str, local_path: str, dest_filename: str, content_type: str) -> str:
        dest = os.path.join(LocalStorageService.interview_folder(interview_id), dest_filename)
        shutil.copy2(local_path, dest)
        return dest
