"""SPHERExView backend: Wiseview-style blink viewer for SPHEREx data.

Endpoints
---------
GET /api/health                    -- liveness check
GET /api/cutouts                   -- cutouts around a position (unordered)
GET /api/epoch-stack               -- time-ordered cutout stack, ready for blinking
GET /api/coadd                     -- per-detector CO-ADD stacks (mixed-lambda)
GET /api/wise-stack                -- unWISE epoch stack (WiseView service)
POST /api/spectra/submit           -- submit an IRSA spectrophotometry job
GET /api/spectra/status/{job_id}   -- poll the job (UWS phase)
GET /api/spectra/table/{job_id}    -- flattened per-exposure spectrum (JSON)
GET /api/spectra/download/{job_id} -- result in votable / csv / json
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Optional, Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from astropy.time import Time
from astropy.io import fits

from . import coadd as cx
from . import releases
from . import hosting, pipeline
from . import research
from . import batching
from . import imaging
from . import spectra_client as spx
from . import spherex_client as sx
from . import wise_client as wc
from .comparison_api import router as comparison_router

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("spherex-wiseview")

STATIC_DIR = os.environ.get(
    "SPHEREX_STATIC_DIR",
    os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "static")),
)
os.makedirs(os.path.join(STATIC_DIR, "cutouts"), exist_ok=True)

@asynccontextmanager
async def lifespan(app):
    await asyncio.to_thread(research.maintenance, True)
    async def clean():
        while True:
            await asyncio.sleep(60)
            try:
                await asyncio.to_thread(research.maintenance)
            except Exception:
                log.exception("Cache maintenance failed")
    task = asyncio.create_task(clean())
    try:
        yield
    finally:
        task.cancel()
        try: await task
        except asyncio.CancelledError: pass


app = FastAPI(title="SPHERExView", version="0.4.0", lifespan=lifespan)
app.include_router(comparison_router)
app.include_router(research.router)
app.add_middleware(research.ResearchMiddleware)
app.add_middleware(hosting.PublicAdmissionMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin for origin in os.getenv("SPHEREX_CORS_ORIGINS", "*").split(",") if origin],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/capacity")
def processing_capacity():
    return hosting.capacity()


def _build_stack(
    ra: float,
    dec: float,
    radius_arcsec: float,
    survey: str,
    band: Optional[str],
    limit: int,
    release: str = "all",
):
    try:
        releases.collections(survey, release)
    except releases.RetiredReleaseError as exc:
        raise HTTPException(410, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    radius_deg = radius_arcsec / 3600.0
    try:
        images = sx.query_releases(ra, dec, radius_deg=radius_deg, survey=survey, release=release, band=band)
    except Exception as exc:  # network / service errors
        log.exception("SIA2 query failed")
        raise HTTPException(502, f"SIA2 query failed: {exc}") from exc

    # Time-sort for blinking; images with no timestamp go last.
    images.sort(key=lambda im: (im.mjd_mid is None, im.mjd_mid or 0.0))

    size_arcsec = 2 * radius_arcsec

    @research.source_reader
    def fetch_one(im: sx.SpherexImage):
        """Download + reproject one cutout, or return a recorded exclusion.

        Never raises: ANY failure on a single frame (transient 503, broken
        chunked transfer, corrupt FITS, WCS trouble) skips that frame
        instead of turning the whole request into a 500.
        """
        # Request a cutout ~45% larger than the display field: SPHEREx
        # exposures are rotated by arbitrary spacecraft roll angles, so the
        # north-up reprojection below needs extra margin to fill the
        # requested FoV without blank corners.
        cutout_url = sx.get_cutout_url(im.access_url, ra, dec, size_arcsec * 1.45)
        def failure(reason):
            return {"failure": {"obs_id": im.obs_id, "access_url": im.access_url, "reason": reason}}
        try:
            fits_path = sx.download_cutout(cutout_url)
            with fits.open(fits_path) as hdul:
                release_meta = releases.fits_provenance(hdul, releases.product_release(im.access_url, im.survey))
        except research.CacheCapacityError:
            raise
        except sx.CutoutNoOverlapError:
            # Footprint matched the cone search but does not contain the
            # exact position (SPHEREx footprints are elongated/rotated).
            return failure("no_overlap")
        except sx.CutoutDownloadError as exc:
            log.warning("Cutout download failed, skipping: %s", exc)
            return failure(f"download: {exc}")
        except Exception as exc:
            log.warning("Unexpected cutout error, skipping: %s", exc)
            return failure(f"invalid_fits: {exc}")

        uid = hashlib.md5(cutout_url.encode()).hexdigest()
        try:
            # Reproject to a north-up/east-left grid centered on the target
            # so every SPHEREx frame is aligned with the WISE panel.
            data, h, w, header_meta, wcs_dict = imaging.fits_to_array(
                fits_path, north_up_center=(ra, dec), out_size_arcsec=size_arcsec
            )
        except Exception as exc:
            log.warning("Pixel extraction failed, skipping: %s", exc)
            return failure(f"pixel_extraction: {exc}")

        meta = im.to_dict()
        meta.update(header_meta)
        meta.update(release_meta)
        if meta.get("mjd_mid") is not None:
            meta["datetime_utc"] = Time(meta["mjd_mid"], format="mjd").isot
        else:
            meta["datetime_utc"] = None
        return {
            "id": uid,
            "data_b64": imaging.array_to_b64(data),
            "width": w,
            "height": h,
            "fits_url": cutout_url,
            "wcs": wcs_dict,
            "metadata": meta,
        }

    # Process every candidate with bounded in-flight downloads. Pixel payloads
    # live on disk and are fetched by the browser only when displayed.
    cutouts = []
    omissions = []
    skipped = 0
    workers = max(1, int(os.getenv("SPHEREX_FETCH_WORKERS", "2")))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for res in research.ordered_window(pool, fetch_one, images, workers):
            batching.check_space(STATIC_DIR)
            if "failure" in res:
                omissions.append(res["failure"])
                skipped += 1
            else:
                research.store_pixels(res)
                cutouts.append(res)

    cutouts.sort(key=lambda c: (c["metadata"].get("mjd_mid") is None, c["metadata"].get("mjd_mid") or 0))
    return {
        "ra": ra,
        "dec": dec,
        "radius_arcsec": radius_arcsec,
        "survey": survey,
        "release": release,
        "release_policy": releases.RELEASE_POLICY,
        "count": len(cutouts),
        "n_inventory": len(images),
        "preview_subset": False,
        "n_attempted": len(images),
        "n_exposures_skipped": skipped,
        "complete": skipped == 0,
        "omissions": omissions,
        "cutouts": cutouts,
    }


@app.get("/api/cutouts")
@research.cached
def get_cutouts(
    ra: float,
    dec: float,
    radius_arcsec: float = Query(60.0, gt=0, le=3600),
    survey: str = "wide",
    release: releases.ReleaseSelection = "all",
    band: Optional[str] = None,
    limit: Optional[int] = Query(None, ge=0, deprecated=True),
):
    return _build_stack(ra, dec, radius_arcsec, survey, band, limit, release)


@app.get("/api/wise-stack")
@research.cached
def get_wise_stack(
    ra: float,
    dec: float,
    size_arcsec: float = Query(120.0, gt=0, le=825),
    band: str = Query("w2", pattern="^(w1|w2|w1w2)$"),
    gaia: bool = False,
):
    """Time-resolved unWISE epoch stack via WiseView (byw.tools), the same
    service AstroToolBox uses.  One frame per ~6-month WISE/NEOWISE visit
    (2010 -> present), each with its real mean observation date -- blinking
    them reveals proper motion exactly like http://byw.tools/wiseview.

    With ``gaia=true``, each frame carries Gaia DR3 markers (image-pixel
    coordinates, proper-motion propagated to the frame's mean epoch).
    """
    # "w1w2" = AstroToolBox-style color composite: W1 -> red, W2 -> blue,
    # green = average.  Frames carry BOTH pixel arrays; the frontend builds
    # the color image client-side with shared contrast limits.
    two_band = band == "w1w2"
    band_num = 1 if band == "w1" else 2

    try:
        tile = wc.get_tile(ra, dec)
        if two_band:
            eps1 = {e["epoch"]: e for e in wc.tile_epochs(tile, 1)}
            eps2 = {e["epoch"]: e for e in wc.tile_epochs(tile, 2)}
            # pair epochs present in both bands (like ATB's min(size1, size2))
            epochs = [
                {
                    "epoch": k,
                    "forward": eps1[k]["forward"],
                    "mjdmean": 0.5 * (eps1[k]["mjdmean"] + eps2[k]["mjdmean"]),
                }
                for k in sorted(set(eps1) & set(eps2))
            ]
        else:
            epochs = wc.tile_epochs(tile, band_num)
    except wc.WiseCutoutError as exc:
        raise HTTPException(502, f"WiseView tiles query failed: {exc}") from exc
    except Exception as exc:
        log.exception("WiseView tiles query failed")
        raise HTTPException(502, f"WiseView tiles query failed: {exc}") from exc

    def load_gaia():
        try:
            return wc.query_gaia(ra, dec, size_arcsec)
        except Exception as exc:
            log.warning("Gaia query failed, markers disabled: %s", exc)
            return None

    # The enclosing source_scope pins W1 until the optional marker pass.
    # A slow catalog request must not hold up the actual image sequence.
    def fetch_epoch(ep):
        try:
            b1 = 1 if two_band else band_num
            fits_path = wc.download_epoch_cutout(ra, dec, size_arcsec, b1, ep["epoch"], tile)
            data, h, w, _, wcs_dict = imaging.fits_to_array(fits_path)
            data2 = None
            if two_band:
                fits_path2 = wc.download_epoch_cutout(ra, dec, size_arcsec, 2, ep["epoch"], tile)
                data2, h2, w2, _, _ = imaging.fits_to_array(fits_path2)
                if (h2, w2) != (h, w):
                    log.info("WISE epoch %s: W1/W2 size mismatch, skipping", ep["epoch"])
                    return None
        except research.CacheCapacityError:
            raise
        except wc.WiseCutoutError as exc:
            log.info("WISE epoch %s unavailable: %s", ep["epoch"], exc)
            return None
        except Exception as exc:
            log.warning("WISE epoch %s fetch failed: %s", ep["epoch"], exc)
            return None

        t = Time(ep["mjdmean"], format="mjd")
        frame = {
            "id": f"{band}_e{ep['epoch']}",
            "epoch": ep["epoch"],
            "forward": ep["forward"],
            "mjd": ep["mjdmean"],
            "datetime_utc": t.isot,
            "band": "W1+W2" if two_band else band.upper(),
            "data_b64": imaging.array_to_b64(data),
            "width": w,
            "height": h,
            "wcs": wcs_dict,
            "gaia_markers": [],
        }
        if data2 is not None:
            frame["data2_b64"] = imaging.array_to_b64(data2)
        if research.view.get():
            research.store_pixels(frame)
        return frame, fits_path, t

    def markers(item):
        frame, fits_path, t = item
        try:
            moved = wc.propagate(gaia_sources, t.decimalyear)
            pix = imaging.world_to_pixels(fits_path, [(s["ra"], s["dec"]) for s in moved])
            frame["gaia_markers"] = [
                {**p, "gmag": s["gmag"], "source_id": s["source_id"]}
                for s, p in zip(moved, pix) if p is not None
            ]
        except Exception as exc:
            log.warning("Gaia projection failed (epoch %s): %s", frame["epoch"], exc)

    from contextvars import copy_context
    workers = max(1, int(os.getenv("SPHEREX_FETCH_WORKERS", "8")))
    ready = []
    with ThreadPoolExecutor(max_workers=workers) as pool, pipeline.stage("wise_stack"):
        catalog = pool.submit(copy_context().run, load_gaia) if gaia else None
        ordered = sorted(epochs, key=lambda e: e["mjdmean"])
        for item in research.ordered_window(pool, fetch_epoch, ordered, workers):
            if item is not None:
                ready.append(item)
                pipeline.publish_frame(dict(item[0]))
        gaia_sources = catalog.result() if catalog else None
        if gaia_sources:
            with pipeline.stage("gaia_projection"):
                list(research.map_context(pool, markers, ready))
    frames = [item[0] for item in ready]
    if epochs and not frames:
        raise HTTPException(502, f"WiseView listed {len(epochs)} epochs but returned no usable FITS images. Retry the archive request.")
    frames.sort(key=lambda f: f["mjd"])
    return {
        "ra": ra,
        "dec": dec,
        "size_arcsec": size_arcsec,
        "pixscale_arcsec": wc.UNWISE_PIXSCALE,
        "band": "W1+W2" if two_band else band.upper(),
        "gaia": bool(gaia_sources),
        "count": len(frames),
        "n_exposures_skipped": len(epochs) - len(frames),
        "frames": frames,
    }


@app.get("/api/epoch-stack")
@research.cached
def get_epoch_stack(
    ra: float,
    dec: float,
    radius_arcsec: float = Query(60.0, gt=0, le=3600),
    survey: str = "wide",
    release: releases.ReleaseSelection = "all",
    band: Optional[str] = None,
    limit: Optional[int] = Query(None, ge=0, deprecated=True),
):
    """Time-ordered stack of cutouts for Wiseview-style blinking.

    All observations are attempted. Legacy ``limit`` is accepted but ignored.
    Pixel payloads are served separately for bounded browser memory.
    """
    return _build_stack(ra, dec, radius_arcsec, survey, band, limit, release)


def _query_sorted_images(ra, dec, radius_arcsec, survey, band, limit, release="all"):
    """Discover every selected release; legacy limit never truncates science."""
    try:
        releases.collections(survey, release)
    except releases.RetiredReleaseError as exc:
        raise HTTPException(410, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        images = sx.query_releases(ra, dec, radius_deg=radius_arcsec / 3600.0,
                                   survey=survey, release=release, band=band)
    except Exception as exc:
        log.exception("SIA2 query failed")
        raise HTTPException(502, f"SIA2 query failed: {exc}") from exc
    return sorted(images, key=lambda im: (im.mjd_mid is None, im.mjd_mid or 0))


def _fetch_aligned(
    images,
    ra,
    dec,
    size_arcsec,
    background,
    pixscale_arcsec=cx.COADD_PIXSCALE_ARCSEC,
    resampling="nearest",
):
    """Download + align exposures onto the shared coadd grid (parallel).

    Per-image failures (no overlap, missing extensions, ...) are skipped,
    never raised.  Returns (exposures, n_skipped).
    """

    omissions = []
    @research.source_reader
    def fetch_one(im: sx.SpherexImage):
        def failure(reason):
            omissions.append({"obs_id": im.obs_id, "access_url": im.access_url, "reason": reason})
            return None
        cutout_url = sx.get_cutout_url(im.access_url, ra, dec, size_arcsec * 1.45)
        def aligned(url, shared=None):
            path = sx.download_cutout(url)
            with pipeline.stage("alignment"):
                return cx.load_aligned_exposure(
                    path, ra, dec, size_arcsec, background=background,
                    pixscale_arcsec=pixscale_arcsec, resampling=resampling,
                    expected_release=releases.product_release(im.access_url, im.survey),
                    **({"shared_source": shared} if shared else {}),
                )
        try:
            padded = pipeline.shared_size(ra, dec, size_arcsec, im.access_url)
            exp = None
            if padded and not sx.has_cutout(cutout_url):
                try:
                    shared_url = sx.get_cutout_url(im.access_url, ra, dec, padded)
                    exp = aligned(shared_url, (padded, im.obs_id, int(im.band[-1])))
                    pipeline.count("shared")
                except research.CacheCapacityError:
                    raise
                except Exception:
                    # An edge, ambiguous WCS or failed padded transfer cannot
                    # change the smaller recipe's coverage or omission policy.
                    pipeline.count("fallback")
            if exp is None:
                exp = aligned(cutout_url)
        except research.CacheCapacityError:
            raise
        except sx.CutoutNoOverlapError:
            return failure("no_overlap")
        except Exception as exc:
            log.warning("Coadd input skipped: %s", exc)
            return failure(f"alignment_or_download: {exc}")
        exp.obs_id = im.obs_id
        exp.did = str(im.extra.get("obs_publisher_did", "") or "")
        if exp.mjd is None:
            exp.mjd = im.mjd_mid
        elif im.mjd_mid is not None and abs(exp.mjd - im.mjd_mid) > 1 / 86400:
            log.warning("FITS and archive exposure time disagree: %s", im.obs_id)
            return failure("FITS/archive time disagreement")
        exp.extras["access_url"] = im.access_url
        exp.extras["superseded_products"] = im.extra.get("superseded_products", [])
        if exp.detector is None:  # header stripped -> fall back to band name
            try:
                exp.detector = int(str(im.band).rsplit("D", 1)[-1])
            except Exception:
                return failure("missing detector identity")
        exp.extras["band"] = im.band
        return exp

    workers = max(1, int(os.getenv("SPHEREX_FETCH_WORKERS", "2")))
    exposures = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for result in research.ordered_window(pool, fetch_one, images, workers):
            if result is not None:
                exposures.append(batching.spill(result, len(exposures)))
    return exposures, batching.Skipped(omissions)


MAX_COADD_SIDE = 1024


def _validate_coadd_workload(n_px: int, n_images: int):
    """Bound single-image dimensions; input count is handled with disk batching."""
    if n_px > MAX_COADD_SIDE:
        raise HTTPException(
            413,
            "Requested coadd is too large; reduce the field of view, increase "
            "the output pixel scale. No observations were discarded.",
        )


@app.get("/api/coadd")
@research.cached
@batching.workspace
def get_coadd(
    ra: float,
    dec: float,
    radius_arcsec: float = Query(60.0, gt=0, le=3600),
    survey: str = "wide",
    release: releases.ReleaseSelection = "all",
    band: Optional[str] = None,
    limit: Optional[int] = Query(None, ge=0, deprecated=True),
    background: str = Query("zodi", pattern="^(zodi|none)$"),
    sigma: float = Query(5.0, ge=0),
    maxiters: int = Query(2, ge=0, le=10),
    pixscale_arcsec: float = Query(cx.COADD_PIXSCALE_ARCSEC, ge=1.5, le=12.0),
    resampling: str = Query("nearest", pattern="^(nearest|bilinear)$"),
):
    """Per-detector CO-ADD of every matching SPHEREx exposure.

    For each detector (D1-D6) all exposures covering the target are
    background-subtracted (IMAGE - ZODI), resampled once onto ONE shared
    north-up grid, quality-masked via FLAGS/VARIANCE, optionally
    sigma-clipped (N >= 5), and combined with an inverse-variance weighted
    mean (per-exposure scalar weights = inverse median sky variance, so
    photometry stays unbiased).  Because each detector's LVF mixes wavelengths, the result is a
    broadband-like image; the response reports the actual wavelength range
    sampled at the target.  See backend/app/coadd.py for the full rationale.
    """
    images = _query_sorted_images(ra, dec, radius_arcsec, survey, band, limit, release)
    size_arcsec = 2 * radius_arcsec
    n_px, wcs_out = cx.output_grid(ra, dec, size_arcsec, pixscale_arcsec)
    _validate_coadd_workload(n_px, len(images))
    clip_sigma = sigma if sigma > 0 else None
    exposures, skipped = _fetch_aligned(
        images,
        ra,
        dec,
        size_arcsec,
        background,
        pixscale_arcsec,
        resampling,
    )

    wcs_dict = imaging.wcs_to_dict(wcs_out, n_px)

    import numpy as np

    coadds = []
    for family, det in sorted({(releases.calibration_family(e.extras["data_release"]), e.detector) for e in exposures}):
        group = [e for e in exposures if e.detector == det and releases.calibration_family(e.extras["data_release"]) == family]
        try:
            img, var, coverage, n_rej, lam = batching.combine(
                group, sigma=clip_sigma, maxiters=maxiters
            )
        except Exception:
            log.exception("Coadd failed for D%s", det)
            raise
        finite = img[np.isfinite(img)]
        if finite.size == 0:
            continue
        # Display orientation contract (matches imaging.fits_to_array):
        # NaN -> median fill, then vertical flip so row 0 is the TOP row.
        disp = np.where(np.isfinite(img), img, np.median(finite))
        disp = np.flipud(disp).astype(np.float32)
        mjds = [e.mjd for e in group if e.mjd is not None]
        meta = {
            "detector": det,
            **releases.release_summary(e.extras["data_release"] for e in group),
            "release_policy": releases.RELEASE_POLICY,
            "input_calibrations": [e.extras for e in group],
            "band": f"SPHEREx-D{det}",
            "n_exposures_used": len(group),
            "n_rejected_pixels": n_rej,
            "coverage_max": int(coverage.max()),
            "coverage_center": int(coverage[n_px // 2, n_px // 2]),
            "mjd_min": min(mjds) if mjds else None,
            "mjd_max": max(mjds) if mjds else None,
            "lambda_target_um": lam,
            "background": background,
            "method": "sky_ivar_weighted_mean"
                      + (f"_sigmaclip{clip_sigma:g}" if clip_sigma and len(group) >= 5 else ""),
            "pixscale_arcsec": pixscale_arcsec,
            "resampling": resampling,
            "bunit": "MJy / sr (zodi-subtracted)" if background == "zodi" else "MJy / sr",
            "median_coadd_sigma": float(np.nanmedian(np.sqrt(var))),
            "obs_ids": [e.obs_id for e in group],
            "provenance": [e.did for e in group if e.did],
        }
        if meta["mjd_min"] is not None:
            meta["datetime_min_utc"] = Time(meta["mjd_min"], format="mjd").isot
            meta["datetime_max_utc"] = Time(meta["mjd_max"], format="mjd").isot
        coadds.append({
            "id": f"coadd-{meta['data_release']}-D{det}",
            "data_b64": imaging.array_to_b64(disp),
            "coverage_b64": imaging.array_to_b64(np.flipud(coverage).astype(np.float32)),
            "width": n_px,
            "height": n_px,
            "wcs": wcs_dict,
            "metadata": meta,
        })

    return {
        "ra": ra,
        "dec": dec,
        "radius_arcsec": radius_arcsec,
        "survey": survey,
        "release": release,
        "release_policy": releases.RELEASE_POLICY,
        "background": background,
        "pixscale_arcsec": pixscale_arcsec,
        "resampling": resampling,
        "n_exposures_input": len(images),
        "n_exposures_skipped": skipped,
        "omissions": getattr(skipped, "records", []),
        "complete": skipped == 0,
        "count": len(coadds),
        "coadds": coadds,
    }


@app.get("/api/epoch-coadds")
@research.cached
@batching.workspace
def get_epoch_coadds(
    ra: float,
    dec: float,
    radius_arcsec: float = Query(120.0, gt=0, le=3600),
    survey: str = "wide",
    release: releases.ReleaseSelection = "all",
    limit: Optional[int] = Query(None, ge=0, deprecated=True),
    bin_months: float = Query(6.0, ge=0.25, le=25),
    background: str = Query("zodi", pattern="^(zodi|none)$"),
    sigma: float = Query(5.0, ge=0),
    maxiters: int = Query(2, ge=0, le=10),
    min_channel_exposures: int = Query(1, ge=1),
    band: str | None = Query(None, pattern="^SPHEREx-D[1-6]$"),
    ref: str = Query("auto", pattern="^(auto|excess|broad|none)$"),
    short_detectors: str | None = Query(None, pattern=r"^[1-6](,[1-6])*$"),
    long_detectors: str | None = Query(None, pattern=r"^[1-6](,[1-6])*$"),
    pixscale_arcsec: float = Query(cx.COADD_PIXSCALE_ARCSEC, ge=1.5, le=12.0),
    resampling: str = Query("nearest", pattern="^(nearest|bilinear)$"),
):
    """Time-resolved COLOR epoch-coadd blink sequence: unWISE-style epoch coadds for SPHEREx.

    EPOCH GROUPING (visit-gap clustering, the unWISE rule scaled to SPHEREx).
    Time-resolved unWISE coadds are NOT calendar bins: Meisner, Lang &
    Schlegel (2018, AJ 156, 69) sort the contributing frames by MJD and
    insert an epoch boundary wherever the gap between consecutive exposures
    exceeds a threshold (90 d for WISE), so each epoch is one physical sky
    pass.  A fixed calendar window anchored at the first exposure can slice
    a natural SPHEREx visit in two, producing shallow fragment coadds (e.g.
    3 + 35 exposures) on either side of an arbitrary boundary.  Here:

    - exposures are partitioned by compatible calibration family, then each family
      is sorted by MJD and split where the gap between
      consecutive exposures exceeds ``G = min(30 d, bin_months*30.4375/4)``
      (SPHEREx builds a full spectrum over ~1-2 weeks and revisits ~every
      6 months, so 30 d separates intra-visit from inter-visit timescales);
    - a gap-defined component whose span fits within the requested window
      is ONE epoch (``grouping = "visit"``);
    - a component longer than the window (continuous coverage: the ecliptic
      deep fields are visible every orbit) is subdivided into BALANCED
      equal-time windows (``grouping = "window"``) instead of anchored
      windows, so no tiny terminal fragment is created.

    CHANNELS.  Each epoch is stacked into a TWO-CHANNEL frame on the exact
    shared north-up grid used by /api/coadd.  The default grouping is:

    - blue channel  = short-wavelength detectors D1-D4 (< 3.82 um)
    - orange channel = long-wavelength detectors D5-D6 (3.82-5.0 um)

    ``short_detectors`` and ``long_detectors`` override those defaults with
    any two non-empty, disjoint detector groups.  This exposes the recipe
    rather than baking one scientific interpretation into the tool.

    ``pixscale_arcsec`` controls output sampling (6.2 arcsec is the native,
    conservative default; 3.1 arcsec is a useful display-oriented
    oversampling), while ``resampling`` selects nearest-neighbour or
    bilinear interpolation.  Finer sampling can reduce visible blockiness
    but cannot recover spatial information absent from the source images.

    ``band`` focuses the blink on ONE detector while KEEPING a two-channel
    color composite (the WiseView W1/W2 paradigm: color is the temperature
    discriminant).  With ``band=SPHEREx-D6``, the orange channel is D6 only
    (4.42-5.0 um, the W2 analogue) and the blue channel is a REFERENCE:

    - ``ref=auto``  -> the W1-analogue counterpart (D4, 2.42-3.82 um, which
      contains W1's 3.4 um bandpass and the 3.3 um CH4 fundamental) — the
      closest detector-level match to the W1-W2 color that identifies cold
      brown dwarfs (a >250 K object like WISE 0855-0714 has W1-W2 > 5);
    - ``ref=broad`` -> the full complementary side (D1-D4), a broad
      short-wave veto with more reference depth;
    - ``ref=excess`` -> same channel pairing as ``auto``; the client renders
      a grayscale reference field with a single-hue overlay only where the
      focus band is in significant excess over the reference (finder mode);
    - ``ref=none``  -> grayscale slice of just that detector (a lone band
      carries no color information, so it is never artificially tinted).

    Focusing a SHORT detector (D1-D4) mirrors this: that detector alone in
    blue against D6 (auto) or D5-D6 (broad) in orange.

    Each channel is a sky-noise (scalar inverse median variance) weighted
    mean of its zodi-subtracted, FLAGS-masked exposures, then robustly
    z-scored (median / 1.4826*MAD over finite pixels).  Z-scoring matters
    here more than in the static coadd: the zodiacal background level and
    its photon noise CHANGE between epochs at a fixed sky position, so
    frames are put in per-epoch sky-noise units to blink smoothly.  Epochs
    where only one channel has coverage are still returned and flagged in
    ``metadata.channels``.
    """
    import numpy as np

    # Detector sets for the two channels. Explicit channel lists power the
    # configurable scientific recipe; otherwise preserve the focused-band
    # presets and their full-depth reference behavior.
    custom_channels = short_detectors is not None or long_detectors is not None
    if custom_channels:
        if band is not None:
            raise HTTPException(400, "band cannot be combined with custom detector channels")
        short_dets = {int(x) for x in short_detectors.split(",")} if short_detectors else set()
        long_dets = {int(x) for x in long_detectors.split(",")} if long_detectors else set()
        if not short_dets or not long_dets:
            raise HTTPException(400, "custom color coadds require at least one detector per channel")
        overlap = short_dets & long_dets
        if overlap:
            names = ", ".join(f"D{d}" for d in sorted(overlap))
            raise HTTPException(400, f"detectors cannot appear in both color channels: {names}")

    # Focused-band presets keep a color reference unless ref=none.
    focus_det = int(band[-1]) if band else None
    if custom_channels:
        pass
    elif focus_det is None:
        short_dets, long_dets = {1, 2, 3, 4}, {5, 6}
    elif ref == "none":
        short_dets = {focus_det} if focus_det <= 4 else set()
        long_dets = {focus_det} if focus_det >= 5 else set()
    elif focus_det >= 5:
        long_dets = {focus_det}
        short_dets = {4} if ref in ("auto", "excess") else {1, 2, 3, 4}
    else:
        short_dets = {focus_det}
        long_dets = {6} if ref in ("auto", "excess") else {5, 6}
    wanted_bands = {f"SPHEREx-D{d}" for d in short_dets | long_dets}

    # Inventory and coadds include all observations in the selected channels.
    query_band = band if (band and ref == "none") else None
    images = _query_sorted_images(ra, dec, radius_arcsec, survey, query_band, None, release)
    images = [im for im in images if str(im.band) in wanted_bands]
    if not images:
        raise HTTPException(404, "No SPHEREx exposures in the requested bands cover this position")
    size_arcsec = 2 * radius_arcsec
    n_px, wcs_out = cx.output_grid(ra, dec, size_arcsec, pixscale_arcsec)
    _validate_coadd_workload(n_px, len(images))
    clip_sigma = sigma if sigma > 0 else None
    exposures, skipped = _fetch_aligned(
        images,
        ra,
        dec,
        size_arcsec,
        background,
        pixscale_arcsec,
        resampling,
    )
    invalid = [e for e in exposures if e.mjd is None or not e.detector]
    omissions = list(getattr(skipped, "records", [])) + [
        {"obs_id": e.obs_id, "reason": "missing time or detector"} for e in invalid]
    skipped += len(invalid)
    exposures = [e for e in exposures if e.mjd is not None and e.detector]
    if not exposures:
        raise HTTPException(404, "No usable SPHEREx exposures cover this position")

    wcs_dict = imaging.wcs_to_dict(wcs_out, n_px)

    # --- Visit-gap epoch clustering (see docstring) ---------------------
    bin_days = bin_months * 30.4375  # requested nominal/maximum epoch span
    gap_days = min(30.0, 0.25 * bin_days)
    # Incompatible calibrations cannot fragment or bridge one another's visits.
    # DR1/QR3 share R7 processing; partition by family before time clustering.
    components: list[list] = []
    for family in sorted({releases.calibration_family(e.extras["data_release"]) for e in exposures}):
        subset = sorted(
            (e for e in exposures if releases.calibration_family(e.extras["data_release"]) == family),
            key=lambda e: (e.mjd, e.obs_id, e.detector),
        )
        components.append([subset[0]])
        for prev, cur in zip(subset, subset[1:]):
            if cur.mjd - prev.mjd > gap_days:
                components.append([])
            components[-1].append(cur)

    epochs: list[tuple[list, str]] = []
    for comp in components:
        span = comp[-1].mjd - comp[0].mjd
        if span <= bin_days:
            epochs.append((comp, "visit"))  # one natural sky-pass visit
        else:
            # Continuous coverage (deep fields): balanced equal-time
            # windows across the component, never an anchored grid that
            # leaves a tiny terminal fragment.
            n_win = max(1, round(span / bin_days))
            if span / n_win > 1.25 * bin_days:
                n_win += 1
            edges = np.linspace(comp[0].mjd, comp[-1].mjd, n_win + 1)
            subs: list[list] = [[] for _ in range(n_win)]
            for e in comp:
                i = min(n_win - 1, int(np.searchsorted(edges, e.mjd, side="right")) - 1)
                subs[i].append(e)
            epochs.extend((s, "window") for s in subs if s)

    # Calibration-specific epochs may overlap in time. Assign frame IDs only after
    # restoring chronological order, with a stable tie-break for equal starts.
    epochs.sort(key=lambda epoch: (epoch[0][0].mjd, epoch[0][0].extras["data_release"]))
    frames = []
    for k, (grp, grouping) in enumerate(epochs):
        groups = {
            "short": [e for e in grp if e.detector in short_dets],
            "long": [e for e in grp if e.detector in long_dets],
        }
        channels = {}
        for name, sub in groups.items():
            # Channels below the exposure floor are dropped (3+ recommended
            # for robust outlier rejection; default 1 keeps sparse visits).
            if len(sub) < min_channel_exposures:
                continue
            try:
                img, var, coverage, n_rej, lam = batching.combine(
                    sub, sigma=clip_sigma, maxiters=maxiters
                )
            except Exception:
                log.exception("Epoch-coadd bin %d channel %s failed", k, name)
                raise
            finite = img[np.isfinite(img)]
            if finite.size == 0:
                continue
            # Robust z-score: per-epoch sky-noise units (zodi varies
            # seasonally, so raw MJy/sr levels differ bin to bin).
            med = float(np.median(finite))
            sig_px = 1.4826 * float(np.median(np.abs(finite - med)))
            if sig_px <= 0:
                sig_px = float(np.std(finite)) or 1.0
            z = (img - med) / sig_px
            disp = np.flipud(np.where(np.isfinite(z), z, 0.0)).astype(np.float32)
            channels[name] = {
                "release_summary": releases.release_summary(e.extras["data_release"] for e in sub),
                "disp": disp,
                "n": len(sub),
                "detectors": sorted({e.detector for e in sub}),
                "lambda_um": lam,
                "coverage_center": int(coverage[n_px // 2, n_px // 2]),
                "sky_sigma_mjy_sr": round(sig_px, 6),
            }
        if not channels:
            continue
        # A dropped channel contributes neither pixels nor release provenance.
        contributing_ids = {id(e) for name in channels for e in groups[name]}
        contributors = [e for e in grp if id(e) in contributing_ids]
        mjds = sorted(e.mjd for e in contributors)
        max_gap = max((b - a for a, b in zip(mjds, mjds[1:])), default=0.0)
        kind = "color" if len(channels) == 2 else f"{next(iter(channels))}-only"
        meta = {
            "epoch_index": k,
            **releases.release_summary(e.extras["data_release"] for e in contributors),
            "release_policy": releases.RELEASE_POLICY,
            "input_calibrations": [dict(e.extras, obs_id=e.obs_id, did=e.did) for e in contributors],
            "grouping": grouping,  # "visit" (natural sky pass) | "window" (continuous-coverage fallback)
            "channels": kind,
            "mjd_min": min(mjds),
            "mjd_max": max(mjds),
            "mjd_mean": round(float(np.mean(mjds)), 5),
            "span_days": round(max(mjds) - min(mjds), 3),
            "max_internal_gap_days": round(max_gap, 3),
            "shallow": len(contributors) < 5,
            "datetime_min_utc": Time(min(mjds), format="mjd").isot,
            "datetime_max_utc": Time(max(mjds), format="mjd").isot,
            "n_exposures": len(contributors),
            "n_epoch_exposures": len(grp),
            "background": background,
            "method": "per-channel sky_ivar_weighted_mean"
                      + (f"_sigmaclip{clip_sigma:g}" if clip_sigma else "")
                      + ", median/MAD z-scored per bin",
            "bunit": "sky-noise sigma (per-bin robust z-score)",
            "pixscale_arcsec": pixscale_arcsec,
            "resampling": resampling,
            "channel_recipe": {
                "short_detectors": sorted(short_dets),
                "long_detectors": sorted(long_dets),
                "custom": custom_channels,
            },
        }
        if band:
            meta["band_focus"] = band
            if ref != "none":
                ref_dets = sorted(short_dets if focus_det >= 5 else long_dets)
                meta["reference"] = (
                    f"D{ref_dets[0]}" if len(ref_dets) == 1
                    else f"D{ref_dets[0]}-D{ref_dets[-1]}"
                )
        for name in ("short", "long"):
            ch = channels.get(name)
            if ch:
                meta[f"{name}_channel"] = {
                    **ch["release_summary"],
                    "n_exposures": ch["n"],
                    "detectors": ch["detectors"],
                    "lambda_target_um": ch["lambda_um"],
                    "coverage_center": ch["coverage_center"],
                    "sky_sigma_mjy_sr": ch["sky_sigma_mjy_sr"],
                }
        frame = {
            "id": f"epoch{k}",
            "width": n_px,
            "height": n_px,
            "wcs": wcs_dict,
            "metadata": meta,
        }
        if "short" in channels:
            frame["data_b64"] = imaging.array_to_b64(channels["short"]["disp"])
            if "long" in channels:
                frame["data2_b64"] = imaging.array_to_b64(channels["long"]["disp"])
        else:  # long-only bin: grayscale from the single available channel
            frame["data_b64"] = imaging.array_to_b64(channels["long"]["disp"])
        frames.append(frame)
        # Custom Lupton colours require a fixed, pooled scale from all visits.
        if band:
            pipeline.publish_frame(frame)

    return {
        "ra": ra,
        "dec": dec,
        "radius_arcsec": radius_arcsec,
        "survey": survey,
        "release": release,
        "release_policy": releases.RELEASE_POLICY,
        "band": band,
        "ref": ref if band else None,
        "channel_recipe": {
            "short_detectors": sorted(short_dets),
            "long_detectors": sorted(long_dets),
            "custom": custom_channels,
        },
        "background": background,
        "pixscale_arcsec": pixscale_arcsec,
        "resampling": resampling,
        "bin_months": bin_months,
        "bin_days": round(bin_days, 3),
        "grouping": {
            "mode": "visit_gap",
            "gap_days": round(gap_days, 3),
            "target_epoch_days": round(bin_days, 3),
            "fallback": "balanced_time_windows",
        },
        "n_exposures_input": len(images),
        "n_exposures_skipped": skipped,
        "omissions": omissions,
        "complete": skipped == 0,
        "n_exposures_contributing": sum(frame["metadata"]["n_exposures"] for frame in frames),
        "count": len(frames),
        "frames": frames,
    }


# ---------------------------------------------------------------------------
# Spectrophotometry (IRSA forced-photometry spectra)


@app.post("/api/spectra/submit")
def spectra_submit(
    ra: float = Query(..., ge=0, lt=360),
    dec: float = Query(..., ge=-90, le=90),
    bkg_region: int = Query(15, ge=1, le=100),
    start_mjd: Optional[float] = None,
    end_mjd: Optional[float] = None,
):
    """Submit a point-source spectrophotometry job to IRSA.

    Returns the UWS job id; the client then polls /api/spectra/status.
    Jobs typically run for a few minutes (IRSA quotes ~1.67 s per
    overlapping image + 50 s), longer near the ecliptic poles.
    """
    try:
        return spx.submit(ra, dec, bkg_region=bkg_region,
                          start_mjd=start_mjd, end_mjd=end_mjd)
    except spx.SpectraError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/spectra/status/{job_id}")
def spectra_status(job_id: str):
    try:
        return spx.status(job_id)
    except spx.SpectraError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/spectra/table/{job_id}")
def spectra_table(job_id: str):
    """Flattened per-exposure spectrum as JSON (one row per exposure)."""
    try:
        content = spx.fetch_result_votable(job_id)
        table = spx.filter_release(spx.flatten_votable(content))
    except spx.SpectraError as exc:
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:
        log.exception("Spectrum table parse failed")
        raise HTTPException(500, f"Could not parse the spectrum table: {exc}") from exc
    table["job_id"] = job_id
    table["count"] = len(table["rows"])
    return table


@app.get("/api/spectra/download/{job_id}")
def spectra_download(
    job_id: str,
    fmt: str = Query("votable", pattern="^(votable|csv|json)$"),
    release: releases.ReleaseSelection = "all",
):
    """Download the spectrum: original VOTable, or flattened CSV / JSON."""
    try:
        content = spx.fetch_result_votable(job_id)
    except spx.SpectraError as exc:
        raise HTTPException(502, str(exc)) from exc

    stem = f"spherex_spectrum_{job_id[:8]}"
    if fmt == "votable":
        if release != "all":
            raise HTTPException(400, "Original VOTable contains all job results; use CSV or JSON for a release-filtered export")
        return Response(
            content,
            media_type="application/x-votable+xml",
            headers={"Content-Disposition": f'attachment; filename="{stem}.xml"'},
        )

    try:
        table = spx.filter_release(spx.flatten_votable(content), release)
    except Exception as exc:
        log.exception("Spectrum table parse failed")
        raise HTTPException(500, f"Could not parse the spectrum table: {exc}") from exc

    stem += f"_{release}"
    if fmt == "json":
        import json as _json

        return Response(
            _json.dumps(table, indent=1),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{stem}.json"'},
        )

    # CSV (matches what the Data Explorer's "save as CSV" produces: one row
    # per exposure).
    import csv
    import io

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(table["columns"])
    for row in table["rows"]:
        writer.writerow([row.get(c, "") for c in table["columns"]])
    return Response(
        buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{stem}.csv"'},
    )


# ---------------------------------------------------------------------------
# Built frontend (one-click launch).  If `frontend/dist` exists (created by
# `npm run build`; shipped with the repo), serve it at the site root so the
# whole app runs from this single server -- users don't need Node at all.
# Mounted last so the /api and /static routes above keep precedence.
_DIST_DIR = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "frontend", "dist")
)
if os.path.isdir(_DIST_DIR):
    app.mount("/", StaticFiles(directory=_DIST_DIR, html=True), name="frontend")
