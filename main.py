from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from agents.gap_agent import run_gap_finder
from agents.plagiarism import run_plagiarism_check
from tools.papers import extract_uploaded_draft

app = FastAPI(title="Research Gap & Plagiarism Agent (Beta)", version="0.1.0")

STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Lock down to your frontend URL before deploying
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/", include_in_schema=False)
def serve_home():
    return FileResponse(STATIC_DIR / "index.html")


class GapRequest(BaseModel):
    topic: str = Field(..., min_length=5, example="Federated learning for edge IoT anomaly detection")
    year_from: int = Field(default=2022, ge=2000, le=2026)
    max_papers: int = Field(default=10, ge=3, le=20)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/find-gaps")
async def find_gaps(req: GapRequest):
    try:
        return await run_gap_finder(req.topic, year_from=req.year_from, max_papers=req.max_papers)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/check-plagiarism")
async def check_plagiarism(file: UploadFile = File(...)):
    try:
        file_bytes = await file.read()
        draft_text = extract_uploaded_draft(file.filename or "draft.txt", file_bytes)
        return await run_plagiarism_check(draft_text)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))