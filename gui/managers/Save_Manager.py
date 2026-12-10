import os
import time
import json
import csv
import numpy as np
from datetime import datetime
from threading import Lock

import h5py
import tifffile
import zarr

from ..widgets.Log_Widget import logger
from .Provenance import acquisition_provenance, physical_pixel_size_um
from .Scan_Types import infer_image_axes
from .Spectro_Stream import (
    BRILLOUIN_ZARR,
    METADATA_JSON,
    POSITIONS_CSV,
    RAMAN_ZARR,
    SpectroStream,
    _write_json_atomic,
)

NGFF_AXES_TCZYX = [
    {"name": "t", "type": "time"},
    {"name": "c", "type": "channel"},
    {"name": "z", "type": "space"},
    {"name": "y", "type": "space"},
    {"name": "x", "type": "space"},
]

def make_unique_path(
    folder: str,
    name: str,
    ext: str,
    default_stem: str,
) -> str:
    """
    Build a unique path inside 'folder', guaranteeing the extension 'ext'.
    - empty name -> default_stem + HHMMSS + ext
    - name without an extension -> ext is appended
    - name that already has an extension:
        - if ext is given and differs, it is replaced by ext (controlled behaviour)
        - otherwise the existing extension is kept
    - if the file exists -> _001, _002, ... is inserted before the extension
    """
    os.makedirs(folder, exist_ok=True)

    name = (name or "").strip()
    if not name:
        name = f"{default_stem}_{time.strftime('%H%M%S')}{ext}"

    base, e = os.path.splitext(name)

    if not e:
        # pas d'ext -> on force ext
        e = ext
    else:
        # déjà une ext: si ext demandé explicitement, on force ext
        if ext and e.lower() != ext.lower():
            e = ext

    if not base:
        base = f"{default_stem}_{time.strftime('%H%M%S')}"

    path = os.path.join(folder, base + e)
    if not os.path.exists(path):
        return path

    k = 1
    while True:
        cand = os.path.join(folder, f"{base}_{k:03d}{e}")
        if not os.path.exists(cand):
            return cand
        k += 1

class SaveManager:
    """
    Handles manual saves and REC sessions.

    Save current view:
      - OME-TIFF (CYX)
      - OME-Zarr (TCZYX with T=1, Z=1)

    REC:
      - OME-TIFF: buffered in RAM, then written at the end
      - OME-Zarr: streamed as it goes (TCZYX)

    Spectro maps: written point by point as they are acquired
    (open_spectro_stream, see Spectro_Stream); HDF5-BLS exported from the
    streamed Zarr once the map is over (export_spectro_hdf5).
    """

    def __init__(self):
        self._lock = Lock()

        # session REC
        self._rec_active = False
        self._rec_path = None
        self._rec_log_path = None
        self._rec_comment = ""
        self._rec_channels = []

        # OME-Zarr streaming state
        self._rec_root = None
        self._rec_arr0 = None
        self._rec_n2 = 1
        self._rec_n3 = 1
        self._rec_z = 1

        # OME-TIFF REC (écriture à la fin)
        self._rec_mode = None          # "ome-zarr" | "ome-tiff"
        self._rec_stack = None         # np.ndarray (T,C,Z,Y,X) float32
        self._rec_scan_params = {}

    def _norm_fmt(self, fmt: str) -> str:
        f = (fmt or "").strip().upper().replace("_", "-").replace(" ", "")
        if f in ("OME-TIFF", "OMETIFF"):
            return "OME-TIFF"
        if f in ("OME-ZARR", "OMEZARR", "ZARR"):
            return "OME-ZARR"
        if f in ("HDF5-BLS", "HDF5BLS", "H5-BLS", "H5BLS", "HD5F-BLS"):
            return "HDF5-BLS"
        return (fmt or "").strip().upper()

    #: A mosaic below this stops being worth a pyramid; the overhead of the
    #: extra levels outweighs what a viewer saves by not decoding it whole.
    PYRAMID_MIN_SIDE_PX = 2048

    #: Past this, a classic TIFF can no longer address its own data and BigTIFF
    #: is the only option. Same threshold tifffile uses when it decides by
    #: itself, so a file written here and one written by imwrite() agree.
    #: It matters which side of it a file lands on: ImageJ's own TIFF reader
    #: does not open BigTIFF at all, and neither it nor a tiled layout is worth
    #: imposing on a file small enough not to need them.
    BIGTIFF_THRESHOLD_BYTES = 2 ** 32 - 2 ** 25

    @staticmethod
    def _pyramid_levels(height: int, width: int, arr=None):
        """Successive half-resolution copies, largest first.

        Returns an empty list for an image small enough that a viewer opens it
        whole anyway, so a modest mosaic is not padded with useless levels.
        """
        if arr is None:
            return []
        levels = []
        current = arr
        while (min(current.shape[-2], current.shape[-1]) > SaveManager.PYRAMID_MIN_SIDE_PX):
            current = current[..., ::2, ::2]
            levels.append(current)
        return levels

    #: A write this large gets a line in the log before it starts, with the RAM
    #: free at that moment: if it never ends -- the process frozen or killed --
    #: that line is all that says what was being attempted.
    LOG_START_ABOVE_BYTES = 256 * 2**20

    @staticmethod
    def _size_text(nbytes: int) -> str:
        nbytes = int(nbytes)
        return f"{nbytes / 2**30:.2f} GiB" if nbytes >= 2**30 else f"{nbytes / 2**20:.1f} MiB"

    @staticmethod
    def _ram_free_text() -> str:
        try:
            import psutil
            vm = psutil.virtual_memory()
            return f"{vm.available / 2**30:.1f} of {vm.total / 2**30:.1f} GiB RAM free"
        except Exception:
            return "RAM free unknown"

    def _logged_write(self, what: str, nbytes: int, write, *args, **kwargs):
        """Run one save, ``write(*args, **kwargs)``, and leave its trace in the log files.

        notice and error rather than info: only those reach the session log on
        disk, and a save is exactly what has to be traceable afterwards -- a
        failed one most of all, whose message used to live only in a status
        label. The failure is logged with its traceback and then raised again:
        the caller still decides what the interface shows.
        """
        if int(nbytes) >= self.LOG_START_ABOVE_BYTES:
            logger.notice(f"[Save] {what}: writing {self._size_text(nbytes)} ({self._ram_free_text()})")
        t0 = time.perf_counter()
        try:
            path = write(*args, **kwargs)
        except Exception as e:
            logger.exception(
                f"[Save] {what} FAILED after {time.perf_counter() - t0:.1f} s "
                f"({self._size_text(nbytes)} of data, {self._ram_free_text()}): "
                f"{type(e).__name__}: {e}"
            )
            raise
        logger.notice(
            f"[Save] {what} saved ({self._size_text(nbytes)}, "
            f"{time.perf_counter() - t0:.1f} s): {path}"
        )
        return path

    def _warn_if_bigtiff(self, label: str, nbytes: int):
        """Say so before a write that will silently become a BigTIFF.

        tifffile changes format on its own past the 4 GB a classic TIFF can
        address. The file stays valid and Fiji reads it through Bio-Formats, but
        ImageJ's own TIFF reader does not open BigTIFF at all -- which looks
        like a corrupt file rather than a format one. Cheaper to read it in the
        log than to work it out from the file afterwards.
        """
        if int(nbytes) <= self.BIGTIFF_THRESHOLD_BYTES:
            return
        logger.warning(
            f"[{label}] {int(nbytes) / 2**30:.1f} GiB exceeds what a classic TIFF can "
            "address: written as BigTIFF. Fiji opens it through Bio-Formats; ImageJ's "
            "own TIFF reader does not. Use OME-Zarr to keep the file readable everywhere."
        )

    def _make_omero_metadata(self, name: str, channels: list[str]) -> dict:
        return {
            "name": str(name),
            "channels": [{"label": str(c)} for c in channels],
        }

    def set_context(self, optics: dict | None = None, lasers: dict | None = None,
                    corrections: dict | None = None, polarization: dict | None = None):
        """Optics, running lasers, dark/flat state and the polarisation chain.

        Pushed in by MainWindow, which owns the panels, so this manager keeps
        knowing nothing about widgets.
        """
        self._optics = dict(optics or {})
        self._lasers = dict(lasers or {})
        self._corrections = dict(corrections or {})
        self._polarization = dict(polarization or {})

    def _provenance(self, scan_params: dict, comment: str) -> dict:
        return acquisition_provenance(
            scan_params=scan_params or {},
            optics=getattr(self, "_optics", {}),
            lasers=getattr(self, "_lasers", {}),
            comment=comment,
            corrections=getattr(self, "_corrections", {}),
            polarization=getattr(self, "_polarization", {}),
        )

    def _ome_physical_size(self, scan_params: dict) -> dict:
        """OME PhysicalSize fields, omitting any axis whose spacing is unknown.

        Stating a wrong size would be worse than stating none: a viewer trusts
        it and scale bars silently lie.
        """
        x, y, z = physical_pixel_size_um(scan_params)
        meta = {}
        if x:
            meta["PhysicalSizeX"] = float(x)
            meta["PhysicalSizeXUnit"] = "µm"
        if y:
            meta["PhysicalSizeY"] = float(y)
            meta["PhysicalSizeYUnit"] = "µm"
        if z:
            meta["PhysicalSizeZ"] = float(z)
            meta["PhysicalSizeZUnit"] = "µm"
        return meta

    def _ngff_scale_tczyx(self, scan_params: dict) -> list[dict]:
        """NGFF coordinateTransformations for a TCZYX dataset.

        Required by the spec for a multiscales entry, and the only place a
        Zarr reader looks for the voxel size. Unknown axes get 1.0, which is
        what NGFF means by "no scaling stated".
        """
        x, y, z = physical_pixel_size_um(scan_params)
        return [{
            "type": "scale",
            "scale": [1.0, 1.0, float(z or 1.0), float(y or 1.0), float(x or 1.0)],
        }]

    def _write_sidecar(self, path: str, comment: str, scan_params: dict,
                       channels=None, extra: dict | None = None) -> str:
        """Text record beside a TIFF: readable first, exhaustive second.

        The provenance block comes first and answers the questions one actually
        asks of an old file; the raw scan parameters stay underneath it so
        nothing is lost, rather than being the whole document as before.
        """
        sidecar = os.path.splitext(path)[0] + ".json"
        payload = {
            "provenance": self._provenance(scan_params, comment),
            "channels": [str(c) for c in (channels or [])],
            "scan_params": scan_params or {},
        }
        if extra:
            payload.update(extra)
        self._write_json(sidecar, payload)
        return sidecar

    def _start_run_log(self, path: str, fmt: str, reps: int, height: int, width: int):
        """Begin the log that travels with this acquisition.

        Beside the data and sharing its name, like the JSON sidecar: what the
        provenance states about the run, the log says about how it went --
        every warning, every retry, every device that answered slowly. Written
        as it goes, so it survives a run that never reaches its last frame.
        """
        self._rec_log_path = logger.open_run_file(os.path.splitext(path)[0] + ".log")
        logger.info(
            f"[REC] {fmt} session: {os.path.basename(path)} — "
            f"{reps} rep(s) x {self._rec_z} plane(s) x {len(self._rec_channels)} channel(s), "
            f"{height}x{width} px, channels {self._rec_channels}"
        )

    def _rec_frame_shape(self, scan_parameters: dict) -> tuple[int, int]:
        """(rows, columns) of one frame, as the backend actually builds it.

        Not pixel_values[1], pixel_values[0]: the fast galvo does not sweep the
        image's x axis. X-Galvo scans the sample's y direction, so a frame comes
        out transposed with respect to the order the scan rows are listed in,
        and a REC buffer shaped from that order refuses every frame written into
        it. Only a square field hid it. Derived here the same way the execution
        plan derives it, so the buffer and the frames cannot disagree.
        """
        pixel_values = list(scan_parameters.get("pixel_values", []) or [])
        axis_order = list(scan_parameters.get("axis_order", []) or [])
        active = [a for a in axis_order if a != "None"]

        if len(active) >= 2:
            rows = {name: i for i, name in enumerate(axis_order) if name != "None"}
            image_x_axis, image_y_axis = infer_image_axes(active[0], active[1])
            try:
                return (max(1, int(pixel_values[rows[image_y_axis]])),
                        max(1, int(pixel_values[rows[image_x_axis]])))
            except (KeyError, IndexError, TypeError, ValueError) as e:
                logger.warning(f"[REC] could not infer the frame shape ({e}); using the row order")

        dim_x = int(pixel_values[0]) if len(pixel_values) > 0 else 1
        dim_y = int(pixel_values[1]) if len(pixel_values) > 1 else 1
        return max(1, dim_y), max(1, dim_x)

    def _now_iso(self) -> str:
        return datetime.now().isoformat(timespec="seconds")
    
    def _write_json(self, path: str, payload: dict) -> None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, default=str)

    @staticmethod
    def _points_acquired(dataset: dict) -> tuple[int, int]:
        """(points acquired, points planned) of a spectro map.

        Points are acquired in order, so the first `acquired` rows of the
        acquisition order are exactly the ones that hold data. A map stopped
        part way -- or whose last point was cut short -- has fewer.
        """
        valid = dataset.get("pixel_valid")
        order = dataset.get("acquisition_order_indices")
        planned = len(order) if order is not None else 0
        if valid is None:
            return planned, planned
        return int(np.count_nonzero(np.asarray(valid))), int(np.asarray(valid).size)

    def _write_positions_csv(self, path: str, dataset: dict) -> None:
        order = np.asarray(dataset.get("acquisition_order_indices", []), dtype=np.int32)
        pos_um = np.asarray(dataset.get("acquisition_order_positions_um", []), dtype=np.float32)
        acquired, _planned = self._points_acquired(dataset)

        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["linear_index", "t_index", "z_index", "y_index", "x_index", "x_um", "y_um", "z_um"])

            # Only the points that hold data: the rows past them were allocated
            # for the whole map and, in a map stopped part way, are zeros that
            # would read as points at the origin.
            n = min(len(order), len(pos_um), acquired)
            for i in range(n):
                row_idx = order[i]
                if len(row_idx) == 4:
                    t_idx, z_idx, y_idx, x_idx = int(row_idx[0]), int(row_idx[1]), int(row_idx[2]), int(row_idx[3])
                else:
                    t_idx, z_idx, y_idx, x_idx = 0, int(row_idx[0]), int(row_idx[1]), int(row_idx[2])
                x_um, y_um, z_um = [float(v) for v in pos_um[i]]
                writer.writerow([i, t_idx, z_idx, y_idx, x_idx, x_um, y_um, z_um])

    # ---------- manual save (what you see) ----------

    def save_current_view(
        self,
        folder: str,
        filename: str,
        fmt: str,
        comment: str,
        images_by_channel: dict,
        scan_params: dict,
    ) -> str:
        """
        images_by_channel: channel -> 2D array, already transposed (exactly what is on screen)
        """
        fmt = self._norm_fmt(fmt)
        nbytes = 4 * sum(int(np.size(img)) for img in images_by_channel.values())   # float32
        return self._logged_write(
            f"view ({fmt})", nbytes, self._save_current_view,
            folder, filename, fmt, comment, images_by_channel, scan_params,
        )

    def _save_current_view(self, folder, filename, fmt, comment, images_by_channel, scan_params) -> str:
        os.makedirs(folder, exist_ok=True)

        if fmt == "OME-TIFF":
            return self.save_current_view_ome_tiff(folder, filename, comment, images_by_channel, scan_params)

        if fmt == "OME-ZARR":
            return self.save_current_view_ome_zarr(folder, filename, comment, images_by_channel, scan_params)

        raise ValueError(f"Unsupported format: {fmt}")

    def save_current_view_ome_tiff(
        self,
        folder: str,
        filename: str,
        comment: str,
        images_by_channel: dict,
        scan_params: dict,
    ) -> str:
        """
        One multi-channel OME-TIFF file: axes CYX.
        -> works with Fiji Bio-Formats and with Napari.
        """
        path = make_unique_path(folder, filename, ext=".ome.tif", default_stem="VIEW")

        channels = list(images_by_channel.keys())
        stack = np.stack([np.asarray(images_by_channel[ch]) for ch in channels], axis=0).astype(np.float32, copy=False)
        # stack: (C, Y, X)

        ome_metadata = {
            "axes": "CYX",
            "Channel": [{"Name": str(ch)} for ch in channels],
        }
        # Sans PhysicalSize, Fiji et Napari ouvrent l'image en pixels et les
        # micromètres sont perdus : l'échelle doit être dans l'OME, pas
        # seulement dans le sidecar.
        ome_metadata.update(self._ome_physical_size(scan_params))

        with self._lock:
            tifffile.imwrite(
                path,
                stack,
                photometric="minisblack",
                metadata=ome_metadata,     # tifffile génère l’OME-XML
            )

            self._write_sidecar(path, comment, scan_params, channels=channels)

        return path

    def save_current_view_ome_zarr(
        self,
        folder: str,
        filename: str,
        comment: str,
        images_by_channel: dict,
        scan_params: dict,
    ) -> str:
        """
        Write a "simple" OME-Zarr for the current view:
        data shape = (T=1, C, Z=1, Y, X) with axes "tczyx"
        """
        os.makedirs(folder, exist_ok=True)

        zarr_path = make_unique_path(folder, filename, ext=".zarr", default_stem="VIEW")

        channels = list(images_by_channel.keys())
        stack_cyx = np.stack([np.asarray(images_by_channel[ch], dtype=np.float32) for ch in channels], axis=0)  # (C,Y,X)
        data = stack_cyx[None, :, None, :, :]  # (1, C, 1, Y, X)

        # store zarr (v2 par défaut) + metadata NGFF minimal
        root = zarr.open_group(zarr_path, mode="w")

        arr0 = root.create_dataset(
            "0",
            shape=data.shape,
            data=data,
            chunks=(1, 1, 1, min(256, data.shape[-2]), min(256, data.shape[-1])),
            dtype=np.float32,
            overwrite=True,
        )

        root.attrs["multiscales"] = [{
            "version": "0.4",
            "datasets": [{
                "path": "0",
                # Requis par NGFF, et seul endroit où un lecteur Zarr trouve la
                # taille du voxel.
                "coordinateTransformations": self._ngff_scale_tczyx(scan_params),
            }],
            "axes": NGFF_AXES_TCZYX,
        }]
        root.attrs["omero"] = self._make_omero_metadata(os.path.basename(zarr_path), channels)

        root.attrs["comment"] = comment or ""
        root.attrs["created"] = self._now_iso()
        root.attrs["provenance"] = json.loads(
            json.dumps(self._provenance(scan_params, comment), default=str)
        )
        root.attrs["scan_params"] = json.loads(json.dumps(scan_params or {}, default=str))

        return zarr_path

    def save_snapshot_png(
        self,
        folder: str,
        filename: str,
        image,
        comment: str = "",
        scan_params: dict | None = None,
        channel: str | None = None,
        scalebar_um: float | None = None,
    ) -> str:
        """Write a displayed image as PNG, with the record it cannot hold.

        A PNG is a picture, not data: no pixel size, no acquisition parameters.
        The same JSON sidecar as the TIFF saves goes next to it, so a figure
        pasted into a notebook can still be traced back to its acquisition.
        """
        return self._logged_write(
            f"snapshot{f' {channel}' if channel else ''} (PNG)",
            4 * int(image.width()) * int(image.height()),
            self._save_snapshot_png,
            folder, filename, image, comment, scan_params, channel, scalebar_um,
        )

    def _save_snapshot_png(self, folder, filename, image, comment, scan_params, channel, scalebar_um) -> str:
        stem = (filename or "").strip()
        if channel and stem:
            stem = f"{stem}_{channel}"
        elif channel:
            stem = str(channel)

        path = make_unique_path(folder, stem, ext=".png", default_stem="SNAP")

        with self._lock:
            if not image.save(path, "PNG"):
                raise IOError(f"could not write {path}")

            extra = {"snapshot": {
                "width_px": int(image.width()),
                "height_px": int(image.height()),
                "channel": str(channel) if channel else None,
                "scalebar_um": scalebar_um,
            }}
            self._write_sidecar(
                path, comment, scan_params or {},
                channels=[channel] if channel else None,
                extra=extra,
            )

        return path

    def save_mosaic(
        self,
        folder: str,
        filename: str,
        comment: str,
        mosaic,
        scan_params: dict,
        mosaic_params: dict | None = None,
    ) -> str:
        """
        Save a stitching mosaic as OME-TIFF.

        - 2D mosaic -> axes "YX"
        - 3D mosaic -> axes "ZYX" (one plane per Z/P stack-axis index)

        A JSON sidecar accompanies the file (scan params + mosaic + comment).
        """
        return self._logged_write(
            "mosaic (OME-TIFF)", 4 * int(np.size(mosaic)), self._save_mosaic,
            folder, filename, comment, mosaic, scan_params, mosaic_params,
        )

    def _save_mosaic(self, folder, filename, comment, mosaic, scan_params, mosaic_params) -> str:
        os.makedirs(folder, exist_ok=True)

        arr = np.asarray(mosaic, dtype=np.float32)
        if arr.ndim == 3 and arr.shape[0] == 1:
            arr = arr[0]

        axes = "ZYX" if arr.ndim == 3 else "YX"

        path = make_unique_path(folder, filename, ext=".ome.tif", default_stem="MOSAIC")

        levels = self._pyramid_levels(arr.shape[-2], arr.shape[-1], arr)

        # A pyramid is only useful with tiles, and tiles and BigTIFF are only
        # worth their cost on a mosaic big enough to need them. Forcing both on
        # every mosaic put small ones out of reach of ImageJ's own TIFF reader,
        # which opens neither, and padded a 50 px mosaic out to a full 256 px
        # tile. So: strips and a classic TIFF unless the data says otherwise.
        pyramidal = bool(levels)
        total_bytes = int(arr.nbytes) + sum(int(level.nbytes) for level in levels)
        bigtiff = total_bytes > self.BIGTIFF_THRESHOLD_BYTES
        layout = {"tile": (256, 256)} if pyramidal else {}

        if bigtiff:
            logger.info(
                f"[Mosaic] {total_bytes / 2**30:.1f} GiB: written as BigTIFF, which "
                "Fiji reads through Bio-Formats but ImageJ's own TIFF reader does not."
            )

        with self._lock:
            mosaic_metadata = {"axes": axes}
            mosaic_metadata.update(self._ome_physical_size(scan_params))

            with tifffile.TiffWriter(path, bigtiff=bigtiff, ome=True) as tif:
                tif.write(
                    arr,
                    photometric="minisblack",
                    metadata=mosaic_metadata,
                    subifds=len(levels),
                    **layout,
                )
                # Halved copies, so a viewer can pan a large mosaic without
                # decoding it whole.
                for level in levels:
                    tif.write(
                        level,
                        photometric="minisblack",
                        subfiletype=1,
                        **layout,
                    )

            self._write_sidecar(
                path, comment, scan_params,
                extra={
                    "axes": axes,
                    "shape": list(arr.shape),
                    "mosaic_params": mosaic_params or {},
                },
            )

        return path

    # ---------- REC ----------

    def start_rec_session(
        self,
        fmt: str,
        folder: str,
        filename: str,
        scan_parameters: dict,
        comment: str = "",
        channels=None,
    ) -> bool:
        """
        REC session:
        - OME-TIFF: buffered in RAM (T,C,Z,Y,X), written at finish_rec_session()
        - OME-Zarr: streamed (written as it goes)
        """
        self.finish_rec_session()

        fmt_u = self._norm_fmt(fmt)
        os.makedirs(folder, exist_ok=True)

        # Nom auto si vide
        if not (filename or "").strip():
            filename = "REC_" + time.strftime("%H%M%S")

        # Channels
        if channels is None:
            channels = list(scan_parameters.get("active_channels") or ["default"])
        self._rec_channels = [str(c) for c in channels]

        # Dims
        reps = int(scan_parameters.get("repetitions", 1))
        pix = list(scan_parameters.get("pixel_values", [256, 256, 1, 1]))

        Y, X = self._rec_frame_shape(scan_parameters)

        active_axes = list(scan_parameters.get("active_axes") or [])
        self._rec_n2 = int(pix[2]) if len(active_axes) >= 3 else 1
        self._rec_n3 = int(pix[3]) if len(active_axes) >= 4 else 1
        self._rec_z = self._rec_n2 * self._rec_n3

        self._rec_comment = comment or ""
        self._rec_scan_params = json.loads(json.dumps(scan_parameters, default=str))
        self._rec_log_path = None

        # -------- OME-TIFF (écrit à la fin) --------
        if fmt_u == "OME-TIFF":
            path = make_unique_path(folder, filename, ext=".ome.tif", default_stem="REC")
            self._rec_path = path
            self._start_run_log(path, fmt_u, reps, Y, X)

            # buffer en RAM
            shape = (reps, len(self._rec_channels), self._rec_z, Y, X)
            nbytes = 4 * int(np.prod(shape))
            logger.notice(
                f"[Save] REC (OME-TIFF) started: {self._size_text(nbytes)} held in RAM "
                f"until the end ({self._ram_free_text()}), then written to {path}"
            )
            try:
                self._rec_stack = np.zeros(shape, dtype=np.float32)
                self._rec_active = True
                self._rec_mode = "ome-tiff"
                return True
            except Exception as e:
                logger.exception(f"[REC] Could not allocate OME-TIFF buffer: {type(e).__name__}: {e}")
                self.finish_rec_session()
                return False

        # -------- OME-ZARR (streaming) --------
        if fmt_u == "OME-ZARR":
            try:
                path = make_unique_path(folder, filename, ext=".zarr", default_stem="REC")
                self._rec_path = path
                self._start_run_log(path, fmt_u, reps, Y, X)

                # zarr group
                root = zarr.open_group(path, mode="w")

                arr0 = root.create_dataset(
                    "0",
                    shape=(reps, len(self._rec_channels), self._rec_z, Y, X),
                    chunks=(1, 1, 1, min(256, Y), min(256, X)),
                    dtype=np.float32,
                    overwrite=True,
                )

                # ---- NGFF minimal metadata ----
                root.attrs["multiscales"] = [{
                    "version": "0.4",
                    "datasets": [{
                        "path": "0",
                        "coordinateTransformations":
                            self._ngff_scale_tczyx(self._rec_scan_params),
                    }],
                    "axes": NGFF_AXES_TCZYX,
                }]
                root.attrs["omero"] = self._make_omero_metadata(os.path.basename(path), self._rec_channels)

                root.attrs["comment"] = self._rec_comment
                root.attrs["created"] = self._now_iso()
                root.attrs["channels"] = self._rec_channels
                root.attrs["provenance"] = json.loads(json.dumps(
                    self._provenance(self._rec_scan_params, self._rec_comment), default=str
                ))
                root.attrs["scan_params"] = self._rec_scan_params

                self._rec_root = root
                self._rec_arr0 = arr0
                self._rec_active = True
                self._rec_mode = "ome-zarr"

                logger.notice(
                    f"[Save] REC (OME-Zarr) started, written as it is acquired "
                    f"({self._size_text(4 * int(np.prod(arr0.shape)))} at most): {path}"
                )
                return True

            except Exception as e:
                logger.exception(f"[REC] Could not start OME-Zarr session: {type(e).__name__}: {e}")
                self.finish_rec_session()
                return False

        logger.error(f"[REC] Unsupported REC format: {fmt}")
        self.finish_rec_session()
        return False

    def _index_tuple_to_z(self, idx_tuple: tuple) -> int:
        i2 = int(idx_tuple[0]) if len(idx_tuple) >= 1 else 0
        i3 = int(idx_tuple[1]) if len(idx_tuple) >= 2 else 0
        return i2 * self._rec_n3 + i3
    
    def append_rec_frame(self, rep: int, idx_tuple: tuple, images_by_channel: dict):
        """
        Streaming only (OME-Zarr):
          writes arr0[rep, c, z, :, :]
        idx_tuple: () or (i2,) or (i2,i3)
        """
        if not self._rec_active:
            return

        z = self._index_tuple_to_z(idx_tuple)

        # -------- OME-TIFF buffer --------
        if self._rec_mode == "ome-tiff":
            if self._rec_stack is None:
                return
            with self._lock:
                for ci, ch in enumerate(self._rec_channels):
                    img = images_by_channel.get(ch)
                    if img is None:
                        continue
                    self._rec_stack[rep, ci, z, :, :] = np.asarray(img, dtype=np.float32, order="C")
            return

        # -------- OME-Zarr streaming --------
        if self._rec_mode != "ome-zarr" or self._rec_arr0 is None:
            return

        with self._lock:
            for ci, ch in enumerate(self._rec_channels):
                img = images_by_channel.get(ch)
                if img is None:
                    continue
                img = np.asarray(img, dtype=np.float32, order="C")
                self._rec_arr0[rep, ci, z, :, :] = img
    
    def finish_rec_session(self):
        """
        - OME-TIFF: writes the file at the end (TCZYX stack)
        - OME-Zarr: nothing to do, the state is just reset

        Returns the path written, or None when no session was running: a script
        driving an acquisition has no status bar to read it from.
        """
        with self._lock:
            mode = self._rec_mode
            path = self._rec_path
            stack = self._rec_stack
            channels = list(self._rec_channels)
            comment = self._rec_comment
            scan_params = dict(self._rec_scan_params)
            had_log = self._rec_log_path is not None

            # reset état (toujours)
            self._rec_active = False
            self._rec_mode = None
            self._rec_path = None
            self._rec_root = None
            self._rec_arr0 = None
            self._rec_channels = []
            self._rec_n2 = 1
            self._rec_n3 = 1
            self._rec_z = 1
            self._rec_stack = None
            self._rec_comment = ""
            self._rec_scan_params = {}

        try:
            # écriture OME-TIFF hors du lock (I/O)
            if mode == "ome-tiff" and path and stack is not None:
                self._logged_write(
                    "REC (OME-TIFF)", stack.nbytes, self._write_rec_tiff,
                    path, stack, channels, comment, scan_params,
                )
            elif mode == "ome-zarr" and path:
                logger.notice(f"[Save] REC (OME-Zarr) closed: {path}")
        finally:
            # After the write, so the log records whether the file actually
            # landed, and closed whatever happened -- an aborted run keeps the
            # log of why.
            if had_log:
                if path:
                    logger.notice(f"[REC] session closed: {os.path.basename(path)}")
                logger.close_run_file()
                self._rec_log_path = None

        return path

    def _write_rec_tiff(self, path, stack, channels, comment, scan_params) -> str:
        ome_metadata = {
            "axes": "TCZYX",
            "Channel": [{"Name": str(ch)} for ch in channels],
        }
        ome_metadata.update(self._ome_physical_size(scan_params))

        self._warn_if_bigtiff("REC", stack.nbytes)
        tifffile.imwrite(
            path,
            stack,  # (T,C,Z,Y,X)
            photometric="minisblack",
            metadata=ome_metadata,
        )

        self._write_sidecar(
            path, comment, scan_params,
            channels=channels,
            extra={"axes_numpy": "TCZYX"},
        )
        return path

    # ---------- Spectro dataset ----------
    #: Format version, matching HDF5_BLS_Version in the HDF5_BLS package.
    HDF5_BLS_VERSION = "1.0"

    def _write_hdf5_bls(self, path: str, dataset: dict, metadata: dict, comment: str) -> str:
        """HDF5-BLS file of a map held in memory (see _write_hdf5_bls_frames)."""
        brillouin = None
        if "brillouin_images" in dataset:
            brillouin = np.asarray(dataset["brillouin_images"], dtype=np.float32)
            if brillouin.ndim == 5:                   # (Z, Y, X, H, W) -> prepend T
                brillouin = brillouin[np.newaxis]
        raman = None
        if "raman_spectra" in dataset:
            raman = np.asarray(dataset["raman_spectra"], dtype=np.float32)
            if raman.ndim == 4:
                raman = raman[np.newaxis]
        return self._write_hdf5_bls_frames(
            path,
            brillouin=brillouin,
            raman=raman,
            raman_layout="TZYXL",
            raman_axis_block=self._raman_axis_block(dataset),
            raman_state=dict((dataset.get("metadata") or {}).get("raman") or {}),
            positions=self._positions_array(dataset),
            metadata=metadata,
            comment=comment,
        )

    def _write_hdf5_bls_frames(
        self,
        path: str,
        *,
        brillouin=None,
        raman=None,
        raman_layout: str = "TZYXL",
        raman_axis_block: dict | None = None,
        raman_state: dict | None = None,
        positions=None,
        metadata: dict | None = None,
        comment: str = "",
        provenance: dict | None = None,
        progress=None,
    ) -> str:
        """Write a spectro map as a single HDF5-BLS 1.0 file, one frame at a time.

        brillouin: (T, Z, Y, X, H, W); raman: (T, Z, Y, X, L) ("TZYXL") or
        (T, L, Z, Y, X) as the Raman Zarr holds it ("TLZYX"). Either may be a
        numpy array or a Zarr array: only one frame, or one map line of
        spectra, is read at a time, so the memory used does not grow with the
        map. progress(done, total) is called after each of them.

        The layout follows the HDF5_BLS reference package (v1.0.1), read from
        its own source rather than guessed: a root "Brillouin" group carrying
        the format version, measure groups below it, and datasets whose meaning
        is given by a "Brillouin_type" attribute drawn from a fixed vocabulary.

            /Brillouin                     Brillouin_type="Root", HDF5_BLS_version
            /Brillouin/Measure             Brillouin_type="Measure" + metadata attrs
            /Brillouin/Measure/Raw data    Brillouin_type="Raw_data"
            /Brillouin/Measure/Frequency   Brillouin_type="Abscissa_5_5" + Unit
            /Brillouin/Measure/Positions   Brillouin_type="Other"

        The file is written with h5py directly rather than through the package:
        HDF5_BLS 1.0.1 cannot be imported on this project's Python because its
        wrapper uses f-strings with nested same-type quotes, which is 3.12+
        syntax, while the acquisition environment runs 3.10. Writing the same
        structure ourselves keeps the format without pinning the whole project
        to a newer interpreter.
        """
        metadata = dict(metadata or {})
        n_frames = int(np.prod(brillouin.shape[:4])) if brillouin is not None else 0
        if raman is not None:
            if raman_layout == "TZYXL":
                r_t, r_z, r_y, r_x, r_l = (int(v) for v in raman.shape)
            else:
                r_t, r_l, r_z, r_y, r_x = (int(v) for v in raman.shape)
            n_lines = r_t * r_z * r_y
        else:
            n_lines = 0
        total = max(1, n_frames + n_lines)
        done = 0

        def step():
            nonlocal done
            done += 1
            if progress is not None:
                progress(done, total)

        with h5py.File(path, "w") as h5:
            root = h5.create_group("Brillouin")
            root.attrs["Brillouin_type"] = "Root"
            root.attrs["HDF5_BLS_version"] = self.HDF5_BLS_VERSION

            measure = root.create_group("Measure")
            measure.attrs["Brillouin_type"] = "Measure"

            if brillouin is not None:
                shape = tuple(int(v) for v in brillouin.shape)
                raw = measure.create_dataset(
                    "Raw data", shape=shape, dtype=brillouin.dtype,
                    chunks=(1, 1, 1, 1) + shape[4:],
                    compression="gzip", compression_opts=4,
                )
                for index in np.ndindex(*shape[:4]):
                    raw[index] = brillouin[index]
                    step()
                raw.attrs["Brillouin_type"] = "Raw_data"
                raw.attrs["Dimensions"] = "T, Z, Y, X, camera_y, camera_x"
                # No "Frequency" abscissa: the Brillouin frequency of each
                # camera column comes from the analysis, not the acquisition.
                # (It used to be filled with the *Raman* wavelengths whenever
                # the two lengths happened to match -- another axis entirely.)

            if raman is not None:
                # Raman beside the Brillouin tree, not inside it: HDF5-BLS has
                # no vocabulary for it, and a reader of the standard should
                # find exactly the standard under /Brillouin.
                group = h5.create_group("Raman")
                data = group.create_dataset(
                    "spectra", shape=(r_t, r_z, r_y, r_x, r_l), dtype=np.float32,
                    chunks=(1, 1, 1, r_x, r_l),
                    compression="gzip", compression_opts=4,
                )
                for t in range(r_t):
                    for z in range(r_z):
                        for y in range(r_y):
                            if raman_layout == "TZYXL":
                                line = np.asarray(raman[t, z, y])                # (X, L)
                            else:
                                line = np.asarray(raman[t, :, z, y, :]).T        # (L, X) -> (X, L)
                            data[t, z, y] = line
                            step()
                data.attrs["Dimensions"] = "T, Z, Y, X, spectral"
                axis_block = dict(raman_axis_block or {})
                axis = group.create_dataset(
                    "axis", data=np.asarray(axis_block.get("values", []), dtype=np.float64)
                )
                axis.attrs["Unit"] = str(axis_block.get("unit", "pixel"))
                axis.attrs["Note"] = str(axis_block.get("note", ""))
                self._write_h5_attrs(group, "RAMAN", dict(raman_state or {}))

            positions = np.zeros((0,), dtype=np.float32) if positions is None else np.asarray(positions)
            if positions.size:
                pos = measure.create_dataset("Positions", data=positions)
                pos.attrs["Brillouin_type"] = "Other"
                pos.attrs["Dimensions"] = "point, (x, y, z)"
                pos.attrs["Unit"] = "um"

            # The reference implementation stores every attribute as text.
            measure.attrs["Name"] = os.path.basename(path)
            measure.attrs["Created"] = self._now_iso()
            measure.attrs["Comment"] = str(comment or "")
            measure.attrs["Producer"] = "DeepLight"
            measure.attrs["MEASURE.Grid_shape"] = str(metadata.get("grid_shape", []))
            measure.attrs["MEASURE.Axis_order"] = str(metadata.get("axis_order", []))
            measure.attrs["MEASURE.Serpentine"] = str(bool(metadata.get("serpentine", False)))

            for section in ("acquisition_parameters", "brillouin_parameters",
                            "raman_parameters", "save_parameters", "modalities", "bipd"):
                self._write_h5_attrs(measure, section, metadata.get(section, {}))

            # Same provenance as the other formats, flattened into the attribute
            # naming HDF5-BLS uses, so a .h5 is as traceable as a .tif sidecar.
            self._write_h5_attrs(measure, "PROVENANCE",
                                 provenance if provenance else self._provenance({}, comment))

        return path

    @staticmethod
    def _write_h5_attrs(group, section: str, values: dict):
        """Flatten one metadata block into HDF5 attributes.

        Stored as text, as the reference implementation does, so anything
        nested keeps its JSON form rather than being dropped.
        """
        for key, value in dict(values or {}).items():
            name = f"{section}.{key}"
            if isinstance(value, (int, float, bool, str)):
                group.attrs[name] = str(value)
            else:
                group.attrs[name] = json.dumps(value, default=str)

    @staticmethod
    def _raman_axis_block(dataset: dict) -> dict:
        """Unit and value of every spectral plane of a Raman map ({} without one).

        Detector pixels unless a calibration applied when the map started; the
        note says which, and why.
        """
        if "raman_spectra" in dataset:
            n_pixels = int(np.asarray(dataset["raman_spectra"]).shape[-1])
        elif dataset.get("raman_n_spectral"):
            # A map streamed to disk: no array in memory, only its length.
            n_pixels = int(dataset["raman_n_spectral"])
        else:
            return {}
        values = dataset.get("raman_axis")
        unit = str(dataset.get("raman_axis_unit", "pixel") or "pixel")
        if values is None:
            values, unit = np.arange(n_pixels, dtype=np.float64), "pixel"
        state = dict((dataset.get("metadata") or {}).get("raman") or {})
        note = str(dict(state.get("axis") or {}).get("note", "") or "")
        return {
            "unit": unit,
            "n_pixels": n_pixels,
            "note": note,
            "values": [float(v) for v in np.asarray(values, dtype=np.float64)],
        }

    @staticmethod
    def _spectro_steps_um(metadata_block: dict) -> tuple:
        """(x, y, z) step of a spectro map in µm, None where it is unknown or zero."""
        params = dict((metadata_block or {}).get("acquisition_parameters") or {})

        def step(key):
            try:
                value = float(params.get(key) or 0.0)
            except (TypeError, ValueError):
                return None
            return value if value > 0.0 else None

        return step("step_x_um"), step("step_y_um"), step("step_z_um")

    @staticmethod
    def _write_raman_axis_csv(path: str, axis_block: dict) -> None:
        """One line per spectral plane: its index and its value.

        Also a valid calibration file for Spectral_Calibration, should the
        axis of one map ever be needed to label another.
        """
        unit = axis_block.get("unit", "pixel")
        column = "wavelength_nm" if unit == "nm" else "pixel"
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(f"# unit = {unit}\n")
            if axis_block.get("note"):
                fh.write(f"# note = {axis_block['note']}\n")
            fh.write(f"index,{column}\n")
            for i, value in enumerate(axis_block.get("values") or []):
                fh.write(f"{i},{value:.6f}\n" if unit == "nm" else f"{i},{int(round(value))}\n")

    @staticmethod
    def _positions_array(dataset: dict) -> np.ndarray:
        """Stage position of each acquired point, in acquisition order.

        Same source as positions.csv, so the two formats describe the same
        points: each row is (x, y, z) in µm.
        """
        # No `or []` here: positions arrive as a numpy array, whose truth value
        # is ambiguous and raises rather than falling back.
        positions = dataset.get("acquisition_order_positions_um")
        if positions is None:
            return np.zeros((0,), dtype=np.float32)
        try:
            return np.asarray(positions, dtype=np.float32)
        except (TypeError, ValueError):
            return np.zeros((0,), dtype=np.float32)

    def save_spectro_dataset(
        self,
        folder: str,
        filename: str,
        comment: str,
        dataset: dict,
        fmt: str = "OME-TIFF",
    ) -> str:
        """Save a spectro map (layout: see _save_spectro_dataset), and log it.

        The size logged is what the map holds in memory -- the Brillouin frames
        and the Raman spectra -- since that is what the write has to get through.
        """
        nbytes = sum(
            int(getattr(dataset.get(key), "nbytes", 0) or 0)
            for key in ("brillouin_images", "raman_spectra")
        )
        acquired, planned = self._points_acquired(dataset)
        return self._logged_write(
            f"spectro map ({self._norm_fmt(fmt)}, {acquired}/{planned} points)", nbytes,
            self._save_spectro_dataset, folder, filename, comment, dataset, fmt,
        )

    def _save_spectro_dataset(
        self,
        folder: str,
        filename: str,
        comment: str,
        dataset: dict,
        fmt: str = "OME-TIFF",
    ) -> str:
        """
        Save a spectro dataset in a plain layout:

        OME-TIFF:
            <root>/
                metadata.json
                positions.csv
                brillouin.ome.tif   (when present)
                raman.ome.tif       (when present: TCZYX, Z = spectral plane)
                raman_axis.csv      (when Raman is present: value of each plane)

        OME-ZARR:
            <root>/
                metadata.json
                positions.csv
                brillouin.zarr      (when present)
                raman.zarr          (when present: t, spectral, z, y, x)
                raman_axis.csv      (when Raman is present)

        HDF5-BLS: one .h5, Brillouin under /Brillouin as the standard has it,
        Raman under /Raman beside it.
        """
        os.makedirs(folder, exist_ok=True)
        fmt = self._norm_fmt(fmt)

        if fmt not in ("OME-TIFF", "OME-ZARR", "HDF5-BLS"):
            raise ValueError(f"Unsupported spectro format: {fmt}")

        if fmt == "HDF5-BLS":
            # One self-describing file rather than a folder of side-car files.
            path = make_unique_path(folder, filename, ext=".h5", default_stem="SPECTRO")
            block = dict(dataset.get("metadata", {}) or {})
            block.update({
                "grid_shape": list(dataset.get("grid_shape", ())),
                "axis_order": list(dataset.get("axis_order", ())),
                "serpentine": bool(dataset.get("serpentine", False)),
            })
            return self._write_hdf5_bls(path, dataset, block, comment)

        root_path = make_unique_path(folder, filename, ext="", default_stem="SPECTRO")
        os.makedirs(root_path, exist_ok=True)

        metadata_block = dict(dataset.get("metadata", {}) or {})
        points_acquired, points_planned = self._points_acquired(dataset)
        metadata = self._spectro_metadata(dataset, comment, points_acquired, points_planned)
        metadata["data_files"] = {}

        self._write_spectro_files(root_path, fmt, comment, dataset, metadata, metadata_block)
        self._write_json(os.path.join(root_path, "metadata.json"), metadata)

        return root_path

    def _spectro_metadata(self, dataset: dict | None, comment: str,
                          points_acquired: int, points_planned: int) -> dict:
        """Body of a spectro map's metadata.json, the same whichever way it is written."""
        dataset = dataset or {}
        metadata_block = dict(dataset.get("metadata", {}) or {})
        return {
            # The spectro grid has its own geometry below, so the provenance
            # here is the part that does not depend on it: build, optics, lasers.
            "provenance": self._provenance({}, comment),
            "created": self._now_iso(),
            "comment": comment or "",
            "format_version": str(dataset.get("version", "spectro_mock")),
            # A map stopped part way is saved as far as it went. The points it
            # never reached -- including one whose exposure was cut short --
            # hold zeros in the data files; positions.csv lists only the
            # acquired ones, in acquisition order.
            "points_acquired": points_acquired,
            "points_planned": points_planned,
            "complete": points_acquired == points_planned,
            "grid_shape": list(dataset.get("grid_shape", ())),
            "axis_order": list(dataset.get("axis_order", ())),
            "serpentine": bool(dataset.get("serpentine", False)),
            "modalities": dict(metadata_block.get("modalities", {}) or {}),
            "acquisition_parameters": dict(metadata_block.get("acquisition_parameters", {}) or {}),
            "brillouin_parameters": dict(metadata_block.get("brillouin_parameters", {}) or {}),
            # The camera crop the frames were taken through: it sets the last two
            # axes of the Brillouin array and how big the file is, so a dataset
            # that does not state it cannot be read back without guessing.
            "brillouin_roi": dict(metadata_block.get("brillouin_roi", {}) or {}),
            "raman_parameters": dict(metadata_block.get("raman_parameters", {}) or {}),
            "save_parameters": dict(metadata_block.get("save_parameters", {}) or {}),
            # Spectrograph setting, detector rows and binning, calibration and
            # excitation, as they were for the whole map.
            "raman": dict(metadata_block.get("raman", {}) or {}),
            "raman_axis": self._raman_axis_block(dataset),
            # BIPD filter state at the start and end of the map, and every
            # automatic re-optimisation of its liquid crystal ({} without one).
            "bipd": dict(metadata_block.get("bipd", {}) or {}),
            "data_files": {},
            "axis_interpretation": {
                "brillouin_ome_tiff": {
                    "axes": "TZCYX",
                    "T": "repetition index (currently always 1 in spectro mock)",
                    "Z": "linear scan index within each XY serpentine plane"
                         " (y * pixels_x + x); positions.csv gives its stage position",
                    "C": "mapping z index",
                    "Y": "camera image y",
                    "X": "camera image x",
                },
                "raman_ome_tiff": {
                    "axes": "TCZYX",
                    "T": "repetition index",
                    "C": "mapping z index",
                    "Z": "spectral index: detector pixel, or wavelength via raman_axis.csv",
                    "Y": "mapping y index",
                    "X": "mapping x index",
                },
                "brillouin_ome_zarr": {
                    "axes": "t, z, y, x, cam_y, cam_x",
                    "t": "repetition index",
                    "z, y, x": "mapping indices; positions.csv gives each point's stage position",
                    "cam_y, cam_x": "camera image",
                },
                "raman_ome_zarr": {
                    "axes": "t, spectral, z, y, x",
                    "spectral": "detector pixel, or wavelength via raman_axis.csv",
                    "z, y, x": "mapping indices",
                },
            },
        }

    def _write_spectro_files(self, root_path: str, fmt: str, comment: str, dataset: dict,
                             metadata: dict, metadata_block: dict) -> None:
        """The data files of a map held in memory, written at the end of it."""
        # Un seul fichier de positions dans tous les cas
        positions_csv_name = "positions.csv"
        self._write_positions_csv(os.path.join(root_path, positions_csv_name), dataset)
        metadata["data_files"]["positions"] = positions_csv_name

        # -------------------------
        # Brillouin
        # dataset["brillouin_images"] attendu en (Z, Y, X, H, W)
        # -------------------------
        if "brillouin_images" in dataset:
            arr = np.asarray(dataset["brillouin_images"], dtype=np.float32)
            # Handle legacy (pz, py, px, h, w) — prepend t=1 dimension
            if arr.ndim == 5:
                arr = arr[np.newaxis]
            pt, pz, py, px, h, w = arr.shape
            n_points = py * px

            if fmt == "OME-TIFF":
                stack = np.zeros((pt, n_points, pz, h, w), dtype=np.float32)

                order = np.asarray(dataset.get("acquisition_order_indices", []), dtype=np.int32)

                for linear_idx in range(len(order)):
                    row = order[linear_idx]
                    if len(row) == 4:
                        t_idx, z_idx, y_idx, x_idx = int(row[0]), int(row[1]), int(row[2]), int(row[3])
                    else:
                        t_idx, z_idx, y_idx, x_idx = 0, int(row[0]), int(row[1]), int(row[2])

                    if not (0 <= t_idx < pt and 0 <= z_idx < pz and 0 <= y_idx < py and 0 <= x_idx < px):
                        continue

                    point_idx = int(y_idx * px + x_idx)
                    stack[t_idx, point_idx, z_idx, :, :] = arr[t_idx, z_idx, y_idx, x_idx, :, :]

                out_name = "brillouin.ome.tif"
                self._warn_if_bigtiff("Spectro", stack.nbytes)
                # The grid point is the Z index, not a channel. The array and
                # the page order are the same either way -- only the label
                # changes -- but a map of 51x51 points declared as 2601
                # channels is a file no viewer opens: Bio-Formats has to build
                # 2601 Channel objects out of a 240 kB OME-XML, and ImageJ then
                # has to make a 2601-channel composite out of the result. As
                # 2601 Z slices it is an ordinary stack, and the OME-XML is
                # 644 bytes. A reader that just takes the array back sees no
                # difference at all.
                tifffile.imwrite(
                    os.path.join(root_path, out_name),
                    stack,
                    photometric="minisblack",
                    metadata={"axes": "TZCYX"},
                )
            else:
                out_name = "brillouin.zarr"
                zarr_path = os.path.join(root_path, out_name)
                root = zarr.open_group(zarr_path, mode="w")
                root.create_dataset(
                    "0",
                    data=arr,
                    shape=arr.shape,
                    chunks=(1, 1, 1, 1, min(256, arr.shape[-2]), min(256, arr.shape[-1])),
                    dtype=np.float32,
                    overwrite=True,
                )
                root.attrs["multiscales"] = [{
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
                root.attrs["comment"] = comment or ""

            metadata["data_files"]["brillouin"] = out_name

        # -------------------------
        # Raman : un spectre par point de la carte.
        # dataset["raman_spectra"] en (T, Z, Y, X, L), L = pixels spectraux.
        # Écrit en cube image : XY = la zone balayée, et l'axe spectral en
        # pile, pour qu'une carte s'ouvre comme une série d'images -- une
        # par pixel spectral -- dans Fiji comme dans napari.
        # -------------------------
        if "raman_spectra" in dataset:
            arr = np.asarray(dataset["raman_spectra"], dtype=np.float32)
            # Handle legacy (pz, py, px, L) — prepend t=1 dimension
            if arr.ndim == 4:
                arr = arr[np.newaxis]

            step_x, step_y, step_z = self._spectro_steps_um(metadata_block)
            axis_block = metadata["raman_axis"]

            # Beside the cube in every format: the value of each spectral plane.
            axis_csv = "raman_axis.csv"
            self._write_raman_axis_csv(os.path.join(root_path, axis_csv), axis_block)
            metadata["data_files"]["raman_axis"] = axis_csv

            if fmt == "OME-TIFF":
                # (T, Z, Y, X, L) -> (T, C = mapping z, Z = spectral, Y, X).
                # OME has no spectral axis; Z is the one a viewer scrolls
                # through as a stack, which is what a hyperspectral map is.
                cube = np.ascontiguousarray(np.moveaxis(arr, 4, 2))
                out_name = "raman.ome.tif"
                ome = {"axes": "TCZYX"}
                if step_x:
                    ome.update({"PhysicalSizeX": float(step_x), "PhysicalSizeXUnit": "µm"})
                if step_y:
                    ome.update({"PhysicalSizeY": float(step_y), "PhysicalSizeYUnit": "µm"})
                self._warn_if_bigtiff("Spectro", cube.nbytes)
                tifffile.imwrite(
                    os.path.join(root_path, out_name),
                    cube,
                    photometric="minisblack",
                    metadata=ome,
                )
            else:
                # NGFF 0.4: time first, then one custom-typed axis, then space.
                # The spectral axis is that custom axis -- named for what it is,
                # rather than passed off as a spatial z.
                cube = np.ascontiguousarray(np.moveaxis(arr, 4, 1))   # (T, L, Z, Y, X)
                out_name = "raman.zarr"
                zarr_path = os.path.join(root_path, out_name)
                root = zarr.open_group(zarr_path, mode="w")
                root.create_dataset(
                    "0",
                    data=cube,
                    shape=cube.shape,
                    chunks=(1, cube.shape[1], 1, min(32, cube.shape[3]), min(32, cube.shape[4])),
                    dtype=np.float32,
                    overwrite=True,
                )
                root.attrs["multiscales"] = [{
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
                root.attrs["raman_axis"] = axis_block
                root.attrs["comment"] = comment or ""

            metadata["data_files"]["raman"] = out_name

    # ---------- Spectro map streamed to disk ----------

    def open_spectro_stream(
        self,
        folder: str,
        filename: str,
        comment: str,
        dataset: dict,
        fmt: str = "OME-TIFF",
    ) -> SpectroStream:
        """Create a map's folder and start writing it as it is acquired.

        The way a map is saved now (see Spectro_Stream): called when the map
        starts, so a folder that cannot be written refuses the map before it
        begins, not after it. The SpectroMappingWorker hands each point to the
        returned stream and closes it at the end. HDF5-BLS maps are streamed
        to OME-Zarr; export_spectro_hdf5 makes the .h5 from it afterwards.
        """
        fmt = self._norm_fmt(fmt)
        if fmt not in ("OME-TIFF", "OME-ZARR", "HDF5-BLS"):
            raise ValueError(f"Unsupported spectro format: {fmt}")

        try:
            root_path = make_unique_path(folder, filename, ext="", default_stem="SPECTRO")
            metadata_block = dict(dataset.get("metadata", {}) or {})
            created = self._now_iso()

            def metadata_fn(ds, acquired, planned):
                payload = self._spectro_metadata(ds if ds is not None else dataset,
                                                 comment, acquired, planned)
                payload["created"] = created
                return payload

            stream = SpectroStream(
                root_path,
                fmt,
                dataset.get("grid_shape", (1, 1, 1, 1)),
                metadata_fn,
                brillouin_binning=dataset.get("brillouin_binning"),
                planned_frame_shape=dataset.get("brillouin_planned_shape"),
                raman_axis_block=self._raman_axis_block(dataset) or None,
                raman_scale_um=self._spectro_steps_um(metadata_block),
                comment=comment,
            )
            stream.open(dataset)
        except Exception as e:
            logger.exception(f"[Save] spectro map: the files could not be created in "
                             f"{folder!r}: {type(e).__name__}: {e}")
            raise

        via = " as OME-Zarr, the .h5 exported at the end" if fmt == "HDF5-BLS" else ""
        logger.notice(f"[Save] spectro map ({fmt}) written to disk as it is acquired{via}: "
                      f"{root_path} ({self._ram_free_text()})")
        return stream

    @staticmethod
    def _read_positions_csv(path: str) -> np.ndarray:
        """(x, y, z) in µm of every point listed in a map's positions.csv."""
        rows = []
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                rows.append((float(row["x_um"]), float(row["y_um"]), float(row["z_um"])))
        return np.asarray(rows, dtype=np.float32).reshape(-1, 3)

    def export_spectro_hdf5(self, root_path: str, progress=None) -> str:
        """The HDF5-BLS file of a map streamed to disk, written inside its folder.

        Read from the map's Zarr one frame at a time, so the memory used does
        not depend on the size of the map; the Zarr is left as it is, and stays
        the reference should the export fail. progress(done, total) is called
        after each frame or line of spectra. Returns the .h5 path.
        """
        b_path = os.path.join(root_path, BRILLOUIN_ZARR)
        r_path = os.path.join(root_path, RAMAN_ZARR)
        brillouin = zarr.open_group(b_path, mode="r")["0"] if os.path.isdir(b_path) else None
        raman = zarr.open_group(r_path, mode="r")["0"] if os.path.isdir(r_path) else None
        if brillouin is None and raman is None:
            raise FileNotFoundError(f"no Zarr data to export in {root_path}")
        nbytes = sum(int(a.nbytes) for a in (brillouin, raman) if a is not None)
        name = os.path.basename(os.path.normpath(root_path))
        path = make_unique_path(root_path, name, ext=".h5", default_stem="SPECTRO")
        return self._logged_write(
            "HDF5-BLS export", nbytes,
            self._export_spectro_hdf5, root_path, path, brillouin, raman, progress,
        )

    def _export_spectro_hdf5(self, root_path, path, brillouin, raman, progress) -> str:
        meta_path = os.path.join(root_path, METADATA_JSON)
        with open(meta_path, encoding="utf-8") as fh:
            meta = json.load(fh)
        self._write_hdf5_bls_frames(
            path,
            brillouin=brillouin,
            raman=raman,
            raman_layout="TLZYX",
            raman_axis_block=meta.get("raman_axis") or {},
            raman_state=meta.get("raman") or {},
            positions=self._read_positions_csv(os.path.join(root_path, POSITIONS_CSV)),
            metadata=meta,
            comment=meta.get("comment", ""),
            provenance=meta.get("provenance"),
            progress=progress,
        )
        meta.setdefault("data_files", {})["hdf5_bls"] = os.path.basename(path)
        _write_json_atomic(meta_path, meta)
        return path