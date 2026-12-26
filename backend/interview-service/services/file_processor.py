import os
import uuid
import zipfile
import tempfile
import shutil
from typing import List, Dict, Any, Optional
from pathlib import Path
import logging
from datetime import datetime
import aiofiles

logger = logging.getLogger(__name__)

class FileProcessor:
    """Handles file processing operations for resume uploads"""
    
    SUPPORTED_EXTENSIONS = {'.pdf', '.doc', '.docx'}
    MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
    MAX_ZIP_SIZE = 50 * 1024 * 1024   # 50MB
    MAX_ZIP_ENTRIES = 100
    
    def __init__(self, temp_dir: str = "temp/resumes"):
        self.temp_dir = Path(temp_dir)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
    
    def generate_upload_id(self) -> str:
        """Generate unique upload ID"""
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        # Suffix keeps uploads in the same second out of each other's directory
        return f"upload_{timestamp}_{uuid.uuid4().hex[:8]}"
    
    def create_upload_directory(self, upload_id: str) -> Path:
        """Create directory for upload"""
        upload_path = self.temp_dir / upload_id
        upload_path.mkdir(parents=True, exist_ok=True)
        return upload_path
    
    def unique_name(self, directory: Path, filename: str) -> str:
        """Base name of filename, suffixed if it is already taken in directory"""
        name = Path(filename).name
        stem, suffix = Path(name).stem, Path(name).suffix
        counter = 1
        while (directory / name).exists():
            name = f"{stem}_{counter}{suffix}"
            counter += 1
        return name
    
    def validate_file(self, filename: str, file_size: int) -> Dict[str, Any]:
        """Validate uploaded file"""
        result = {
            "valid": True,
            "error": None,
            "file_type": None
        }
        
        # Check file size
        if file_size > self.MAX_FILE_SIZE:
            result["valid"] = False
            result["error"] = f"File size {file_size} exceeds maximum allowed size {self.MAX_FILE_SIZE}"
            return result
        
        # Check file extension
        file_ext = Path(filename).suffix.lower()
        if file_ext == '.zip':
            result["file_type"] = "zip"
        elif file_ext in self.SUPPORTED_EXTENSIONS:
            result["file_type"] = "resume"
        else:
            result["valid"] = False
            result["error"] = f"Unsupported file type: {file_ext}. Supported types: {', '.join(self.SUPPORTED_EXTENSIONS)}, .zip"
        
        return result
    
    async def save_file(self, file_content: bytes, filename: str, upload_path: Path) -> Dict[str, Any]:
        """Save uploaded file to disk"""
        try:
            file_path = upload_path / filename
            
            # Write file content using async file operations
            async with aiofiles.open(file_path, 'wb') as f:
                await f.write(file_content)
            
            return {
                "success": True,
                "file_path": str(file_path),
                "url": f"/temp/resumes/{upload_path.name}/{filename}",
                "size": len(file_content)
            }
        except Exception as e:
            logger.error(f"Error saving file {filename}: {str(e)}")
            return {
                "success": False,
                "error": str(e)
            }
    
    def extract_zip_files(self, zip_path: Path, upload_path: Path) -> List[Dict[str, Any]]:
        """Extract files from ZIP archive"""
        extracted_files = []
        
        try:
            with zipfile.ZipFile(zip_path, 'r') as zip_ref:
                entries = [info for info in zip_ref.infolist() if not info.is_dir()]
                if len(entries) > self.MAX_ZIP_ENTRIES:
                    raise ValueError(f"ZIP contains more than {self.MAX_ZIP_ENTRIES} files")
                
                # Check total extracted size
                total_size = sum(info.file_size for info in entries)
                if total_size > self.MAX_ZIP_SIZE:
                    raise ValueError(f"ZIP contents exceed maximum size {self.MAX_ZIP_SIZE}")
                
                for file_info in entries:
                    parts = file_info.filename.replace('\\', '/').split('/')
                    filename = parts[-1]
                    
                    # Skip traversal/absolute names, hidden files and macOS metadata
                    if '..' in parts or parts[0] == '' or filename.startswith('.') or '__MACOSX' in parts:
                        continue
                    
                    # Only resume types are processed (nested ZIPs and other files are ignored)
                    if Path(filename).suffix.lower() not in self.SUPPORTED_EXTENSIONS:
                        continue
                    
                    # Check individual file size
                    if file_info.file_size > self.MAX_FILE_SIZE:
                        logger.warning(f"Skipping large file in ZIP: {file_info.filename}")
                        continue
                    
                    try:
                        extracted_content = zip_ref.read(file_info)
                        disk_name = self.unique_name(upload_path, filename)
                        extracted_path = upload_path / disk_name
                        with open(extracted_path, 'wb') as f:
                            f.write(extracted_content)
                    except Exception as e:
                        # A corrupt or encrypted member fails alone
                        logger.warning(f"Could not extract {file_info.filename}: {e}")
                        extracted_files.append({
                            "filename": filename,
                            "status": "failed",
                            "error": str(e),
                            "size": file_info.file_size,
                            "source": "zip"
                        })
                        continue
                    
                    extracted_files.append({
                        "filename": filename,
                        "file_path": str(extracted_path),
                        "url": f"/temp/resumes/{upload_path.name}/{disk_name}",
                        "size": file_info.file_size,
                        "status": "processed",
                        "source": "zip"
                    })
                    
        except Exception as e:
            logger.error(f"Error extracting ZIP file: {str(e)}")
            raise
        
        return extracted_files
    
    def cleanup_upload(self, upload_id: str) -> bool:
        """Clean up upload directory"""
        try:
            upload_path = self.temp_dir / upload_id
            if upload_path.exists():
                shutil.rmtree(upload_path)
                logger.info(f"Cleaned up upload directory: {upload_path}")
                return True
        except Exception as e:
            logger.error(f"Error cleaning up upload {upload_id}: {str(e)}")
        
        return False
