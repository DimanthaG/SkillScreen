import logging
import re
from concurrent.futures import ThreadPoolExecutor
from starlette.concurrency import run_in_threadpool
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
from pathlib import Path
import sys
import os
import uuid

from services.file_processor import FileProcessor
from services.text_extractor import TextExtractor
from services.email_extractor import EmailExtractor
from services.azure_resume_storage import AzureResumeStorage, redact_query
# Import local candidate service
from services.candidate_service import CandidateService

# Import database components
sys.path.append(os.path.join(os.path.dirname(__file__), '..', '..', 'common-service'))
from db import DBFactory

logger = logging.getLogger(__name__)

# Shared by all requests. Kept below DBFactory's pool_size of 5.
UPLOAD_WORKERS = 4
_upload_pool = ThreadPoolExecutor(max_workers=UPLOAD_WORKERS, thread_name_prefix="resume-upload")

# Common technical skills, matched as whole words and reported in this order
SKILL_KEYWORDS = [
    'python', 'java', 'javascript', 'typescript', 'react', 'angular', 'vue',
    'node.js', 'express', 'django', 'flask', 'fastapi', 'spring', 'laravel',
    'sql', 'postgresql', 'mysql', 'mongodb', 'redis', 'elasticsearch',
    'aws', 'azure', 'gcp', 'docker', 'kubernetes', 'terraform',
    'git', 'github', 'gitlab', 'jenkins', 'ci/cd', 'devops',
    'machine learning', 'ai', 'tensorflow', 'pytorch', 'scikit-learn',
    'html', 'css', 'bootstrap', 'tailwind', 'sass', 'less',
    'rest api', 'graphql', 'microservices', 'agile', 'scrum',
    'linux', 'unix', 'bash', 'powershell', 'shell scripting',
    'c++', 'c#', '.net', 'php', 'ruby', 'go', 'rust', 'swift',
    'android', 'ios', 'react native', 'flutter', 'xamarin'
]

# Other spellings that count as the same skill
_SKILL_PATTERNS = {
    'react': r'react(?:\.?js)?',
    'angular': r'angular(?:\.?js)?',
    'vue': r'vue(?:\.?js)?',
    'express': r'express(?:\.?js)?',
    'node.js': r'node\.?js',
    'go': r'go(?:lang)?',
    'rest api': r'rest(?:ful)? apis?',
}


def _compile_skill(skill: str) -> re.Pattern:
    body = _SKILL_PATTERNS.get(skill, re.escape(skill))
    if skill == '.net':
        # ".net", "ASP.NET" and "VB.NET", but not the end of "name@company.net"
        return re.compile(r'(?:(?<![\w.@-])|(?<=asp)|(?<=vb))\.net(?![a-z])')
    # Trailing digits are allowed so "Python3", "HTML5" and "C++17" still match
    end = r'(?![a-z_+#])' if skill in ('c++', 'c#') else r'(?![a-z_])'
    return re.compile(r'(?<![a-z0-9_])' + body + end)


_SKILL_REGEXES = [(skill, _compile_skill(skill)) for skill in SKILL_KEYWORDS]


class ResumeService:
    """Main service for handling resume uploads and processing"""
    
    def __init__(self):
        self.file_processor = FileProcessor()
        self.text_extractor = TextExtractor()
        self.email_extractor = EmailExtractor()
        self.azure_storage = AzureResumeStorage()
    
    
    async def process_resume_upload(self, files: List[Any], organization_id: str) -> Dict[str, Any]:
        """Process uploaded resume files"""
        try:
            # Generate upload ID and path
            upload_id = self.file_processor.generate_upload_id()
            upload_path = self.file_processor.create_upload_directory(upload_id)
            
            logger.info(f"Processing {len(files)} files for upload {upload_id}")
            
            # Read and save the uploads on the event loop, then do the blocking work in a thread
            staged_files = [await self._stage_file(file, upload_path) for file in files]
            processed_files, saved_candidates = await run_in_threadpool(
                self._process_staged_files, staged_files, upload_path, organization_id)
            
            # Prepare response data
            response_data = self._prepare_response_data(upload_id, files, processed_files, saved_candidates)
            
            return {
                "success": True,
                "data": response_data
            }
            
        except Exception as e:
            logger.error(f"Error processing resume upload: {str(e)}")
            return {
                "success": False,
                "error": str(e),
                "data": None
            }
    
    def _process_staged_files(self, staged_files, upload_path: Path, organization_id: str):
        """Parse saved files and save their candidates (blocking)"""
        processed_files = []
        
        # Parsing is pure Python (GIL bound) and takes milliseconds, so it stays serial
        for file_result, file_type in staged_files:
            if file_result["status"] == "failed":
                processed_files.append(file_result)
            elif file_type == "zip":
                processed_files.extend(self._process_zip_file(file_result, upload_path))
            else:
                processed_files.append(self._process_resume_file_sync(file_result, file_result["file_path"]))
        
        return processed_files, self._save_candidates_to_database(processed_files, organization_id)
    
    def _save_candidates_to_database(self, processed_files: List[Dict[str, Any]], organization_id: str) -> List[Dict[str, Any]]:
        """Save candidates to database"""
        logger.info(f"Checking {len(processed_files)} files for candidate saving...")
        
        # Rows are created one at a time in upload order, so the first of two
        # resumes with the same email is always the one that is kept
        created = []
        for file_result in processed_files:
            if self._should_save_candidate(file_result):
                candidate_data = self._prepare_candidate_data(file_result, organization_id)
                candidate = self._save_single_candidate(candidate_data, file_result)
                if candidate:
                    created.append((candidate, candidate_data, file_result))
        
        # Uploads and follow-up writes are independent; each call opens its own DB sessions
        list(_upload_pool.map(lambda item: self._finish_candidate(*item), created))
        
        return [candidate for candidate, _, _ in created]
    
    def _should_save_candidate(self, file_result: Dict[str, Any]) -> bool:
        """Check if a file result should be saved as a candidate"""
        return (file_result.get('status') == 'processed' and 
                file_result.get('extracted_name') and 
                file_result.get('extracted_emails'))
    
    def _prepare_candidate_data(self, file_result: Dict[str, Any], organization_id: str) -> Dict[str, Any]:
        """Prepare candidate data for database"""
        # Get extracted structured data
        skills = file_result.get('extracted_skills', [])
        experience = file_result.get('extracted_experience', [])
        education = file_result.get('extracted_education', [])
        projects = file_result.get('extracted_projects', [])
        
        return {
            'organization_id': organization_id,  # Use organization_id from request
            'full_name': file_result['extracted_name'],
            'email': file_result['extracted_emails'][0],  # Use first email
            'resume_url': file_result.get('url'),
            'phone': None,  # Could extract from resume text if needed
            'location': None,  # Could extract from resume text if needed
            'skills': skills if skills else None,  # Store as JSONB array
            'experience': experience if experience else None,  # Store as JSONB array
            'education': education if education else None,  # Store as JSONB array
            'projects': projects if projects else None  # Store as JSONB array
        }
    
    def _save_single_candidate(self, candidate_data: Dict[str, Any], file_result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Create the candidate row for one file"""
        logger.info(f"File: {file_result.get('filename')}, Status: {file_result.get('status')}, Name: {file_result.get('extracted_name')}, Emails: {file_result.get('extracted_emails')}")
        
        try:
            # CandidateService holds a DB session, so it is never shared
            result = CandidateService().create_candidate(candidate_data)
        except Exception as e:
            result = {"success": False, "error": str(e), "data": None}
        
        if result['success']:
            candidate_id = result['data']['id']
            file_result['id'] = candidate_id
            logger.info(f"Saved candidate: {file_result['extracted_name']} - {file_result['extracted_emails'][0]} with ID: {candidate_id}")
            return result['data']
        
        self._handle_candidate_save_error(result, file_result)
        return None
    
    def _finish_candidate(self, candidate: Dict[str, Any], candidate_data: Dict[str, Any], file_result: Dict[str, Any]) -> None:
        """Upload the resume to Azure and create the interview record"""
        candidate_id = candidate['id']
        
        # Upload resume to Azure Blob Storage
        try:
            file_content = file_result.get('file_content')
            filename = file_result.get('filename')
            
            if file_content and filename:
                azure_url = self.azure_storage.upload_resume(
                    file_content=file_content,
                    candidate_id=candidate_id,
                    filename=Path(filename).name
                )
                logger.info(f"Uploaded resume to Azure: {redact_query(azure_url)}")
                
                # Update candidate record with Azure URL
                self._update_candidate_resume_url(candidate_id, azure_url)
            else:
                logger.warning(f"No file content available for Azure upload for candidate {candidate_id}")
        except Exception as e:
            logger.error(f"Failed to upload resume to Azure for candidate {candidate_id}: {redact_query(str(e))}")
            # Don't fail the whole process if Azure upload fails
        
        # Create interview record automatically
        try:
            self._create_interview_for_candidate(candidate, candidate_data.get('organization_id'))
        except Exception as e:
            logger.error(f"Failed to create interview record for candidate {candidate_id}: {str(e)}")
            # Don't fail the whole process if interview creation fails
    
    def _update_candidate_resume_url(self, candidate_id: str, azure_url: str) -> None:
        """Update candidate record with Azure resume URL"""
        try:
            from repository.candidate_repository import CandidateRepository
            session = DBFactory.get_session()
            try:
                candidate_repo = CandidateRepository(session)
                candidate_repo.update_candidate(candidate_id, {'resume_url': azure_url})
                session.commit()
                logger.info(f"Updated candidate {candidate_id} with Azure resume URL")
            finally:
                session.close()
        except Exception as e:
            logger.error(f"Failed to update candidate resume URL: {redact_query(str(e))}")
    
    def _create_interview_for_candidate(self, candidate_data: Dict[str, Any], organization_id: Optional[str]) -> None:
        """Create an interview record automatically when a candidate is created"""
        try:
            from repository.interview_repository import InterviewRepository
            session = DBFactory.get_session()
            try:
                interview_repo = InterviewRepository(session)
                
                # Extract candidate_id - handle both dict with 'id' key and direct string
                candidate_id = candidate_data.get('id') if isinstance(candidate_data, dict) else str(candidate_data)
                if not candidate_id:
                    logger.warning("Cannot create interview: candidate ID is missing")
                    return
                
                # Ensure candidate_id is a string
                candidate_id = str(candidate_id)
                
                # Generate session_id
                timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                session_id = f"session_{timestamp}_{uuid.uuid4().hex[:8]}"
                
                # Create interview record matching the sample format
                interview_data = {
                    'organization_id': organization_id,
                    'candidate_id': candidate_id,
                    'status': 'scheduled',  # Start as scheduled
                    'mode': 'chat',  # Default mode
                    'scheduled_at': datetime.now(timezone.utc).isoformat(),
                    'settings': {
                        'difficulty': 'medium',
                        'session_id': session_id,
                        'max_questions': 15,
                        'interview_type': 'mixed',
                        'candidate_record_id': candidate_id,
                        'target_duration_minutes': 12
                    }
                }
                
                interview = interview_repo.create_interview(interview_data)
                session.commit()
                
                logger.info(f"Created interview record {interview.id} for candidate {candidate_id}")
            finally:
                session.close()
        except Exception as e:
            logger.error(f"Error creating interview record: {str(e)}")
            raise
    
    def _handle_candidate_save_error(self, result: Dict[str, Any], file_result: Dict[str, Any]) -> None:
        """Handle candidate save errors"""
        logger.warning(f"Failed to save candidate: {result['error']}")
        file_result['candidate_save_error'] = result['error']
        
        # Check if it's a unique constraint error
        if "Database constraint: Only one candidate per email address is allowed" in result['error']:
            file_result['status'] = 'duplicate_email'
            logger.info(f"Candidate with email {file_result['extracted_emails'][0]} already exists - marked as duplicate")
    
    def _prepare_response_data(self, upload_id: str, files: List[Any], processed_files: List[Dict[str, Any]], saved_candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Prepare response data"""
        # Strip out non-serializable / internal-only fields before returning to API
        safe_files: List[Dict[str, Any]] = []
        for f in processed_files:
            cleaned = dict(f)
            # Remove raw file bytes and local paths from API response
            cleaned.pop("file_content", None)
            cleaned.pop("file_path", None)
            safe_files.append(cleaned)

        return {
            "upload_id": upload_id,
            "status": "completed",
            "files_received": len(files),
            "files_processed": len(processed_files),
            "files": safe_files,
            "candidates_saved": len(saved_candidates),
            "timestamp": datetime.now().isoformat()
        }
    
    async def _stage_file(self, file: Any, upload_path: Path):
        """Read, validate and save one upload. Returns (file_result, file_type)"""
        file_content = b""
        try:
            filename = file.filename
            file_content = await file.read()
            
            logger.info(f"Processing file: {filename} ({len(file_content)} bytes)")
            
            # Validate file
            validation = self.file_processor.validate_file(filename, len(file_content))
            if not validation["valid"]:
                logger.warning(f"File validation failed for file: {validation['error']}")
                return {
                    "filename": filename,
                    "status": "failed",
                    "error": validation["error"],
                    "size": len(file_content)
                }, None
            
            # Save file (never outside upload_path, never over another upload)
            disk_name = self.file_processor.unique_name(upload_path, filename)
            save_result = await self.file_processor.save_file(file_content, disk_name, upload_path)
            if not save_result["success"]:
                logger.error(f"Failed to save file: {save_result['error']}")
                return {
                    "filename": filename,
                    "status": "failed",
                    "error": save_result["error"],
                    "size": len(file_content)
                }, None
            
            return {
                "filename": filename,
                "url": save_result["url"],
                "size": save_result["size"],
                "status": "processed",
                "file_content": file_content,  # Store for Azure upload
                "file_path": save_result["file_path"]  # Store local path
            }, validation["file_type"]
            
        except Exception as e:
            logger.error(f"Error processing file {file.filename}: {str(e)}")
            return {
                "filename": file.filename,
                "status": "failed",
                "error": str(e),
                "size": len(file_content)
            }, None
    
    def _process_zip_file(self, file_result: Dict[str, Any], upload_path: Path) -> List[Dict[str, Any]]:
        """Return one result per resume in the ZIP, or the ZIP's own result if there are none"""
        try:
            extracted_files = self.file_processor.extract_zip_files(Path(file_result["file_path"]), upload_path)
            
            processed_files = [
                f if f["status"] == "failed" else self._process_resume_file_sync(f, f["file_path"])
                for f in extracted_files
            ]
            
            return processed_files or [file_result]
            
        except Exception as e:
            logger.error(f"Error processing ZIP file: {str(e)}")
            file_result["status"] = "failed"
            file_result["error"] = str(e)
            return [file_result]
    
    def _process_resume_file_sync(self, file_result: Dict[str, Any], file_path: str) -> Dict[str, Any]:
        """Process individual resume file and extract information"""
        try:
            # Read file content if not already present (for Azure upload)
            if 'file_content' not in file_result and os.path.exists(file_path):
                with open(file_path, 'rb') as f:
                    file_result['file_content'] = f.read()
            
            # Extract text from file
            text_result = self.text_extractor.extract_text(file_path)
            
            if not text_result["success"]:
                file_result["status"] = "failed"
                file_result["error"] = text_result["error"]
                return file_result
            
            resume_text = text_result["text"]
            
            # Extract candidate information (name, email)
            candidate_info = self.email_extractor.extract_candidate_info(resume_text)
            
            # Extract structured data (skills, experience, education, projects)
            parsed_data = self._parse_resume_data(resume_text)
            
            # Update file result
            file_result.update({
                "extracted_emails": candidate_info["emails"],
                "extracted_name": candidate_info["name"],
                "email_count": candidate_info["email_count"],
                "extracted_skills": parsed_data.get("skills", []),
                "extracted_experience": parsed_data.get("experience", []),
                "extracted_education": parsed_data.get("education", []),
                "extracted_projects": parsed_data.get("projects", [])
            })
            
            logger.info(f"Processed {file_result['filename']}: "
                       f"emails={len(candidate_info['emails'])}, "
                       f"name={candidate_info['name']}, "
                       f"skills={len(parsed_data.get('skills', []))}, "
                       f"experience={len(parsed_data.get('experience', []))}")
            
            return file_result
            
        except Exception as e:
            logger.error(f"Error processing resume file {file_path}: {str(e)}")
            file_result["status"] = "failed"
            file_result["error"] = str(e)
            return file_result
    
    def _parse_resume_data(self, text: str) -> Dict[str, Any]:
        """Parse resume text to extract skills, experience, education, and projects"""
        result = {
            "skills": [],
            "experience": [],
            "education": [],
            "projects": []
        }
        
        text_lower = text.lower()
        
        # Extract skills (common technical skills)
        result["skills"] = [skill.title() for skill, regex in _SKILL_REGEXES if regex.search(text_lower)]
        
        # Extract experience (look for date patterns and job titles)
        experience_pattern = re.compile(
            r'(\d{4}|\w+\s+\d{4})\s*[-–]\s*(\d{4}|\w+\s+\d{4}|\bpresent\b|\bcurrent\b)',
            re.IGNORECASE
        )
        experience_matches = experience_pattern.findall(text)
        if experience_matches:
            result["experience"] = [{"period": f"{start} - {end}"} for start, end in experience_matches[:5]]
        
        # Extract education (look for degree keywords and institutions)
        education_keywords = ['bachelor', 'master', 'phd', 'doctorate', 'degree', 'diploma', 'certificate']
        education_section = []
        lines = text.split('\n')
        for i, line in enumerate(lines):
            line_lower = line.lower()
            if any(keyword in line_lower for keyword in education_keywords):
                # Try to get institution from nearby lines
                institution = ""
                if i + 1 < len(lines):
                    institution = lines[i + 1].strip()
                education_section.append({
                    "degree": line.strip(),
                    "institution": institution
                })
        result["education"] = education_section[:5]  # Limit to 5
        
        # Extract projects (look for "project" keyword)
        project_pattern = re.compile(r'(?:project|portfolio|work)[\s:]+(.+?)(?:\n|$)', re.IGNORECASE)
        project_matches = project_pattern.findall(text)
        if project_matches:
            result["projects"] = [{"name": match.strip()} for match in project_matches[:5]]
        
        return result
