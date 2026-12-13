import shutil
import tempfile
from pathlib import Path
from typing import List, Optional
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from processor import run_batch

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.post("/api/process-batch")
async def process_batch(
    business_name: str = Form(""),
    shipping_policy: str = Form("GSP_AUTO"),
    make: str = Form(...),
    model: str = Form(...),
    engine: Optional[str] = Form(None),
    files: List[UploadFile] = File(...),
):
    if not files:
        raise HTTPException(status_code=400, detail="No images uploaded.")

    job_dir = Path(tempfile.mkdtemp(prefix="msr_batch_"))
    input_dir = job_dir / "photos"
    input_dir.mkdir(parents=True, exist_ok=True)

    for idx, upload in enumerate(files):
        safe_name = f"{idx:04d}_{Path(upload.filename or 'photo.jpg').name}"
        dest = input_dir / safe_name
        with dest.open("wb") as out:
            shutil.copyfileobj(upload.file, out)

    csv_path = job_dir / "eBay_Scheduled_Listings_Upload.csv"
    try:
        run_batch(
            input_dir=input_dir,
            output_csv=csv_path,
            make=make,
            model=model,
            engine=engine,
            business_name=business_name,
            shipping_policy=shipping_policy,
            log_callback=print,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    return FileResponse(
        path=csv_path,
        media_type="text/csv",
        filename="eBay_Scheduled_Listings_Upload.csv",
    )
```[cite: 6]

* *Verification:* Save `server.py` alongside `processor.py` and `requirements.txt`, push them to GitHub, and create the Render Web Service with `/health` set as the health check path.

Once Render finishes deploying, open `https://<your-render-service>[.onrender.com/health](https://.onrender.com/health)` in your browser to confirm it returns `{"status":"ok"}`—then paste `https://<your-render-service>[.onrender.com/api/process-batch](https://.onrender.com/api/process-batch)` into `index.html` and test a batch.
