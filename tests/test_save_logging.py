"""Every save leaves a trace in the session log -- a failed one above all.

A spectro map that could not be written used to say so only in a status
label: hours of acquisition gone, and nothing on disk to tell why.
"""

import pytest


@pytest.fixture
def session_log(tmp_path):
    """The application logger writing to a file of its own, as it does on the bench."""
    from DeepLight.gui.widgets.Log_Widget import logger

    path = tmp_path / "session.log"
    logger.open_session_file(str(path))
    yield path
    logger.close_session_file()


def test_a_failed_save_is_logged_with_its_traceback_and_raised(session_log):
    from DeepLight.gui.managers.Save_Manager import SaveManager

    def full_disk():
        raise OSError("No space left on device")

    with pytest.raises(OSError):
        SaveManager()._logged_write("spectro map (OME-TIFF)", 5 * 2**30, full_disk)

    text = session_log.read_text(encoding="utf-8")
    assert "ERROR" in text
    assert "spectro map (OME-TIFF) FAILED" in text
    assert "OSError: No space left on device" in text
    assert "Traceback (most recent call last)" in text      # in the file, for afterwards
    assert "full_disk" in text                              # down to where it failed


def test_a_save_leaves_its_path_in_the_log(session_log):
    from DeepLight.gui.managers.Save_Manager import SaveManager

    path = SaveManager()._logged_write("view (OME-TIFF)", 1024, lambda: "C:/Data/VIEW.ome.tif")

    assert path == "C:/Data/VIEW.ome.tif"
    text = session_log.read_text(encoding="utf-8")
    assert "NOTICE" in text and "view (OME-TIFF) saved" in text and "C:/Data/VIEW.ome.tif" in text
    assert "writing" not in text                            # small: no start line


def test_a_big_write_announces_itself_with_the_ram_free(session_log):
    from DeepLight.gui.managers.Save_Manager import SaveManager

    SaveManager()._logged_write("spectro map (OME-ZARR)", 6 * 2**30, lambda: "C:/Data/SPECTRO")

    text = session_log.read_text(encoding="utf-8")
    assert "spectro map (OME-ZARR): writing 6.00 GiB" in text
    assert "RAM free" in text


def test_a_spectro_map_save_is_logged_end_to_end(session_log, tmp_path):
    import numpy as np
    from DeepLight.gui.managers.Save_Manager import SaveManager

    dataset = {
        "grid_shape": (1, 1, 2, 2),
        "axis_order": ("t", "z", "y", "x"),
        "acquisition_order_indices": np.array(
            [[0, 0, 0, 0], [0, 0, 0, 1], [0, 0, 1, 1], [0, 0, 1, 0]], dtype=np.int32),
        "acquisition_order_positions_um": np.zeros((4, 3), dtype=np.float32),
        "pixel_valid": np.ones((1, 1, 2, 2), dtype=bool),
        "brillouin_images": np.ones((1, 1, 2, 2, 8, 8), dtype=np.float32),
        "metadata": {},
    }
    root = SaveManager().save_spectro_dataset(str(tmp_path / "data"), "map", "", dataset, "OME-TIFF")

    text = session_log.read_text(encoding="utf-8")
    assert "spectro map (OME-TIFF, 4/4 points) saved" in text
    assert root in text
