import json
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile as StarletteUploadFile

from agents.gap_agent import run_gap_finder
from agents.orchestrator import run_agent_turn, stream_agent_turn
from agents.plagiarism import run_plagiarism_check, split_into_chunks
from agents.remediate import (
    build_clean_text,
    export_clean_document,
    prepare_scan_document,
    remediate_scan,
    scan_store,
)
from agents.state import create_default_session_store
from tools.papers import extract_uploaded_draft

app = FastAPI(title="Research Gap & Plagiarism Agent (Beta)", version="0.1.0")
session_store = create_default_session_store()

STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Lock down to your frontend URL before deploying
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_no_cache_for_ui(request: Request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "no-cache")
    return response


@app.get("/", include_in_schema=False)
def serve_home():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


class GapRequest(BaseModel):
    topic: str = Field(..., min_length=5, examples=["Federated learning for edge IoT anomaly detection"])
    year_from: int = Field(default=2022, ge=2000, le=2026)
    max_papers: int = Field(default=15, ge=3, le=25)
    publishers: list[str] = Field(default=["ieee", "springer", "elsevier"])


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/find-gaps")
async def find_gaps(req: GapRequest):
    try:
        return await run_gap_finder(
            req.topic,
            year_from=req.year_from,
            max_papers=req.max_papers,
            publishers=req.publishers,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class RemediateRequest(BaseModel):
    scan_id: str = Field(..., min_length=4)
    intensity: Literal["balanced", "deep"] = "balanced"
    chunk_indices: list[int] | None = None


class ExportCleanRequest(BaseModel):
    scan_id: str = Field(..., min_length=4)
    edits: dict[int, str] = Field(default_factory=dict)
    export_format: Literal["docx", "txt", "md", "text"] = "docx"


@app.post("/check-plagiarism")
async def check_plagiarism(file: UploadFile = File(...)):
    try:
        file_bytes = await file.read()
        filename = file.filename or "draft.txt"
        scan = prepare_scan_document(filename, file_bytes)
        result = await run_plagiarism_check(scan.body_text)
        if not result.get("error"):
            scan.scan_result = result
            await scan_store.put(scan)
            result["scan_id"] = scan.scan_id
            result["source_format"] = scan.ext.lstrip(".")
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/remediate-plagiarism")
async def remediate_plagiarism(req: RemediateRequest):
    scan = await scan_store.get(req.scan_id)
    if not scan:
        raise HTTPException(
            status_code=404,
            detail="Scan session expired or not found. Please re-run Originality check on your file.",
        )
    try:
        return await remediate_scan(
            scan,
            intensity=req.intensity,
            chunk_indices=req.chunk_indices,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/export-clean-document")
async def export_clean(req: ExportCleanRequest):
    scan = await scan_store.get(req.scan_id)
    if not scan:
        raise HTTPException(
            status_code=404,
            detail="Scan session expired or not found. Please re-run Originality check on your file.",
        )
    try:
        if req.export_format == "text":
            return {"clean_text": build_clean_text(scan, req.edits)}
        out_bytes, media_type, dl_name = export_clean_document(
            scan,
            req.edits,
            export_format=req.export_format,
        )
        safe_name = dl_name.replace('"', "").replace("\n", "").replace("\r", "")
        return Response(
            content=out_bytes,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


async def _parse_agent_request(request: Request) -> tuple[str | None, str, str | None, bytes | None]:
    """Parses either JSON or multipart/form-data for /agent/chat and /agent/stream."""
    content_type = (request.headers.get("content-type") or "").lower()
    session_id: str | None = None
    message = ""
    filename: str | None = None
    file_bytes: bytes | None = None

    if "multipart/form-data" in content_type:
        form = await request.form()
        raw_sid = form.get("session_id")
        session_id = str(raw_sid).strip() if raw_sid else None
        raw_msg = form.get("message")
        message = str(raw_msg).strip() if raw_msg else ""
        upload = form.get("file")
        if isinstance(upload, (UploadFile, StarletteUploadFile)) and upload.filename:
            filename = upload.filename
            file_bytes = await upload.read()
    else:
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON request body.")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Request body must be a JSON object.")
        raw_sid = body.get("session_id")
        session_id = str(raw_sid).strip() if raw_sid else None
        message = str(body.get("message") or "").strip()

    if not message and file_bytes:
        message = "Inspect the attached manuscript and check it for overlap and related citations."
    if not message:
        raise HTTPException(status_code=400, detail="Field 'message' is required.")

    return session_id, message, filename, file_bytes


async def _prepare_agent_session(request: Request):
    session_id, message, filename, file_bytes = await _parse_agent_request(request)
    session = await session_store.get_or_create(session_id)

    if filename and file_bytes is not None:
        try:
            draft_text = extract_uploaded_draft(filename, file_bytes)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        chunks = split_into_chunks(draft_text)[:40]
        if not chunks:
            raise HTTPException(status_code=400, detail="Uploaded draft text is too short to analyze.")
        session.set_draft(filename, chunks)
        await session_store.save(session)

    return session, message


def _format_sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/agent/chat")
async def agent_chat(request: Request):
    """Autonomous research agent turn (JSON response). Accepts JSON or multipart/form-data."""
    session, message = await _prepare_agent_session(request)
    try:
        result = await run_agent_turn(message, session)
        await session_store.save(session)
        return result
    except Exception as e:
        await session_store.save(session)
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/agent/stream")
async def agent_stream(request: Request):
    """Autonomous research agent turn with Server-Sent Events (SSE) progress streaming."""
    session, message = await _prepare_agent_session(request)

    async def event_generator():
        try:
            async for event_name, payload in stream_agent_turn(message, session):
                yield _format_sse(event_name, payload)
        finally:
            await session_store.save(session)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.delete("/agent/sessions/{session_id}")
async def clear_agent_session(session_id: str):
    deleted = await session_store.delete(session_id)
    return {"deleted": deleted, "session_id": session_id}