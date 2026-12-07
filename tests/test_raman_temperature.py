"""The Raman detector's cooling state is shown without ever getting in the way.

It is what says when acquiring makes sense ("locked"), so it is polled all the
time -- which must never open the camera by itself, nor wait behind an
exposure that may last minutes.
"""

import threading
import time

from DeepLight.gui.managers.Raman_Detector import MockRamanDetector
from DeepLight.gui.managers.Raman_Spectrometer import RamanSpectrometer
from DeepLight.gui.managers.Spectrograph_Manager import MockSpectrograph


def _chain():
    return RamanSpectrometer(MockSpectrograph(), MockRamanDetector())


def test_nothing_is_reported_and_nothing_opened_before_the_detector_is():
    raman = _chain()

    assert raman.temperature_state() is None
    assert raman.detector.connected is False


def test_once_open_the_sensor_reports_its_cooling():
    raman = _chain()
    raman.connect()

    state = raman.temperature_state()

    assert state["setpoint_c"] == MockRamanDetector._SETPOINT_C
    assert state["temperature_c"] > state["setpoint_c"]        # just switched on: still warm
    assert state["status"] == "unlocked"


def test_a_running_exposure_is_never_waited_for():
    """The last value comes back at once while another thread holds the chain."""
    raman = _chain()
    raman.connect()
    first = raman.temperature_state()

    held, release = threading.Event(), threading.Event()

    def exposure():
        with raman._lock:
            held.set()
            release.wait(5.0)

    worker = threading.Thread(target=exposure)
    worker.start()
    held.wait(5.0)
    try:
        t0 = time.perf_counter()
        during = raman.temperature_state()
        assert time.perf_counter() - t0 < 0.5
        assert during["read_at"] == first["read_at"]          # the cached reading
    finally:
        release.set()
        worker.join()


def test_every_spectrum_refreshes_the_reading():
    raman = _chain()
    raman.connect()
    before = raman.temperature_state()["read_at"]

    time.sleep(0.01)
    raman.acquire_spectrum(exposure_ms=1.0)

    assert raman._temperature["read_at"] > before
