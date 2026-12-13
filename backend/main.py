import asyncio
import logging
import shutil
import uuid
from pathlib import Path
from typing import Dict

from fastapi import FastAPI, UploadFile, File, BackgroundTasks, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool

if __package__:
    from .converter import convert_jp2_to_pyramidal_tiff, convert_jp2_to_jpeg
else:
    from converter import convert_jp2_to_pyramidal_tiff, convert_jp2_to_jpeg

logging.basicConfig(level=logging.INFO)
app = FastAPI()
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"],
)

tasks: Dict[str, Dict] = {}
UPLOAD_DIR = Path("uploads")
OUTPUT_DIR = Path("outputs")
UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)
# Queue one decoder at a time without occupying idle worker threads.
conversion_slot = asyncio.Semaphore(1)


def process_conversion(task_id: str, input_path: str, format_type: str):
    try:
        tasks[task_id]["status"] = "processing"
        output_filename = f"{task_id}.{format_type}"
        output_path = OUTPUT_DIR / output_filename
        if format_type in ("tiff", "tif"):
            convert_jp2_to_pyramidal_tiff(input_path, str(output_path))
        elif format_type in ("jpeg", "jpg"):
            convert_jp2_to_jpeg(input_path, str(output_path))
        else:
            raise ValueError("Unsupported format")
        tasks[task_id]["result_file"] = output_filename
        tasks[task_id]["status"] = "completed"
    except Exception as exc:
        tasks[task_id]["error"] = str(exc)
        tasks[task_id]["status"] = "failed"
    finally:
        try:
            Path(input_path).unlink(missing_ok=True)
        except OSError:
            logging.exception("Could not remove uploaded file %s", task_id)


async def queued_conversion(task_id: str, input_path: str, format_type: str):
    async with conversion_slot:
        await run_in_threadpool(process_conversion, task_id, input_path, format_type)


def save_upload(upload, path):
    with open(path, "wb") as buffer:
        shutil.copyfileobj(upload, buffer, length=1024*1024)


@app.post("/api/convert")
async def convert_image(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    format: str = "tiff"
):
    try:
        suffix = Path(file.filename or "").suffix.lower()
        if suffix not in (".jp2", ".j2k", ".jpf"):
            return JSONResponse(status_code=400, content={"message":
                "Invalid file type. Only JP2 files are supported."})
        format = format.lower()
        if format not in ("tiff", "tif", "jpeg", "jpg"):
            return JSONResponse(status_code=400, content={"message": "Unsupported format."})
        task_id = str(uuid.uuid4())
        input_path = UPLOAD_DIR / f"{task_id}{suffix}"
        try:
            await run_in_threadpool(save_upload, file.file, input_path)
        except OSError:
            input_path.unlink(missing_ok=True)
            return JSONResponse(status_code=500, content={"message":
                "Could not save upload. Check available disk space."})
    finally:
        await file.close()

    tasks[task_id] = {
        "status": "pending", "filename": file.filename, "target_format": format,
    }
    background_tasks.add_task(queued_conversion, task_id, str(input_path), format)
    return {"task_id": task_id, "status": "pending"}


@app.get("/api/status/{task_id}")
async def get_status(task_id: str):
    task = tasks.get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@app.get("/api/download/{task_id}")
async def download_image(task_id: str):
    task = tasks.get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if task["status"] != "completed":
        raise HTTPException(status_code=400, detail="Conversion not finished")
    path = OUTPUT_DIR / task["result_file"]
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Output file not found")
    return FileResponse(path, filename=f"converted_{task['result_file']}")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000, workers=1)
