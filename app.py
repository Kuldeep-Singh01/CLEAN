"""
CLEAN — Document Layer Studio Server (FastAPI + SQLite + Uvicorn Launcher)

Place `app.py`, `CLEAN_UI.html`, and `NANO_BANANA_Code.py` in the same folder,
then simply run:

    python app.py

Everything starts automatically: SQLite initializes (storing both your persistent
UI settings/API key and run history), FastAPI serves CLEAN Studio at
http://127.0.0.1:8000, and your browser opens automatically.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import io
import json
import os
import re
import sqlite3
import threading
import uuid
import webbrowser
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field

import nano_banana_code as pipeline

# ===================== RUNTIME PATHS =====================
BASE_DIR = Path(__file__).resolve().parent
UI_FILE = BASE_DIR / "clean_studio_UI.html"
DB_PATH = BASE_DIR / "clean_studio.db"
STORAGE_DIR = BASE_DIR / "storage"
INPUTS_DIR = STORAGE_DIR / "inputs"
OUTPUTS_DIR = STORAGE_DIR / "outputs"

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB safety cap
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000

# Initial seed values inserted into SQLite only on first boot; editable & persisted via UI
INITIAL_SETTINGS: dict[str, Any] = {
    "apiKey": "",
    "apiVersion": "v1beta",
    "model": "gemini-nano-banana-3",
    "imageSize": "2K",
    "maxInputSide": 2048,
    "maxRetries": 2,
    "outputCount": 3,
    "overwriteExisting": False,
    "theme": "light",
    "mcpUrl": "",
    "systemPrompt": (
        "Isolate ALL intentional document content onto a transparent alpha channel: "
        "printed and handwritten text, signatures, marginalia, date stamps, coats of arms, "
        "crests, emblems, symbols, official seals, circular and revenue stamps, logos, "
        "woodcuts, photographs, dividing rules, tables, borders, and drop-cap initials. "
        "Completely remove ONLY background and degradation noise: paper grain, microfilm "
        "speckles, ink blotches, mold stains, dark shadows, reverse-page bleed-through, "
        "scratches, fold creases, scan lines, and dark scanner edges. "
        "Preserve exact original letterforms, artwork details, and pixel-exact alignment. "
        "Never invent or alter unreadable details."
    ),
}


# ===================== SQLITE DATABASE LAYER =====================
def _get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> None:
    """Creates SQLite tables, indexes, and seeds initial settings if absent."""
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    INPUTS_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)

    now_utc = datetime.now(timezone.utc).isoformat()
    with _get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS history_runs (
                id TEXT PRIMARY KEY,
                run_number INTEGER NOT NULL,
                tab TEXT NOT NULL,
                title TEXT NOT NULL,
                dims TEXT NOT NULL,
                width INTEGER NOT NULL,
                height INTEGER NOT NULL,
                model TEXT NOT NULL,
                image_size TEXT NOT NULL,
                prompt TEXT NOT NULL,
                input_rel_path TEXT NOT NULL,
                preview_rel_path TEXT NOT NULL,
                cache_key TEXT NOT NULL,
                cache_hit INTEGER NOT NULL DEFAULT 0,
                elapsed_ms INTEGER NOT NULL DEFAULT 0,
                display_date TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS history_layers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                layer_index INTEGER NOT NULL,
                label TEXT NOT NULL,
                suffix TEXT NOT NULL,
                checker INTEGER NOT NULL DEFAULT 0,
                rel_path TEXT NOT NULL,
                FOREIGN KEY (run_id) REFERENCES history_runs(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_history_runs_created
                ON history_runs(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_history_runs_cache_key
                ON history_runs(cache_key);
            CREATE INDEX IF NOT EXISTS idx_history_layers_run
                ON history_layers(run_id, layer_index);
            """
        )

        # Seed missing keys once so SQLite is the single source of truth
        for key, value in INITIAL_SETTINGS.items():
            conn.execute(
                """
                INSERT OR IGNORE INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                """,
                (key, json.dumps(value), now_utc),
            )


def _to_media_url(rel_path: str) -> str:
    clean = rel_path.replace("\\", "/").lstrip("/")
    return f"/media/{clean}"


def _format_display_date(dt: datetime | None = None) -> str:
    now = dt or datetime.now()
    return now.strftime("%d %b %Y")


def _serialize_run(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    layer_rows = conn.execute(
        """
        SELECT layer_index, label, suffix, checker, rel_path
        FROM history_layers
        WHERE run_id = ?
        ORDER BY layer_index ASC
        """,
        (row["id"],),
    ).fetchall()

    layers = [
        {
            "index": lr["layer_index"],
            "label": lr["label"],
            "suffix": lr["suffix"],
            "checker": bool(lr["checker"]),
            "src": _to_media_url(lr["rel_path"]),
            "filter": "none",
        }
        for lr in layer_rows
    ]

    return {
        "id": row["id"],
        "runNumber": row["run_number"],
        "tab": row["tab"],
        "title": row["title"],
        "dims": row["dims"],
        "width": row["width"],
        "height": row["height"],
        "model": row["model"],
        "imageSize": row["image_size"],
        "prompt": row["prompt"],
        "date": row["display_date"],
        "createdAt": row["created_at"],
        "cacheHit": bool(row["cache_hit"]),
        "elapsedMs": row["elapsed_ms"],
        "inputSrc": _to_media_url(row["input_rel_path"]),
        "src": _to_media_url(row["preview_rel_path"]),
        "layers": layers,
    }


def db_list_history(limit: int = 24) -> list[dict[str, Any]]:
    capped = max(1, min(100, int(limit)))
    with _get_db() as conn:
        rows = conn.execute(
            """
            SELECT * FROM history_runs
            ORDER BY run_number DESC, created_at DESC
            LIMIT ?
            """,
            (capped,),
        ).fetchall()
        return [_serialize_run(conn, r) for r in rows]


def db_get_run(run_id: str) -> dict[str, Any] | None:
    with _get_db() as conn:
        row = conn.execute(
            "SELECT * FROM history_runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        if not row:
            return None
        return _serialize_run(conn, row)


def db_save_run(
    *,
    title: str,
    dims: str,
    width: int,
    height: int,
    model: str,
    image_size: str,
    prompt: str,
    input_rel_path: str,
    layers: list[dict[str, Any]],
    cache_key: str,
    cache_hit: bool,
    elapsed_ms: int,
) -> dict[str, Any]:
    now_utc = datetime.now(timezone.utc).isoformat()
    display_date = _format_display_date()
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    preview_rel = layers[0]["rel_path"] if layers else input_rel_path

    with _get_db() as conn:
        next_num_row = conn.execute(
            "SELECT COALESCE(MAX(run_number), 0) + 1 AS next_num FROM history_runs"
        ).fetchone()
        run_number = int(next_num_row["next_num"])
        tab_prefix = str(run_number).zfill(2)
        tab = f"{tab_prefix} / RUN"
        clean_title = (title or "").strip() or f"Render {tab_prefix}"

        conn.execute(
            """
            INSERT INTO history_runs (
                id, run_number, tab, title, dims, width, height, model,
                image_size, prompt, input_rel_path, preview_rel_path,
                cache_key, cache_hit, elapsed_ms, display_date, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                run_number,
                tab,
                clean_title[:48],
                dims,
                width,
                height,
                model,
                image_size,
                prompt,
                input_rel_path,
                preview_rel,
                cache_key,
                1 if cache_hit else 0,
                elapsed_ms,
                display_date,
                now_utc,
            ),
        )

        for layer in layers:
            conn.execute(
                """
                INSERT INTO history_layers (
                    run_id, layer_index, label, suffix, checker, rel_path
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    int(layer["index"]),
                    str(layer["label"]),
                    str(layer["suffix"]),
                    1 if layer.get("checker") else 0,
                    str(layer["rel_path"]),
                ),
            )

        row = conn.execute("SELECT * FROM history_runs WHERE id = ?", (run_id,)).fetchone()
        return _serialize_run(conn, row)


def db_delete_run(run_id: str) -> bool:
    with _get_db() as conn:
        row = conn.execute(
            "SELECT input_rel_path FROM history_runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        if not row:
            return False

        layer_rows = conn.execute(
            "SELECT rel_path FROM history_layers WHERE run_id = ?",
            (run_id,),
        ).fetchall()
        candidate_paths = {row["input_rel_path"]} | {lr["rel_path"] for lr in layer_rows}

        conn.execute("DELETE FROM history_runs WHERE id = ?", (run_id,))

        # Remove disk files only if no remaining history record references them
        for rel in candidate_paths:
            still_in_runs = conn.execute(
                "SELECT 1 FROM history_runs WHERE input_rel_path = ? OR preview_rel_path = ? LIMIT 1",
                (rel, rel),
            ).fetchone()
            still_in_layers = conn.execute(
                "SELECT 1 FROM history_layers WHERE rel_path = ? LIMIT 1",
                (rel,),
            ).fetchone()
            if not still_in_runs and not still_in_layers:
                target = (STORAGE_DIR / rel).resolve()
                if STORAGE_DIR.resolve() in target.parents and target.is_file():
                    try:
                        target.unlink()
                    except OSError:
                        pass
        return True


def db_get_settings() -> dict[str, Any]:
    merged = dict(INITIAL_SETTINGS)
    with _get_db() as conn:
        rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
        for r in rows:
            if r["key"] in merged:
                try:
                    merged[r["key"]] = json.loads(r["value"])
                except json.JSONDecodeError:
                    merged[r["key"]] = r["value"]
    return merged


def db_save_settings(payload: dict[str, Any]) -> dict[str, Any]:
    now_utc = datetime.now(timezone.utc).isoformat()
    with _get_db() as conn:
        for key, value in payload.items():
            if key in INITIAL_SETTINGS and value is not None:
                conn.execute(
                    """
                    INSERT INTO app_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (key, json.dumps(value), now_utc),
                )
    return db_get_settings()


# ===================== INPUT HELPERS =====================
DATA_URL_RE = re.compile(r"^data:image/[a-zA-Z0-9.+-]+;base64,(.+)$", re.DOTALL)


def _load_image_bytes(file_bytes: bytes | None, image_data_url: str | None) -> tuple[bytes, str]:
    """Resolves uploaded file bytes, base64 data URL, or existing /media/... asset into raw bytes."""
    if file_bytes:
        if len(file_bytes) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Image exceeds 25 MB upload limit.")
        return file_bytes, "upload"

    if not image_data_url or not image_data_url.strip():
        raise HTTPException(status_code=400, detail="Provide an image file or image_data_url.")

    raw = image_data_url.strip()

    match = DATA_URL_RE.match(raw)
    if match:
        try:
            decoded = base64.b64decode(match.group(1), validate=False)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid base64 image payload.") from exc
        if len(decoded) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Image exceeds 25 MB upload limit.")
        return decoded, "data_url"

    parsed_path = urlparse(raw).path
    if parsed_path.startswith("/media/"):
        rel = parsed_path[len("/media/"):].lstrip("/")
        target = (STORAGE_DIR / rel).resolve()
        if STORAGE_DIR.resolve() not in target.parents or not target.is_file():
            raise HTTPException(status_code=404, detail="Referenced media image not found.")
        return target.read_bytes(), target.stem

    raise HTTPException(status_code=400, detail="Unsupported image source format.")


def _save_input_to_storage(image_bytes: bytes) -> str:
    """Stores deduplicated input image on disk under storage/inputs/ and returns relative path."""
    digest = hashlib.sha256(image_bytes).hexdigest()[:16]
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            fmt = (img.format or "PNG").upper()
            ext = ".jpg" if fmt in ("JPEG", "JPG") else ".webp" if fmt == "WEBP" else ".png"
            out_path = INPUTS_DIR / f"{digest}{ext}"
            if not out_path.exists():
                out_path.write_bytes(image_bytes)
            return out_path.relative_to(STORAGE_DIR).as_posix()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Uploaded data is not a valid image.") from exc


# ===================== SCHEMAS =====================
class SettingsPayload(BaseModel):
    apiKey: str | None = None
    apiVersion: str | None = None
    model: str | None = None
    imageSize: str | None = None
    maxInputSide: int | None = Field(default=None, ge=256, le=8192)
    maxRetries: int | None = Field(default=None, ge=0, le=10)
    outputCount: int | None = Field(default=None, ge=1, le=12)
    overwriteExisting: bool | None = None
    theme: str | None = None
    mcpUrl: str | None = None
    systemPrompt: str | None = None


# ===================== FASTAPI APPLICATION =====================
@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="CLEAN — Document Layer Studio API",
    version="1.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

STORAGE_DIR.mkdir(parents=True, exist_ok=True)
INPUTS_DIR.mkdir(parents=True, exist_ok=True)
OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/media", StaticFiles(directory=str(STORAGE_DIR)), name="media")


@app.get("/", response_class=HTMLResponse)
async def serve_ui():
    if not UI_FILE.is_file():
        raise HTTPException(
            status_code=404,
            detail=f"UI file not found at {UI_FILE}. Place CLEAN_UI.html next to app.py.",
        )
    return FileResponse(UI_FILE, media_type="text/html")


@app.get("/api/health")
async def get_health():
    with _get_db() as conn:
        count = conn.execute("SELECT COUNT(*) FROM history_runs").fetchone()[0]
    saved = db_get_settings()
    return {
        "status": "ok",
        "database": DB_PATH.name,
        "historyCount": int(count),
        "hasApiKey": bool(str(saved.get("apiKey", "")).strip()),
    }


@app.get("/api/settings")
async def get_settings():
    saved = db_get_settings()
    return {
        "settings": saved,
        "hasApiKey": bool(str(saved.get("apiKey", "")).strip()),
    }


@app.put("/api/settings")
async def update_settings(payload: SettingsPayload):
    saved = db_save_settings(payload.model_dump(exclude_none=True))
    return {
        "settings": saved,
        "hasApiKey": bool(str(saved.get("apiKey", "")).strip()),
    }


@app.get("/api/history")
async def list_history(limit: int = Query(default=24, ge=1, le=100)):
    items = db_list_history(limit=limit)
    return {"items": items, "count": len(items)}


@app.get("/api/history/{run_id}")
async def get_history_item(run_id: str):
    item = db_get_run(run_id)
    if not item:
        raise HTTPException(status_code=404, detail="History run not found.")
    return item


@app.delete("/api/history/{run_id}")
async def delete_history_item(run_id: str):
    deleted = db_delete_run(run_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="History run not found.")
    return {"deleted": True, "id": run_id}


@app.post("/api/process")
async def process_document(
    file: UploadFile | None = File(default=None),
    image_data_url: str | None = Form(default=None),
    title: str = Form(default=""),
    prompt: str | None = Form(default=None),
    model: str | None = Form(default=None),
    api_version: str | None = Form(default=None),
    image_size: str | None = Form(default=None),
    max_input_side: int | None = Form(default=None),
    max_retries: int | None = Form(default=None),
    output_count: int | None = Form(default=None),
    overwrite_existing: bool | None = Form(default=None),
    api_key: str | None = Form(default=None),
):
    raw_file_bytes = await file.read() if file is not None else None
    image_bytes, fallback_name = _load_image_bytes(raw_file_bytes, image_data_url)

    # Load persisted UI settings from SQLite as the single source of truth,
    # allowing explicit per-run form overrides when provided.
    saved = db_get_settings()
    resolved_key = (api_key if (api_key and api_key.strip()) else str(saved.get("apiKey", ""))).strip()
    if not resolved_key:
        raise HTTPException(
            status_code=400,
            detail="API key is not set. Open Settings, enter your API key, and click Save.",
        )

    cfg = pipeline.PipelineConfig(
        api_key=resolved_key,
        api_version=(api_version or str(saved.get("apiVersion", "v1beta"))).strip() or "v1beta",
        model=(model or str(saved.get("model", "gemini-nano-banana-3"))).strip(),
        image_size=(image_size or str(saved.get("imageSize", "2K"))).strip(),
        max_input_side=max(256, min(8192, int(max_input_side if max_input_side is not None else saved.get("maxInputSide", 2048)))),
        max_retries=max(0, min(10, int(max_retries if max_retries is not None else saved.get("maxRetries", 2)))),
        overwrite_existing=bool(overwrite_existing if overwrite_existing is not None else saved.get("overwriteExisting", False)),
        output_count=max(1, min(3, int(output_count if output_count is not None else saved.get("outputCount", 3)))),
        prompt=(prompt if (prompt and prompt.strip()) else str(saved.get("systemPrompt", ""))).strip(),
    )

    input_rel_path = await asyncio.to_thread(_save_input_to_storage, image_bytes)

    try:
        result = await asyncio.to_thread(
            pipeline.run_pipeline_on_bytes,
            image_bytes,
            OUTPUTS_DIR,
            cfg,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Pipeline failed: {exc}") from exc

    stored_layers = [
        {
            "index": layer["index"],
            "label": layer["label"],
            "suffix": layer["suffix"],
            "checker": layer["checker"],
            "rel_path": Path(layer["path"]).relative_to(STORAGE_DIR).as_posix(),
        }
        for layer in result["layers"]
    ]

    derived_title = title.strip()
    if not derived_title and file and file.filename:
        derived_title = Path(file.filename).stem
    if not derived_title and fallback_name not in ("upload", "data_url"):
        derived_title = fallback_name

    entry = await asyncio.to_thread(
        db_save_run,
        title=derived_title,
        dims=result["dims"],
        width=result["width"],
        height=result["height"],
        model=result["model"],
        image_size=result["image_size"],
        prompt=result["prompt"],
        input_rel_path=input_rel_path,
        layers=stored_layers,
        cache_key=result["cache_key"],
        cache_hit=result["cache_hit"],
        elapsed_ms=result["elapsed_ms"],
    )

    return {
        "run": entry,
        "cacheHit": result["cache_hit"],
        "elapsedMs": result["elapsed_ms"],
    }


# ===================== SINGLE-COMMAND LAUNCHER =====================
def _open_browser_later(url: str, delay_sec: float = 1.2) -> None:
    def _target() -> None:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    timer = threading.Timer(delay_sec, _target)
    timer.daemon = True
    timer.start()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run CLEAN — Document Layer Studio")
    parser.add_argument("--host", default=os.environ.get("CLEAN_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(os.environ.get("CLEAN_PORT", DEFAULT_PORT)))
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open the web browser")
    args = parser.parse_args()

    init_db()
    url = f"http://{args.host}:{args.port}"
    print("=" * 60)
    print("  CLEAN — Document Layer Studio")
    print(f"  UI & API : {url}")
    print(f"  Database : {DB_PATH}")
    print(f"  Storage  : {STORAGE_DIR}")
    print("=" * 60)

    if not args.no_browser and os.environ.get("CLEAN_NO_BROWSER") != "1":
        _open_browser_later(url)

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()