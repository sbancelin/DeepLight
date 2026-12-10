"""A spectro map written to disk point by point, while it is acquired.

A map used to live whole in memory, in float32, and reach the disk only once
it was over. A 2 h map that could not be written at the end -- not enough RAM
for the copy the TIFF writer made, a folder of 175 000 chunk files the
antivirus held up -- was lost entirely, and the largest maps did not fit in
memory at all. Here every frame and every spectrum goes to disk while the next
point is being acquired, from a thread of its own, into an array allocated at
its final size:

- memory holds the few frames waiting to be written, whatever the size of the
  map;
- a map interrupted by anything -- Stop, an error, the program killed -- leaves
  every point written so far readable on disk, and positions.csv lists exactly
  those points: a line is appended only once its data are written;
- the acquisition waits for the disk only when the disk is slower than the
  acquisition, and the log says so.

Layout of <root>/ ::

    metadata.json      written at the start ("in_progress": true), rewritten at the end
    positions.csv      one line per point whose data are on disk, in acquisition order
    raman_axis.csv     when Raman is on: the value of every spectral plane
    brillouin.zarr     OME-Zarr, HDF5-BLS: (t, z, y, x, cam_y, cam_x), one file per
                       point, Blosc-LZ4 (lossless)
    brillouin.ome.tif  OME-TIFF: (T, Z = point y*px + x, C = map z, Y, X), allocated
                       at its final size, then filled in place
    raman.zarr         (t, spectral, z, y, x), one file per map line
    raman.ome.tif      (T, C = map z, Z = spectral, Y, X)

The TIFF and Zarr layouts are those the end-of-map save always wrote, so a file
reads the same as before. HDF5-BLS is not streamed: an HDF5 file still open when
the program dies can be unreadable as a whole. Such a map is streamed to Zarr,
and the .h5 exported from it once the map is over
(SaveManager.export_spectro_hdf5), the Zarr kept beside it.
"""

import csv
import json
import os
import queue
import threading
import time
from datetime import datetime

import numpy as np
import tifffile
import zarr
from numcodecs import Blosc

from ..widgets.Log_Widget import logger

#: Lossless, and the fastest of Blosc's codecs: about 17 ms to compress and
#: write a 1200x1200 frame from the writer thread, against 36 ms for zstd,
#: measured on the development PC. Chosen over a better ratio so the writer
#: never holds up the acquisition; zstd is the one line to change should the
#: files grow too large.
ZARR_COMPRESSOR = Blosc(cname="lz4", clevel=5, shuffle=Blosc.SHUFFLE)

#: Past this, a classic TIFF cannot address its own data and tifffile writes a
#: BigTIFF. Same threshold as SaveManager.BIGTIFF_THRESHOLD_BYTES.
BIGTIFF_THRESHOLD_BYTES = 2 ** 32 - 2 ** 25

BRILLOUIN_ZARR = "brillouin.zarr"
BRILLOUIN_TIFF = "brillouin.ome.tif"
RAMAN_ZARR = "raman.zarr"
RAMAN_TIFF = "raman.ome.tif"
POSITIONS_CSV = "positions.csv"
RAMAN_AXIS_CSV = "raman_axis.csv"
METADATA_JSON = "metadata.json"


def parse_binning(value) -> int:
    """Binning factor from "2x2", 2 or None (1 when unreadable)."""
    if isinstance(value, (int, np.integer)):
        return max(1, int(value))
    try:
        return max(1, int(str(value).lower().split("x")[0]))
    except (TypeError, ValueError):
        return 1


def brillouin_storage_dtype(binning) -> np.dtype:
    """The integer type Brillouin frames are stored in.

    The camera (a Kuro, Mono16 only) gives whole counts from 0 to 65535, which
    float32 holds exactly -- in twice the space, for no information at all. So
    uint16 at 1x1. Binning is done in software by summing b x b pixels
    (PiCam_Manager.snap), and the sum can pass 65535: uint32 as soon as there
    is any. Decided on the binning alone, assuming the full 16 bits per pixel,
    so it never depends on what the camera's ADC actually delivers.
    """
    return np.dtype(np.uint16) if parse_binning(binning) == 1 else np.dtype(np.uint32)


def brillouin_storage_text(binning) -> str:
    """The storage type and why, as the Spectro panel shows it."""
    b = parse_binning(binning)
    if b == 1:
        return "uint16 (1×1: camera counts, lossless)"
    return f"uint32 ({b}×{b} binning: sum of {b * b} pixels, lossless)"


def _size_text(nbytes: float) -> str:
    nbytes = float(nbytes)
    return f"{nbytes / 2**30:.2f} GiB" if nbytes >= 2**30 else f"{nbytes / 2**20:.1f} MiB"


def _write_json_atomic(path: str, payload: dict) -> None:
    """Replace a JSON file in one step: never half-written, even by a crash."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, default=str)
    os.replace(tmp, path)


class _IntegerFrames:
    """Brillouin frames into their storage type, never silently altered.

    A camera frame arrives as float32 holding whole counts: converting it is
    exact. Anything else -- a fraction, a negative value, more than the type
    holds -- would be rounded or clipped, so it is counted and said in the log
    rather than written as if nothing happened.
    """

    def __init__(self, dtype: np.dtype):
        self.dtype = np.dtype(dtype)
        self.max = int(np.iinfo(self.dtype).max)
        self.altered = 0

    def __call__(self, frame, point_index: int) -> np.ndarray:
        a = np.asarray(frame)
        if a.dtype == self.dtype:
            return a
        # Converted, then compared with the original: equal only if every
        # value was a whole number the type holds -- a fraction is truncated,
        # a negative or too large value wraps, NaN becomes 0, and the
        # comparison fails. Two passes over the frame, the cheapest exact check.
        with np.errstate(invalid="ignore", over="ignore"):
            stored = a.astype(self.dtype)
        if np.array_equal(stored, a):
            return stored

        rounded = np.rint(a)
        self.altered += 1
        if self.altered == 1:
            logger.warning(
                f"[Save] point {point_index + 1}: Brillouin frame not in whole counts within "
                f"0-{self.max} (min {float(np.nanmin(a)):.3g}, max {float(np.nanmax(a)):.3g}); "
                f"stored rounded and clipped to {self.dtype.name}. The camera is not sending "
                "what it is expected to: worth checking before trusting the values."
            )
        return np.clip(np.nan_to_num(rounded), 0, self.max).astype(self.dtype)


class SpectroStreamError(RuntimeError):
    """The map's data could not be written: the acquisition has to stop."""


class SpectroStream:
    """Writes one spectro map to disk as it is acquired. See the module docstring.

    The acquisition thread hands over frames, spectra and finished points;
    a writer thread of its own writes them, in that order. Frames handed over
    must not be modified afterwards: they are queued as they are, not copied.
    """

    #: Frames waiting to be written, at most. Bounds the memory used whatever
    #: the size of the map, and absorbs a slow write now and then without the
    #: acquisition noticing.
    QUEUE_ITEMS = 16

    #: A write failing with an OSError (an antivirus holding a new file, a
    #: network share hiccuping) is tried again this many times in all, this
    #: far apart, before the map is stopped.
    WRITE_ATTEMPTS = 4
    RETRY_DELAY_S = 1.0

    #: A memory-mapped TIFF is handed to the OS this often: what the program
    #: wrote survives it being killed anyway; this covers the machine itself
    #: going down.
    TIFF_FLUSH_PERIOD_S = 10.0

    #: At most one "the disk is slower than the acquisition" warning per period.
    WAIT_WARNING_PERIOD_S = 60.0

    def __init__(
        self,
        root_path: str,
        fmt: str,
        grid_shape,
        metadata_fn,
        *,
        brillouin_binning=None,
        planned_frame_shape=None,
        raman_axis_block: dict | None = None,
        raman_scale_um=(None, None, None),
        comment: str = "",
    ):
        """
        root_path: the map's folder, created by open().
        fmt: "OME-TIFF", "OME-ZARR" or "HDF5-BLS" (streamed as Zarr).
        grid_shape: (t, z, y, x) points of the map.
        metadata_fn: (dataset, points_acquired, points_planned) -> dict, the body
            of metadata.json; this class adds what it knows about the files.
        brillouin_binning: None without Brillouin; sets the storage type.
        planned_frame_shape: (h, w) expected from the ROI and binning; the
            arrays follow the frames actually received, this only checks them.
        raman_axis_block: SaveManager._raman_axis_block(); None without Raman.
        raman_scale_um: (x, y, z) step of the map, written into the Raman files.
        """
        self.root = str(root_path)
        self.fmt = str(fmt)
        self.container = "tiff" if self.fmt == "OME-TIFF" else "zarr"
        self.grid_shape = tuple(max(1, int(v)) for v in grid_shape)
        self.points_planned = int(np.prod(self.grid_shape))
        self._metadata_fn = metadata_fn
        self.comment = str(comment or "")

        self.has_brillouin = brillouin_binning is not None
        self.binning = parse_binning(brillouin_binning) if self.has_brillouin else None
        self.brillouin_dtype = brillouin_storage_dtype(self.binning) if self.has_brillouin else None
        self.planned_frame_shape = tuple(planned_frame_shape) if planned_frame_shape else None
        self.raman_axis = dict(raman_axis_block) if raman_axis_block else None
        self.has_raman = self.raman_axis is not None
        self.raman_scale_um = tuple(raman_scale_um or (None, None, None))

        self._convert = _IntegerFrames(self.brillouin_dtype) if self.has_brillouin else None
        self._b_arr = None          # Brillouin array (zarr.Array or numpy memmap)
        self._b_frame_shape = None
        self._r_arr = None
        self._mmaps = []            # memmaps to flush and release
        self._csv_handle = None
        self._csv = None

        self._queue = queue.Queue(maxsize=self.QUEUE_ITEMS)
        self._thread = None
        self._error = None
        self._error_point = None
        self._opened = False
        self._closed = False
        self._last_flush = time.monotonic()

        # What the writer did, for the closing log line.
        self.points_written = 0
        self._write_ms = []
        self._waited_s = 0.0
        self._last_wait_warning = 0.0

    # ------------------------------------------------------------------
    # names and metadata
    # ------------------------------------------------------------------

    @property
    def brillouin_name(self) -> str:
        return BRILLOUIN_TIFF if self.container == "tiff" else BRILLOUIN_ZARR

    @property
    def raman_name(self) -> str:
        return RAMAN_TIFF if self.container == "tiff" else RAMAN_ZARR

    @property
    def error(self):
        """The write error that stopped the map, None while all is well."""
        return self._error

    def _path(self, name: str) -> str:
        return os.path.join(self.root, name)

    def _data_files(self) -> dict:
        files = {"positions": POSITIONS_CSV}
        if self.has_brillouin:
            files["brillouin"] = self.brillouin_name
        if self.has_raman:
            files["raman"] = self.raman_name
            files["raman_axis"] = RAMAN_AXIS_CSV
        return files

    def _storage_block(self) -> dict:
        block = {
            "written": "point by point during the acquisition",
            "container": "OME-TIFF" if self.container == "tiff" else "OME-Zarr",
        }
        if self.has_brillouin:
            b = self.binning
            block["brillouin"] = {
                "dtype": self.brillouin_dtype.name,
                "binning": f"{b}x{b}",
                "values": ("camera counts (ADU)" if b == 1
                           else f"sum of {b}x{b} camera pixels, in camera counts (ADU)"),
                "frame_shape": list(self._b_frame_shape or self.planned_frame_shape or []),
                "compression": ("none" if self.container == "tiff"
                                else "blosc-lz4 (lossless)"),
                "chunks": ("" if self.container == "tiff" else "one per point (one file per frame)"),
            }
        if self.has_raman:
            block["raman"] = {
                "dtype": "float32",
                "values": "average of the exposures, in detector counts",
                "compression": ("none" if self.container == "tiff"
                                else "blosc-lz4 (lossless)"),
                "chunks": ("" if self.container == "tiff" else "one per map line"),
            }
        return block

    def _metadata(self, dataset, in_progress: bool) -> dict:
        payload = dict(self._metadata_fn(dataset, self.points_written, self.points_planned) or {})
        payload["in_progress"] = bool(in_progress)
        payload["points_acquired"] = int(self.points_written)
        payload["points_planned"] = int(self.points_planned)
        payload["complete"] = (not in_progress and self._error is None
                               and self.points_written == self.points_planned)
        if in_progress:
            payload["note"] = (
                "Written when the map started, rewritten when it ends. Still true "
                "here: the map was interrupted. positions.csv lists every point "
                "whose data are on disk; the others hold zeros."
            )
        else:
            payload["closed"] = datetime.now().isoformat(timespec="seconds")
        if self._error is not None:
            payload["write_error"] = f"{type(self._error).__name__}: {self._error}"
        payload["data_files"] = self._data_files()
        payload["storage"] = self._storage_block()
        return payload

    # ------------------------------------------------------------------
    # opening and closing -- the acquisition thread
    # ------------------------------------------------------------------

    def open(self, dataset) -> "SpectroStream":
        """Create the folder and the files known before the first point.

        Everything that can be refused -- the folder, its permissions -- is
        tried here, before the map starts, not after two hours of it. The
        large arrays are allocated by the writer thread when the first data
        arrive, at the shape the instrument actually delivers.
        """
        os.makedirs(self.root, exist_ok=False)
        _write_json_atomic(self._path(METADATA_JSON), self._metadata(dataset, in_progress=True))

        # Open for the whole map, a line appended per point; closed by close().
        self._csv_handle = open(self._path(POSITIONS_CSV), "w", newline="", encoding="utf-8")  # noqa: SIM115
        self._csv = csv.writer(self._csv_handle)
        self._csv.writerow(["linear_index", "t_index", "z_index", "y_index", "x_index",
                            "x_um", "y_um", "z_um"])
        self._csv_handle.flush()

        if self.has_raman:
            from .Save_Manager import SaveManager
            SaveManager._write_raman_axis_csv(self._path(RAMAN_AXIS_CSV), self.raman_axis)

        self._thread = threading.Thread(target=self._run, name="spectro-stream-writer", daemon=True)
        self._thread.start()
        self._opened = True
        return self

    def write_brillouin(self, t: int, z: int, y: int, x: int, frame, point_index: int):
        self._put(("brillouin", int(point_index), (int(t), int(z), int(y), int(x)), frame))

    def write_raman(self, t: int, z: int, y: int, x: int, values, point_index: int):
        self._put(("raman", int(point_index), (int(t), int(z), int(y), int(x)),
                   np.asarray(values, dtype=np.float32)))

    def point_done(self, point_index: int, index_tzyx, position_um):
        """The point's data are all handed over: list it in positions.csv once written."""
        self._put(("point", int(point_index), tuple(int(v) for v in index_tzyx),
                   tuple(float(v) for v in position_um)))

    def wait_written(self):
        """Block until everything handed over so far has been written (or refused)."""
        self._queue.join()

    def close(self, dataset=None) -> str:
        """Write what is still queued, release the files, write the final metadata.

        Returns the map's folder. Safe after a write error, and a second call
        does nothing.
        """
        if self._closed or not self._opened:
            return self.root
        self._closed = True
        self._enqueue(None)
        self._thread.join()

        self._release_files()

        try:
            _write_json_atomic(self._path(METADATA_JSON), self._metadata(dataset, in_progress=False))
        except Exception as e:
            logger.exception(f"[Save] spectro map: metadata.json not rewritten at the end: "
                             f"{type(e).__name__}: {e}")

        if self._convert is not None and self._convert.altered > 1:
            logger.warning(f"[Save] {self._convert.altered} Brillouin frame(s) were rounded or "
                           f"clipped to {self.brillouin_dtype.name} (see the first warning)")

        on_disk = 0
        for folder, _dirs, files in os.walk(self.root):
            for name in files:
                try:
                    on_disk += os.path.getsize(os.path.join(folder, name))
                except OSError:
                    pass
        timing = ""
        if self._write_ms:
            timing = (f", writer {np.median(self._write_ms):.0f} ms/write median, "
                      f"{max(self._write_ms):.0f} ms max")
        if self._waited_s > 0.05:
            timing += f", the acquisition waited {self._waited_s:.1f} s for the disk"
        what = (f"spectro map ({self.fmt}, {self.points_written}/{self.points_planned} points, "
                f"{_size_text(on_disk)} on disk{timing})")
        if self._error is None:
            logger.notice(f"[Save] {what} saved: {self.root}")
        else:
            logger.error(f"[Save] {what} stopped by a write error at point "
                         f"{(self._error_point or 0) + 1}; everything before it is in {self.root}")
        return self.root

    # ------------------------------------------------------------------
    # queue
    # ------------------------------------------------------------------

    def _put(self, item):
        if self._closed:
            raise SpectroStreamError("the map's files are already closed")
        if self._error is not None:
            raise SpectroStreamError(
                f"the data could not be written ({type(self._error).__name__}: {self._error}); "
                f"{self.points_written} point(s) are on disk in {self.root}"
            )
        self._enqueue(item)

    def _enqueue(self, item):
        try:
            self._queue.put_nowait(item)
            return
        except queue.Full:
            pass
        # The writer is behind: the acquisition waits for it rather than let
        # the memory grow -- and the log says so, since it slows the map down.
        t0 = time.monotonic()
        while True:
            try:
                self._queue.put(item, timeout=0.5)
                break
            except queue.Full:
                if self._thread is None or not self._thread.is_alive():
                    raise SpectroStreamError("the writer thread is gone") from None
        waited = time.monotonic() - t0
        self._waited_s += waited
        now = time.monotonic()
        if now - self._last_wait_warning >= self.WAIT_WARNING_PERIOD_S:
            self._last_wait_warning = now
            logger.warning(
                f"[Save] the disk is slower than the acquisition: it waited {waited:.1f} s "
                f"for the writer ({self._waited_s:.0f} s so far in this map). A local disk "
                "rather than a network share, or a folder excluded from the antivirus, helps."
            )

    # ------------------------------------------------------------------
    # writer thread
    # ------------------------------------------------------------------

    def _run(self):
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                if self._error is None:
                    self._handle(item)
            except Exception as e:
                # From here on nothing more is written -- the items still
                # queued are let through, so the acquisition is never left
                # waiting on a full queue -- and the next hand-over stops the
                # map. What was written before stays on disk, listed.
                self._error = e
                self._error_point = item[1]
                logger.exception(
                    f"[Save] spectro map: writing the {item[0]} data of point {item[1] + 1} "
                    f"FAILED: {type(e).__name__}: {e}. The map stops; the "
                    f"{self.points_written} point(s) before it are on disk in {self.root}"
                )
            finally:
                self._queue.task_done()
            if self._mmaps and time.monotonic() - self._last_flush >= self.TIFF_FLUSH_PERIOD_S:
                self._flush_mmaps()

    def _handle(self, item):
        kind, point_index, index, payload = item
        if kind == "point":
            t, z, y, x = index
            self._csv.writerow([point_index, t, z, y, x, *payload])
            self._csv_handle.flush()
            self.points_written += 1
            return

        t0 = time.perf_counter()
        if kind == "brillouin":
            data = self._convert(payload, point_index)
            if self._b_arr is None:
                self._allocate_brillouin(data.shape)
            elif data.shape != self._b_frame_shape:
                raise ValueError(f"Brillouin frame of {data.shape[0]}x{data.shape[1]} px, "
                                 f"the map's frames are {self._b_frame_shape[0]}x{self._b_frame_shape[1]}")
            self._with_retries(lambda: self._store_brillouin(index, data),
                               f"Brillouin frame of point {point_index + 1}")
        elif kind == "raman":
            if self._r_arr is None:
                self._allocate_raman(int(payload.size))
            self._with_retries(lambda: self._store_raman(index, payload),
                               f"Raman spectrum of point {point_index + 1}")
        else:
            raise ValueError(f"unknown item {kind!r}")
        self._write_ms.append((time.perf_counter() - t0) * 1000.0)

    def _with_retries(self, write, what: str):
        for attempt in range(1, self.WRITE_ATTEMPTS + 1):
            try:
                return write()
            except OSError as e:
                if attempt == self.WRITE_ATTEMPTS:
                    raise
                logger.warning(
                    f"[Save] {what}: {type(e).__name__}: {e} -- tried again in "
                    f"{self.RETRY_DELAY_S:.0f} s ({attempt}/{self.WRITE_ATTEMPTS - 1})"
                )
                time.sleep(self.RETRY_DELAY_S)

    def _store_brillouin(self, index, data):
        t, z, y, x = index
        if self.container == "tiff":
            px = self.grid_shape[3]
            self._b_arr[t, y * px + x, z] = data
        else:
            self._b_arr[t, z, y, x] = data

    def _store_raman(self, index, values):
        t, z, y, x = index
        if self.container == "tiff":
            self._r_arr[t, z, :, y, x] = values
        else:
            self._r_arr[t, :, z, y, x] = values

    def _allocate_brillouin(self, frame_shape):
        h, w = (int(v) for v in frame_shape)
        pt, pz, py, px = self.grid_shape
        nbytes = pt * pz * py * px * h * w * self.brillouin_dtype.itemsize
        path = self._path(self.brillouin_name)
        t0 = time.perf_counter()

        if self.container == "tiff":
            if nbytes > BIGTIFF_THRESHOLD_BYTES:
                logger.warning(
                    f"[Save] {_size_text(nbytes)} exceeds what a classic TIFF can address: "
                    "written as BigTIFF. Fiji opens it through Bio-Formats; ImageJ's own "
                    "TIFF reader does not. OME-Zarr has no such limit."
                )
            shape = (pt, py * px, pz, h, w)
            mm = tifffile.memmap(path, shape=shape, dtype=self.brillouin_dtype,
                                 photometric="minisblack", metadata={"axes": "TZCYX"})
            self._mmaps.append(mm)
            self._b_arr = mm if mm.shape == shape else mm.reshape(shape)
            how = "reserved on disk"
        else:
            group = zarr.open_group(path, mode="w")
            self._b_arr = group.create_dataset(
                "0",
                shape=(pt, pz, py, px, h, w),
                chunks=(1, 1, 1, 1, h, w),
                dtype=self.brillouin_dtype,
                compressor=ZARR_COMPRESSOR,
                fill_value=0,
                dimension_separator="/",
                overwrite=True,
            )
            group.attrs["multiscales"] = [{
                "version": "0.4",
                "datasets": [{"path": "0"}],
                "axes": [
                    {"name": "t", "type": "time"},
                    {"name": "z", "type": "space"},
                    {"name": "y", "type": "space"},
                    {"name": "x", "type": "space"},
                    {"name": "cam_y", "type": "space"},
                    {"name": "cam_x", "type": "space"},
                ],
            }]
            group.attrs["comment"] = self.comment
            how = "uncompressed, written as it comes"
        self._b_frame_shape = (h, w)

        logger.notice(
            f"[Save] {self.brillouin_name}: {pt * pz * py * px} point(s) x {w}x{h} px, "
            f"{self.brillouin_dtype.name}, {_size_text(nbytes)} {how} "
            f"({time.perf_counter() - t0:.1f} s)"
        )
        if self.planned_frame_shape and tuple(self.planned_frame_shape) != (h, w):
            ph, pw = self.planned_frame_shape
            logger.warning(
                f"[Save] the Brillouin frames are {w}x{h} px where {pw}x{ph} were planned "
                "from the ROI and binning: the file follows the frames actually received"
            )

    def _allocate_raman(self, n_spectral: int):
        pt, pz, py, px = self.grid_shape
        step_x, step_y, step_z = self.raman_scale_um
        path = self._path(self.raman_name)

        if self.container == "tiff":
            shape = (pt, pz, n_spectral, py, px)
            ome = {"axes": "TCZYX"}
            if step_x:
                ome.update({"PhysicalSizeX": float(step_x), "PhysicalSizeXUnit": "µm"})
            if step_y:
                ome.update({"PhysicalSizeY": float(step_y), "PhysicalSizeYUnit": "µm"})
            mm = tifffile.memmap(path, shape=shape, dtype=np.float32,
                                 photometric="minisblack", metadata=ome)
            self._mmaps.append(mm)
            self._r_arr = mm if mm.shape == shape else mm.reshape(shape)
        else:
            group = zarr.open_group(path, mode="w")
            self._r_arr = group.create_dataset(
                "0",
                shape=(pt, n_spectral, pz, py, px),
                # One chunk per map line: rewritten at each of its points
                # (a few ms), never more than one line from complete.
                chunks=(1, n_spectral, 1, 1, px),
                dtype=np.float32,
                compressor=ZARR_COMPRESSOR,
                fill_value=0.0,
                dimension_separator="/",
                overwrite=True,
            )
            group.attrs["multiscales"] = [{
                "version": "0.4",
                "datasets": [{
                    "path": "0",
                    "coordinateTransformations": [{
                        "type": "scale",
                        "scale": [1.0, 1.0, float(step_z or 1.0),
                                  float(step_y or 1.0), float(step_x or 1.0)],
                    }],
                }],
                "axes": [
                    {"name": "t", "type": "time"},
                    {"name": "spectral", "type": "spectral"},
                    {"name": "z", "type": "space", "unit": "micrometer"},
                    {"name": "y", "type": "space", "unit": "micrometer"},
                    {"name": "x", "type": "space", "unit": "micrometer"},
                ],
            }]
            group.attrs["raman_axis"] = self.raman_axis
            group.attrs["comment"] = self.comment

    def _flush_mmaps(self):
        self._last_flush = time.monotonic()
        for mm in self._mmaps:
            try:
                mm.flush()
            except Exception as e:
                logger.warning(f"[Save] TIFF flush failed: {type(e).__name__}: {e}")

    def _release_files(self):
        """Flush and let go of every file, so the folder can be moved or deleted."""
        self._flush_mmaps()
        self._mmaps = []
        self._b_arr = None
        self._r_arr = None
        if self._csv_handle is not None:
            try:
                self._csv_handle.close()
            except OSError:
                pass
            self._csv_handle = None
            self._csv = None
