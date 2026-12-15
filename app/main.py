import os
import secrets
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

from app.recorder import RECORDINGS_ROOT, SkyroomRecorderManager

app = FastAPI(title="Skyroom Auto Recorder")
manager = SkyroomRecorderManager()
security = HTTPBasic(auto_error=False)

PANEL_PASSWORD = os.getenv("PANEL_PASSWORD", "").strip()
STATIC_DIR = Path(__file__).parent / "static"


def verify_auth(credentials: HTTPBasicCredentials = Depends(security)) -> None:
    if not PANEL_PASSWORD:
        return
    if not credentials or not secrets.compare_digest(credentials.password, PANEL_PASSWORD):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="نیاز به ورود رمز عبور پنل",
            headers={"WWW-Authenticate": "Basic"},
        )


class StartRequest(BaseModel):
    url: str = Field(..., min_length=5)
    title: str = Field(default="")
    guest_name: str = Field(default="مهمان")
    segment_minutes: int = Field(default=60, ge=1, le=240)


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(verify_auth)])
async def index():
    html_file = STATIC_DIR / "index.html"
    return HTMLResponse(html_file.read_text(encoding="utf-8"))


@app.get("/api/sessions", dependencies=[Depends(verify_auth)])
async def list_sessions():
    return {"sessions": manager.get_sessions()}


@app.post("/api/sessions/start", dependencies=[Depends(verify_auth)])
async def start_session(req: StartRequest):
    meta = await manager.start_session(
        url=req.url,
        title=req.title,
        guest_name=req.guest_name,
        segment_minutes=req.segment_minutes,
    )
    return {"session": meta}


@app.post("/api/sessions/{session_id}/stop", dependencies=[Depends(verify_auth)])
async def stop_session(session_id: str):
    try:
        meta = await manager.stop_session(session_id)
        return {"session": meta}
    except KeyError:
        raise HTTPException(status_code=404, detail="جلسه پیدا نشد")


@app.delete("/api/sessions/{session_id}", dependencies=[Depends(verify_auth)])
async def delete_session(session_id: str):
    await manager.delete_session(session_id)
    return {"ok": True}


@app.get("/api/sessions/{session_id}/preview", dependencies=[Depends(verify_auth)])
async def get_preview(session_id: str):
    preview_path = RECORDINGS_ROOT / session_id / "preview.jpg"
    if not preview_path.exists():
        raise HTTPException(status_code=404, detail="پیش‌نمایش موجود نیست")
    return FileResponse(preview_path, media_type="image/jpeg")


@app.get("/api/files/{session_id}/{filename}", dependencies=[Depends(verify_auth)])
async def download_file(session_id: str, filename: str):
    safe_name = Path(filename).name
    file_path = RECORDINGS_ROOT / session_id / safe_name
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="فایل پیدا نشد")
    return FileResponse(
        path=file_path,
        filename=f"{session_id}_{safe_name}",
        media_type="application/octet-stream",
    )
