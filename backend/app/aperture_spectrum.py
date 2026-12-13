"""Precompute exposure-level, background-subtracted aperture F_nu on a sky grid.

Operate on native pixels, before coadd resampling. Elliptical pixel apertures
are the local affine image of a fixed sky circle; Photutils supplies exact
pixel overlap. The small-aperture affine approximation is recorded explicitly.
"""
from . import research
import hashlib
import json
import math
import re

import astropy.units as u
from astropy.coordinates import SkyCoord
from astropy.io import fits
import numpy as np
from photutils.geometry import elliptical_overlap_grid

from . import spherex_client as sx
from . import releases

AREA_VERSIONS = {release: config["solid_angle_calibration"] for release, config in releases.RELEASES.items()}
MAX_SPECTRAL_CELLS = 2_500_000
UNITS = {"flux": "uJy", "variance": "uJy2", "sky_flux": "uJy", "sky_variance": "uJy2", "wavelength": "um", "bandwidth": "um",
         "usable_flux": "uJy", "usable_variance": "uJy2", "usable_sky_flux": "uJy", "usable_sky_variance": "uJy2",
         "lambda_min": "um", "lambda_max": "um", "aperture_coverage": "", "sky_coverage": ""}
METHOD = {
    "version": "native-aperture-2",
    "usable_pixel_estimator": "Same linear aperture estimator over valid pixels only; no correction for missing area or flux. Strict flux fields additionally require complete aperture coverage.",
    "flux_estimator": "1e12 * sum(aperture_fraction * solid_angle_sr * I_nu_MJy_sr); supplied recipe background only",
    "sky_flux_estimator": "1e12 * sum((aperture_fraction * solid_angle_sr - aperture_solid_angle_sr * sky_weight) * I_nu_MJy_sr)",
    "sky_estimator": "Solid-angle-weighted mean in annulus, excluding SOURCE and fatal pixels; no sigma clipping",
    "variance_estimator": "Sum of squared combined linear coefficients times native VARIANCE; assumes independent native pixels",
    "wavelength_estimator": "Solid-angle/aperture-overlap weighted CWAVE; range and mean CBAND retained; not flux weighted",
    "aperture_geometry": "Fixed sky radius, local affine WCS ellipse, exact fractional pixel overlap",
    "position_sampling": "Nearest output grid center; no spatial or spectral interpolation on hover",
    "minimum_aperture_coverage": 0.999999,
    "minimum_sky_coverage": 0.5,
    "limitations": [
        "Aperture flux density, not PSF-corrected total source flux; wavelength-dependent PSF losses remain.",
        "One point per usable exposure; finite LVF bandpasses and wavelengths across the aperture are retained, not monochromatic bins.",
        "Epoch samples are not simultaneous. A highest measured F_nu sample is not a fitted spectral-line peak or a peak in F_lambda.",
        "Default flux retains local sky after the selected supplied background model. Optional local-annulus subtraction can remove extended emission or include uncatalogued sources. Neighbours inside the aperture are not deblended.",
        "Usable-pixel flux can omit a stellar core; changing masks can distort its spectral shape. Coverage is area, not a fraction of recovered source flux. Strict fields omit incomplete apertures. Neither estimator rescales missing flux. Annulus requires 50% usable area and 10 effective pixels.",
        "Errors exclude calibration, background-model systematics, input covariance, aperture corrections and astrometric errors.",
    ],
}


@research.file_cache(maxsize=24)
def solid_angle_file(detector, release, version):
    if release not in AREA_VERSIONS or not re.fullmatch(r"cal-sapm-v\d+-\d{4}-\d{3}", version):
        raise ValueError("Unsupported solid-angle calibration")
    url = f"https://irsa.ipac.caltech.edu/ibe/data/spherex/{release}/solid_angle_pixel_map/{version}/{detector}/solid_angle_pixel_map_D{detector}_spx_{version}.fits"
    path = sx.download_cutout(url)
    with fits.open(path) as hdul:
        hdu = hdul["IMAGE"]
        # QR2 names this ARRAY; QR3 adds DETECTOR. Reject disagreement if both
        # are present rather than silently preferring either identity.
        identities = [int(hdu.header[key]) for key in ("DETECTOR", "ARRAY") if key in hdu.header]
        if hdu.data.shape != (2040, 2040) or not identities or any(d != detector for d in identities) or hdu.header.get("DETCOORD") != "sky":
            raise ValueError("Solid-angle map has incompatible shape, detector or orientation")
        u.Unit(hdu.header["BUNIT"]).to(u.sr)
    with open(path, "rb") as stream:
        digest = hashlib.sha256(stream.read()).hexdigest()
    return path, url, digest


def solid_angles(header, detector, release, xcal, ycal):
    history = " ".join(str(c.value) for c in header.cards if c.keyword == "HISTORY")
    versions = set(re.findall(r"cal-sapm-v\d+-\d{4}-\d{3}", history))
    if len(versions) > 1:
        raise ValueError("Ambiguous solid-angle calibration provenance")
    version = next(iter(versions)) if versions else AREA_VERSIONS[release]
    path, url, digest = solid_angle_file(detector, release, version)
    with fits.open(path) as hdul:
        omega = np.asarray(hdul["IMAGE"].data[ycal, xcal], dtype=float) * u.Unit(hdul["IMAGE"].header["BUNIT"]).to(u.sr)
    if not np.all(np.isfinite(omega) & (omega > 0)):
        raise ValueError("Invalid solid-angle calibration values")
    return omega, {"solid_angle_url": url, "solid_angle_sha256": digest, "solid_angle_version": version}


def exact_ellipse(shape, x, y, a, b, theta):
    """Photutils exact overlap on its native bounding box, clipped to the cutout."""
    c, s = np.cos(theta), np.sin(theta)
    dx = np.sqrt((a*c)**2 + (b*s)**2)
    dy = np.sqrt((a*s)**2 + (b*c)**2)
    left, right = math.floor(x-dx+.5), math.ceil(x+dx+.5)
    bottom, top = math.floor(y-dy+.5), math.ceil(y+dy+.5)
    result = np.zeros(shape)
    x0, x1 = max(0, left), min(shape[1], right)
    y0, y1 = max(0, bottom), min(shape[0], top)
    if x0 < x1 and y0 < y1:
        weights = elliptical_overlap_grid(left-.5-x, right-.5-x, bottom-.5-y, top-.5-y,
                                         right-left, top-bottom, a, b, theta, 1, 1)
        result[y0:y1, x0:x1] = weights[y0-bottom:y1-bottom, x0-left:x1-left]
    return result


def sky_grid(wcs_out, n):
    """Output positions and sky offsets are identical for every input exposure."""
    yy, xx = np.indices((n, n))
    ra, dec = wcs_out.pixel_to_world_values(xx.ravel(), yy.ravel())
    coords = SkyCoord(ra * u.deg, dec * u.deg)
    offsets = []
    for angle in (90, 0):
        plus = coords.directional_offset_by(angle * u.deg, .5 * u.arcsec)
        minus = coords.directional_offset_by((angle + 180) * u.deg, .5 * u.arcsec)
        offsets.append((plus.ra.deg, plus.dec.deg, minus.ra.deg, minus.dec.deg))
    return ra, dec, offsets


def aperture_maps(sci, variance, wavelength, bandwidth, valid, sky_valid, omega, sky_wcs, wcs_out, n, radius,
                  *, grid=None, priority=None, background=None):
    """Return one measurement per output grid center; no reprojection of flux.

    The annulus radii are 1.5r and 2.5r. All weights of a native pixel are
    combined BEFORE squaring for variance, including any fractional overlap
    between aperture/annulus. Masked/edge apertures are never renormalized.
    """
    maps = {key: np.full((n, n), np.nan, dtype="<f4") for key in UNITS}
    ra, dec, offsets = grid if grid is not None else sky_grid(wcs_out, n)
    # Project the full grid together even for a single priority position.
    # SIP inversion can converge differently on a smaller input vector.
    x, y = sky_wcs.world_to_pixel_values(ra, dec)
    columns = []
    for plus_ra, plus_dec, minus_ra, minus_dec in offsets:
        xp, yp = sky_wcs.world_to_pixel_values(plus_ra, plus_dec)
        xm, ym = sky_wcs.world_to_pixel_values(minus_ra, minus_dec)
        columns.append(np.stack((xp - xm, yp - ym), axis=-1))
    jacobian = np.stack(columns, axis=-1)
    finite = np.isfinite(jacobian).all(axis=(1, 2)) & np.isfinite(x) & np.isfinite(y)
    indices = np.flatnonzero(finite)
    axes, scales, _ = np.linalg.svd(jacobian[indices])
    angles = np.arctan2(axes[:, 1, 0], axes[:, 0, 0])
    def integrate(mask):
        _integrate(maps, indices[mask], radius * scales[mask], angles[mask], x, y,
                   sci, variance, wavelength, bandwidth, valid, sky_valid, omega)
        return maps

    if background is not None and priority is not None:
        # Only the priority cell is readable before the future completes.
        # The worker writes disjoint indices and keeps all source arrays alive.
        first = indices == priority
        integrate(first)
        return maps, background.submit(integrate, ~first)
    return integrate(slice(None))


def _integrate(maps, indices, radii, angles, x, y,
               sci, variance, wavelength, bandwidth, valid, sky_valid, omega):
    # Group only equal clipped shapes. Each reduction still traverses the same
    # native pixels in the same row-major order as a single-position sum.
    groups = {}
    for i, (a, b), theta in zip(indices, radii, angles):
        if not (0 < b <= a < 100):
            continue
        # A common native-pixel bounding box makes the covariance accounting explicit.
        half = int(np.ceil(2.5 * a + 1))
        cx, cy = int(np.floor(x[i])), int(np.floor(y[i]))
        x0, x1 = max(0, cx - half), min(sci.shape[1], cx + half + 2)
        y0, y1 = max(0, cy - half), min(sci.shape[0], cy + half + 2)
        if x1 <= x0 or y1 <= y0:
            continue
        shape = (y1 - y0, x1 - x0)
        groups.setdefault(shape, []).append((i, x0, y0, a, b, theta))
    for shape, positions in groups.items():
        # Bound temporary arrays even for large or strongly distorted apertures.
        batch_size = max(1, 65536 // math.prod(shape))
        for start in range(0, len(positions), batch_size):
            batch = positions[start:start + batch_size]
            aperture = np.empty((len(batch), *shape))
            sky = np.empty_like(aperture)
            for row, (i, x0, y0, a, b, theta) in enumerate(batch):
                dx, dy = x[i] - x0, y[i] - y0
                aperture[row] = exact_ellipse(shape, dx, dy, a, b, theta)
                outer = exact_ellipse(shape, dx, dy, a * 2.5, b * 2.5, theta)
                inner = exact_ellipse(shape, dx, dy, a * 1.5, b * 1.5, theta)
                sky[row] = np.maximum(0, outer - inner)
            indices, left, bottom = np.array([p[:3] for p in batch]).T
            area = np.array([np.pi * p[3] * p[4] for p in batch])
            rows = bottom[:, None, None] + np.arange(shape[0])[None, :, None]
            cols = left[:, None, None] + np.arange(shape[1])[None, None, :]
            _measure_batch(maps, indices, area, aperture, sky, (rows, cols),
                           sci, variance, wavelength, bandwidth, valid, sky_valid, omega)


def _measure_batch(maps, indices, area, aperture, sky, pixels,
                   sci, variance, wavelength, bandwidth, valid, sky_valid, omega):
    good = valid[pixels]
    usable_sky = sky_valid[pixels] & good
    ap_coverage = np.sum(aperture * good, axis=(1, 2)) / area
    sky_coverage = np.sum(sky * usable_sky, axis=(1, 2)) / (area * (2.5**2 - 1.5**2))
    maps["aperture_coverage"].flat[indices] = np.minimum(1, ap_coverage)
    maps["sky_coverage"].flat[indices] = np.minimum(1, sky_coverage)
    usable = ap_coverage > 0
    if not usable.any():
        return
    complete = ap_coverage >= METHOD["minimum_aperture_coverage"]
    solid_angle = omega[pixels]
    aw = aperture * solid_angle * good
    intensity = np.where(good, sci[pixels], 0)
    var = np.where(good, variance[pixels], 0)
    ap_area = aw.sum(axis=(1, 2))
    wave, width = wavelength[pixels], bandwidth[pixels]
    # Preserve the compact summation order for the irregular wavelength mask.
    used = aw > 0
    lengths = used.sum(axis=(1, 2))
    for length in np.unique(lengths[usable]):
        if not length:
            raise ValueError("Missing positive solid angle in a usable aperture")
        rows = np.flatnonzero(usable & (lengths == length))
        mask = used[rows]
        def compact(array):
            return array[rows][mask].reshape(len(rows), length)
        weights, wavelengths = compact(aw), compact(wave)
        target = indices[rows]
        maps["wavelength"].flat[target] = np.sum(weights * wavelengths, axis=1) / ap_area[rows]
        maps["bandwidth"].flat[target] = np.sum(weights * compact(width), axis=1) / ap_area[rows]
        maps["lambda_min"].flat[target] = np.min(wavelengths, axis=1)
        maps["lambda_max"].flat[target] = np.max(wavelengths, axis=1)

    def store(prefix, keep, coefficients):
        flux = np.sum(coefficients * intensity, axis=(1, 2))
        uncertainty = np.sum(coefficients ** 2 * var, axis=(1, 2))
        for name, mask in (("usable_" + prefix, keep), (prefix, keep & complete)):
            maps[name + "flux"].flat[indices[mask]] = flux[mask]
            maps[name + "variance"].flat[indices[mask]] = uncertainty[mask]

    store("", usable, 1e12 * aw)
    sw = sky * solid_angle * usable_sky
    total = sw.sum(axis=(1, 2))
    squares = np.sum(sw ** 2, axis=(1, 2))
    effective = np.divide(total ** 2, squares, out=np.zeros_like(total), where=squares > 0)
    has_sky = usable & (sky_coverage >= METHOD["minimum_sky_coverage"]) & (total > 0) & (effective >= 10)
    if has_sky.any():
        sw /= np.where(has_sky, total, 1)[:, None, None]
        store("sky_", has_sky, 1e12 * (aw - ap_area[:, None, None] * sw))


def save_spectra(path, spectra, wcs, recipe, epoch, inputs=()):
    primary = fits.PrimaryHDU()
    spectral_release = releases.release_summary(s["data_release"] for s in spectra)
    primary.header.update({"ALGO": METHOD["version"], "RELEASE": spectral_release["data_release"], "CALFAM": spectral_release["calibration_family"], "APRADIUS": recipe.aperture_radius_arcsec,
                           "ANNIN": 1.5 * recipe.aperture_radius_arcsec, "ANNOUT": 2.5 * recipe.aperture_radius_arcsec,
                           "PSFCORR": False, "GAINCONV": False, "TIMESYS": "UTC", "BKG": recipe.background})
    hdus = [primary]
    if spectra:
        for key, unit in UNITS.items():
            h = wcs.to_header(); h["BUNIT"] = unit
            h.update({"WCSAXES": 3, "CTYPE3": "EXPOSURE", "CRPIX3": 1, "CRVAL3": 1, "CDELT3": 1})
            hdus.append(fits.ImageHDU(np.stack([s["arrays"][key] for s in spectra]), h, name=key.upper()))
        hdus.append(fits.BinTableHDU.from_columns([
            fits.Column(name="DETECTOR", format="J", array=[s["detector"] for s in spectra]),
            fits.Column(name="MJD", format="D", unit="d", array=[s["mjd"] for s in spectra]),
            fits.Column(name="RELEASE", format="8A", array=[s["data_release"] for s in spectra]),
            fits.Column(name="OBSID", format=f'{max(len(s["obs_id"]) for s in spectra)}A', array=[s["obs_id"] for s in spectra]),
        ], name="EXPOSURES"))
    hdus.append(fits.ImageHDU(np.frombuffer(json.dumps({"method": METHOD, "recipe": recipe.model_dump(mode="json"),
        "releases": spectral_release, "inputs": list(inputs),
        "epoch": {k: epoch[k] for k in ("index", "mjd_start", "mjd_end")},
        "samples": [{k: v for k, v in s.items() if k != "arrays"} for s in spectra]}, allow_nan=False).encode(), dtype=np.uint8), name="PROVENANCE"))
    fits.HDUList(hdus).writeto(path, overwrite=True, checksum=True)
