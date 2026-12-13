"""Bounded, cancellable comparison jobs and immutable result downloads."""
from __future__ import annotations

import json
import base64
import os
import re
import threading
import time
import uuid
from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response, StreamingResponse
from astropy.io import fits

from . import detector_comparison as dc
from . import spherex_client as sx
from . import releases
from . import hosting
from . import research, pipeline
from . import library

router = APIRouter(prefix="/api/detector-comparison", tags=["detector comparison"])
_max_jobs = int(os.getenv("SPHEREX_MAX_COMPARISONS", "2"))
_pool = ThreadPoolExecutor(max_workers=_max_jobs, thread_name_prefix="six-detector")
_lock = threading.Lock()
_jobs = {}


def result_dir(job_id):
    if not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise HTTPException(404, "Comparison not found")
    return research.product_dir(sx.CACHE_DIR) / job_id


def _run(job_id, recipe, cancel):
    def progress(message, done, total):
        with _lock:
            _jobs[job_id].update(message=message, done=done, total=total)
    try:
        if cancel.is_set():
            raise dc.Cancelled()
        with _lock:
            _jobs[job_id]["status"] = "running"
        with pipeline.running(research.current.get(), research.launch.get(), _jobs[job_id]["run"]):
            result = dc.build(recipe, result_dir(job_id), progress, cancel)
        path = result_dir(job_id)
        # Publish only after all six slots in every epoch have been resolved.
        filename = 'overview.json' if research.view.get() else 'result.json'
        research.write_json(path / 'result.tmp', result)
        research.maintain_outputs(research.workspace())
        (path / 'result.tmp').replace(path / filename)
        if research.view.get():
            accepted = sum(row['status'] == 'accepted' for row in result.get('inputs', []))
            library.publish(research.workspace(), 'detectors', library.recipe_key('comparison', recipe.model_dump(mode='json')),
                            job_id, research.view.get(), accepted < result.get('n_selected', 0))
        with _lock:
            _jobs[job_id].update(status="complete", message="Comparison ready")
    except dc.Cancelled:
        with _lock:
            _jobs[job_id].update(status="cancelled", message="Cancelled")
    except Exception as exc:
        for name in ('overview.json', 'result.json', 'result.tmp'):
            (result_dir(job_id) / name).unlink(missing_ok=True)
        with _lock:
            _jobs[job_id].update(status="error", message=str(exc))
    finally:
        with _lock:
            job = _jobs.get(job_id)
            if job and "run" in job:
                job["metrics"] = job.pop("run").timings()
        (result_dir(job_id) / 'first-epoch.json').unlink(missing_ok=True)


def _run_guarded(job_id, recipe, cancel, lease):
    try:
        with research.source_scope():
            _run(job_id, recipe, cancel)
    finally:
        lease.release()
        research.release(research.workspace())
        research.maintain_outputs()


@router.post("", status_code=202)
def start_comparison(recipe: dc.Recipe):
    try:
        releases.collections(recipe.survey, recipe.release)
    except releases.RetiredReleaseError as exc:
        raise HTTPException(410, str(exc)) from exc
    hosting.validate_comparison(recipe)
    workspace = research.current.get()
    key = library.recipe_key('comparison', recipe.model_dump(mode='json')) if research.view.get() else None
    owner = str(workspace) if workspace else None
    lease = None
    job_id = None
    try:
        with _lock:
            if key:
                for existing_id, job in _jobs.items():
                    if (job.get("workspace") == owner and job.get("recipe_key") == key
                            and job["status"] in ("queued", "running") and not job["cancel"].is_set()
                            and job.get("refresh") == research.refresh.get()):
                        return {"job_id": existing_id, "status": job["status"]}
                if not research.refresh.get():
                    existing = library.lookup(workspace, 'detectors', key)
                    if existing and (result_dir(existing['product'])/'overview.json').is_file():
                        return {'job_id': existing['product'], 'status': 'complete'}
            lease = hosting.acquire()
            if sum(j["status"] in ("queued", "running") for j in _jobs.values()) >= _max_jobs:
                raise HTTPException(429, "The comparison server is busy; cancel a job or wait for completion")
            # Disk exports survive registry eviction and server restarts.
            terminal = [key for key, value in _jobs.items() if value["status"] not in ("queued", "running")]
            for finished_id in terminal[:-8]:
                _jobs.pop(finished_id)
            job_id, cancel = uuid.uuid4().hex, threading.Event()
            _jobs[job_id] = {"run": pipeline.Run(), "status": "queued", "message": "Queued", "done": 0, "total": 0, "cancel": cancel, "created": time.time(), "workspace": owner, "recipe_key": key, "refresh": research.refresh.get()}
            research.hold(research.workspace())
            try:
                _pool.submit(copy_context().run, _run_guarded, job_id, recipe, cancel, lease)
            except BaseException:
                del _jobs[job_id]
                research.release(research.workspace())
                raise
        return {"job_id": job_id, "status": "queued"}
    except BaseException:
        if job_id is not None:
            with _lock:
                _jobs.pop(job_id, None)
        if lease:
            lease.release()
        raise


@router.get("/{job_id}")
def comparison_status(job_id: str):
    path = result_dir(job_id)
    with _lock:
        job = _jobs.get(job_id)
        if job and job.get("workspace") == (str(research.current.get()) if research.current.get() else None):
            state = {key: value for key, value in job.items() if key not in ("cancel", "workspace", "recipe_key", "refresh", "run")}
            run = job.get("run")
            if run:
                state["metrics"] = run.timings()
                if run.visit and job["done"] and not job["cancel"].is_set():
                    state["live_visit"] = True
            if job["status"] == "running" and (path / "first-epoch.json").is_file():
                state["first_epoch_ready"] = True
            return {"job_id": job_id, **state}
    if (path / "result.json").is_file() or (path / 'overview.json').is_file():
        return {"job_id": job_id, "status": "complete", "message": "Comparison ready"}
    raise HTTPException(404, "Comparison not found")


@router.delete("/{job_id}")
def cancel_comparison(job_id: str):
    result_dir(job_id)
    with _lock:
        job = _jobs.get(job_id)
        if not job or job.get("workspace") != (str(research.current.get()) if research.current.get() else None):
            raise HTTPException(404, "Comparison not found")
        if job["status"] in ("queued", "running"):
            job["cancel"].set()
            job["message"] = "Cancelling after the current exposure finishes"
    return {"job_id": job_id, "status": "cancellation_requested"}


def _completed(job_id):
    path = result_dir(job_id)
    if not (path / "result.json").is_file() and not (path / 'overview.json').is_file():
        raise HTTPException(410, "Temporary comparison expired or is not complete. Refresh the target to rebuild it.")
    return path


def _first_epoch_path(job_id):
    path = result_dir(job_id) / "first-epoch.json"
    with _lock:
        job = _jobs.get(job_id)
        if (job and job["status"] == "running" and research.current.get()
                and job["workspace"] == str(research.current.get()) and not job["cancel"].is_set()):
            if path.is_file():
                return path
    return None


@router.get("/{job_id}/progress")
def comparison_progress(job_id: str, index: int | None = None, received_tiles: int = 0):
    with _lock:
        job = _jobs.get(job_id)
        if not (job and research.current.get() and job["workspace"] == str(research.current.get())):
            raise HTTPException(404, "Comparison not found")
        run = job.get("run")
        visit = run.visit if run and not job["cancel"].is_set() and job["status"] == "running" else None
    if not visit:
        return Response(status_code=204)
    return visit.snapshot(index, received_tiles)


@router.get("/{job_id}/first-epoch")
def first_epoch(job_id: str):
    path = _first_epoch_path(job_id)
    if path:
        try:
            return Response(path.read_bytes(), media_type="application/json")
        except FileNotFoundError:
            pass  # The complete result superseded this handoff.
    raise HTTPException(404, "First epoch not available separately")


@router.get("/{job_id}/result")
def comparison_result(job_id: str):
    path = _completed(job_id)
    overview = path / 'overview.json'
    if overview.is_file():
        if research.view.get():
            return research.retained_response(overview, overview.stat().st_mtime)
        return StreamingResponse(_full_result(path), media_type='application/json')
    return FileResponse(path / "result.json", media_type="application/json")


def _full_result(path):
    """Stream the legacy JSON contract, materializing at most one exposure's maps at a time."""
    def encode(value):
        return json.dumps(value, separators=(',', ':'), allow_nan=False)

    metadata = json.loads((path / 'overview.json').read_bytes())
    epochs = metadata.pop('epochs')
    yield encode(metadata)[:-1] + ',"epochs":['
    for pos, epoch in enumerate(epochs):
        samples = epoch.pop('spectra')
        epoch.pop('spectra_deferred', None)
        yield (',' if pos else '') + encode(epoch)[:-1] + ',"spectra":['
        if samples:
            with fits.open(path / f"spectrum-{epoch['index']}.fits", memmap=True) as hdus:
                for i, sample in enumerate(samples):
                    maps = {key: hdus[key.upper()].data[i].astype('<f4') for key in dc.spectrum.UNITS}
                    yield (',' if i else '') + encode({**sample, 'maps': dc.encode_maps(maps)})
        yield ']}'
    yield ']}'


@router.get('/{job_id}/spectra/{epoch}/cell/{index}')
def spectrum_cell(job_id: str, epoch: int, index: int):
    folder = result_dir(job_id) if epoch == 0 and _first_epoch_path(job_id) else _completed(job_id)
    path = folder / f'spectrum-{epoch}.fits'
    if epoch < 0 or index < 0 or not path.is_file():
        raise HTTPException(404, 'Spectrum cell unavailable')
    with fits.open(path, memmap=True) as hdus:
        if 'FLUX' not in hdus:
            raise HTTPException(404, 'Epoch contains no spectrum samples')
        count, height, width = hdus['FLUX'].shape
        if index >= height * width:
            raise HTTPException(422, 'Cell outside the output grid')
        top_row, col = divmod(index, width)
        # FITS rows run opposite to the north-up API display. Preserve the
        # exposure order, float32 bits and missing-value masks of encode_maps.
        maps = {}
        for key in dc.spectrum.UNITS:
            column = hdus[key.upper()].data[:, height - 1 - top_row, col].astype('<f4')
            maps[key] = {'dtype':'<f4', 'data_b64':base64.b64encode(column.tobytes()).decode('ascii')}
    return {'index':index, 'count':count, 'maps':maps}


@router.get("/{job_id}/manifest")
def comparison_manifest(job_id: str):
    return FileResponse(_completed(job_id) / "manifest.json", media_type="application/json", filename=f"spherex-comparison-{job_id[:8]}.json")


@router.get("/{job_id}/epochs/{epoch}.fits")
def comparison_fits(job_id: str, epoch: int):
    path = _completed(job_id) / f"epoch-{epoch}.fits"
    if epoch < 0 or not path.is_file():
        raise HTTPException(404, "Epoch not found")
    return FileResponse(path, media_type="application/fits", filename=f"spherex-{job_id[:8]}-epoch-{epoch + 1}.fits")


@router.get("/{job_id}/spectra/{epoch}.fits")
def comparison_spectrum_fits(job_id: str, epoch: int):
    path = _completed(job_id) / f"spectrum-{epoch}.fits"
    if epoch < 0 or not path.is_file():
        raise HTTPException(404, "Spectrum epoch not found")
    return FileResponse(path, media_type="application/fits", filename=f"spherex-{job_id[:8]}-spectrum-{epoch + 1}.fits")
