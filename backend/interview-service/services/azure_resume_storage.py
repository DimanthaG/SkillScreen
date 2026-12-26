"""
Azure Blob Storage service for resume uploads
"""
import os
import re
import logging
from typing import Optional
from azure.storage.blob import BlobServiceClient, ContentSettings
from urllib.parse import urlparse, parse_qs

logger = logging.getLogger(__name__)

class AzureResumeStorage:
    """Azure Blob Storage service for storing resumes"""
    
    def __init__(self):
        # Parse the SAS URL to get container URL and SAS token
        sas_url = os.getenv("AZURE_RESUME_SAS_URL")
        if not sas_url:
            # Fail on first use, not here: candidates are still saved without an upload
            self._container_client = None
            return
        
        parsed_url = urlparse(sas_url)
        # Extract container name from path (e.g., "/resumes" -> "resumes")
        path_parts = [p for p in parsed_url.path.split('/') if p]
        self.container_name = path_parts[0] if path_parts else "resumes"
        self.account_url = f"{parsed_url.scheme}://{parsed_url.netloc}"
        self.sas_token = parsed_url.query
        
        # Create blob service client with SAS token
        self.blob_service_client = BlobServiceClient(
            account_url=self.account_url,
            credential=self.sas_token
        )
        self._container_client = self.blob_service_client.get_container_client(self.container_name)
    
    @property
    def container_client(self):
        if self._container_client is None:
            raise RuntimeError("AZURE_RESUME_SAS_URL is not set; resume storage is unavailable")
        return self._container_client
    
    def upload_resume(self, file_content: bytes, candidate_id: str, filename: str) -> str:
        """
        Upload resume to Azure Blob Storage
        
        Args:
            file_content: File content as bytes
            candidate_id: Candidate ID (UUID string)
            filename: Original filename
            
        Returns:
            Full URL to the uploaded blob
        """
        try:
            # Create blob name: resumes/{candidate_id}/{filename}
            blob_name = f"resumes/{candidate_id}/{filename}"
            
            # Get blob client
            blob_client = self.container_client.get_blob_client(blob_name)
            
            # Determine content type
            content_type = "application/pdf"
            if filename.lower().endswith('.docx'):
                content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            elif filename.lower().endswith('.doc'):
                content_type = "application/msword"
            
            # Upload blob
            blob_client.upload_blob(
                file_content,
                overwrite=True,
                content_settings=ContentSettings(content_type=content_type)
            )
            
            # Return full URL
            blob_url = blob_client.url
            logger.info(f"Uploaded resume to Azure: {blob_name}")
            return blob_url
            
        except Exception as e:
            logger.error(f"Error uploading resume to Azure: {redact_query(str(e))}")
            raise
    
    def get_resume_url(self, candidate_id: str, filename: str) -> str:
        """Get the URL for a resume blob"""
        blob_name = f"resumes/{candidate_id}/{filename}"
        blob_client = self.container_client.get_blob_client(blob_name)
        return blob_client.url
    
    def delete_resume(self, candidate_id: str, filename: str) -> bool:
        """Delete a resume from Azure Blob Storage"""
        try:
            blob_name = f"resumes/{candidate_id}/{filename}"
            blob_client = self.container_client.get_blob_client(blob_name)
            blob_client.delete_blob()
            logger.info(f"Deleted resume from Azure: {blob_name}")
            return True
        except Exception as e:
            logger.error(f"Error deleting resume from Azure: {redact_query(str(e))}")
            return False


def redact_query(text: str) -> str:
    """Hide URL query strings (they carry the SAS token) before logging"""
    return re.sub(r'\?[^\s\'"]+', '?<redacted>', text)
