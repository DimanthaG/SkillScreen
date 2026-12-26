from faster_whisper import WhisperModel
from config import settings, logger
from typing import Dict
from services.model_registry import get_model


class TranscriptionService:
    """Handles audio transcription using Whisper"""
    
    def __init__(self):
        self.model = None
        self.device = settings.WHISPER_DEVICE
    
    def load_model(self):
        """Load Whisper model (lazy, shared by every instance in the process)"""
        if self.model is None:
            device, _, index = self.device.partition(":")
            compute_type = "float16" if device == "cuda" else "int8"
            
            def load():
                logger.info(f"Loading Whisper model: {settings.WHISPER_MODEL_SIZE}")
                logger.info(f"Using device: {self.device} ({compute_type})")
                model = WhisperModel(
                    settings.WHISPER_MODEL_SIZE,
                    device=device,
                    device_index=int(index or 0),
                    compute_type=compute_type,
                    cpu_threads=settings.WHISPER_CPU_THREADS,
                    num_workers=settings.WHISPER_NUM_WORKERS,
                    download_root=settings.MODEL_CACHE_DIR
                )
                logger.info("Whisper model loaded successfully")
                return model
            
            try:
                self.model = get_model(
                    ("whisper", "batch", settings.WHISPER_MODEL_SIZE, self.device, compute_type),
                    load
                )
            except Exception as e:
                logger.error(f"Failed to load Whisper model: {str(e)}")
                raise
    
    def transcribe(self, audio_path: str) -> Dict:
        """
        Transcribe audio file
        
        Args:
            audio_path: Path to audio file
        
        Returns:
            Dictionary with transcription results
        """
        try:
            # Load model if not already loaded
            self.load_model()
            
            logger.info(f"Transcribing audio: {audio_path}")
            
            # Transcribe with word-level timestamps.
            # beam_size/best_of of 1 match openai-whisper's transcribe() defaults
            # (greedy with temperature fallback); faster-whisper defaults to 5.
            # WhisperModel is safe to call from several threads.
            segment_iter, info = self.model.transcribe(
                audio_path,
                language="en",  # Force English for now
                word_timestamps=True,
                beam_size=1,
                best_of=1,
                vad_filter=False  # VAD would cut the silences filler/pause analysis measures
            )
            # The generator does the decoding as it is consumed
            segments = [self._segment_to_dict(i, s) for i, s in enumerate(segment_iter)]
            
            logger.info("Transcription completed successfully")
            
            # Extract word-level details
            words = []
            for segment in segments:
                for word in segment["words"]:
                    words.append({**word, "word": word["word"].strip()})
            
            return {
                "text": "".join(s["text"] for s in segments).strip(),
                "language": info.language or "en",
                "segments": segments,
                "words": words
            }
            
        except Exception as e:
            error_msg = f"Transcription error: {str(e)}"
            logger.error(error_msg)
            raise Exception(error_msg)
    
    @staticmethod
    def _segment_to_dict(index: int, segment) -> Dict:
        """Convert a faster-whisper segment to the openai-whisper dict shape"""
        # Plain floats: these values end up in JSON responses and JSONB columns
        return {
            "id": index,
            "seek": segment.seek,
            "start": float(segment.start),
            "end": float(segment.end),
            "text": segment.text,
            "tokens": list(segment.tokens),
            "temperature": float(segment.temperature),
            "avg_logprob": float(segment.avg_logprob),
            "compression_ratio": float(segment.compression_ratio),
            "no_speech_prob": float(segment.no_speech_prob),
            "words": [
                {
                    "word": word.word,
                    "start": float(word.start),
                    "end": float(word.end),
                    "probability": float(word.probability)
                }
                for word in (segment.words or [])
            ]
        }
    
    def get_word_count(self, text: str) -> int:
        """Count words in transcript"""
        return len(text.split())