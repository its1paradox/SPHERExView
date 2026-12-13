import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits
from fastapi import HTTPException
from photutils.aperture import EllipticalAperture

from backend.app import aperture_spectrum, hosting, research, spherex_client as sx, wise_client as wise


def test_native_overlap_preserves_exact_masks_at_edges():
    rng = np.random.default_rng(815)
    for x, y, a, b, theta in [(1.5, 2.5, 3, 1, 0), *[
        (rng.uniform(-4, 17), rng.uniform(-5, 13), rng.uniform(2, 8), rng.uniform(.1, 2), rng.uniform(-3, 3))
        for _ in range(60)]]:
        shape = (12, 16)
        expected = EllipticalAperture((x,y), a,b,theta=theta).to_mask(method='exact').to_image(shape)
        np.testing.assert_array_equal(aperture_spectrum.exact_ellipse(shape,x,y,a,b,theta),
                                      expected if expected is not None else np.zeros(shape))


def test_inventory_shares_only_the_exact_cone_and_keeps_provenance_private(monkeypatch):
    calls = []
    def query(ra, dec, radius_deg, collection):
        calls.append((ra, dec, radius_deg, collection))
        return [SimpleNamespace(band='SPHEREx-D1', extra={}), SimpleNamespace(band='SPHEREx-D6', extra={})]
    monkeypatch.setattr(sx, 'query_sia2', query)
    token = research.launch.set(b'a'*32)
    try:
        rows = sx.workspace_inventory(10, -5, .01, 'DR1')
        rows[0].extra['superseded_products'] = ['another']
        one = sx.workspace_inventory(10, -5, .01, 'DR1', 'SPHEREx-D1')
        assert len(one) == 1 and one[0].extra == {} and len(calls) == 1
        sx.workspace_inventory(10, -5, .011, 'DR1')
        sx.workspace_inventory(10, -5, .01, 'QR3')
        assert len(calls) == 3
    finally:
        research.launch.reset(token)


def test_two_slots_run_concurrently_and_refuse_a_third(monkeypatch, tmp_path):
    monkeypatch.setattr(hosting, '_slot', threading.BoundedSemaphore(2))
    monkeypatch.setenv('SPHEREX_PUBLIC_LIMITS','1')
    monkeypatch.setenv('SPHEREX_CACHE_DIR',str(tmp_path))
    monkeypatch.setenv('SPHEREX_MIN_FREE_GB','0')
    with ThreadPoolExecutor(2) as pool:
        leases = list(pool.map(lambda _: hosting.acquire(), range(2)))
        try:
            assert hosting.capacity()['active'] == 2
            with pytest.raises(HTTPException) as busy:
                hosting.acquire()
            assert busy.value.status_code == 429
        finally:
            for lease in leases: lease.release()
    hosting.acquire().release()
    assert hosting.capacity()['active'] == 0


def test_identical_timeline_requests_share_one_build(monkeypatch, tmp_path):
    import json
    from fastapi.testclient import TestClient
    from backend.app import main
    monkeypatch.setenv('SPHEREX_CACHE_DIR', str(tmp_path))
    monkeypatch.setenv('SPHEREX_PUBLIC_LIMITS', '0')
    waiting = threading.Event()
    calls = []

    class ObservedFuture(research.Future):
        def result(self, *args, **kwargs):
            waiting.set()
            return super().result(*args, **kwargs)

    def build(*args):
        calls.append(args)
        assert waiting.wait(8)
        return {'count': 3}

    monkeypatch.setattr(research, 'Future', ObservedFuture)
    monkeypatch.setattr(main, '_build_stack', build)
    headers = {'X-Research-Key': 'a'*64, 'X-Research-Target': 'b'*32,
               'X-Research-View': json.dumps(dict(ra=1, dec=2, size=120, survey='wide', release='all'))}
    client = TestClient(main.app)
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda _: client.get('/api/epoch-stack?ra=1&dec=2', headers=headers), range(2)))
    assert len(calls) == 1
    assert all(r.is_success and r.json()['count'] == 3 for r in replies)
    assert replies[0].headers['x-research-checked'] == replies[1].headers['x-research-checked']


def test_running_detector_job_is_shared_only_by_its_owner(monkeypatch, tmp_path):
    import json
    from fastapi.testclient import TestClient
    from backend.app import main, comparison_api
    monkeypatch.setenv('SPHEREX_CACHE_DIR', str(tmp_path))
    monkeypatch.setenv('SPHEREX_PUBLIC_LIMITS', '0')
    monkeypatch.setattr(comparison_api, '_jobs', {})
    monkeypatch.setattr(comparison_api, '_max_jobs', 2)
    submissions = []
    monkeypatch.setattr(comparison_api._pool, 'submit', lambda *args: submissions.append(args))
    client = TestClient(main.app)
    recipe = dict(ra=1, dec=2, size_arcsec=120)
    def start(owner):
        headers = {'X-Research-Key': owner * 64, 'X-Research-Target': 'a'*32,
                   'X-Research-View': json.dumps(dict(ra=1, dec=2, size=120, survey='wide', release='all'))}
        response = client.post('/api/detector-comparison', json=recipe, headers=headers)
        response.raise_for_status()
        return response.json()['job_id']
    try:
        first = start('b')
        assert start('b') == first
        assert start('c') != first
        assert len(submissions) == 2
    finally:
        for owner in ('b', 'c'):
            research.release(research.target_path(research.owner(owner*64), 'a'*32))


def test_wise_tile_request_and_fits_epoch_validation(monkeypatch,tmp_path):
    import io
    monkeypatch.setenv('SPHEREX_CACHE_DIR',str(tmp_path))
    monkeypatch.setenv('SPHEREX_MIN_FREE_GB','0')
    tile = dict(coadd_id='1342m076', px=100.25, py=522.5)
    blob = io.BytesIO()
    hdu = fits.PrimaryHDU(np.arange(20,dtype='f4').reshape(4,5))
    hdu.header['EPOCH'] = 7
    hdu.writeto(blob)
    calls = []
    def fetch(url, params, label):
        calls.append(params)
        return SimpleNamespace(status_code=200,json=lambda:dict(url='https://amnh-citsci-public.s3-us-west-2.amazonaws.com/cutouts/id'),
                               content=blob.getvalue())
    monkeypatch.setattr(wise, '_get_with_retries', fetch)
    path = wise.download_epoch_cutout(133.,-7.,120,1,7,tile)
    np.testing.assert_array_equal(fits.getdata(path), hdu.data)
    assert calls[0] == dict(**tile,ra=133.,dec=-7.,size=44,band=1,epoch=7,covmap='true')
    assert wise.download_epoch_cutout(133.,-7.,120,1,7,tile) == path and len(calls)==2
    with pytest.raises(wise.WiseCutoutError, match='epoch'):
        wise.download_epoch_cutout(133.,-7.,120,1,8,tile)
