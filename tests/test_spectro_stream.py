"""A spectro map written to disk point by point, while it is acquired.

What it has to guarantee: a map is never held whole in memory, every point
written survives the program dying, and what is read back is exactly what the
camera gave.
"""

import csv
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import numpy as np
import pytest
import tifffile
import zarr

PACKAGE_PARENT = Path(__file__).resolve().parents[2]


def _dataset(grid=(1, 1, 2, 3), binning=1, frame=(16, 24), raman_n=None):
    """What SpectroManager._create_dataset(in_memory=False) describes a map with."""
    ds = {
        "version": "test",
        "grid_shape": grid,
        "axis_order": ("t", "z", "y", "x"),
        "serpentine": True,
        "metadata": {"acquisition_parameters": {"step_x_um": 2.0, "step_y_um": 3.0}},
    }
    if binning is not None:
        ds["brillouin_binning"] = binning
        ds["brillouin_planned_shape"] = frame
    if raman_n:
        ds["raman_n_spectral"] = raman_n
        ds["raman_axis"] = np.linspace(800.0, 850.0, raman_n)
        ds["raman_axis_unit"] = "nm"
    return ds


def _serpentine(grid):
    pt, pz, py, px = grid
    for t in range(pt):
        for z in range(pz):
            for y in range(py):
                for x in (range(px) if y % 2 == 0 else reversed(range(px))):
                    yield t, z, y, x


def _frame(i, shape, scale=1):
    """Whole camera counts over the full 16 bits, in float32 as PiCam_Manager.snap gives them."""
    return np.random.default_rng(i).integers(0, 65536, shape).astype(np.float32) * scale


def _spectrum(i, n):
    return (np.arange(n, dtype=np.float32) + 0.25 * i).astype(np.float32)


def _acquire(stream, grid, shape, *, raman_n=None, scale=1, sync=False):
    frames, spectra = {}, {}
    for lin, (t, z, y, x) in enumerate(_serpentine(grid)):
        if stream.has_brillouin:
            frames[(t, z, y, x)] = _frame(lin, shape, scale)
            stream.write_brillouin(t, z, y, x, frames[(t, z, y, x)], point_index=lin)
        if raman_n:
            spectra[(t, z, y, x)] = _spectrum(lin, raman_n)
            stream.write_raman(t, z, y, x, spectra[(t, z, y, x)], point_index=lin)
        stream.point_done(lin, (t, z, y, x), (2.0 * x, 3.0 * y, 0.0))
        if sync:
            stream.wait_written()
    return frames, spectra


def _open(tmp_path, dataset, fmt):
    from DeepLight.gui.managers.Save_Manager import SaveManager

    return SaveManager().open_spectro_stream(str(tmp_path), "map", "a comment", dataset, fmt)


def _metadata(root):
    with open(os.path.join(root, "metadata.json"), encoding="utf-8") as fh:
        return json.load(fh)


def _positions(root):
    with open(os.path.join(root, "positions.csv"), newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_a_zarr_map_reads_back_exactly_with_one_file_per_point(tmp_path):
    grid, shape = (1, 1, 2, 3), (16, 24)
    dataset = _dataset(grid, 1, shape)
    stream = _open(tmp_path, dataset, "OME-Zarr")
    frames, _ = _acquire(stream, grid, shape)
    root = stream.close(dataset)

    arr = zarr.open_group(os.path.join(root, "brillouin.zarr"), mode="r")["0"]
    assert arr.dtype == np.uint16 and arr.shape == (1, 1, 2, 3, 16, 24)
    assert arr.chunks == (1, 1, 1, 1, 16, 24)
    assert arr.compressor.cname == "lz4"                       # lossless, the fast one
    for (t, z, y, x), frame in frames.items():
        assert np.array_equal(arr[t, z, y, x], frame.astype(np.uint16))

    chunk_files = [p for p in Path(root, "brillouin.zarr", "0").rglob("*")
                   if p.is_file() and not p.name.startswith(".")]
    assert len(chunk_files) == 6                               # one per point, not 25

    meta = _metadata(root)
    assert meta["complete"] is True and meta["in_progress"] is False
    assert meta["points_acquired"] == 6 and meta["comment"] == "a comment"
    assert meta["storage"]["brillouin"]["dtype"] == "uint16"
    rows = _positions(root)
    assert len(rows) == 6
    assert (rows[3]["y_index"], rows[3]["x_index"]) == ("1", "2")   # serpentine, acquisition order


def test_a_binned_map_is_stored_in_uint32_without_clipping(tmp_path):
    from DeepLight.gui.managers.Spectro_Stream import brillouin_storage_dtype

    assert brillouin_storage_dtype("1x1") == np.uint16
    assert brillouin_storage_dtype("2x2") == np.uint32

    grid, shape = (1, 1, 1, 2), (8, 8)
    dataset = _dataset(grid, "2x2", shape)
    stream = _open(tmp_path, dataset, "OME-Zarr")
    frames, _ = _acquire(stream, grid, shape, scale=4)          # sums of 4 pixels: up to 262140
    root = stream.close(dataset)

    arr = zarr.open_group(os.path.join(root, "brillouin.zarr"), mode="r")["0"]
    assert arr.dtype == np.uint32
    assert max(int(f.max()) for f in frames.values()) > 65535
    for (t, z, y, x), frame in frames.items():
        assert np.array_equal(arr[t, z, y, x], frame.astype(np.uint32))


def test_an_ome_tiff_map_keeps_its_layout_and_lets_go_of_the_file(tmp_path):
    grid, shape = (1, 1, 2, 3), (16, 24)
    dataset = _dataset(grid, 1, shape)
    stream = _open(tmp_path, dataset, "OME-TIFF")
    frames, _ = _acquire(stream, grid, shape)
    root = stream.close(dataset)

    with tifffile.TiffFile(os.path.join(root, "brillouin.ome.tif")) as tf:
        series = tf.series[0]
        data = series.asarray()
    # As the end-of-map save always wrote it: Z = point y * px + x.
    assert series.axes == "ZYX" and data.shape == (6, 16, 24) and data.dtype == np.uint16
    for (_t, _z, y, x), frame in frames.items():
        assert np.array_equal(data[y * 3 + x], frame.astype(np.uint16))

    os.rename(root, root + "_moved")                           # no file left open


@pytest.mark.parametrize("fmt", ["OME-TIFF", "OME-Zarr"])
def test_a_raman_map_is_streamed_in_the_layout_it_always_had(tmp_path, fmt):
    grid, n = (1, 1, 3, 4), 50
    dataset = _dataset(grid, None, raman_n=n)
    stream = _open(tmp_path, dataset, fmt)
    _, spectra = _acquire(stream, grid, None, raman_n=n)
    root = stream.close(dataset)

    if fmt == "OME-TIFF":
        with tifffile.TiffFile(os.path.join(root, "raman.ome.tif")) as tf:
            series = tf.series[0]
            cube = series.asarray()
        assert series.axes == "ZYX" and cube.shape == (n, 3, 4)
        for (_t, _z, y, x), spectrum in spectra.items():
            assert np.array_equal(cube[:, y, x], spectrum)
    else:
        arr = zarr.open_group(os.path.join(root, "raman.zarr"), mode="r")["0"]
        assert arr.shape == (1, n, 1, 3, 4) and arr.dtype == np.float32
        for (t, z, y, x), spectrum in spectra.items():
            assert np.array_equal(arr[t, :, z, y, x], spectrum)
    assert os.path.isfile(os.path.join(root, "raman_axis.csv"))
    assert _metadata(root)["raman_axis"]["unit"] == "nm"


_CHILD = """
import os, sys
sys.path.insert(0, {package_parent!r})
import numpy as np
from DeepLight.gui.managers.Save_Manager import SaveManager

dataset = {dataset!r}
dataset["metadata"] = {{}}
stream = SaveManager().open_spectro_stream({folder!r}, "map", "", dataset, {fmt!r})
order = [(0, 0, 0, 0), (0, 0, 0, 1), (0, 0, 0, 2), (0, 0, 1, 2), (0, 0, 1, 1), (0, 0, 1, 0)]
for lin, (t, z, y, x) in enumerate(order[:3]):
    frame = np.random.default_rng(lin).integers(0, 65536, (16, 24)).astype(np.float32)
    stream.write_brillouin(t, z, y, x, frame, point_index=lin)
    stream.point_done(lin, (t, z, y, x), (0.0, 0.0, 0.0))
stream.wait_written()
os._exit(3)          # killed: no close, no flush, no metadata rewritten
"""


@pytest.mark.parametrize("fmt", ["OME-TIFF", "OME-Zarr"])
def test_the_points_written_survive_the_program_dying(tmp_path, fmt):
    dataset = {"grid_shape": (1, 1, 2, 3), "axis_order": ("t", "z", "y", "x"),
               "brillouin_binning": 1, "brillouin_planned_shape": (16, 24)}
    script = _CHILD.format(package_parent=str(PACKAGE_PARENT), dataset=dataset,
                           folder=str(tmp_path), fmt=fmt)
    result = subprocess.run([sys.executable, "-c", textwrap.dedent(script)],
                            capture_output=True, text=True, timeout=120, check=False)
    assert result.returncode == 3, result.stderr
    root = os.path.join(str(tmp_path), "map")

    meta = _metadata(root)
    assert meta["in_progress"] is True and meta["complete"] is False
    assert len(_positions(root)) == 3

    if fmt == "OME-TIFF":
        data = tifffile.imread(os.path.join(root, "brillouin.ome.tif")).reshape(6, 16, 24)
        stored = [data[0], data[1], data[2], data[5]]          # points (y,x) 00, 01, 02, then 12
    else:
        arr = zarr.open_group(os.path.join(root, "brillouin.zarr"), mode="r")["0"]
        stored = [arr[0, 0, 0, 0], arr[0, 0, 0, 1], arr[0, 0, 0, 2], arr[0, 0, 1, 2]]
    for lin in range(3):
        assert np.array_equal(stored[lin], _frame(lin, (16, 24)).astype(np.uint16))
    assert not stored[3].any()                                 # never acquired


def test_a_write_that_keeps_failing_stops_the_map_and_keeps_the_rest(tmp_path):
    from DeepLight.gui.managers.Spectro_Stream import SpectroStreamError

    grid, shape = (1, 1, 2, 3), (16, 24)
    dataset = _dataset(grid, 1, shape)
    stream = _open(tmp_path, dataset, "OME-Zarr")
    stream.RETRY_DELAY_S = 0.0
    original = stream._store_brillouin
    attempts = []

    def disk_full_at_the_third_point(index, data):
        if index == (0, 0, 0, 2):
            attempts.append(index)
            raise OSError(28, "No space left on device")
        return original(index, data)

    stream._store_brillouin = disk_full_at_the_third_point
    with pytest.raises(SpectroStreamError):
        _acquire(stream, grid, shape, sync=True)
    root = stream.close(dataset)

    assert len(attempts) == stream.WRITE_ATTEMPTS               # tried again before giving up
    meta = _metadata(root)
    assert meta["complete"] is False and meta["points_acquired"] == 2
    assert "No space left on device" in meta["write_error"]
    assert len(_positions(root)) == 2                           # exactly the points on disk


def test_a_frame_that_is_not_whole_counts_is_said_in_the_log(tmp_path):
    from DeepLight.gui.widgets.Log_Widget import logger

    log = tmp_path / "session.log"
    logger.open_session_file(str(log))
    try:
        dataset = _dataset((1, 1, 1, 1), 1, (4, 4))
        stream = _open(tmp_path, dataset, "OME-Zarr")
        stream.write_brillouin(0, 0, 0, 0, np.full((4, 4), 10.6, np.float32), point_index=0)
        stream.point_done(0, (0, 0, 0, 0), (0.0, 0.0, 0.0))
        root = stream.close(dataset)
    finally:
        logger.close_session_file()

    arr = zarr.open_group(os.path.join(root, "brillouin.zarr"), mode="r")["0"]
    assert int(arr[0, 0, 0, 0].max()) == 11
    assert "not in whole counts" in log.read_text(encoding="utf-8")


def test_an_hdf5_bls_map_is_exported_from_its_zarr_which_stays(tmp_path):
    import h5py
    from DeepLight.gui.managers.Save_Manager import SaveManager

    grid, shape, n = (1, 1, 2, 3), (16, 24), 20
    dataset = _dataset(grid, 1, shape, raman_n=n)
    stream = _open(tmp_path, dataset, "HDF5-BLS")
    frames, spectra = _acquire(stream, grid, shape, raman_n=n)
    root = stream.close(dataset)
    assert os.path.isdir(os.path.join(root, "brillouin.zarr"))  # streamed as Zarr

    seen = []
    path = SaveManager().export_spectro_hdf5(root, progress=lambda done, total: seen.append((done, total)))

    assert os.path.dirname(path) == root and path.endswith(".h5")
    assert seen[-1][0] == seen[-1][1]
    with h5py.File(path, "r") as h5:
        assert h5["Brillouin"].attrs["HDF5_BLS_version"] == "1.0"
        raw = h5["Brillouin/Measure/Raw data"]
        assert raw.shape == (1, 1, 2, 3, 16, 24) and raw.dtype == np.uint16
        for (t, z, y, x), frame in frames.items():
            assert np.array_equal(raw[t, z, y, x], frame.astype(np.uint16))
        cube = h5["Raman/spectra"]
        assert cube.shape == (1, 1, 2, 3, n)
        for (t, z, y, x), spectrum in spectra.items():
            assert np.array_equal(cube[t, z, y, x], spectrum)
        assert h5["Brillouin/Measure/Positions"].shape == (6, 3)
    assert os.path.isdir(os.path.join(root, "brillouin.zarr"))  # kept
    assert _metadata(root)["data_files"]["hdf5_bls"] == os.path.basename(path)


def test_the_window_exports_hdf5_off_its_thread_and_hears_back(tmp_path, qapp):
    """The export runs in a plain thread; its reports reach the window in the
    window's own thread, where widgets may be touched."""
    import threading

    from DeepLight.gui.main_window import MainWindow
    from DeepLight.gui.managers.Save_Manager import SaveManager
    from PySide6.QtCore import QCoreApplication, QObject

    class Window(QObject):
        _start_spectro_hdf5_export = MainWindow._start_spectro_hdf5_export
        _on_spectro_export_progress = MainWindow._on_spectro_export_progress
        _on_spectro_export_done = MainWindow._on_spectro_export_done
        _on_spectro_export_failed = MainWindow._on_spectro_export_failed
        _wait_for_spectro_exports = MainWindow._wait_for_spectro_exports

        def __init__(self):
            super().__init__()
            self.save_manager = SaveManager()
            self.status = []

        def _on_spectro_status_changed(self, text):
            self.status.append((text, threading.current_thread() is threading.main_thread()))

    grid, shape = (1, 1, 2, 3), (16, 24)
    dataset = _dataset(grid, 1, shape)
    stream = _open(tmp_path, dataset, "HDF5-BLS")
    _acquire(stream, grid, shape)
    root = stream.close(dataset)

    window = Window()
    window._start_spectro_hdf5_export(root)
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and not any("saved" in s for s, _ in window.status):
        QCoreApplication.processEvents()
        time.sleep(0.01)
    window._wait_for_spectro_exports()

    texts = [s for s, _ in window.status]
    assert any(s.startswith("HDF5-BLS saved:") and s.endswith(".h5") for s in texts), texts
    assert all(in_window_thread for _, in_window_thread in window.status)


def test_a_map_streams_through_the_worker_without_holding_its_frames(tmp_path, qapp):
    from DeepLight.gui.managers.Save_Manager import SaveManager
    from DeepLight.gui.managers.Spectro_Manager import (
        SpectroManager,
        _SpectroMappingWorker,
    )

    manager = SpectroManager()
    scan = {"pixels_x": 3, "pixels_y": 2, "pixels_z": 1, "n_repeats": 1,
            "size_x_um": 4.0, "size_y_um": 2.0, "step_x_um": 2.0, "step_y_um": 2.0}
    modes = {"brillouin": True, "raman": False}
    params = {"exposure_ms": 10.0, "binning": "1x1", "roi_enabled": True,
              "roi_x": 100, "roi_y": 200, "roi_width": 40, "roi_height": 20}
    save = {"format": "OME-Zarr"}

    dataset = manager._create_dataset(scan, modes, params, {}, save, in_memory=False)
    assert "brillouin_images" not in dataset                    # nothing allocated for the frames
    stream = SaveManager().open_spectro_stream(str(tmp_path), "map", "", dataset, "OME-Zarr")
    pixels = manager._build_serpentine_grid(3, 2, 1, 1)
    worker = _SpectroMappingWorker(
        hardware=None, positioner_manager=None, scan_parameters=scan, modes=modes,
        brillouin_params=params, raman_params={}, save_params=save, pixel_list=pixels,
        dataset=dataset, mapping_started_t0=time.perf_counter(), stream=stream,
    )
    finished = []
    worker.sigFinished.connect(lambda d: finished.append(d))
    worker.run()

    assert finished and finished[0]["saved_path"] == stream.root
    assert "save_error" not in finished[0]
    arr = zarr.open_group(os.path.join(stream.root, "brillouin.zarr"), mode="r")["0"]
    assert arr.shape == (1, 1, 2, 3, 20, 40) and arr.dtype == np.uint16
    for info in pixels:
        expected = worker._mock_brillouin_image(
            x_idx=info["x_index"], y_idx=info["y_index"], z_idx=info["z_index"],
            t_index=info["linear_index"], params=params,
        )
        stored = arr[0, info["z_index"], info["y_index"], info["x_index"]]
        assert np.array_equal(stored, expected.astype(np.uint16))
    assert _metadata(stream.root)["complete"] is True


def test_the_spectro_panel_says_how_a_map_will_be_stored(qapp):
    from DeepLight.gui.widgets.Spectro_Panel_Widget import SpectroPanelWidget

    panel = SpectroPanelWidget()
    panel.button_brillouin.setChecked(True)
    panel.button_raman.setChecked(False)

    panel.set_brillouin_binning("1x1")
    assert panel.data_type_edit.text().startswith("uint16")
    size_1x1 = float(panel.estimated_size_edit.text().split()[0])

    panel.set_brillouin_binning("2x2")
    assert panel.data_type_edit.text().startswith("uint32")
    size_2x2 = float(panel.estimated_size_edit.text().split()[0])
    # A quarter of the pixels, each twice as wide.
    assert size_2x2 == pytest.approx(size_1x1 / 2, rel=0.01)
