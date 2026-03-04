from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel
from typing import Optional, List
import sqlite3
import os
import subprocess
import socket
import time
import shutil
import logging
import yaml
import json
from datetime import datetime
from pathlib import Path
from contextlib import contextmanager

app = FastAPI()

# ── Config from env ───────────────────────────────────────────────────────────

INBOX        = Path(os.getenv("BOLTZ_INBOX",   "/jobs/inbox"))
RESULTS      = Path(os.getenv("BOLTZ_RESULTS", "/jobs/results"))
LOGS         = Path(os.getenv("BOLTZ_LOGS",    "/jobs/logs"))
DB_PATH      = "/jobs/boltz.db"
PC_MAC       = os.getenv("PC_MAC",      "AA:BB:CC:DD:EE:FF")
PC_IP        = os.getenv("PC_IP",       "192.168.1.100")
PC_USER      = os.getenv("PC_USER",     "max")
PC_SSH_PORT  = int(os.getenv("PC_SSH_PORT", "22"))
PC_WORKDIR   = os.getenv("PC_WORKDIR",  "/home/max/boltz-jobs")
BOOT_TIMEOUT = int(os.getenv("BOOT_TIMEOUT", "120"))
JOB_TIMEOUT  = int(os.getenv("JOB_TIMEOUT",  "3600"))
COPYPARTY_RESULTS_URL = os.getenv("COPYPARTY_RESULTS_URL", "")

for p in [INBOX, RESULTS, LOGS]:
    p.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOGS / "api.log"),
        logging.StreamHandler()
    ]
)
log = logging.getLogger(__name__)

# ── Database ──────────────────────────────────────────────────────────────────

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id        TEXT PRIMARY KEY,
                name      TEXT NOT NULL,
                type      TEXT NOT NULL,
                status    TEXT NOT NULL DEFAULT 'queued',
                created   TEXT NOT NULL,
                updated   TEXT NOT NULL,
                log       TEXT DEFAULT '',
                yaml      TEXT DEFAULT ''
            )
        """)
        conn.commit()

@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()

def update_job(job_id, **kwargs):
    kwargs["updated"] = datetime.utcnow().isoformat()
    sets = ", ".join(f"{k}=?" for k in kwargs)
    vals = list(kwargs.values()) + [job_id]
    with get_db() as conn:
        conn.execute(f"UPDATE jobs SET {sets} WHERE id=?", vals)
        conn.commit()

def append_log(job_id, msg):
    log.info(f"[{job_id}] {msg}")
    with get_db() as conn:
        row = conn.execute("SELECT log FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row:
            current = row["log"] or ""
            new_log = current + f"[{datetime.utcnow().strftime('%H:%M:%S')}] {msg}\n"
            conn.execute("UPDATE jobs SET log=?, updated=? WHERE id=?",
                        (new_log, datetime.utcnow().isoformat(), job_id))
            conn.commit()

# ── Models ────────────────────────────────────────────────────────────────────

class ProteinChain(BaseModel):
    ids: List[str]
    sequence: str
    msa: Optional[str] = None

class LigandChain(BaseModel):
    ids: List[str]
    smiles: Optional[str] = None
    ccd: Optional[str] = None

class JobRequest(BaseModel):
    name: str
    job_type: str  # protein | protein_ligand | multimer | affinity
    proteins: List[ProteinChain]
    ligands: Optional[List[LigandChain]] = None
    affinity_binder: Optional[str] = None  # chain ID of binder for affinity

# ── YAML builder ──────────────────────────────────────────────────────────────

def build_yaml(req: JobRequest) -> str:
    doc = {"version": 1, "sequences": []}

    for p in req.proteins:
        entry = {"protein": {"id": p.ids if len(p.ids) > 1 else p.ids[0], "sequence": p.sequence}}
        if p.msa:
            entry["protein"]["msa"] = p.msa
        doc["sequences"].append(entry)

    if req.ligands:
        for lig in req.ligands:
            entry = {"ligand": {"id": lig.ids if len(lig.ids) > 1 else lig.ids[0]}}
            if lig.smiles:
                entry["ligand"]["smiles"] = lig.smiles
            elif lig.ccd:
                entry["ligand"]["ccd"] = lig.ccd
            doc["sequences"].append(entry)

    if req.affinity_binder:
        doc["properties"] = [{"affinity": {"binder": req.affinity_binder}}]

    return yaml.dump(doc, default_flow_style=False, allow_unicode=True)

# ── SSH / WoL helpers ─────────────────────────────────────────────────────────

def wake_pc(job_id):
    append_log(job_id, f"Sending WoL to {PC_MAC}...")
    subprocess.run(["wakeonlan", PC_MAC], check=True)

def wait_for_ssh(job_id, timeout=120):
    append_log(job_id, f"Waiting for {PC_IP} to come online...")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((PC_IP, PC_SSH_PORT), timeout=3):
                append_log(job_id, "3090 is online.")
                return True
        except (OSError, ConnectionRefusedError):
            time.sleep(5)
    return False

def ssh_run(cmd, check=True):
    return subprocess.run([
        "ssh", "-o", "StrictHostKeyChecking=no",
        "-o", "ConnectTimeout=10",
        "-p", str(PC_SSH_PORT),
        f"{PC_USER}@{PC_IP}", cmd
    ], capture_output=True, text=True, check=check)

def scp_to(local, remote):
    subprocess.run([
        "scp", "-P", str(PC_SSH_PORT),
        "-o", "StrictHostKeyChecking=no",
        str(local), f"{PC_USER}@{PC_IP}:{remote}"
    ], check=True)

def rsync_from(remote_dir, local_dir):
    subprocess.run([
        "rsync", "-avz",
        "-e", f"ssh -p {PC_SSH_PORT} -o StrictHostKeyChecking=no",
        f"{PC_USER}@{PC_IP}:{remote_dir}/",
        str(local_dir) + "/"
    ], check=True)

# ── Pipeline runner ───────────────────────────────────────────────────────────

def run_job(job_id: str, yaml_content: str, job_name: str):
    remote = f"{PC_WORKDIR}/{job_id}"
    result_dir = RESULTS / job_id
    result_dir.mkdir(parents=True, exist_ok=True)
    yaml_file = INBOX / f"{job_id}.yaml"

    try:
        update_job(job_id, status="waking")
        yaml_file.write_text(yaml_content)

        wake_pc(job_id)
        if not wait_for_ssh(job_id, BOOT_TIMEOUT):
            raise TimeoutError("3090 did not come online in time")
        time.sleep(5)

        update_job(job_id, status="running")
        append_log(job_id, "Setting up remote directory...")
        ssh_run(f"mkdir -p {remote}")

        append_log(job_id, "Copying input to 3090...")
        scp_to(yaml_file, f"{remote}/input.yaml")

        append_log(job_id, "Running Boltz prediction...")
        boltz_cmd = (
            f"cd {remote} && "
            f"boltz predict input.yaml "
            f"--out_dir {remote}/output "
            f"--accelerator gpu --devices 1"
        )
        result = ssh_run(boltz_cmd, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"Boltz failed:\n{result.stderr}")

        append_log(job_id, "Syncing results back...")
        rsync_from(f"{remote}/output", result_dir)

        ssh_run(f"rm -rf {remote}", check=False)
        yaml_file.unlink(missing_ok=True)

        (result_dir / "DONE.txt").write_text(
            f"Job: {job_id}\nName: {job_name}\nCompleted: {datetime.utcnow().isoformat()}\n"
        )
        update_job(job_id, status="done")
        append_log(job_id, "Done.")

    except Exception as e:
        err = str(e)
        log.error(f"Job {job_id} failed: {err}")
        (result_dir / "ERROR.txt").write_text(err)
        update_job(job_id, status="failed")
        append_log(job_id, f"FAILED: {err}")

# ── Routes ────────────────────────────────────────────────────────────────────

@app.post("/api/jobs")
async def create_job(req: JobRequest, bg: BackgroundTasks):
    job_id = datetime.utcnow().strftime("%Y%m%d_%H%M%S") + "_" + req.name.replace(" ", "_")[:20]
    yaml_content = build_yaml(req)
    now = datetime.utcnow().isoformat()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO jobs (id, name, type, status, created, updated, yaml) VALUES (?,?,?,?,?,?,?)",
            (job_id, req.name, req.job_type, "queued", now, now, yaml_content)
        )
        conn.commit()
    bg.add_task(run_job, job_id, yaml_content, req.name)
    return {"job_id": job_id, "yaml": yaml_content}

@app.get("/api/jobs")
def list_jobs():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM jobs ORDER BY created DESC").fetchall()
    return [dict(r) for r in rows]

@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Job not found")
    return dict(row)

@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str):
    with get_db() as conn:
        conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        conn.commit()
    return {"deleted": job_id}

@app.get("/api/preview-yaml")
def preview_yaml(req: JobRequest):
    return {"yaml": build_yaml(req)}

@app.post("/api/preview-yaml")
def preview_yaml_post(req: JobRequest):
    return {"yaml": build_yaml(req)}

@app.get("/api/config")
def get_config():
    return {"copyparty_results_url": COPYPARTY_RESULTS_URL}

app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/")
def index():
    return FileResponse("static/index.html")

@app.on_event("startup")
def startup():
    init_db()
