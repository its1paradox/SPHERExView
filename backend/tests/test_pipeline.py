"""Numerical, isolation and lifecycle checks for progressive scientific products."""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.app import detector_comparison as dc, pipeline, main
from test_detector_comparison import image, calibrated_cutout
from test_aperture_spectrum import scene


@pytest.mark.parametrize('kind', ['bright', 'faint', 'saturated', 'crowded', 'edge'])
def test_priority_matches_all_final_native_values(kind):
    s = scene(17)
    y, x = np.indices(s['sci'].shape)
    s['sci'] += (1e-4 if kind == 'faint' else 1e5) * np.exp(-((x - 13)**2 + (y - 16)**2) / 3)
    s['omega'] *= 1 + .001 * x
    s['wavelength'] += .005 * y
    s['sky_valid'][s['sci'] > 10] = False
    if kind == 'crowded':
        s['sci'] += 10**4 * np.exp(-((x - 16)**2 + (y - 16)**2) / 2)
        s['sky_valid'] &= s['sci'] < 10
    if kind == 'saturated':
        s['valid'][15:18, 12:15] = False
        s['sci'][~s['valid']] = np.nan
    if kind == 'edge':
        s['sky_wcs'].wcs.crpix -= 13
    n, pos = s['n'], 9 * 17 + 6
    expected = dc.spectrum.aperture_maps(**s)
    gate = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        pool.submit(gate.wait, 10)
        try:
            maps, pending = dc.spectrum.aperture_maps(**s, grid=dc.spectrum.sky_grid(s['wcs_out'], n),
                                                      priority=pos, background=pool)
            assert not pending.done()
            for key, values in expected.items():
                assert maps[key].flat[pos].tobytes() == values.flat[pos].tobytes()
                assert np.count_nonzero(np.isfinite(maps[key])) <= 1
        finally:
            gate.set()
        for key, result in pending.result().items():
            assert result.tobytes() == expected[key].tobytes()


def test_exposure_plan_and_frame_stream_do_not_cross_owners_or_launches():
    token = pipeline.progress_id.set(b'1'*32)
    try:
        with pipeline.running('alice', 'a'):
            pipeline.share_exposures(20, -1, 120, 260.8, ['v1'])
            pipeline.publish_frame({'id': 'w1'})
            assert pipeline.read_frames('alice', b'1'*32, 0) == [{'id':'w1'}]
            assert not pipeline.read_frames('bob', b'1'*32, 0)
            pipeline.progress_id.set(None)
            for owner, session in [('bob','a'), ('alice','b'), ('alice','a')]:
                with pipeline.running(owner, session):
                    assert bool(pipeline.shared_size(20, -1, 120, 'v1')) == (owner == 'alice' and session == 'a')
                    assert pipeline.shared_size(20, -1, 120, 'v2') is None
                    assert pipeline.shared_size(20, -1.01, 120, 'v1') is None
        assert not pipeline.read_frames('alice', b'1'*32, 0)
        with pipeline.running('alice', 'a'):
            assert pipeline.shared_size(20, -1, 120, 'v1') is None
    finally:
        pipeline.progress_id.reset(token)


def test_native_crop_preserves_pixel_grid_and_rejects_clipped_sources():
    _, wcs = dc.cx.output_grid(20, -5, 42 * 6.2, 6.2)
    header = wcs.to_header()
    header.update({'CTYPE1':'RA---TAN-SIP', 'CTYPE2':'DEC--TAN-SIP', 'A_ORDER':2, 'B_ORDER':2,
                   'A_2_0':1e-6, 'B_0_2':1e-6, 'OBSID':'a', 'DETECTOR':4,
                   'CRPIX1A':-11., 'CRPIX2A':-9., 'CRPIX1W':-11., 'CRPIX2W':-9.})
    data = np.arange(42**2).reshape(42, 42)
    source = (260.8,'a',4)
    h, cut = dc.cx._aligned_crop(header, data, 20, -5, 174., source)
    np.testing.assert_array_equal(data[cut], data[7:35, 7:35])
    for key in ('CRPIX1','CRPIX2','CRPIX1A','CRPIX2A','CRPIX1W','CRPIX2W'):
        assert h[key] == header[key] - 7
    with pytest.raises(ValueError, match='Clipped'):
        dc.cx._aligned_crop(header, data[:-1], 20, -5, 174., source)
    with pytest.raises(ValueError, match='Wrong detector'):
        dc.cx._aligned_crop(header, data, 20, -5, 174., (260.8,'a',6))


@pytest.mark.parametrize('cancel', [True, False])
def test_pending_visit_cell_identity_access_and_cancellation(calibrated_cutout, monkeypatch, tmp_path, cancel):
    path, cal, _, _ = calibrated_cutout
    monkeypatch.setenv('SPHEREX_CACHE_DIR', str(tmp_path))
    monkeypatch.setenv('SPHEREX_MIN_FREE_GB','0')
    monkeypatch.setenv('SPHEREX_PUBLIC_LIMITS','1')
    monkeypatch.setattr(dc, 'calibration_file', lambda *args: (cal,'fixture','synthetic'))
    build = dc.build
    started, resume = threading.Event(), threading.Event()

    def fixture(recipe, output, progress, cancelled):
        def report(message, done, total):
            progress(message, done, total)
            if done == 1:
                started.set()
                assert resume.wait(10)
        return build(recipe, output, report, cancelled, query=lambda *a, **k: [image()], downloader=lambda _: path)

    monkeypatch.setattr(dc, 'build', fixture)
    endpoint = '/api/detector-comparison'
    headers = {'X-Research-Key':'a'*64, 'X-Research-Target':'b'*32,
               'X-Research-View':json.dumps(dict(ra=10, dec=-5, size=24.8, survey='wide', release='all'))}
    client = TestClient(main.app)
    job = client.post(endpoint, headers=headers, json=dict(ra=10, dec=-5, size_arcsec=24.8)).json()['job_id']
    url = f'{endpoint}/{job}'
    def get(suffix='', h=headers):
        return client.get(url+suffix, headers=h)
    try:
        assert started.wait(6), get().json()
        assert get().json()['live_visit']
        assert get('/progress', {**headers, 'X-Research-Key':'c'*64}).status_code == 404
        assert get('/result').status_code == 410
        assert get('/manifest').status_code == 410
        values = get('/progress').json()
        cell = values['cell']
        assert values['building'] and cell['count'] == 1
        assert cell['index'] == 10 and len(values['epochs'][0]['tiles']) == 6
        assert get('/progress?index=2').json()['cell']['index'] == 2
        if cancel:
            client.delete(url,headers=headers).raise_for_status()
            assert get('/progress').status_code == 204
    finally:
        resume.set()
    for _ in range(500):
        status = get().json()
        if status['status'] in ('complete','cancelled','error'):
            break
        time.sleep(.01)
    assert status['status'] == ('cancelled' if cancel else 'complete'), status
    assert get('/progress').status_code == 204
    if cancel:
        assert get('/result').status_code == 410
        assert client.get('/api/research/history',headers=headers).json()['targets'] == []
    else:
        assert get('/spectra/0/cell/10').json() == cell
        assert 'download_wait_ms' in status['metrics']



@pytest.mark.parametrize('fallback', [False, True])
def test_shared_timeline_reuses_exact_exposure_or_reverts_to_original(monkeypatch, tmp_path, fallback):
    monkeypatch.setenv('SPHEREX_CACHE_DIR', str(tmp_path))
    row = image(4)
    urls = []
    def fetch(url):
        urls.append(url)
        return url
    def load(path, *args, **kwargs):
        if 'shared_source' in kwargs:
            assert kwargs['shared_source'] == (260.8, row.obs_id, 4)
            if fallback:
                raise ValueError('Clipped archive source')
        data = np.ones((3, 3))
        return main.cx.AlignedExposure(data, data, data > 0, row.mjd_mid, 3.2, .03, 4, extras={})
    monkeypatch.setattr(main.sx, 'download_cutout', fetch)
    monkeypatch.setattr(main.cx, 'load_aligned_exposure', load)
    monkeypatch.setattr(main.batching, 'spill', lambda e, i: e)
    with pipeline.running('workspace', 'launch'):
        pipeline.share_exposures(10, -5, 120, 260.8, [row.access_url])
        with pipeline.running('workspace', 'launch') as run:
            results, failures = main._fetch_aligned([row], 10, -5, 120, 'zodi')
    assert len(results) == 1 and not failures
    assert urls[0].endswith('size=260.8arcsec') and len(urls) == 1 + fallback
    if fallback:
        assert urls[-1].endswith('size=174.0arcsec')
    assert run.timings()['fallback' if fallback else 'shared'] == 1


def test_wise_frames_available_during_catalog_wait_and_never_saved_early(tmp_path, monkeypatch):
    monkeypatch.setenv('SPHEREX_CACHE_DIR', str(tmp_path))
    monkeypatch.setenv('SPHEREX_MIN_FREE_GB', '0')
    monkeypatch.setenv('SPHEREX_FETCH_WORKERS', '3')
    gate = threading.Event()
    def gaia(*args):
        assert gate.wait(10)
        return [{'source_id': 'a', 'gmag': 11}]
    monkeypatch.setattr(main.wc, 'get_tile', lambda *args: {})
    monkeypatch.setattr(main.wc, 'tile_epochs', lambda *args: [
        dict(epoch=i, mjdmean=55000 + i, forward=True) for i in [1, 0]])
    monkeypatch.setattr(main.wc, 'download_epoch_cutout', lambda *args: 'fixture')
    monkeypatch.setattr(main.imaging, 'fits_to_array', lambda *args: (np.ones((4,4)), 4, 4, {}, {}))
    monkeypatch.setattr(main.wc, 'query_gaia', gaia)
    monkeypatch.setattr(main.wc, 'propagate', lambda *a: [dict(ra=1, dec=2, source_id='a', gmag=11)])
    monkeypatch.setattr(main.imaging, 'world_to_pixels', lambda *a: [dict(x=1, y=2)])
    client = TestClient(main.app)
    key = {'X-Research-Key':'a'*64, 'X-Research-Target':'b'*32}
    headers = {**key, 'X-Frame-Request':'d'*32,
               'X-Research-View':json.dumps(dict(ra=10, dec=-5, size=120, survey='wide', release='all'))}
    stream = '/api/research/frames/' + 'd'*32
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(client.get, '/api/wise-stack?ra=10&dec=-5&size_arcsec=120&gaia=true&band=w1w2', headers=headers)
        try:
            for _ in range(150):
                frames = client.get(stream, headers=key).json()['frames']
                if len(frames) == 2:
                    break
                time.sleep(.01)
            assert [f['epoch'] for f in frames] == [0, 1]
            assert all(f['data_url'] and not f['gaia_markers'] for f in frames)
            assert client.get(stream+'?offset=1', headers=key).json()['frames'] == frames[1:]
            assert client.get(stream, headers={**key,'X-Research-Key':'f'*64}).json()['frames'] == []
            assert client.get('/api/research/history', headers=key).json()['targets'] == []
        finally:
            gate.set()
        result = future.result().json()
        assert result['count'] == 2
        assert all(f['gaia_markers'][0]['source_id'] == 'a' for f in result['frames'])
        assert client.get(stream, headers=key).json()['frames'] == []


@pytest.mark.parametrize('pmra,pmdec', [(-802.803, 10362.5), (500., -250.), (0., 0.)])
def test_time_dependent_motion_and_fixed_control(pmra, pmdec):
    from astropy.coordinates import SkyCoord
    import astropy.units as u
    row = dict(ra=359.9999, dec=72., pmra=pmra, pmdec=pmdec, source_id='fixture')
    early, late = (main.wc.propagate([row], year)[0] for year in (2010.25, 2024.25))
    points = [SkyCoord(r['ra']*u.deg, r['dec']*u.deg) for r in (early, late)]
    east, north = points[0].spherical_offsets_to(points[1])
    assert east.to_value(u.mas) == pytest.approx(pmra*14, abs=20)
    assert north.to_value(u.mas) == pytest.approx(pmdec*14, abs=20)
    assert row['ra'] == 359.9999 and row['dec'] == 72.
