"""Ephemeral progress and timing for a single process. No scientific cache keys."""
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import perf_counter

_active = ContextVar("pipeline", default=None)
progress_id = ContextVar("progress_id", default=None)
_lock = Lock()
_timelines = {}
_plans = {}


class Run:
    def __init__(self):
        self.started = perf_counter()
        self.lock = Lock()
        self.values = {}
        self.frames = []
        self.plan = None
        self.visit = None

    def metric(self, name, value):
        with self.lock:
            self.values[name] = self.values.get(name, 0) + value

    def timings(self):
        with self.lock:
            return dict(self.values, elapsed_ms=round(1000 * (perf_counter() - self.started)))

    def frame(self, frame):
        with self.lock:
            self.frames.append(frame)


def count(name, value=1):
    run = _active.get()
    if run:
        run.metric(name, value)


@contextmanager
def stage(name):
    start = perf_counter()
    try:
        yield
    finally:
        count(name + "_ms", round((perf_counter() - start) * 1000))


@contextmanager
def running(workspace, launch, run=None):
    run = run or Run()
    token = _active.set(run)
    request = progress_id.get()
    key = (workspace, request) if workspace and request else None
    run.session = (workspace, launch) if workspace and launch else None
    if key:
        with _lock:
            _timelines[key] = run
    try:
        yield run
    finally:
        _active.reset(token)
        with _lock:
            if key and _timelines.get(key) is run:
                del _timelines[key]
            if run.plan and _plans.get(run.plan) is run:
                del _plans[run.plan]


def current():
    return _active.get()


def publish_frame(frame):
    run = current()
    if run and progress_id.get():
        run.frame(frame)


def read_frames(workspace, request, offset):
    with _lock:
        run = _timelines.get((workspace, request))
    if not run:
        return []
    with run.lock:
        return run.frames[offset:offset + 8]


def share_exposures(ra, dec, size, padded, urls):
    """Only reuse exposures the detector build actually selected for this launch."""
    run = current()
    if run and run.session:
        run.exposures = {url: padded for url in urls}
        run.plan = (*run.session, ra, dec, size)
        with _lock:
            _plans[run.plan] = run


def shared_size(ra, dec, size, url):
    run = current()
    if run and run.session:
        with _lock:
            other = _plans.get((*run.session, ra, dec, size))
            if other:
                return other.exposures.get(url)



class Visit:
    """First-epoch display only. All indices at the API boundary are north up."""
    def __init__(self, base, epoch, total, target):
        self.base = base
        self.epoch = {k: v for k, v in epoch.items() if k != "tiles"}
        self.total = total
        self.target = target
        self.lock = Lock()
        self.samples = []
        self.tiles = []
        self.done = 0

    def add(self, sample, ready, target):
        with self.lock:
            self.samples.append((sample, ready, target))

    def tile(self, tile):
        with self.lock:
            self.tiles.append(tile)

    def snapshot(self, index, received_tiles=0):
        import base64
        import numpy as np
        from . import releases, aperture_spectrum

        with self.lock:
            n = self.base["width"]
            if index is not None and 0 <= index < n * n:
                self.target = index
            index = self.target
            samples = [s for s, ready, first in self.samples
                       if ready is None or (ready.done() and not ready.cancelled() and ready.exception() is None)
                       or (first == index and not ready.done())]
            tiles = list(self.tiles)
            done = self.done
        # The worker never writes the prioritized cell. All other cells are
        # read only after the entire exposure has been integrated.
        row, col = divmod(index, n)
        metadata = [{k: v for k, v in s.items() if k != "arrays"} for s in samples]
        columns = {}
        for name in aperture_spectrum.UNITS:
            values = np.asarray([s["arrays"][name][n - 1 - row, col] for s in samples], dtype="<f4")
            columns[name] = dict(dtype="<f4", data_b64=base64.b64encode(values.tobytes()).decode("ascii"))
        # Coadds are immutable at the end of each detector. Clients retain
        # previously decoded tiles instead of transferring all maps per poll.
        ready_tiles = len(tiles)
        for i in range(min(received_tiles, ready_tiles)):
            tiles[i] = {k:v for k,v in tiles[i].items() if k != "maps"}
        for d in range(len(tiles) + 1, 7):
            tiles.append(dict(detector=d, status="pending", n_accepted=0, n_selected=0,
                              n_inventory=0, failures={}, mjd_start=None, mjd_end=None))
        epoch = dict(self.epoch, tiles=tiles, spectra=metadata,
                     spectra_enabled=self.base["recipe"]["include_spectra"],
                     spectrum_release_summary=releases.release_summary(s["data_release"] for s in samples))
        return dict(self.base, epochs=[epoch], inputs=[], building=True,
                    examined=done, visit_total=self.total, ready_tiles=ready_tiles,
                    cell=dict(index=index, count=len(samples), maps=columns))
