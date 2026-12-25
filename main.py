from pathlib import Path
from typing import Optional

from fastapi import FastAPI
from fastapi.responses import FileResponse
from pydantic import BaseModel

from agents import MODEL_NAME, run_build_pipeline

app = FastAPI(title="AppCraft — Agentic AI App Builder")
STATIC_DIR = Path(__file__).parent / "static"


class BuildRequest(BaseModel):
    prompt: str
    existing_html: Optional[str] = None
    existing_plan: Optional[dict] = None


@app.get("/")
def home():
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/health")
def health():
    return {"status": "ok", "model": MODEL_NAME}


@app.post("/api/build")
def build_app(req: BuildRequest):
    return run_build_pipeline(
        prompt=req.prompt,
        existing_html=req.existing_html,
        existing_plan=req.existing_plan,
    )