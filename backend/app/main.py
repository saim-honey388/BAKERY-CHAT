#!/usr/bin/env python3
"""
Main FastAPI application for the bakery chatbot.
"""

from fastapi import FastAPI, HTTPException, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from typing import List, Dict, Any, Optional
from fastapi.staticfiles import StaticFiles
import uuid
import os
import openai
import tempfile

from .config import Config
from .preprocess import Preprocessor
from .session import SessionManager
from .embed import EmbeddingClient
from .retrieval import HybridRetriever
from .rerank import Reranker
from .prompt_builder import PromptBuilder
from .generate import GenerationClient
from .postprocess import Postprocessor
from .controller import Controller, AGENT_MAP
from .geo_util import GeoUtil

# Local STT (faster-whisper)
try:
    from faster_whisper import WhisperModel  # type: ignore
except Exception:
    WhisperModel = None  # type: ignore

# Initialize FastAPI app
app = FastAPI(
    title="Bakery Chatbot API",
    description="RAG-based chatbot for bakery information",
    version="1.0.0"
)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # In production, specify your frontend domain
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Initialize components
preprocessor = Preprocessor()
session_manager = SessionManager()
# embed_client = EmbeddingClient()  # Not used directly in API
retriever = HybridRetriever()
reranker = Reranker()
prompt_builder = PromptBuilder()
gen_client = GenerationClient()
postprocessor = Postprocessor()
controller = Controller()
geo_util = GeoUtil(contact_email=os.getenv("CONTACT_EMAIL", "support@example.com"))

# Initialize local Whisper model if configured
local_whisper_model = None
if Config.USE_LOCAL_STT and WhisperModel is not None:
    try:
        local_whisper_model = WhisperModel(
            model_size_or_path=Config.WHISPER_LOCAL_MODEL,
            device=Config.WHISPER_DEVICE,
            compute_type=Config.WHISPER_COMPUTE_TYPE,
        )
        print(f"[STT] Loaded local faster-whisper model: {Config.WHISPER_LOCAL_MODEL} on {Config.WHISPER_DEVICE} ({Config.WHISPER_COMPUTE_TYPE})")
    except Exception as e:
        print(f"[STT] Failed to load local faster-whisper model: {e}. Will fall back to OpenAI if available.")
        local_whisper_model = None

class QueryRequest(BaseModel):
    """Request model for chat queries."""
    session_id: str
    query: str

class QueryResponse(BaseModel):
    """Response model for chat queries."""
    session_id: str
    response: str
    citations: List[Dict[str, str]]

class SessionCreateRequest(BaseModel):
    """Request model for session creation."""
    session_id: Optional[str] = None

class SessionCreateResponse(BaseModel):
    """Response model for session creation."""
    session_id: str
    created: bool
    cart_state: Dict[str, Any]

class GeoSearchRequest(BaseModel):
    raw_address: str
    branch_city_hint: str | None = None

class GeoSearchResponse(BaseModel):
    candidates: List[Dict[str, Any]]

class GeoReverseRequest(BaseModel):
    lat: float
    lon: float

class GeoReverseResponse(BaseModel):
    address: Dict[str, Any]

class GeoDistanceRequest(BaseModel):
    branch_name: str
    dest_lat: float
    dest_lon: float

class GeoDistanceResponse(BaseModel):
    branch_coords: Dict[str, Any] | None
    distance_km: float | None

class STTResponse(BaseModel):
    text: str
    confidence: float | None = None

@app.get("/")
async def root():
    """Root endpoint."""
    return FileResponse(os.path.join(static_files_path, "chat.html"))

@app.post("/geo/search", response_model=GeoSearchResponse)
async def geo_search(req: GeoSearchRequest):
    try:
        q = req.raw_address or ""
        if req.branch_city_hint and req.branch_city_hint.lower() not in q.lower():
            q = f"{q}, {req.branch_city_hint}"
        if "pakistan" not in q.lower():
            q = f"{q}, Pakistan"
        results = geo_util.geocode(q)
        return GeoSearchResponse(candidates=results)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"geo_search failed: {e}")

@app.post("/geo/reverse", response_model=GeoReverseResponse)
async def geo_reverse(req: GeoReverseRequest):
    try:
        addr = geo_util.reverse(req.lat, req.lon)
        return GeoReverseResponse(address=addr)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"geo_reverse failed: {e}")

@app.post("/geo/distance", response_model=GeoDistanceResponse)
async def geo_distance(req: GeoDistanceRequest):
    try:
        res = geo_util.distance_from_branch(req.branch_name, float(req.dest_lat), float(req.dest_lon))
        if not res:
            return GeoDistanceResponse(branch_coords=None, distance_km=None)
        return GeoDistanceResponse(branch_coords=res.get('branch_coords'), distance_km=res.get('distance_km'))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"geo_distance failed: {e}")

@app.post("/stt", response_model=STTResponse)
async def speech_to_text(audio_file: UploadFile = File(...)):
    """
    Convert speech to text using local faster-whisper if configured, otherwise OpenAI Whisper API.
    """
    try:
        # Validate file type (basic check)
        if not audio_file.content_type or not audio_file.content_type.startswith('audio/'):
            raise HTTPException(status_code=400, detail="File must be an audio file")

        # Save uploaded file temporarily
        with tempfile.NamedTemporaryFile(delete=False, suffix=".webm") as temp_file:
            content = await audio_file.read()
            temp_file.write(content)
            temp_file_path = temp_file.name

        try:
            # Prefer local faster-whisper if available
            if Config.USE_LOCAL_STT and local_whisper_model is not None:
                try:
                    # Determine language: auto or explicit
                    lang = None if Config.WHISPER_LANGUAGE in ("auto", "", None) else Config.WHISPER_LANGUAGE
                    segments, info = local_whisper_model.transcribe(
                        temp_file_path,
                        language=lang,
                        vad_filter=Config.WHISPER_VAD,
                        beam_size=Config.WHISPER_BEAM_SIZE,
                        initial_prompt=(Config.WHISPER_INITIAL_PROMPT or None),
                    )
                    text_parts = []
                    for seg in segments:
                        text_parts.append(seg.text)
                    text = " ".join(text_parts).strip()
                    return STTResponse(text=text, confidence=None)
                except Exception as le:
                    print(f"[STT] Local faster-whisper failed: {le}. Falling back to OpenAI if available.")
                    # fall through to OpenAI

            # Fallback: OpenAI Whisper API
            openai_api_key = os.getenv("OPENAI_API_KEY")
            if not openai_api_key:
                raise HTTPException(status_code=500, detail="No local STT available and OPENAI_API_KEY not configured")

            client = openai.OpenAI(api_key=openai_api_key)
            with open(temp_file_path, "rb") as audio_file_obj:
                transcript = client.audio.transcriptions.create(
                    model="whisper-1",
                    file=audio_file_obj,
                    language="en",
                    response_format="verbose_json"
                )
            text = transcript.text
            confidence = getattr(transcript, 'confidence', None)
            return STTResponse(text=text, confidence=confidence)

        finally:
            # Clean up temporary file
            try:
                os.unlink(temp_file_path)
            except Exception:
                pass

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Speech-to-text failed: {str(e)}")

@app.post("/session", response_model=SessionCreateResponse)
async def create_session(request: SessionCreateRequest):
    """
    Create a new chat session.
    
    Args:
        request: Session creation request
        
    Returns:
        Session creation response
    """
    # Generate session ID if not provided
    session_id = request.session_id or str(uuid.uuid4())
    
    # Create session
    created = session_manager.create_session(session_id)
    # Include initial cart state from OrderAgent
    try:
        order_agent = AGENT_MAP.get("order")
        cart_state = order_agent.get_cart_state(session_id) if order_agent else {"has_cart": False}
    except Exception:
        cart_state = {"has_cart": False}
    
    return SessionCreateResponse(session_id=session_id, created=created, cart_state=cart_state)

@app.post("/query", response_model=QueryResponse)
async def query_chatbot(request: QueryRequest):
    """
    Process a chat query using the Controller orchestration.
    """
    try:
        print(f"DEBUG: Controller handling query for session {request.session_id}: {request.query}", flush=True)
        # Decide whether to call the LLM: prefer explicit USE_LLM env var, else require a non-test GEMINI_API_KEY
        use_llm_env = os.getenv("USE_LLM", "false").lower() in ("1", "true", "yes")
        gemini_key = Config.GEMINI_API_KEY
        has_real_key = bool(gemini_key) and gemini_key not in ("test", "dev")
        call_llm = use_llm_env or has_real_key
        result = controller.handle_query(request.session_id, request.query, skip_llm=not call_llm)

        response_text = result.get("response", "")
        citations = result.get("citations", [])

        # Add assistant message to session (controller already does this, but keep idempotent)
        try:
            session_manager.add_message(request.session_id, "assistant", response_text)
        except Exception:
            pass

        return QueryResponse(session_id=request.session_id, response=response_text, citations=citations)

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error processing query: {str(e)}")

@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "healthy"}

# Serve static files from frontend/public
static_files_path = os.path.join(os.path.dirname(__file__), "..", "..", "frontend", "public")
if os.path.exists(static_files_path):
    app.mount("/", StaticFiles(directory=static_files_path, html=True), name="static")

if __name__ == "__main__":
    import uvicorn
    # Bind to loopback so browsers treat it as localhost (geolocation allowed over HTTP)
    uvicorn.run(app, host="127.0.0.1", port=8000)