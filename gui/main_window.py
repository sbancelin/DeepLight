from PySide6.QtWidgets import QMainWindow, QFileDialog, QMessageBox
from PySide6.QtGui import QIcon, QGuiApplication, QPixmap, QPainter, QColor
from PySide6.QtCore import QObject, Signal, Slot, QTimer, Qt

import json
import os
import threading
import time
from datetime import datetime

import numpy as np
import pyqtgraph as pg
pg.setConfigOptions(imageAxisOrder='row-major')

from ..config import CONFIG, preset_folder
from .main_window_design import (
    MainWindowLayout,
    SATURATION_ALARM_STYLE, SATURATION_OK_STYLE, SATURATION_WARN_STYLE,
)
from .resources import icon_path
from .managers.Acquisition_Manager import AcquisitionManager
from .managers.Bipd_Manager import BipdManager
from .managers.Field_Correction import FieldCorrection
from .managers.Frame_Builder import analog_pixel_ceiling, saturated_fraction
from .managers.Hardware_Manager import HardwareManager
from .managers.Provenance import physical_pixel_size_um
from .managers.Save_Manager import SaveManager
from .managers.Scan_manager import ScanManager
from .managers.Scan_Types import image_rows_by_axis
from .managers.Snapshot import render_snapshot
from .managers.Settings_Manager import SettingsManager
from .managers.Spectral_Calibration import SpectralCalibration
from .managers.Stitching_Manager import StitchingManager
from .managers.Spectro_Manager import SpectroManager
from .managers.Laser_Manager import LaserManager
from .widgets.Log_Widget import logger, open_session_log
from .widgets.Depth_Compensation_Widget import DEPTH_AXIS
from .widgets.Positions_Widget import POSITION_AXES

#: The app's one accent orange, used everywhere from toggle buttons to the
#: shutter icon -- Qt's own confirmation dialogs default to a blue "?"
#: instead, which is the only icon in the app that doesn't match.
ACCENT_ORANGE = "#FF7700"


class _ExportSignals(QObject):
    """Reports of an HDF5-BLS export running in a plain thread, back to the window.

    Emitted from that thread; the window's slots run in its own, queued.
    """

    progress = Signal(int, int)
    done = Signal(str)
    failed = Signal(str)


def _orange_question_icon(size: int = 64) -> QPixmap:
    """A question-mark icon drawn in ACCENT_ORANGE, for QMessageBox dialogs
    that would otherwise show Qt's default blue one."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setBrush(QColor(ACCENT_ORANGE))
    painter.setPen(Qt.NoPen)
    painter.drawEllipse(0, 0, size, size)

    painter.setPen(QColor("white"))
    font = painter.font()
    font.setPixelSize(int(size * 0.6))
    font.setBold(True)
    painter.setFont(font)
    painter.drawText(pixmap.rect(), Qt.AlignCenter, "?")
    painter.end()

    return pixmap


class MainWindow(QMainWindow):
    """
    Main window class for the Prog application.
    Attributes:
        guiReadyFlag (bool): Flag indicating if the GUI is ready.
        init_ready (bool): Flag indicating if the initialization is ready.
    """

    def __init__(self, args=None, microscope_backend=None):
        self.guiReadyFlag = False   # Initialise le drapeau de l'UI 
        self.init_ready = False # Initialise le drapeau d'initialisation

        super(MainWindow, self).__init__()

        self.args = args
        self.backend_name = getattr(args, "backend", "mock")
        self.microscope_backend = microscope_backend

        #: Première position Z du run : sert de surface pour la rampe de puissance.
        self._depth_surface_rel_um = None

        # Avant de construire quoi que ce soit : ce qui se passe au démarrage
        # (matériel absent, port occupé) est justement ce qu'on veut relire.
        open_session_log()

        self.ui = MainWindowLayout()
        self.ui.build(self)      # crée les widgets et les attache à la fenêtre
        self._connect_actions()  # branche la barre d'action sur les slots ci-dessous
        #self.setWindowState(self.windowState() | Qt.WindowMaximized)

        screen = self.screen() or QGuiApplication.primaryScreen()
        available = screen.availableGeometry()

        half_width = available.width() // 2

        self.showNormal()
        self.setGeometry(
            available.x() + half_width,
            available.y() + 30,
            half_width,
            available.height() - 30
        )

        self.settings_manager = SettingsManager()
        # Avant que les widgets ne remplissent leurs défauts codés en dur (ce
        # qu'ils ne font que pour un axe/laser encore vide) : une valeur
        # sauvegardée ("Save value" d'un popup settings) l'emporte ainsi sur
        # le défaut d'usine.
        self.settings_manager.load_persisted()

        self.ui.scan_widget.set_settings_manager(self.settings_manager)
        self.ui.positioner_widget.set_settings_manager(self.settings_manager)
        self.ui.laser_widget.set_settings_manager(self.settings_manager)
        self.ui.spectro_panel_widget.set_settings_manager(self.settings_manager)
        self.ui.bipd_widget.set_settings_manager(self.settings_manager)
        self.ui.spectrum_cut_widget.set_settings_manager(self.settings_manager)

        self.setDockOptions(
            QMainWindow.AnimatedDocks |
            QMainWindow.AllowNestedDocks
        )
        
        # Récupérer les références aux ImageView et au QSplitter
        self.im_widgets = self.ui.im_widgets
        self.splitter = self.ui.splitter

        # Initialisation des varialbles
        self.preset_dict = {}  # Dictionnaire pour les préréglages
        self.last_images = {}  # channel -> np.ndarray
        self._mouse_move_proxies = {}  # pour garder les références des slots lambda

        self.connect_image_mouse_tracking()
        
        # Définir le titre de la fenêtre
        self.setWindowTitle(f"DeepLight [{self.backend_name.upper()}]")
        self.setWindowIcon(QIcon(icon_path("Microscope_icon_green.ico")))

        self.user_shutter_override = None  # None=no override, True/False=user forced state
        # État de la séquence dark Brillouin (cf. _on_brillouin_dark_clicked) :
        # tourne pas à pas via QTimer.singleShot plutôt qu'en boucle bloquante,
        # pour que la barre de progression s'affiche et que Stop puisse l'interrompre.
        self._brillouin_dark_running = False
        self._brillouin_dark_stop_requested = False
        self._brillouin_dark_frames = []
        self._brillouin_dark_index = 0
        self._brillouin_dark_params = {}
        self._brillouin_dark_folder = ""
        self._brillouin_dark_shutter_was_open = False
        self._brillouin_dark_resume_live = False
        self.hardware = HardwareManager(backend_name=self.backend_name, settings_manager=self.settings_manager, parent=self)
        self.laser_manager = self.hardware.create_laser_manager()
        self.camera_controller = self.hardware.create_camera_controller(parent=self)
        self._connect_camera_controller_signals()
        self._connect_camera_controls()
        self._setup_laser_worker()
        self._connect_laser_controls()
        QTimer.singleShot(0, self._sync_laser_widget_from_hardware)
        QTimer.singleShot(1000, self._sync_laser_widget_from_hardware)

        self.save_manager = SaveManager()
        self.positioner_manager = self.hardware.create_positioner_manager(parent=self)

        self.scan_manager = ScanManager(self)
        self.ui.positioner_widget.set_manager(self.positioner_manager)

        self.ui.positions_widget.set_position_getter(self._current_stage_position)
        self.ui.positions_widget.sigGoToPosition.connect(self.go_to_position)

        self.spectro_manager = SpectroManager(hardware_manager=self.hardware, positioner_manager=self.positioner_manager, parent=self)

        # --- Spectro UI throttling ---
        self._pending_brillouin_image = None
        self._pending_raman_spectrum = None

        self._spectro_brillouin_ui_timer = QTimer(self)
        self._spectro_brillouin_ui_timer.setInterval(500)
        self._spectro_brillouin_ui_timer.timeout.connect(self._flush_pending_brillouin_image)
        self._spectro_brillouin_ui_timer.start()

        self._spectro_raman_ui_timer = QTimer(self)
        self._spectro_raman_ui_timer.setInterval(500)
        self._spectro_raman_ui_timer.timeout.connect(self._flush_pending_raman_spectrum)
        self._spectro_raman_ui_timer.start()

        self._connect_spectro_controls()

        # Filtre BIPD (extinction du bras Brillouin) et coupe du spectre : deux
        # panneaux à droite, affichés avec l'onglet Spectro.
        self.bipd_manager = BipdManager(
            hardware_manager=self.hardware,
            frame_source=self.spectro_manager.acquire_brillouin_frame,
            parent=self,
        )
        self._bipd_resume_live_params = None
        self._connect_bipd_controls()

        self._rec_saving_active = False
        # Pour les notices [Acquisition] Started/Finished/Stopped manually :
        # capturés au démarrage, car acquisition_manager.mode est déjà remis à
        # None quand acquisition_stopped s'émet (cf. AcquisitionManager.stop_acquisition).
        self._last_acquisition_mode = None
        self._user_stop_requested = False
        self._stepper_return_targets_rel = {"x": None, "y": None, "z": None, "p": None}
        self._update_estimated_stack_size()

        # Connection des signaux
        scan_parameters = self._attach_initial_relative_positions(self.ui.scan_widget.get_scan_parameters())
        self.ui.frc_widget.set_current_image_getter(
            lambda channel: self.last_images.get(channel)
        )
        self.acquisition_manager = AcquisitionManager(
            scan_parameters=scan_parameters,
            microscope_backend=self.microscope_backend,
        )
        try:
            self.acquisition_manager.microscope.positioner_manager = self.positioner_manager
        except Exception as e:
            logger.error(f"[MainWindow] positioner_manager injection into microscope failed: {e}")

        self.acquisition_manager.acquisition_started.connect(self.on_acquisition_started)
        self.acquisition_manager.acquisition_stopped.connect(self.on_acquisition_stopped)
        self.acquisition_manager.image_updated.connect(self.update_image_views_with_data)
        self.acquisition_manager.image_updated.connect(self._forward_image_to_frc)
        self.ui.detector_widget.detectors_changed.connect(lambda _: self._update_frc_channels())
        self._update_frc_channels()
        self.ui.frc_widget.request_single_frame.connect(self.on_frc_request_single_frame)
        self.acquisition_manager.shutter_requested.connect(self.on_shutter_requested)
        self.acquisition_manager.shutter_requested.connect(self.hardware.set_shutter)
        self.acquisition_manager.acquisition_done.connect(self.on_acquisition_done)
        self.ui.detector_widget.detectors_changed.connect(lambda _: self._update_estimated_stack_size())
        self.ui.scan_widget.view_update_requested.connect(self.on_view_update_requested)
        self.scan_manager.analog_waveforms_chunk.connect(self.ui.analog_out_widget.update_plots)
        self.scan_manager.analog_waveforms_ready.connect(self.ui.analog_out_widget.show_full_waveforms)
        # Stepper visualizer (Z/P)       
                
        self.acquisition_manager.stepper_move_requested.connect(self.ui.visu_step_widget.on_stepper_move_requested)
        self.scan_manager.xy_frame_duration_ready.connect(self.ui.visu_step_widget.set_xy_frame_hold_ms)
        self.acquisition_manager.stepper_move_requested.connect(self.positioner_manager.move_from_scan)
        
        self.ui.save_widget.sigSaveClicked.connect(self.on_save_clicked)
        # Un seul utilisateur à la fois au microscope : le choisir dans un
        # panneau de sauvegarde le sélectionne aussi dans l'autre.
        self.ui.save_widget.sigUserChanged.connect(self.ui.spectro_panel_widget.set_user)
        self.ui.spectro_panel_widget.sigUserChanged.connect(self.ui.save_widget.set_user)
        self.ui.scan_widget.sigPresetSave.connect(self.save_acquisition_preset)
        self.ui.scan_widget.sigPresetLoad.connect(self.load_acquisition_preset)
        self.acquisition_manager.acquisition_frame.connect(self.on_rec_frame)
        self.acquisition_manager.samples_progress.connect(self.on_samples_progress)
        self.acquisition_manager.sample_status_updated.connect(self.on_sample_status_updated)
        self.ui.positioner_widget.stepperPositionForVisualizer.connect(self.ui.visu_step_widget.on_positioner_relative_position_changed)

        self.stitching_manager = StitchingManager(
            positioner_manager=self.positioner_manager,
            acquisition_manager=self.acquisition_manager,
            image_getter=lambda ch: self.last_images.get(ch),
            parent=self
        )
        self._stitching_geom_um = (1.0, 1.0)
        self._last_mosaic = None            # dernière mosaïque reçue (2D ou pile 3D)
        # --- Connexions StitchingManager -> UI / MainWindow ---
        self.stitching_manager.request_preview_single.connect(self._start_stitch_preview_single)
        self.stitching_manager.request_global_stop.connect(self._stop_stitching_hardware)
        self.stitching_manager.mosaic_updated.connect(self._on_stitch_mosaic_updated)
        self.stitching_manager.status_changed.connect(self.ui.stitch_widget.set_status)
        self.stitching_manager.run_started.connect(self._on_stitch_run_started)
        self.stitching_manager.run_finished.connect(self._on_stitch_run_finished)
        self.stitching_manager.run_failed.connect(self._on_stitch_run_failed)
        self.stitching_manager.run_progress.connect(self._on_stitch_run_progress)

        # --- Connexions UI -> StitchingManager ---
        self.ui.stitch_widget.button_acquire.clicked.connect(self.on_stitch_acquire_clicked)
        self.ui.stitch_widget.button_stop.clicked.connect(self.on_stitch_stop_clicked)
        self.ui.stitch_widget.spin_tile_x.valueChanged.connect(self.refresh_stitching_preview_grid)
        self.ui.stitch_widget.spin_tile_y.valueChanged.connect(self.refresh_stitching_preview_grid)
        self.ui.stitch_widget.spin_overlap.valueChanged.connect(self.refresh_stitching_preview_grid)
        self.ui.stitch_widget.cb_show_layout.toggled.connect(self.refresh_stitching_preview_grid)
        self.ui.stitch_widget.combo_scan_order.currentTextChanged.connect(self.refresh_stitching_preview_grid)
        self.ui.stitch_widget.combo_tile_order.currentTextChanged.connect(self.refresh_stitching_preview_grid)
        # Reset seul (_reset_controls) efface la grille de tuiles et ne la
        # redessine pas : il ne connaît pas les paramètres du ScanWidget. Sans
        # ce second appel, la tuile placeholder unique remplace la vraie
        # grille -- refresh_stitching_preview_grid() doit tourner APRÈS.
        self.ui.stitch_widget.button_reset.clicked.connect(self.refresh_stitching_preview_grid)
        self.ui.stitch_widget.button_save.clicked.connect(self.on_stitch_save_clicked)
        # Le layout doit suivre les paramètres du ScanWidget (taille/pixels des
        # tuiles), sinon la grille reste basée sur d'anciennes valeurs et
        # apparaît décalée par rapport à la mosaïque réellement acquise.
        self.ui.scan_widget.view_update_requested.connect(
            lambda _params: self.refresh_stitching_preview_grid()
        )

        # La compensation en profondeur et l'aperçu de mosaïque (dont le choix
        # d'ordre de scan Z/P) doivent suivre le choix d'axe, or
        # view_update_requested n'est émis que par le bouton "Update view" :
        # sans ces connexions, choisir Z-Vcoil ne débloquait pas Activate, et
        # passer de Z à P (ou l'inverse) laissait le combo "Scan order" de
        # l'onglet Stitching affiché sur les choix de l'ancien axe.
        for combo in self.ui.scan_widget.scan_dim_combos:
            combo.currentTextChanged.connect(
                lambda _=None: self.refresh_depth_compensation()
            )
            combo.currentTextChanged.connect(
                lambda _=None: self.refresh_stitching_preview_grid()
            )
        for edit in (*self.ui.scan_widget.size_edits, *self.ui.scan_widget.pixel_edits):
            edit.textChanged.connect(lambda _=None: self.refresh_depth_compensation())
            edit.textChanged.connect(lambda _=None: self.refresh_stitching_preview_grid())

        self.ui.depth_comp_widget.set_laser_widget(self.ui.laser_widget)
        self.ui.depth_comp_widget.powerRampRequested.connect(
            self.laser_command_manager.enqueue_power
        )
        self.acquisition_manager.stepper_move_requested.connect(
            self.on_depth_power_step
        )

        QTimer.singleShot(0, self.refresh_stitching_preview_grid)
        QTimer.singleShot(50, self.refresh_stitching_preview_grid)
        QTimer.singleShot(0, self.refresh_depth_compensation)

        # λ/4 en linéaire au démarrage : c'est l'état dans lequel une série
        # P-SHG a du sens, et un état connu vaut mieux que celui où la session
        # précédente a laissé la lame. No-op si la λ/4 est absente.
        QTimer.singleShot(200, lambda: self.ui.positioner_widget.apply_polarization_state("linear"))

        self._visualizer_flush_timer = QTimer(self)
        self._visualizer_flush_timer.setInterval(250)
        self._visualizer_flush_timer.timeout.connect(self._flush_visualizers)

        self.init_ready = True  # Marque l'initialisation comme terminée
    
    @Slot()
    def _sync_laser_widget_from_hardware(self):
        try:
            percent = self.hardware.get_laser_power_percent("Cobolt 660")
            self.ui.laser_widget.set_laser_power_value("Cobolt 660", int(round(percent)))

            output_mw = self.laser_manager.get_output_power_mw("Cobolt 660")
            enabled = self.laser_manager.get_enabled("Cobolt 660")

            logger.debug(
                f"[MainWindow] Cobolt synced: "
                f"setpoint={percent:.1f}% output={output_mw:.1f} mW enabled={enabled}"
            )
        except Exception as e:
            logger.warning(f"[MainWindow] Cobolt sync failed: {e}")

    def _setup_laser_worker(self):
        self.laser_command_manager = LaserManager(
            hardware_manager=self.hardware,
            laser_manager=self.laser_manager,
            settings_manager=self.settings_manager,
            parent=self,
        )
    
    def _clear_spectro_ui_buffers(self):
        self._pending_brillouin_image = None
        self._pending_raman_spectrum = None
    
    def _connect_spectro_controls(self):
        sp = self.ui.spectro_panel_widget
        sw = self.ui.spectro_widget
        sm = self.spectro_manager

        sp.sigSpectroModeChanged.connect(sw.set_modes)
        sp.sigSpectroModeChanged.connect(self._on_spectro_mode_changed)
        sw.sigBrillouinRoiChanged.connect(sp.set_brillouin_roi_state)
        # The binning sets how a map is stored (uint16 or uint32) and its size.
        sw.combo_brillouin_binning.currentTextChanged.connect(sp.set_brillouin_binning)
        sp.set_brillouin_binning(sw.combo_brillouin_binning.currentText())
        sp.sigAcquireClicked.connect(self._on_spectro_acquire_clicked)
        sp.sigStopClicked.connect(self._on_spectro_stop_clicked)
        sp.settleTimeChanged.connect(self.ui.scan_widget.set_settle_ms)
        self.ui.scan_widget.set_settle_ms(float(sp._settle_ms))

        # --- Manager spectro ---
        sm.sigImageUpdate.connect(self._on_spectro_image_update)
        sm.sigSpectrumUpdate.connect(self._on_spectro_spectrum_update)
        sm.sigStatusMessage.connect(self._on_spectro_status_changed)
        sm.sigFinished.connect(self._on_spectro_acquisition_finished)
        sm.sigProgress.connect(self._on_spectro_progress_changed)
        sm.sigEta.connect(self._on_spectro_eta_changed)
        sm.sigFailed.connect(self._on_spectro_acquisition_failed)
        sm.sigBrillouinLiveRunningChanged.connect(sw.set_brillouin_live_button_state)
        sm.sigRamanLiveRunningChanged.connect(sw.set_raman_live_button_state)

        # --- Brillouin controls ---
        sw.button_brillouin_snap.clicked.connect(self._on_brillouin_snap_clicked)
        sw.button_brillouin_live.clicked.connect(self._on_brillouin_live_clicked)
        sw.button_brillouin_stop.clicked.connect(self._on_spectro_stop_clicked)
        sw.sigBrillouinReconnectRequested.connect(self._on_brillouin_reconnect_clicked)
        sw.sigBrillouinSaveRequested.connect(self._on_brillouin_save_clicked)
        sw.button_brillouin_dark.clicked.connect(self._on_brillouin_dark_clicked)
        sw.spin_brillouin_exposure_ms.valueChanged.connect(self._on_brillouin_acq_params_changed)
        sw.combo_brillouin_binning.currentIndexChanged.connect(self._on_brillouin_acq_params_changed)
        sw.spin_brillouin_exposure_ms.valueChanged.connect(sp.set_brillouin_exposure_ms)

        # --- Raman controls ---
        sw.button_raman_snap.clicked.connect(self._on_raman_snap_clicked)
        sw.button_raman_live.clicked.connect(self._on_raman_live_clicked)
        sw.button_raman_stop.clicked.connect(self._on_spectro_stop_clicked)
        sw.spin_raman_exposure_ms.valueChanged.connect(sp.set_raman_exposure_ms)
        sw.spin_raman_averages.valueChanged.connect(sp.set_raman_averages)
        sw.spin_raman_exposure_ms.valueChanged.connect(self._on_raman_acq_params_changed)
        sw.spin_raman_averages.valueChanged.connect(self._on_raman_acq_params_changed)
        sw.sigRamanGratingRequested.connect(lambda index: sm.move_raman_spectrograph(grating=index))
        sw.sigRamanCenterRequested.connect(lambda nm: sm.move_raman_spectrograph(center_nm=nm))
        sm.sigRamanSpectrographChanged.connect(self._on_raman_spectrograph_changed)
        sm.sigRamanSpectrographBusy.connect(sw.set_raman_spectrograph_busy)
        sm.sigRamanTemperature.connect(sw.set_raman_temperature)

        # Settings du tab spectro : bande de lignes et calibration vont à la
        # chaîne Raman ; un fichier de calibration est vérifié par elle, seule
        # à connaître le nombre de pixels et le réglage courant.
        sp.sigRamanSettingsChanged.connect(self._apply_raman_settings)
        sp.raman_calibration_loader = self._load_raman_calibration
        self._apply_raman_settings(sp.get_raman_settings())

    def _connect_bipd_controls(self):
        sw = self.ui.spectro_widget
        sm = self.spectro_manager
        bm = self.bipd_manager
        bipd = self.ui.bipd_widget
        cut = self.ui.spectrum_cut_widget

        bipd.set_manager(bm)
        bipd.attach_image_view(sw.brillouin_image_view)
        cut.set_image_view(sw.brillouin_image_view)
        # The cut's GHz scale is per camera pixel: it needs the binning to
        # convert the binned frame's pixels.
        sw.combo_brillouin_binning.currentTextChanged.connect(cut.set_binning)
        cut.set_binning(sw.combo_brillouin_binning.currentText())

        # Every Brillouin frame (snap, live, map) feeds the cut and the border
        # level, unthrottled: each panel paces itself. The 2 Hz of the image
        # display would be too slow to adjust the extinction by eye.
        sm.sigImageUpdate.connect(cut.on_frame)
        sm.sigImageUpdate.connect(bipd.on_frame)
        # Frames of an extinction search are shown like any other.
        bm.sigFrame.connect(self._on_spectro_image_update)
        bm.sigFrame.connect(cut.on_frame)
        bm.sigFrame.connect(bipd.on_frame)

        bipd.sigOptimizeRequested.connect(self._on_bipd_optimize_requested)
        bm.sigBusy.connect(self._on_bipd_busy_changed)

        self.ui.tabWidget.currentChanged.connect(self._on_main_tab_changed)
        self._on_main_tab_changed(self.ui.tabWidget.currentIndex())

    @Slot(int)
    def _on_main_tab_changed(self, index: int):
        """The Brillouin cut and the BIPD panel only mean something on the Spectro tab."""
        on_spectro = self.ui.tabWidget.widget(index) is self.ui.spectro_widget
        for panel in (self.ui.spectrum_cut_panel, self.ui.bipd_panel):
            panel.setVisible(on_spectro)
        self.ui.right_panel_dock._refresh_scroll_area()

    @Slot()
    def _on_bipd_optimize_requested(self):
        """Search the liquid-crystal voltage now, with the Spectro tab's camera settings."""
        if self.spectro_manager.is_running():
            logger.warning(
                "[BIPD] a map is running: it re-optimises the extinction itself "
                "if 'Re-optimise during maps' is on"
            )
            return
        params = self.ui.spectro_widget.get_brillouin_parameters()

        # The live view drives the same camera; the search takes its own frames
        # at chosen moments, so the live pauses and resumes afterwards.
        was_live = self.spectro_manager.is_brillouin_live_running()
        if was_live:
            self.spectro_manager.stop_live_brillouin()

        if self.bipd_manager.optimize(params, self.ui.bipd_widget.get_settings()):
            self._bipd_resume_live_params = params if was_live else None
        elif was_live:
            self.spectro_manager.start_live_brillouin(params)

    @Slot(bool)
    def _on_bipd_busy_changed(self, busy: bool):
        if busy:
            return
        params, self._bipd_resume_live_params = self._bipd_resume_live_params, None
        if params is not None and not self.spectro_manager.is_running():
            # The camera settings may have been edited meanwhile: take the current ones.
            self.spectro_manager.start_live_brillouin(self.ui.spectro_widget.get_brillouin_parameters())

    @Slot(bool, bool)
    def _on_spectro_mode_changed(self, brillouin: bool, raman: bool):
        if bool(raman):
            # Connects in a worker and fills the grating list and the centre.
            self.spectro_manager.refresh_raman_spectrograph()

        if not bool(brillouin):
            return

        if self.backend_name == "mock":
            self._on_spectro_status_changed("Simulated (mock)")
            return
        try:
            self._on_spectro_status_changed("Initializing Brillouin camera...")
            self.hardware.ensure_brillouin_camera_ready()
            self._on_spectro_status_changed("Brillouin camera connected")
        except Exception as e:
            self._on_spectro_status_changed(f"Brillouin init failed: {e}")

    @Slot()
    def _on_brillouin_reconnect_clicked(self):
        if self.backend_name == "mock":
            self._on_spectro_status_changed("Simulated (mock)")
            return
        try:
            self._on_spectro_status_changed("Connecting Brillouin camera...")
            self.hardware.ensure_brillouin_camera_ready()
            self._on_spectro_status_changed("Brillouin camera connected")
            logger.info("[Spectro] Brillouin camera connected successfully.")
        except Exception as e:
            self._on_spectro_status_changed(f"Connect failed: {e}")
            logger.error(f"[Spectro] Brillouin connect failed: {e}")

    @Slot()
    def _on_brillouin_save_clicked(self):
        import tifffile
        img = self.ui.spectro_widget.brillouin_image
        if img is None or img.size == 0:
            logger.warning("[Spectro] No Brillouin image to save.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Brillouin image",
            "",
            "TIFF (*.tif *.tiff);;NumPy (*.npy);;All files (*)",
        )
        if not path:
            return
        try:
            if path.lower().endswith(".npy"):
                import numpy as np
                np.save(path, img)
            else:
                if not (path.lower().endswith(".tif") or path.lower().endswith(".tiff")):
                    path += ".tif"
                tifffile.imwrite(path, img)
            logger.notice(f"[Save] Brillouin image saved: {path}")
            self._on_spectro_status_changed("Image saved")
        except Exception as e:
            logger.exception(f"[Save] Brillouin image FAILED ({path}): {type(e).__name__}: {e}")
            self._on_spectro_status_changed(f"Save failed: {e}")

    @Slot()
    def _on_spectro_acquire_clicked(self):
        if self.spectro_manager.is_running():
            return

        try:
            modes = self.ui.spectro_panel_widget.get_modes()
            acquisition_params = self.ui.spectro_panel_widget.get_acquisition_parameters()
            save_params = self.ui.spectro_panel_widget.get_save_parameters()

            brillouin_params = self.ui.spectro_widget.get_brillouin_parameters()
            raman_params = self.ui.spectro_widget.get_raman_parameters()
            # Recorded with the map, never computed with: see Settings.
            raman_params["excitation_nm"] = self.ui.spectro_panel_widget.get_raman_settings()["excitation_nm"]

            self._clear_spectro_ui_buffers()

            self.ui.spectro_widget.clear_raman_spectrum(show_placeholder=False)
            self.ui.spectro_widget.clear_brillouin_image()
            self.ui.spectro_widget.set_running(True)
            self.ui.spectro_panel_widget.set_running(True)
            self.ui.spectro_panel_widget.reset_progress()

            self._open_shutter_for_spectro()

            # A connected BIPD filter is recorded with the map, and re-optimised
            # during it if asked; None when no filter is connected.
            extinction_guard = None
            if modes.get("brillouin", False):
                extinction_guard = self.bipd_manager.make_map_guard(
                    self.ui.bipd_widget.get_settings(),
                    enabled=self.ui.bipd_widget.auto_lc_enabled(),
                )

            # The map is written to disk point by point from its start (see
            # Spectro_Stream): its folder, name and format are those of the
            # moment it starts, and the optics recorded with it too.
            self._push_save_context()
            self._spectro_save_format = save_params.get("format", "OME-TIFF")
            folder = save_params.get("folder", "")
            filename = save_params.get("filename", "") or "SPECTRO"
            comment = save_params.get("comment", "")
            fmt = self._spectro_save_format

            def open_stream(dataset):
                return self.save_manager.open_spectro_stream(folder, filename, comment, dataset, fmt)

            self.spectro_manager.start_mapping(
                scan_parameters=acquisition_params,
                modes=modes,
                brillouin_params=brillouin_params,
                raman_params=raman_params,
                save_params=save_params,
                extinction_guard=extinction_guard,
                open_stream=open_stream,
            )

            # start_mapping reports a refusal through sigFailed, which has
            # already reset the panels and closed the shutter by now: the
            # progress bar must not be started for a run that never began.
            if self.spectro_manager.is_running():
                try:
                    self.ui.global_progress_widget.start_task("Spectro")
                except Exception as e:
                    logger.debug(f"[MainWindow] ignored exception: {e}")
        except Exception as e:
            self._on_spectro_status_changed(f"Spectro start failed: {e}")
            self.ui.spectro_panel_widget.set_running(False)
            self.ui.spectro_widget.set_running(False)
            self._close_shutter_after_spectro()

    @Slot()
    def _on_spectro_stop_clicked(self):
        mapping = self.spectro_manager.is_running()
        already_stopping = self.spectro_manager.is_stopping()

        # Séquence dark Brillouin : arrêtée avant sa prochaine image, ce qui a
        # déjà été acquis est enregistré (cf. _acquire_next_brillouin_dark_frame).
        if self._brillouin_dark_running:
            self._brillouin_dark_stop_requested = True

        try:
            self.spectro_manager.stop_mapping()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            self.spectro_manager.stop_all_live()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        # A map brings the stage back to its starting position itself: halting
        # the stage under it cancelled that return, which then waited 30 s for a
        # position that never came and left the stage off its origin. So the
        # stage is only halted when no map is driving it -- or on a second Stop
        # while the map is on its way back, the request to leave it where it is.
        if not mapping or already_stopping:
            try:
                self.positioner_manager.stop_all()
            except Exception as e:
                logger.debug(f"[MainWindow] ignored exception: {e}")

        self._clear_spectro_ui_buffers()

        # The laser leaves the sample at once, whatever the stage is doing.
        self._close_shutter_after_spectro()

        if mapping:
            # The map ends on its own once the stage is back, and is saved as
            # far as it went (_on_spectro_acquisition_finished). The panels stay
            # "running" until then, so no new map can take the stage meanwhile.
            self._on_spectro_status_changed(
                "Stage halted where it is." if already_stopping
                else "Stopping: returning the stage to its starting position..."
            )
            return

        try:
            self.ui.spectro_panel_widget.set_running(False)
            self.ui.spectro_widget.set_running(False)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            self.ui.global_progress_widget.finish_task("Stopped")
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        self._on_spectro_status_changed("Spectro stopped")

    #: A noise-floor reference, not an average to subtract: 10 raw frames is
    #: enough to characterise it without making the operator wait minutes.
    BRILLOUIN_DARK_FRAMES = 10

    @Slot()
    def _on_brillouin_dark_clicked(self):
        """Save a short sequence of raw frames (shutter closed) to disk.

        Acquisition only: nothing here is subtracted from a live image, and
        no correction is installed anywhere -- DeepLight acquires, whatever
        processing the frames need happens afterwards, outside DeepLight.
        Runs one frame at a time (QTimer.singleShot) rather than in a
        blocking loop, so the progress bar updates live and Stop can
        interrupt it, same as any other acquisition.
        """
        sw = self.ui.spectro_widget

        if self._brillouin_dark_running:
            return

        if not self.ui.save_widget.require_user():
            return

        params = sw.get_brillouin_parameters() if hasattr(sw, "get_brillouin_parameters") else {}
        exposure_ms = float(sw.spin_brillouin_exposure_ms.value())

        confirm = QMessageBox(self)
        confirm.setWindowTitle("Acquire a Brillouin dark")
        confirm.setText(
            f"The shutter will be closed and {self.BRILLOUIN_DARK_FRAMES} raw frames "
            f"saved at {exposure_ms:.0f} ms, as a noise-floor reference.\n\n"
            "Acquisition only: no correction is applied or installed."
        )
        confirm.setIconPixmap(_orange_question_icon())
        confirm.setStandardButtons(QMessageBox.Ok | QMessageBox.Cancel)
        confirm.setDefaultButton(QMessageBox.Cancel)
        if confirm.exec() != QMessageBox.Ok:
            return

        folder = self.ui.save_widget.folder_line_edit.text().strip()
        if not folder:
            logger.warning("[Brillouin] set a save folder first.")
            return
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            logger.error(f"[Brillouin] could not create {folder}: {e}")
            return

        # The live view drives the same camera from its own thread. Two
        # overlapping acquisitions on one PICam handle leave the camera armed
        # and unusable until it is reconnected, so the live view stops first and
        # is put back once the sequence has completed (not after a Stop or a
        # failure) -- rather than the operator having to know that.
        was_live = self.spectro_manager.is_brillouin_live_running()
        if was_live:
            self.spectro_manager.stop_live_brillouin()
        self._brillouin_dark_resume_live = was_live

        self._brillouin_dark_params = params
        self._brillouin_dark_frames = []
        self._brillouin_dark_index = 0
        self._brillouin_dark_stop_requested = False
        self._brillouin_dark_folder = folder
        self._brillouin_dark_shutter_was_open = self.hardware.is_shutter_open()
        self._brillouin_dark_running = True

        self.hardware.set_shutter(False)
        sw.label_brillouin_dark.setText(f"0/{self.BRILLOUIN_DARK_FRAMES}")
        QGuiApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self.ui.global_progress_widget.start_task("Brillouin dark", total=self.BRILLOUIN_DARK_FRAMES)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")
        logger.notice(
            f"[Brillouin] Dark sequence started: {self.BRILLOUIN_DARK_FRAMES} frames at {exposure_ms:.0f} ms."
        )

        QTimer.singleShot(0, self._acquire_next_brillouin_dark_frame)

    def _acquire_next_brillouin_dark_frame(self):
        if not self._brillouin_dark_running:
            return

        sw = self.ui.spectro_widget

        if self._brillouin_dark_stop_requested or self._brillouin_dark_index >= self.BRILLOUIN_DARK_FRAMES:
            self._finish_brillouin_dark_sequence(stopped=self._brillouin_dark_stop_requested)
            return

        try:
            frame = self.hardware.acquire_brillouin_image(self._brillouin_dark_params)
        except Exception as e:
            logger.error(f"[Brillouin] dark frame {self._brillouin_dark_index + 1} failed: {e}")
            self._finish_brillouin_dark_sequence(stopped=True)
            return

        if frame is None:
            # Backend mock, ou pas de caméra : le dire vaut mieux que sauver
            # une séquence vide en silence.
            if self._brillouin_dark_index == 0:
                logger.warning("[Brillouin] no camera to acquire a dark from.")
            self._finish_brillouin_dark_sequence(stopped=True)
            return

        self._brillouin_dark_frames.append(np.asarray(frame, dtype=np.float32))
        self._brillouin_dark_index += 1

        sw.label_brillouin_dark.setText(f"{self._brillouin_dark_index}/{self.BRILLOUIN_DARK_FRAMES}")
        try:
            self.ui.global_progress_widget.set_progress(
                self._brillouin_dark_index, self.BRILLOUIN_DARK_FRAMES
            )
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        QTimer.singleShot(0, self._acquire_next_brillouin_dark_frame)

    def _finish_brillouin_dark_sequence(self, stopped: bool):
        sw = self.ui.spectro_widget
        self._brillouin_dark_running = False

        # Pendant de setOverrideCursor() au lancement : une seule sortie, ici,
        # quelle que soit la raison de la fin (terminé, Stop, échec).
        QGuiApplication.restoreOverrideCursor()

        try:
            if self._brillouin_dark_shutter_was_open:
                self.hardware.set_shutter(True)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        # Le live arrêté pour la séquence reprend si elle est allée au bout. Pas
        # après un Stop (l'opérateur a demandé l'arrêt) ni après un échec (la
        # caméra qui vient d'échouer ferait échouer le live aussitôt).
        resume_live, self._brillouin_dark_resume_live = self._brillouin_dark_resume_live, False
        if resume_live and not stopped and not self.spectro_manager.is_running():
            try:
                self.spectro_manager.start_live_brillouin(sw.get_brillouin_parameters())
            except Exception as e:
                logger.error(f"[Brillouin] live not resumed after the dark: {e}")

        n = len(self._brillouin_dark_frames)
        if n == 0:
            sw.label_brillouin_dark.setText("no dark")
            try:
                self.ui.global_progress_widget.finish_task("Stopped" if stopped else "Failed")
            except Exception as e:
                logger.debug(f"[MainWindow] ignored exception: {e}")
            return

        stack = np.stack(self._brillouin_dark_frames, axis=0)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(self._brillouin_dark_folder, f"brillouin_dark_{timestamp}.tif")
        try:
            import tifffile
            tifffile.imwrite(path, stack, photometric="minisblack")
            logger.notice(f"[Save] Brillouin dark sequence saved ({n} frames): {path}")
        except Exception as e:
            logger.exception(f"[Save] Brillouin dark sequence FAILED ({path}): {type(e).__name__}: {e}")
            sw.label_brillouin_dark.setText("save failed")
            try:
                self.ui.global_progress_widget.finish_task("Save failed")
            except Exception as e2:
                logger.debug(f"[MainWindow] ignored exception: {e2}")
            return

        sw.label_brillouin_dark.setText(f"{n}/{self.BRILLOUIN_DARK_FRAMES} saved")
        try:
            self.ui.global_progress_widget.finish_task("Stopped" if stopped else "Done")
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")
        logger.notice(
            f"[Brillouin] Dark sequence {'stopped' if stopped else 'finished'}: "
            f"{n}/{self.BRILLOUIN_DARK_FRAMES} frames written to {path}"
        )

    @Slot()
    def _on_brillouin_snap_clicked(self):
        try:
            params = self.ui.spectro_widget.get_brillouin_parameters()
            self.spectro_manager.snap_brillouin(params)
        except Exception as e:
            logger.error(f"[Spectro] Brillouin snap failed: {e}")
            self._on_spectro_status_changed("Error")


    @Slot()
    def _on_brillouin_live_clicked(self):
        try:
            if self.spectro_manager.is_brillouin_live_running():
                self.spectro_manager.stop_live_brillouin()
            else:
                params = self.ui.spectro_widget.get_brillouin_parameters()
                self.spectro_manager.start_live_brillouin(params)
        except Exception as e:
            logger.error(f"[Spectro] Brillouin live failed: {e}")
            self._on_spectro_status_changed("Error")

    @Slot()
    def _on_brillouin_acq_params_changed(self):
        if self.spectro_manager.is_brillouin_live_running():
            params = self.ui.spectro_widget.get_brillouin_parameters()
            self.spectro_manager.update_brillouin_live_params(params)

    @Slot()
    def _on_raman_snap_clicked(self):
        try:
            params = self.ui.spectro_widget.get_raman_parameters()
            self.spectro_manager.snap_raman(params)
        except Exception as e:
            logger.error(f"[Spectro] Raman snap failed: {e}")
            self._on_spectro_status_changed("Error")


    @Slot()
    def _on_raman_live_clicked(self):
        try:
            if self.spectro_manager.is_raman_live_running():
                self.spectro_manager.stop_live_raman()
            else:
                params = self.ui.spectro_widget.get_raman_parameters()
                self.spectro_manager.start_live_raman(params)
        except Exception as e:
            logger.error(f"[Spectro] Raman live failed: {e}")
            self._on_spectro_status_changed("Error")

    @Slot()
    def _on_raman_acq_params_changed(self, *_args):
        """Exposure or averages edited: the live view picks them up at its next spectrum."""
        if self.spectro_manager.is_raman_live_running():
            self.spectro_manager.update_raman_live_params(self.ui.spectro_widget.get_raman_parameters())

    @Slot(object)
    def _on_raman_spectrograph_changed(self, info):
        info = dict(info or {})
        self.ui.spectro_widget.set_raman_spectrograph(info)
        axis = dict(info.get("axis") or {})
        if axis.get("n_pixels"):
            self.ui.spectro_panel_widget.set_raman_spectral_pixels(int(axis["n_pixels"]))
        setting = dict(info.get("setting") or {})
        if setting:
            self.ui.spectro_widget.set_raman_status(
                f"grating {setting.get('grating')}, {float(setting.get('center_nm', 0.0)):.2f} nm"
            )

    @Slot(dict)
    def _apply_raman_settings(self, settings: dict):
        """Detector rows and calibration from the spectro Settings, to the Raman chain."""
        raman = self.hardware.raman_spectrometer()
        if raman is None:
            return
        settings = dict(settings or {})
        raman.set_detector_rows(int(settings.get("row_start", 0) or 0),
                                int(settings.get("row_count", 0) or 0))

        calibration = None
        if settings.get("calibration"):
            try:
                calibration = SpectralCalibration.from_dict(settings["calibration"])
            except Exception as e:
                logger.warning(f"[Raman] saved calibration ignored ({e}); spectra on detector pixels")
        raman.set_calibration(calibration)

        # The axis may have changed (a calibration now applies, or no longer):
        # the Raman banner says so, without waiting for the next spectrum.
        if self.ui.spectro_panel_widget.get_modes().get("raman", False):
            self.spectro_manager.refresh_raman_spectrograph()

    def _load_raman_calibration(self, path: str):
        """Read and check a calibration file; installed only when Settings are accepted."""
        raman = self.hardware.raman_spectrometer()
        if raman is None:
            raise RuntimeError(self.hardware.raman_unavailable_reason() or "no Raman spectrometer")
        return raman.load_calibration(path)

    @Slot(str)
    def _on_spectro_status_changed(self, text: str):
        modes = self.ui.spectro_panel_widget.get_modes()
        if bool(modes.get("brillouin", False)):
            self.ui.spectro_widget.set_brillouin_status(str(text))
        if bool(modes.get("raman", False)):
            self.ui.spectro_widget.set_raman_status(str(text))

    @Slot(object)
    def _on_spectro_image_update(self, image):
        try:
            self._pending_brillouin_image = np.asarray(image, dtype=np.float32)
        except Exception as e:
            self._on_spectro_status_changed(f"Brillouin buffer failed: {e}")

    @Slot()
    def _flush_pending_brillouin_image(self):
        if self._pending_brillouin_image is None:
            return

        try:
            image = self._pending_brillouin_image
            self._pending_brillouin_image = None
            self.ui.spectro_widget.set_brillouin_image(image)
        except Exception as e:
            self._on_spectro_status_changed(f"Brillouin display failed: {e}")

    @Slot(object)
    def _on_spectro_spectrum_update(self, spectrum):
        # A RamanSpectrum carries its own axis: nothing to look up elsewhere.
        # Only the latest is kept; the UI timer paints it at its own pace.
        self._pending_raman_spectrum = spectrum

    @Slot()
    def _flush_pending_raman_spectrum(self):
        spectrum, self._pending_raman_spectrum = self._pending_raman_spectrum, None
        if spectrum is None:
            return

        try:
            self.ui.spectro_widget.set_raman_spectrum(
                spectrum.axis.values,
                spectrum.values,
                unit=spectrum.axis.unit,
                note=spectrum.axis.note,
            )
        except Exception as e:
            self._on_spectro_status_changed(f"Raman display failed: {e}")

    @Slot(float, float)
    def _on_spectro_eta_changed(self, elapsed_s: float, remaining_s: float):
        # Le champ "Estimated time" du panneau spectro reste figé sur la valeur
        # calculée ; l'écoulé/restant temps réel est affiché dans la barre
        # de progression globale en bas du GUI.
        try:
            self.ui.global_progress_widget.set_eta(elapsed_s, remaining_s)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

    @Slot(int, int)
    def _on_spectro_progress_changed(self, done: int, total: int):
        try:
            self.ui.spectro_panel_widget.set_progress(done, total)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            self.ui.global_progress_widget.set_progress(done, total, source="Spectro")
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        self._on_spectro_status_changed(f"Spectro {done}/{total}")

    @Slot(object)
    def _open_shutter_for_spectro(self):
        """
        Open the (laser) shutter when a spectro acquisition starts.

        Symmetric with _close_shutter_after_spectro: the spectro path handles the
        shutter itself, whereas the laser scan goes through the Acquisition_Manager.
        A no-op on the hardware side for a non-nidaq backend.
        """
        try:
            self.user_shutter_override = None
            self.hardware.set_shutter(True)
        except Exception as e:
            logger.debug(f"[MainWindow] spectro shutter open failed: {e}")
        try:
            self.set_shutter_state(True)
        except Exception as e:
            logger.debug(f"[MainWindow] spectro shutter UI update failed: {e}")

    def _close_shutter_after_spectro(self):
        """
        Close the (laser) shutter at the end of a spectro/Brillouin acquisition.

        Unlike the laser scan (Acquisition_Manager), the spectro path does not
        open and close the shutter automatically, so the close is forced here so
        the laser is not left on the sample after the acquisition. A no-op on the
        hardware side for a non-nidaq backend.
        """
        try:
            self.user_shutter_override = None
            self.hardware.set_shutter(False)
        except Exception as e:
            logger.debug(f"[MainWindow] spectro shutter close failed: {e}")
        try:
            self.set_shutter_state(False)
        except Exception as e:
            logger.debug(f"[MainWindow] spectro shutter UI update failed: {e}")

    def _on_spectro_acquisition_finished(self, dataset):
        self._flush_pending_brillouin_image()
        self._flush_pending_raman_spectrum()

        self.ui.spectro_panel_widget.set_running(False)
        self.ui.spectro_widget.set_running(False)

        self._close_shutter_after_spectro()

        # A stopped map arrives here too, with the points it reached.
        valid = dataset.get("pixel_valid") if isinstance(dataset, dict) else None
        total = int(np.asarray(valid).size) if valid is not None else len(self.spectro_manager.pixel_list)
        acquired = int(np.count_nonzero(valid)) if valid is not None else total
        complete = acquired == total

        try:
            self.ui.spectro_panel_widget.set_progress(acquired, total)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            self.ui.global_progress_widget.finish_task("Done" if complete else "Stopped")
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        if not complete:
            logger.notice(f"[Spectro] map stopped: {acquired} of {total} points acquired, saved as such")

        # A streamed map holds no data arrays: it is already on disk, point by
        # point, and only reported here.
        streamed = isinstance(dataset, dict) and not (
            "brillouin_images" in dataset or "raman_spectra" in dataset
        )
        if streamed:
            path = dataset.get("saved_path")
            error = dataset.get("save_error")
            if error:
                where = f" -- what was written is in {path}" if path else ""
                self._on_spectro_status_changed(f"Spectro save failed (see the log): {error}{where}")
            elif path:
                self._on_spectro_status_changed(f"Spectro saved: {path}")
                if self.save_manager._norm_fmt(getattr(self, "_spectro_save_format", "")) == "HDF5-BLS":
                    self._start_spectro_hdf5_export(path)
            else:
                self._on_spectro_status_changed("Spectro save failed (see the log)")
            return

        # A map held in memory (started without a stream): saved now, whole.
        try:
            save_params = self.ui.spectro_panel_widget.get_save_parameters()
            folder = save_params.get("folder", "")
            filename = save_params.get("filename", "")
            comment = save_params.get("comment", "")
            file_format = save_params.get("format", "OME-TIFF")
        except Exception:
            folder = ""
            filename = ""
            comment = ""
            file_format = "OME-TIFF"

        try:
            if not filename:
                filename = "SPECTRO"

            self._push_save_context()
            path = self.save_manager.save_spectro_dataset(
                folder=folder,
                filename=filename,
                comment=comment,
                dataset=dataset,
                fmt=file_format,
            )
            self._on_spectro_status_changed(f"Spectro saved: {path}")
        except Exception as e:
            # Logged, with its traceback, by the SaveManager.
            self._on_spectro_status_changed(f"Spectro save failed (see the log): {e}")

    @Slot(str)
    def _on_spectro_acquisition_failed(self, message: str):
        self._clear_spectro_ui_buffers()

        self.ui.spectro_panel_widget.set_running(False)
        self.ui.spectro_widget.set_running(False)

        self._close_shutter_after_spectro()

        try:
            self.ui.global_progress_widget.finish_task("Failed")
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        logger.error(f"[Spectro] {message}")
        self._on_spectro_status_changed("Error")

    def _start_spectro_hdf5_export(self, root_path: str):
        """Make the .h5 of an HDF5-BLS map from its streamed Zarr, in the background.

        A plain thread: it touches no widget and can run for minutes on a large
        map (about 30 MB/s of data). The window stays usable, a new map can
        start, and closing the window waits for it (closeEvent). Should it fail,
        the Zarr beside it holds the whole map.
        """
        signals = _ExportSignals(self)
        signals.progress.connect(self._on_spectro_export_progress)
        signals.done.connect(self._on_spectro_export_done)
        signals.failed.connect(self._on_spectro_export_failed)

        def run():
            last = 0.0

            def progress(done, total):
                nonlocal last
                now = time.monotonic()
                if done == total or now - last >= 0.5:
                    last = now
                    signals.progress.emit(int(done), int(total))

            try:
                path = self.save_manager.export_spectro_hdf5(root_path, progress=progress)
            except Exception as e:
                # Logged, with its traceback, by the SaveManager.
                signals.failed.emit(f"{type(e).__name__}: {e}")
            else:
                signals.done.emit(path)

        thread = threading.Thread(target=run, name="spectro-hdf5-export", daemon=True)
        self._spectro_export_threads = [
            t for t in getattr(self, "_spectro_export_threads", []) if t.is_alive()
        ] + [thread]
        self._spectro_export_signals = getattr(self, "_spectro_export_signals", []) + [signals]
        self._on_spectro_status_changed("HDF5-BLS export started")
        thread.start()

    @Slot(int, int)
    def _on_spectro_export_progress(self, done: int, total: int):
        self._on_spectro_status_changed(f"HDF5-BLS export {100 * done // max(1, total)}%")

    @Slot(str)
    def _on_spectro_export_done(self, path: str):
        self._on_spectro_status_changed(f"HDF5-BLS saved: {path}")

    @Slot(str)
    def _on_spectro_export_failed(self, message: str):
        self._on_spectro_status_changed(
            f"HDF5-BLS export failed (see the log): {message} -- the Zarr holds the map"
        )

    def _wait_for_spectro_exports(self):
        """At exit: let an HDF5-BLS export finish rather than leave a truncated .h5."""
        for thread in getattr(self, "_spectro_export_threads", []):
            if thread.is_alive():
                logger.notice("[Save] waiting for the HDF5-BLS export to finish before closing")
                thread.join()

    def _connect_camera_controller_signals(self):
        self.camera_controller.frame_ready.connect(self._on_camera_frame_ready)
        self.camera_controller.status_changed.connect(self.ui.camera_widget.set_status)
        self.camera_controller.running_changed.connect(self._on_camera_running_changed)

    def _connect_camera_controls(self):
        cw = self.ui.camera_widget

        # boutons d'acquisition
        cw.button_snap.clicked.connect(self._on_camera_snap_clicked)
        cw.button_live.toggled.connect(self._on_camera_live_clicked)
        cw.button_stop.clicked.connect(self._on_camera_stop_clicked)
        cw.button_reset.clicked.connect(self._on_camera_reset_clicked)
        cw.sigReconnectRequested.connect(self._on_camera_reconnect_clicked)
        cw.sigSaveRequested.connect(self._on_camera_save_clicked)
        cw.sigRoiParamsChanged.connect(self._push_camera_parameters)
        cw.sigReferenceRequested.connect(self._on_camera_reference_requested)
        cw.sigCorrectionCleared.connect(self._on_camera_correction_cleared)
        cw.sigCorrectionToggled.connect(self._on_camera_correction_toggled)

        # paramètres — pushés au controller à chaque changement
        cw.spin_exposure_ms.valueChanged.connect(self._push_camera_parameters)
        cw.cb_auto_exposure.toggled.connect(self._push_camera_parameters)
        cw.combo_binning.currentTextChanged.connect(self._push_camera_parameters)
        cw.cb_roi_enabled.toggled.connect(self._push_camera_parameters)
        cw.spin_roi_x.valueChanged.connect(self._push_camera_parameters)
        cw.spin_roi_y.valueChanged.connect(self._push_camera_parameters)
        cw.spin_roi_width.valueChanged.connect(self._push_camera_parameters)
        cw.spin_roi_height.valueChanged.connect(self._push_camera_parameters)

    #: Frames averaged into a reference. Enough for the read noise to fall well
    #: below what is being measured, without making the operator wait.
    REFERENCE_FRAMES = 16

    @Slot(str)
    def _on_camera_reference_requested(self, kind: str):
        """Acquire a dark or a flat for the camera and install it.

        The camera has no shutter of its own, so blocking the light is the
        operator's move and the dialog says so: a "dark" taken in the light
        would be subtracted from every frame afterwards with nothing looking
        wrong.
        """
        kind = "flat" if str(kind) == "flat" else "dark"
        instruction = (
            "Block all light reaching the camera, then continue."
            if kind == "dark" else
            "Put an empty, evenly lit field in front of the camera, then continue."
        )

        confirm = QMessageBox(self)
        confirm.setWindowTitle(f"Acquire a {kind} reference")
        confirm.setText(f"{instruction}\n\n{self.REFERENCE_FRAMES} frames will be averaged.")
        confirm.setIconPixmap(_orange_question_icon())
        confirm.setStandardButtons(QMessageBox.Ok | QMessageBox.Cancel)
        confirm.setDefaultButton(QMessageBox.Cancel)
        if confirm.exec() != QMessageBox.Ok:
            return

        try:
            frame = self.camera_controller.acquire_reference(
                self.ui.camera_widget.get_parameters(), count=self.REFERENCE_FRAMES
            )
        except Exception as e:
            logger.error(f"[Camera] {kind} reference failed: {e}")
            self.ui.camera_widget.set_status(f"{kind.capitalize()} failed: {e}")
            return

        if frame is None:
            self.ui.camera_widget.set_status(f"{kind.capitalize()} failed: no frame")
            return

        current = self.camera_controller.correction
        dark = frame if kind == "dark" else (current.dark if current else None)
        flat = frame if kind == "flat" else (current.flat if current else None)

        params = self.ui.camera_widget.get_parameters()
        try:
            correction = FieldCorrection(dark=dark, flat=flat, metadata={
                "instrument": "camera",
                "frames_averaged": self.REFERENCE_FRAMES,
                "exposure_ms": float(params.get("exposure_ms", 0.0) or 0.0),
                "binning": str(params.get("binning", "1x1")),
            })
        except ValueError as e:
            # Un dark et un flat de tailles différentes : on garde le nouveau seul.
            logger.warning(f"[Camera] {e}; keeping only the new {kind}")
            correction = FieldCorrection(
                dark=frame if kind == "dark" else None,
                flat=frame if kind == "flat" else None,
                metadata={"instrument": "camera", "frames_averaged": self.REFERENCE_FRAMES},
            )

        self.camera_controller.set_correction(correction, enabled=True)
        self._refresh_camera_correction_label()
        logger.info(
            f"[Camera] {kind} reference: {self.REFERENCE_FRAMES} frames, "
            f"shape {frame.shape}, mean {float(np.mean(frame)):.1f}"
        )

    @Slot()
    def _on_camera_correction_cleared(self):
        self.camera_controller.clear_correction()
        self._refresh_camera_correction_label()
        logger.info("[Camera] field correction cleared")

    @Slot(bool)
    def _on_camera_correction_toggled(self, enabled: bool):
        self.camera_controller.correction_enabled = bool(enabled)
        self._refresh_camera_correction_label()

    def _refresh_camera_correction_label(self):
        correction = self.camera_controller.correction
        if correction is None or correction.is_empty:
            self.ui.camera_widget.set_correction_state("none", False)
            return

        parts = []
        if correction.dark is not None:
            parts.append("dark")
        if correction.flat is not None:
            parts.append("flat")

        self.ui.camera_widget.set_correction_state(
            " + ".join(parts), True, self.camera_controller.correction_enabled
        )

    def _correction_context(self) -> dict:
        """What was subtracted, for the provenance of the next save.

        Brillouin has no entry here: DeepLight only acquires for it, it does
        not subtract anything from a live image (see _on_brillouin_dark_clicked).
        """
        context = {}
        try:
            correction = self.camera_controller.correction
            if correction is not None and not correction.is_empty and self.camera_controller.correction_enabled:
                context["camera"] = correction.describe()
        except Exception as e:
            logger.debug(f"[Save] camera correction state unavailable: {e}")

        return context

    @Slot()
    def _push_camera_parameters(self, *_args):
        try:
            self.camera_controller.apply_parameters(self.ui.camera_widget.get_parameters())
        except Exception as e:
            self.ui.camera_widget.set_status(f"Camera param error: {e}")

    @Slot()
    def _on_camera_snap_clicked(self):
        try:
            self.camera_controller.snap(self.ui.camera_widget.get_parameters())
        except Exception as e:
            self.ui.camera_widget.set_status(f"Snap failed: {e}")

    @Slot(bool)
    def _on_camera_live_clicked(self, checked: bool):
        try:
            if checked:
                self.camera_controller.start_live(self.ui.camera_widget.get_parameters())
            else:
                self.camera_controller.stop_live()
        except Exception as e:
            self.ui.camera_widget.set_status(f"Live failed: {e}")
            self.ui.camera_widget.set_live_button_state(False)

    @Slot()
    def _on_camera_stop_clicked(self):
        try:
            self.camera_controller.stop_live()
        except Exception as e:
            self.ui.camera_widget.set_status(f"Stop failed: {e}")

    @Slot()
    def _on_camera_reset_clicked(self):
        try:
            self.camera_controller.stop_live()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            self.ui.camera_widget.reset_controls()
            self.camera_controller.apply_parameters(self.ui.camera_widget.get_parameters())
            self.ui.camera_widget.set_status("Idle")
        except Exception as e:
            self.ui.camera_widget.set_status(f"Reset failed: {e}")

    @Slot()
    def _on_camera_reconnect_clicked(self):
        try:
            self.ui.camera_widget.set_status("Reconnecting...")
            self.camera_controller.reconnect_camera()
        except Exception as e:
            self.ui.camera_widget.set_status(f"Reconnect failed: {e}")

    @Slot()
    def _on_camera_save_clicked(self):
        import tifffile
        img = self.ui.camera_widget.current_image
        if img is None or img.size == 0:
            self.ui.camera_widget.set_status("No image to save")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Camera image", "",
            "TIFF (*.tif *.tiff);;NumPy (*.npy);;All files (*)",
        )
        if not path:
            return
        try:
            if path.lower().endswith(".npy"):
                import numpy as np
                np.save(path, img)
            else:
                if not (path.lower().endswith(".tif") or path.lower().endswith(".tiff")):
                    path += ".tif"
                tifffile.imwrite(path, img)
            logger.notice(f"[Save] camera image saved: {path}")
            self.ui.camera_widget.set_status("Image saved")
        except Exception as e:
            logger.exception(f"[Save] camera image FAILED ({path}): {type(e).__name__}: {e}")
            self.ui.camera_widget.set_status(f"Save failed: {e}")

    @Slot(bool)
    def _on_camera_running_changed(self, running: bool):
        self.ui.camera_widget.set_running(bool(running))
        self.ui.camera_widget.set_live_button_state(bool(running))

    @Slot(object)
    def _on_camera_frame_ready(self, img):
        try:
            cw = self.ui.camera_widget
            if img is not None:
                h, w = img.shape[:2]
                # Only update the native sensor shape from full, unbinned, un-cropped frames
                roi_off = not cw.cb_roi_enabled.isChecked()
                binning_off = cw.combo_binning.currentText() == "1x1"
                if roi_off and binning_off:
                    cw.set_camera_full_shape(h, w)
            cw.set_image(img)
            self._refresh_analysis_widgets_for_channel("Camera")
        except Exception as e:
            self.ui.camera_widget.set_status(f"Display failed: {e}")

    def _refresh_analysis_widgets_for_channel(self, channel: str):
        try:
            lpw = self.ui.line_profile_widget
            if lpw.toggle_btn.isChecked() and lpw.channel_combo.currentText() == channel:
                lpw.update_profile()
        except Exception:
            pass
        try:
            hw = self.ui.histogram_widget
            if (hw.toggle_btn.isChecked()
                    and hw.rect_roi is not None
                    and hw.rect_roi.isVisible()
                    and hw.channel_combo.currentText() == channel):
                hw.update_histogram()
        except Exception:
            pass

    def closeEvent(self, event):
        try:
            if getattr(self, "laser_command_manager", None) is not None:
                self.laser_command_manager.close()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")
        
        try:
            self._spectro_brillouin_ui_timer.stop()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            self._spectro_raman_ui_timer.stop()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            # Before the spectro threads: an extinction search takes its frames
            # through them. Cut short, and its thread waited for.
            self.bipd_manager.shutdown()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            # Stops the live views and any map, and waits for their threads:
            # an exposure in progress has to end before its thread can go.
            self.spectro_manager.shutdown()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            self._wait_for_spectro_exports()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            speed = max(0.01, float(self.positioner_manager.get_max_speed("x")))
            self.positioner_manager.move_xy_to_rel(0.0, 0.0, speed, speed)
            wait_fn = getattr(self.positioner_manager, "wait_until_xy_reached", None)
            if callable(wait_fn):
                wait_fn(0.0, 0.0, timeout_s=30.0)
            logger.info("[MainWindow] XY stage returned to origin.")
        except Exception as e:
            logger.warning(f"[MainWindow] XY return to origin at close failed: {e}")

        try:
            self.acquisition_manager.close()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            self.hardware.close()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        # En dernier : tout ce qui précède mérite d'être dans le fichier.
        logger.info("[MainWindow] DeepLight closed")
        logger.close_files()

        super().closeEvent(event)
    
    @Slot()
    def on_stitch_acquire_clicked(self):
        if self.stitching_manager.is_running():
            return

        scan_params = self.ui.scan_widget.get_scan_parameters()
        scan_params = self._attach_detector_specs(scan_params)
        channels = list(scan_params.get("active_channels", [])) or ["default"]
        # Répétitions volontairement PAS forcées à 1 ici : StitchingManager en
        # a besoin (scan_params["repetitions"]) pour savoir combien de fois
        # répéter la mosaïque entière (T, cf. _build_config). Chaque
        # acquisition individuelle d'une tuile est, elle, forcée à 1 rep plus
        # loin (_launch_single_preview) -- c'est ce qui compte pour le backend.

        # XY obligatoires pour la mosaïque ; les axes stack (Z/P) éventuels sont
        # gérés en profondeur (pile de plans par tuile).
        active_axes = list(scan_params.get("active_axes", []))
        if len(active_axes) < 2:
            self.ui.stitch_widget.set_status("Need at least 2 active scan axes.")
            return

        try:
            rows = [row for row in scan_params.get("rows", []) if row.get("axis") != "None"]
            row_x = next(row for row in rows if str(row.get("axis", "")).startswith("X"))
            row_y = next(row for row in rows if str(row.get("axis", "")).startswith("Y"))
        except Exception:
            self.ui.stitch_widget.set_status("Stitching requires XY scan axes.")
            return

        tile_w_um = float(row_x.get("size_um", 1.0) or 1.0)
        tile_h_um = float(row_y.get("size_um", 1.0) or 1.0)
        tile_w_px = int(row_x.get("pixels", 1) or 1)
        tile_h_px = int(row_y.get("pixels", 1) or 1)

        mosaic_params = self.ui.stitch_widget.get_parameters()
        channels = list(self.ui.detector_widget.detectors) or ["default"]
        if mosaic_params["channel"] not in channels:
            mosaic_params["channel"] = channels[0]

        overlap_px = int(mosaic_params.get("overlap_px", 0) or 0)

        mosaic_w_um = mosaic_params["tiles_x"] * tile_w_um - max(0, mosaic_params["tiles_x"] - 1) * (
            tile_w_um * overlap_px / float(tile_w_px)
        )
        mosaic_h_um = mosaic_params["tiles_y"] * tile_h_um - max(0, mosaic_params["tiles_y"] - 1) * (
            tile_h_um * overlap_px / float(tile_h_px)
        )
        self._stitching_geom_um = (mosaic_w_um, mosaic_h_um)

        # Resynchronise la grille du layout sur les paramètres réellement
        # utilisés pour cette acquisition.
        self.refresh_stitching_preview_grid()

        self.stitching_manager.start_run(mosaic_params, scan_params)

    @Slot()
    def on_stitch_stop_clicked(self):
        self.stitching_manager.stop_run()


    @Slot(dict)
    def _start_stitch_preview_single(self, scan_parameters: dict):
        """
        Start the acquisition of one tile for the stitching.

        The FULL acquisition pipeline (run_acquisition) is used rather than
        preview_single: preview_single acquires a single frame and does not fill
        `acquired`, whereas multi-axis stitching (XYZ/XYP) needs the whole stack
        of planes (one per Z/P axis index) through `acquired`.
        """
        self.acquisition_manager.set_scan_parameters(scan_parameters)
        self.start_scan_outputs(scan_parameters, mode="acquisition")
        self.acquisition_manager.start_acquisition(scan_parameters)

    @Slot()
    def _stop_stitching_hardware(self):
        try:
            self.acquisition_manager.stop_acquisition()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            self.positioner_manager.stop_all()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

    @Slot(object)
    def _on_stitch_mosaic_updated(self, mosaic):
        self._last_mosaic = mosaic
        w_um, h_um = self._stitching_geom_um
        self.ui.stitch_widget.set_image(mosaic, width_um=w_um, height_um=h_um)

    def refresh_depth_compensation(self):
        """Let the depth panel follow the scan axes as they are edited."""
        try:
            scan_params = self.ui.scan_widget.get_scan_parameters()
        except Exception as e:
            logger.debug(f"[MainWindow] depth compensation refresh skipped: {e}")
            return
        self.ui.depth_comp_widget.update_from_scan_parameters(scan_params)

    def on_depth_power_step(self, axis_name, target_rel, velocity, t_ms, reason):
        """Step the laser power together with every Z step of the stack.

        The depth reference is the first Z position of the run rather than a
        computed one: Z-Vcoil is scanned downwards, and around/from modes put
        the start in different places, so measuring from what actually happened
        is the only version that holds in every case.
        """
        if str(axis_name) != DEPTH_AXIS:
            return

        widget = self.ui.depth_comp_widget
        if not widget.get_compensation().enabled:
            return

        if self._depth_surface_rel_um is None:
            self._depth_surface_rel_um = float(target_rel)

        depth_um = abs(float(target_rel) - self._depth_surface_rel_um)
        percent = widget.power_percent_at(depth_um)

        laser = widget.laser_name()
        self.ui.laser_widget.set_laser_power_value(laser, percent)
        # set_laser_power_value blocks its signals, so the command has to be
        # sent explicitly; enqueue_power is threaded and will not stall the scan.
        widget.powerRampRequested.emit(laser, float(percent))

        logger.debug(
            f"[DepthComp] {depth_um:.1f} µm -> {percent:.2f} % on {laser}"
        )

    def refresh_stitching_preview_grid(self):
        try:
            scan_params = self.ui.scan_widget.get_scan_parameters()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")
            return

        try:
            self.ui.stitch_widget.set_mosaic_layout_preview(scan_params)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        # La compensation en profondeur suit l'axe Z : elle se désarme seule si
        # Z cesse d'être balayé.
        try:
            self.ui.depth_comp_widget.update_from_scan_parameters(scan_params)
        except Exception as e:
            logger.debug(f"[MainWindow] depth compensation refresh failed: {e}")

        # Adapte les choix d'ordre de balayage (Z vs P vs T) à l'axe stack actif.
        # T (répétitions) n'a de choix à proposer que si aucun axe spatial (Z/P)
        # n'est déjà le stack actif : sinon T se superpose automatiquement, sans
        # entrée de combo dédiée (cf. StitchingManager._build_config).
        try:
            rows = [r for r in scan_params.get("rows", []) if r.get("axis") != "None"]
            _AXIS_TO_POS = {"Z-Vcoil": "z", "Polarization": "p"}
            stack_axes = [
                _AXIS_TO_POS[str(r.get("axis", ""))]
                for r in rows
                if str(r.get("axis", "")) in _AXIS_TO_POS
            ]
            reps = int(scan_params.get("repetitions", 1) or 1)

            if len(stack_axes) == 1:
                stack_axis = stack_axes[0]
            elif not stack_axes and reps > 1:
                stack_axis = "t"
            else:
                stack_axis = None

            self.ui.stitch_widget.set_stack_axis(stack_axis)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        # Temps estimé TOTAL du run (acquisitions + trajets XY + moves stack +
        # latences + retour à la base), pas seulement la somme des acquisitions.
        try:
            total_s = self._compute_stitching_estimate_s(scan_params)
            self.ui.stitch_widget.set_estimated_time(total_s)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

    def _compute_stitching_estimate_s(self, scan_params: dict) -> float:
        """
        Realistic estimate of the total duration of a mosaic (see
        StitchingManager.estimate_duration_seconds).
        """
        rows = [r for r in scan_params.get("rows", []) if r.get("axis") != "None"]
        row_x = next((r for r in rows if str(r.get("axis", "")).startswith("X")), None)
        row_y = next((r for r in rows if str(r.get("axis", "")).startswith("Y")), None)
        if row_x is None or row_y is None:
            return 0.0

        mp = self.ui.stitch_widget.get_parameters()
        per_acq = float(self.ui.scan_widget.get_estimated_scan_duration_s())

        def speed(ax, default):
            try:
                return float(self.positioner_manager.get_max_speed(ax))
            except Exception:
                return float(default)

        # Axes stack supplémentaires (Z/P) -> n_planes et, si 'per plane', range.
        _AXIS_TO_POS = {"Z-Vcoil": "z", "Polarization": "p"}
        extra = [r for r in rows if r is not row_x and r is not row_y]
        n_planes = 1
        for r in extra:
            n_planes *= max(1, int(r.get("pixels", 1) or 1))

        scan_order = str(mp.get("scan_order", "z_per_tile"))
        plane_outer = False
        stack_range_um = 0.0
        stack_speed = 1.0
        if scan_order.endswith("_per_plane") and n_planes > 1 and len(extra) == 1:
            req_axis = scan_order.split("_", 1)[0]
            r = extra[0]
            ax = _AXIS_TO_POS.get(str(r.get("axis", "")))
            if ax == req_axis:
                plane_outer = True
                stack_range_um = abs(float(r.get("size_um", 0.0) or 0.0))
                stack_speed = speed(ax, 1.0)

        return StitchingManager.estimate_duration_seconds(
            tiles_x=int(mp.get("tiles_x", 1)),
            tiles_y=int(mp.get("tiles_y", 1)),
            overlap_px=int(mp.get("overlap_px", 0)),
            tile_w_um=float(row_x.get("size_um", 1.0) or 1.0),
            tile_h_um=float(row_y.get("size_um", 1.0) or 1.0),
            tile_w_px=int(row_x.get("pixels", 1) or 1),
            tile_h_px=int(row_y.get("pixels", 1) or 1),
            per_acq_full_s=per_acq,
            speed_x_mm_s=speed("x", 3.8),
            speed_y_mm_s=speed("y", 3.8),
            n_planes=n_planes,
            plane_outer=plane_outer,
            tile_order=str(mp.get("tile_order", "row")),
            stack_range_um=stack_range_um,
            stack_speed_mm_s=stack_speed,
            n_reps=max(1, int(scan_params.get("repetitions", 1) or 1)),
        )

    @Slot()
    def on_stitch_save_clicked(self):
        if self.stitching_manager.is_running():
            self.ui.stitch_widget.set_status("Cannot save while running.")
            return

        mosaic = self._last_mosaic
        if mosaic is None:
            self.ui.stitch_widget.set_status("No mosaic to save.")
            return

        if not self.ui.save_widget.require_user():
            return

        try:
            folder = self.ui.save_widget.folder_line_edit.text().strip()
            filename = self.ui.save_widget.filename_line_edit.text().strip()
            comment = self.ui.save_widget.comment_text_edit.toPlainText().strip()
        except Exception:
            folder = ""
            filename = ""
            comment = ""

        if not folder:
            self.ui.stitch_widget.set_status("Set a save folder first.")
            return

        if not filename:
            filename = "MOSAIC"

        try:
            scan_params = self.ui.scan_widget.get_scan_parameters()
        except Exception:
            scan_params = {}

        try:
            mosaic_params = self.ui.stitch_widget.get_parameters()
        except Exception:
            mosaic_params = {}

        self._push_save_context()

        try:
            path = self.save_manager.save_mosaic(
                folder=folder,
                filename=filename,
                comment=comment,
                mosaic=mosaic,
                scan_params=scan_params,
                mosaic_params=mosaic_params,
            )
            self.ui.stitch_widget.set_status(f"Mosaic saved: {path}")
        except Exception as e:
            # Logged, with its traceback, by the SaveManager.
            self.ui.stitch_widget.set_status(f"Save failed: {e}")

    @Slot()
    def _on_stitch_run_started(self):
        self.ui.stitch_widget.set_running(True)
        logger.notice("[Stitch] Mosaic started.")
        # Barre de progression globale : suit la mosaïque entière (nb de tuiles/
        # plans acquis), et non chaque image tuile par tuile.
        try:
            self.ui.global_progress_widget.start_task("Mosaic")
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

    @Slot()
    def _on_stitch_run_finished(self):
        self.ui.stitch_widget.set_running(False)
        logger.notice("[Stitch] Mosaic finished.")
        try:
            self.ui.global_progress_widget.finish_task("Done")
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

    @Slot(str)
    def _on_stitch_run_failed(self, message: str):
        # Le bandeau du panneau est étroit : le message complet va au log, qui
        # est maintenant aussi un fichier.
        logger.error(f"[Stitch] {message}")
        self.ui.stitch_widget.set_running(False)
        self.ui.stitch_widget.set_status(f"Error: {message}")
        try:
            self.ui.global_progress_widget.finish_task("Failed")
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

    @Slot(int, int)
    def _on_stitch_run_progress(self, done: int, total: int):
        self.ui.stitch_widget.set_status(f"Tiles: {done}/{total}")
        try:
            self.ui.global_progress_widget.set_progress(done, total, source="Mosaic")
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")
        
    def _capture_stepper_return_targets(self):
        """
        Remember the initial relative position of X, Y, Z and P at the start of an
        acquisition.
        """
        for axis in ("x", "y", "z", "p"):
            try:
                self._stepper_return_targets_rel[axis] = float(self.positioner_manager.get_rel_pos(axis))
            except Exception:
                self._stepper_return_targets_rel[axis] = None
    
    
    def _attach_initial_relative_positions(self, scan_parameters: dict) -> dict:
        """
        Attach the initial relative positions of the stepper axes to the scan dict.
        The original dict is not modified: a copy is returned.
        """
        params = dict(scan_parameters or {})

        initial = dict(params.get("initial_relative_positions", {}) or {})

        axis_map = {
            "X-Stage": "x",
            "Y-Stage": "y",
            "Z-Vcoil": "z",
            "Polarization": "p",
        }

        for scan_axis_name, pos_axis in axis_map.items():
            if scan_axis_name in initial:
                continue

            try:
                initial[scan_axis_name] = float(self.positioner_manager.get_rel_pos(pos_axis))
            except Exception:
                initial[scan_axis_name] = 0.0

        params["initial_relative_positions"] = initial
        return params
    
    def _scan_limits_ok(self, scan_parameters: dict) -> bool:
        """Re-check the scan against the stage's real limits before starting.

        The scan panel already refuses an out-of-range field as it is typed,
        but it judges against the position the stage held *then*. A scan is
        defined relative to where the sample is, so driving to another region
        afterwards carries the whole window with it and nothing looks again.
        This asks the controllers themselves, with freshly read positions, and
        covers the sweep extremes and the return to base as well.
        """
        try:
            self.hardware.validate_scan_positions(self.positioner_manager, scan_parameters)
            return True
        except Exception as e:
            logger.error(f"[Scan] refused: {e}")
            QMessageBox.warning(
                self, "Scan outside the stage range",
                f"{e}\n\nThe stage has probably moved since these values were set.",
            )
            return False

    def _attach_detector_specs(self, scan_parameters: dict) -> dict:
        """
        Attach to the scan dict:
        - active_channels
        - detector_channels (structured description)
        """
        params = dict(scan_parameters or {})

        try:
            detector_specs = self.ui.detector_widget.get_detector_specs()
        except Exception:
            detector_specs = []

        params["detector_channels"] = detector_specs
        params["active_channels"] = [
            str(d.get("name"))
            for d in detector_specs
            if bool(d.get("enabled", True))
        ] or ["default"]

        return params

    # ---- Positions mémorisées -------------------------------------------

    def _current_stage_position(self) -> dict:
        """Where every axis is, in the relative frame the scan offsets use."""
        position = {}
        for axis in POSITION_AXES:
            try:
                position[axis] = float(self.positioner_manager.get_rel_pos(axis))
            except Exception:
                position[axis] = 0.0
        return position

    @Slot(dict)
    def go_to_position(self, position: dict):
        """Drive the stage back to a remembered position.

        XY go together when the controller offers a combined move -- driving
        them one after the other traces an L across the sample instead of a
        diagonal, which passes the beam over places nobody asked to expose.

        Refused only while something is *recording*: a preview is for looking
        around, and jumping between saved fields during one is the whole point
        of keeping them. This matches the keyboard lock, which the acquisition
        arms and a preview does not.
        """
        recording = (
            str(getattr(self.acquisition_manager, "mode", "")) == "acquisition"
            or self.stitching_manager.is_running()
        )
        if recording:
            logger.warning("[Positions] not moving: an acquisition is recording.")
            self.statusBar().showMessage(
                "Stop the acquisition before moving to a saved position.", 4000
            )
            return

        def speed(axis):
            try:
                return max(0.01, float(self.positioner_manager.get_max_speed(axis)))
            except Exception:
                return 1.0

        try:
            x, y = float(position.get("x", 0.0)), float(position.get("y", 0.0))
            move_xy = getattr(self.positioner_manager, "move_xy_to_rel", None)
            if callable(move_xy):
                move_xy(x, y, speed("x"), speed("y"))
            else:
                self.positioner_manager.move_to_rel("x", x, speed("x"))
                self.positioner_manager.move_to_rel("y", y, speed("y"))

            for axis in ("z", "p"):
                if axis in position and self.positioner_manager.has_axis(axis):
                    self.positioner_manager.move_to_rel(
                        axis, float(position[axis]), speed(axis)
                    )
        except Exception as e:
            logger.error(f"[Positions] move failed: {e}")

    # ---- Presets d'acquisition ------------------------------------------

    #: Bumped only if the shape of a preset file changes incompatibly.
    PRESET_VERSION = 1

    def acquisition_preset(self) -> dict:
        """The current acquisition settings, as a file.

        The recipe block is exactly what the scripting API consumes, so a
        preset saved from the window can be replayed by a batch script without
        being translated. Hardware calibration is deliberately absent: a preset
        describes an experiment, not a microscope.
        """
        recipe = self.ui.scan_widget.get_preset()
        recipe["detectors"] = self.ui.detector_widget.enabled_detectors()
        recipe["fmt"] = self.ui.save_widget.get_manual_format()
        recipe["comment"] = self.ui.save_widget.comment_text_edit.toPlainText().strip()

        try:
            recipe["optics"] = self.ui.nyquist_widget.get_optics()
        except Exception as e:
            logger.warning(f"[Preset] optics unavailable: {e}")
            recipe["optics"] = {}

        return {
            "deeplight_preset": self.PRESET_VERSION,
            "saved": datetime.now().astimezone().isoformat(timespec="seconds"),
            "recipe": recipe,
            "ui": {
                "rec_format": self.ui.save_widget.get_rec_format(),
                # Kept beside the recipe rather than inside it: a position is a
                # place on this sample, not part of the acquisition's shape.
                "positions": self.ui.positions_widget.positions(),
            },
        }

    def apply_acquisition_preset(self, doc: dict) -> list:
        """Restore the panels from a preset; returns what could not be applied.

        Each panel is restored independently: one that refuses a value should
        not cost the others, and what was dropped is said out loud rather than
        left for the user to notice mid-experiment.
        """
        doc = dict(doc or {})
        version = int(doc.get("deeplight_preset", 0) or 0)
        if version > self.PRESET_VERSION:
            raise ValueError(
                f"This preset was written by a newer DeepLight (format {version}, "
                f"this one reads {self.PRESET_VERSION})."
            )
        if "recipe" not in doc:
            raise ValueError("Not a DeepLight preset: no 'recipe' block.")

        recipe = dict(doc.get("recipe") or {})
        rejected = []

        for label, apply in (
            ("scan", lambda: self.ui.scan_widget.apply_preset(recipe)),
            ("detectors", lambda: self.ui.detector_widget.apply_preset(recipe.get("detectors", []))),
        ):
            try:
                rejected += [f"{label}: {item}" for item in (apply() or [])]
            except Exception as e:
                logger.error(f"[Preset] restoring the {label} failed: {e}")
                rejected.append(f"{label}: {e}")

        try:
            self.ui.nyquist_widget.apply_optics(recipe.get("optics", {}))
        except Exception as e:
            logger.error(f"[Preset] restoring the optics failed: {e}")
            rejected.append(f"optics: {e}")

        ui = dict(doc.get("ui") or {})
        self.ui.save_widget.set_manual_format(recipe.get("fmt", "OME-TIFF"))
        self.ui.save_widget.set_rec_format(ui.get("rec_format", "OME-TIFF"))

        if "positions" in ui:
            rejected += [
                f"position: {item}"
                for item in self.ui.positions_widget.set_positions(ui["positions"])
            ]

        comment = str(recipe.get("comment", "") or "")
        if comment:
            self.ui.save_widget.comment_text_edit.setPlainText(comment)

        self._update_estimated_stack_size()
        return rejected

    @Slot()
    def save_acquisition_preset(self):
        """Ask for a file and write the current settings into it."""
        folder = preset_folder()
        os.makedirs(folder, exist_ok=True)

        path, _ = QFileDialog.getSaveFileName(
            self, "Save an acquisition preset",
            os.path.join(str(folder), "preset.json"), "DeepLight preset (*.json)",
        )
        if not path:
            return

        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.acquisition_preset(), fh, indent=2, default=str)
        except OSError as e:
            logger.error(f"[Preset] could not write {path}: {e}")
            self.statusBar().showMessage(f"Preset not saved: {e}", 5000)
            return

        logger.info(f"[Preset] saved to {path}")
        self.statusBar().showMessage(f"Preset saved: {os.path.basename(path)}", 4000)

    @Slot()
    def load_acquisition_preset(self):
        """Ask for a file and restore the settings it holds."""
        path, _ = QFileDialog.getOpenFileName(
            self, "Load an acquisition preset",
            str(preset_folder()), "DeepLight preset (*.json)",
        )
        if not path:
            return

        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
            rejected = self.apply_acquisition_preset(doc)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            logger.error(f"[Preset] could not load {path}: {e}")
            self.statusBar().showMessage(f"Preset not loaded: {e}", 6000)
            return

        logger.info(f"[Preset] loaded from {path}")
        if rejected:
            logger.warning(f"[Preset] not applied: {', '.join(rejected)}")
            self.statusBar().showMessage(
                f"Preset loaded, {len(rejected)} setting(s) not applied — see the log", 6000
            )
        else:
            self.statusBar().showMessage(f"Preset loaded: {os.path.basename(path)}", 4000)

    def _push_save_context(self):
        """Hand the save manager the optics and lasers of the moment.

        Read just before saving rather than kept in sync continuously: the
        panels are the reference, and what matters is their state when the
        acquisition was written, not every intermediate edit.
        """
        try:
            optics = self.ui.nyquist_widget.get_optics()
        except Exception as e:
            logger.warning(f"[Save] optics unavailable for provenance: {e}")
            optics = {}

        try:
            lasers = self.ui.laser_widget.active_lasers()
        except Exception as e:
            logger.warning(f"[Save] laser state unavailable for provenance: {e}")
            lasers = {}

        self.save_manager.set_context(
            optics=optics, lasers=lasers,
            corrections=self._correction_context(),
            polarization=self._polarization_context(),
        )

    def _polarization_context(self) -> dict:
        """How the polarisation chain is set, for the next save.

        The azimuths a scan visits are meaningless without the plate angle they
        are counted from, and a series taken with the quarter-wave plate left
        on a circular position is not linear at the sample -- neither shows up
        in the images.
        """
        context = {}
        try:
            settings = self.settings_manager.get_axis_settings("Polarization") or {}
            if "offset_deg" in settings:
                context["half_wave_horizontal_deg"] = float(settings["offset_deg"])
        except Exception as e:
            logger.debug(f"[Save] half-wave zero unavailable: {e}")

        try:
            state = self.positioner_manager.quarter_wave_state()
            context["quarter_wave_state"] = state if state else "unknown"
            context["quarter_wave_deg"] = float(self.positioner_manager.get_rel_pos("p4"))
        except Exception as e:
            logger.debug(f"[Save] quarter-wave state unavailable: {e}")

        return context

    #: Beyond this share of clipped pixels the indicator turns amber, and red
    #: ten times higher. A handful of hot pixels is normal; a percent of the
    #: frame on the rail is data one should not be measuring from.
    SATURATION_WARN = 1e-3
    SATURATION_ALARM = 1e-2

    def _update_saturation_indicator(self, channel: str, image, scan_parameters: dict):
        """Say how much of the frame is sitting on the input range limit.

        Only for analog channels: a counter has no fixed ceiling, so there is
        nothing honest to compare a digital channel against.
        """
        label = self.ui.im_saturation_labels.get(channel)
        if label is None:
            return

        if self._channel_unit_label(channel) != "V·µs":
            label.setText("")
            return

        dwell_us = float(scan_parameters.get("dwell_time", 0.0) or 0.0) * 1e6
        ceiling = analog_pixel_ceiling(float(CONFIG.ni.get("ai_max_v", 10.0)), dwell_us)
        fraction = saturated_fraction(image, ceiling)

        if fraction >= self.SATURATION_ALARM:
            style = SATURATION_ALARM_STYLE
        elif fraction >= self.SATURATION_WARN:
            style = SATURATION_WARN_STYLE
        else:
            style = SATURATION_OK_STYLE

        label.setStyleSheet(style)
        label.setText("sat 0%" if fraction == 0.0 else f"sat {fraction * 100:.2g}%")

    def _channel_unit_label(self, channel: str) -> str:
        """
        Return the unit displayed for a channel.
        - analog  -> V
        - digital -> counts
        """
        try:
            specs = self.ui.detector_widget.get_detector_specs()
        except Exception:
            specs = []

        for spec in specs:
            if str(spec.get("name")) != str(channel):
                continue
            kind = str(spec.get("kind", "analog"))
            return "V·µs" if kind == "analog" else "counts"

        return "value"
    
    def start_scan_outputs(self, scan_parameters: dict, mode: str):
        """Prepare the analog/stepper plan; the real timing will come from the acquisition."""
        self.ui.analog_out_widget.reset_buffer()
        try:
            self.ui.visu_step_widget.reset_buffer()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        # On utilise les positions initiales déjà capturées si elles existent,
        # sinon on lit directement le positioner.
        try:
            z0 = self._stepper_return_targets_rel.get("z")
            if z0 is None:
                z0 = float(self.positioner_manager.get_rel_pos("z"))
            self.ui.visu_step_widget.set_initial_position("Z-Vcoil", float(z0))
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            p0 = self._stepper_return_targets_rel.get("p")
            if p0 is None:
                p0 = float(self.positioner_manager.get_rel_pos("p"))
            self.ui.visu_step_widget.set_initial_position("Polarization", float(p0))
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        # ---- config FRC depuis ScanWidget / ScanParams dict ----
        try:
            channels = list(scan_parameters.get("active_channels", []))
            self.ui.frc_widget.set_active_channels(channels)
        except Exception as e:
            logger.warning(f"[MainWindow] FRC set_active_channels error: {e}")

        try:
            step_sizes = scan_parameters.get("step_sizes", {})
            pix_x = 0.0
            pix_y = 0.0

            for axis_name, step_um in step_sizes.items():
                if str(axis_name).startswith("X-"):
                    pix_x = float(step_um or 0.0)
                elif str(axis_name).startswith("Y-"):
                    pix_y = float(step_um or 0.0)

            if pix_x > 0 and pix_y > 0:
                self.ui.frc_widget.set_pixel_size_um(0.5 * (pix_x + pix_y))
            elif pix_x > 0:
                self.ui.frc_widget.set_pixel_size_um(pix_x)
            elif pix_y > 0:
                self.ui.frc_widget.set_pixel_size_um(pix_y)
        except Exception as e:
            logger.warning(f"[MainWindow] FRC set_pixel_size_um error: {e}")

        scan_kind = str(scan_parameters.get("scan_kind", "laser") or "laser")

        if scan_kind == "sample":
            try:
                total_pixels = int(scan_parameters.get("total_pixels", 0) or 0)
            except Exception:
                total_pixels = 0

            if total_pixels <= 0:
                total_pixels = 1
                for row in scan_parameters.get("rows", []):
                    if row.get("axis") != "None":
                        total_pixels *= int(row.get("pixels", 1) or 1)

            dwell_s = float(scan_parameters.get("dwell_time", 0.0) or 0.0)
            settle_s = float(scan_parameters.get("sample_settle_time_s", 0.0) or 0.0)
            reps = int(scan_parameters.get("repetitions", 1) or 1)
            delay_s = float(scan_parameters.get("delay_between_rep", 0.0) or 0.0)

            rows = [row for row in scan_parameters.get("rows", []) if row.get("axis") != "None"]
            xy_pixels = 1
            for row in rows[:2]:
                xy_pixels *= int(row.get("pixels", 1) or 1)

            extra_frames = 1
            if mode == "acquisition":
                for row in rows[2:]:
                    extra_frames *= int(row.get("pixels", 1) or 1)
            else:
                reps = 1

            effective_pixel_s = max(0.0, dwell_s) + max(0.0, settle_s)
            total_ms = (effective_pixel_s * total_pixels * reps + max(0, reps - 1) * delay_s) * 1e3

            try:
                self.ui.visu_step_widget.set_run_total_ms(total_ms)
                self.ui.analog_out_widget.set_run_total_ms(total_ms)
            except Exception as e:
                logger.debug(f"[MainWindow] ignored exception: {e}")

            # IMPORTANT:
            # en mode sample scan, on ne pousse pas de ExecutionPlan galvo.
            # On ne fait PAS set_execution_plan(None), sinon le microscope mock
            # repasse ses buffers image à 1x1 via configure_execution_plan(None).

            try:
                self.scan_manager.stop_stream()
            except Exception as e:
                logger.debug(f"[MainWindow] ignored exception: {e}")

            try:
                self._visualizer_flush_timer.stop()
            except Exception as e:
                logger.debug(f"[MainWindow] ignored exception: {e}")

        else:
            self.scan_manager.prepare_run(scan_parameters, mode=mode)

            total_ms = None

            try:
                plan = self.scan_manager.get_last_execution_plan()
                if plan is not None and float(plan.sample_rate_hz) > 0:
                    total_ms = (float(plan.total_samples) / float(plan.sample_rate_hz)) * 1e3
                    self.ui.visu_step_widget.set_run_total_ms(total_ms)
                    self.ui.analog_out_widget.set_run_total_ms(total_ms)
            except Exception as e:
                logger.debug(f"[MainWindow] ignored exception: {e}")

            try:
                self.acquisition_manager.set_execution_plan(self.scan_manager.get_last_execution_plan())
            except Exception as e:
                logger.warning(f"[MainWindow] set_execution_plan error: {e}")

            self._visualizer_flush_timer.start()
    
    @Slot(int)
    def on_samples_progress(self, delta_samples: int):
        """
        The run's real clock: called from the acquisition thread.
        """
        try:
            scan_kind = str(self.ui.scan_widget.get_scan_kind())
        except Exception:
            scan_kind = "laser"

        if scan_kind == "sample":
            return

        try:
            self.scan_manager.consume_samples(int(delta_samples))
        except Exception as e:
            logger.warning(f"[MainWindow] consume_samples error: {e}")

        # Progression globale (bas du GUI) pour les scans laser.
        # En stitching, la barre globale suit la mosaïque (tuiles), pas les
        # samples de la tuile courante : on ne l'écrase pas ici.
        try:
            self._scan_samples_done = int(getattr(self, "_scan_samples_done", 0)) + int(delta_samples)
            total = int(getattr(self, "_scan_samples_total", 0))
            if total > 0 and not self.stitching_manager.is_running():
                # en preview continu, les samples dépassent le total d'une
                # frame : on affiche la progression de la frame courante
                done = self._scan_samples_done
                if done > total:
                    done = done % total or total
                self.ui.global_progress_widget.set_progress(done, total, source="Scan")
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")
    
    @Slot(dict)
    def on_sample_status_updated(self, info: dict):
        try:
            if not isinstance(info, dict):
                return

            if str(info.get("mode", "")) != "sample":
                return

            # En stitching, la barre globale suit la mosaïque entière : une tuile
            # (scan sample) ne doit ni la faire progresser ni la clôturer, sinon
            # finish_task remet _source=None et la barre Mosaic se fige.
            stitching = self.stitching_manager.is_running()

            if bool(info.get("done", False)):
                elapsed_s = float(info.get("elapsed_s", 0.0) or 0.0)
                px_s = float(info.get("pixels_per_s", 0.0) or 0.0)
                total_px = int(info.get("pixel_total", 0) or 0)

                if not stitching:
                    try:
                        self.ui.global_progress_widget.set_progress(total_px, total_px, source="Scan")
                        self.ui.global_progress_widget.finish_task("Done")
                    except Exception as e:
                        logger.debug(f"[MainWindow] ignored exception: {e}")

                self.statusBar().showMessage(
                    f"Sample scan done - {total_px} px in {elapsed_s:.2f} s ({px_s:.1f} px/s)",
                    5000
                )
                return

            line_index = int(info.get("line_index", 0) or 0)
            line_count = int(info.get("line_count", 0) or 0)
            pixel_done = int(info.get("pixel_done", 0) or 0)
            pixel_total = int(info.get("pixel_total", 0) or 0)
            x_um = float(info.get("x_um", 0.0) or 0.0)
            y_um = float(info.get("y_um", 0.0) or 0.0)

            if pixel_total > 0:
                if not stitching:
                    try:
                        self.ui.global_progress_widget.set_progress(pixel_done, pixel_total, source="Scan")
                    except Exception as e:
                        logger.debug(f"[MainWindow] ignored exception: {e}")

                msg = (
                    f"Sample scan - line {line_index + 1}/{line_count} | "
                    f"{pixel_done}/{pixel_total} px | "
                    f"X={x_um:.2f} µm, Y={y_um:.2f} µm"
                )
            else:
                msg = (
                    f"Sample scan - line {line_index + 1}/{line_count} | "
                    f"X={x_um:.2f} µm, Y={y_um:.2f} µm"
                )

            self.statusBar().showMessage(msg)

        except Exception as e:
            logger.warning(f"[MainWindow] on_sample_status_updated error: {e}")
    
    @Slot()
    def _flush_visualizers(self):
        try:
            self.scan_manager.flush_pending_buffers()
        except Exception as e:
            logger.warning(f"[MainWindow] flush_visualizers error: {e}")
    
    @Slot(str, str, str, str)
    def on_save_clicked(self, folder: str, filename: str, file_format: str, comment: str):
        # images affichées = self.last_images (déjà transposées => exactement ce que tu vois)
        channels = list(self.ui.im_widgets.keys()) or ["default"]

        images = {}
        for ch in channels:
            img = self.last_images.get(ch)
            if img is not None:
                images[ch] = np.asarray(img)

        if not images:
            logger.warning("[Save] No image to save (empty last_images).")
            return

        scan_params = self.ui.scan_widget.get_scan_parameters()
        scan_params = self._attach_detector_specs(scan_params)
        self._push_save_context()

        try:
            self.save_manager.save_current_view(
                folder=folder,
                filename=filename,
                fmt=file_format,
                comment=comment,
                images_by_channel=images,
                scan_params=scan_params
            )
        except Exception:
            pass        # logged, with its traceback, by the SaveManager
    
    # ---- Snapshot : l'image telle qu'affichée, prête à coller ----

    def _snapshot_um_per_pixel(self, im_widget) -> float | None:
        """Sampling interval of the displayed image, in µm per pixel.

        Taken from the scan parameters, the same source the saved metadata
        uses, so a burnt-in scale bar and an OME PhysicalSize can never
        disagree. The display transform is the fallback for the cases where the
        parameters say nothing.
        """
        try:
            x, _, _ = physical_pixel_size_um(self.ui.scan_widget.get_scan_parameters())
            if x:
                return float(x)
        except Exception as e:
            logger.debug(f"[Snapshot] pixel size unavailable from the scan: {e}")

        try:
            scale = abs(float(im_widget.getImageItem().transform().m11()))
            return scale or None
        except Exception:
            return None

    def _render_snapshot(self, im_widget):
        """(QImage, µm per pixel, bar length) for one image widget, or None.

        The pixmap pyqtgraph already holds is what is on screen -- colour map
        and contrast applied -- at one output pixel per acquired pixel, so the
        figure does not depend on how large the window happened to be.
        """
        try:
            source = im_widget.getImageItem().getPixmap().toImage()
        except Exception as e:
            logger.error(f"[Snapshot] could not read the displayed image: {e}")
            return None

        if source.isNull() or source.width() == 0:
            return None

        um_per_pixel = self._snapshot_um_per_pixel(im_widget)
        image, bar_um = render_snapshot(source, um_per_pixel)
        return image, um_per_pixel, bar_um

    def _snapshot_targets(self):
        """Which images a snapshot acts on: the hovered one, else every channel."""
        return self.ui._levels_targets()

    @Slot()
    def copy_snapshot_to_clipboard(self):
        """Put the displayed image, scale bar included, on the clipboard."""
        targets = self._snapshot_targets()
        if not targets:
            return

        channel, im_widget = targets[0]
        result = self._render_snapshot(im_widget)
        if result is None:
            self.statusBar().showMessage("Nothing to snapshot.", 3000)
            return

        image, _, bar_um = result
        QGuiApplication.clipboard().setImage(image)

        scale = f", scale bar {bar_um:g} µm" if bar_um else " (no scale bar: unknown pixel size)"
        self.statusBar().showMessage(f"{channel} copied to the clipboard{scale}", 4000)
        logger.info(f"[Snapshot] {channel} copied to the clipboard{scale}")

    @Slot()
    def save_snapshot_png(self):
        """Write one PNG per displayed image into the save folder."""
        targets = self._snapshot_targets()
        if not targets:
            return

        if not self.ui.save_widget.require_user():
            return

        folder = self.ui.save_widget.folder_line_edit.text().strip()
        if not folder:
            self.statusBar().showMessage("Set a save folder first.", 4000)
            return

        filename = self.ui.save_widget.filename_line_edit.text().strip()
        comment = self.ui.save_widget.comment_text_edit.toPlainText().strip()

        try:
            scan_params = self._attach_detector_specs(
                self.ui.scan_widget.get_scan_parameters()
            )
        except Exception:
            scan_params = {}

        self._push_save_context()

        written = []
        for channel, im_widget in targets:
            result = self._render_snapshot(im_widget)
            if result is None:
                continue
            image, _, bar_um = result
            try:
                path = self.save_manager.save_snapshot_png(
                    folder=folder,
                    filename=filename,
                    image=image,
                    comment=comment,
                    scan_params=scan_params,
                    channel=channel,
                    scalebar_um=bar_um,
                )
            except Exception:
                continue    # logged, with its traceback, by the SaveManager
            written.append(path)

        if written:
            self.statusBar().showMessage(
                f"Snapshot saved: {os.path.basename(written[0])}"
                + (f" (+{len(written) - 1} more)" if len(written) > 1 else ""),
                4000,
            )
        else:
            self.statusBar().showMessage("Snapshot failed.", 4000)

    def _get_display_axes_from_scan_params(self, scan_parameters: dict):
        """
        Return the two axes actually displayed in the image.

        Which is not the order they are listed in: X-Galvo sweeps the sample's
        y direction, so on a field whose two axes differ the image comes out
        transposed with respect to the scan rows. Answered in one place, so the
        µm axes drawn under the image, the placeholder frame and a zoom ROI
        read back all agree with the file that gets written.
        """
        return image_rows_by_axis(scan_parameters)
    
    def _extract_view_geometry(self, scan_parameters: dict):
        row_x, row_y = self._get_display_axes_from_scan_params(scan_parameters)

        if row_x is not None and row_y is not None:
            pix_x = int(row_x.get("pixels", 1) or 1)
            pix_y = int(row_y.get("pixels", 1) or 1)

            width_um = float(row_x.get("size_um", 1.0) or 1.0)
            height_um = float(row_y.get("size_um", 1.0) or 1.0)
        else:
            pix_x = 1
            pix_y = 1
            width_um = 1.0
            height_um = 1.0

        return pix_x, pix_y, width_um, height_um

    def _apply_physical_scale(self, im_widget, image, scan_parameters: dict):
        """Put the image on its µm axes.

        The width belongs to whichever axis draws the columns, which is why it
        is read through the helper rather than from the first scan row: pairing
        one axis's extent with the other's pixel count scaled a non-square field
        wrong in both directions, and nothing on screen said so.
        """
        row_x, row_y = self._get_display_axes_from_scan_params(scan_parameters)

        if row_x is not None:
            width_um = float(row_x.get("size_um", 1.0) or 1.0)
        else:
            width_um = 1.0

        if row_y is not None:
            height_um = float(row_y.get("size_um", 1.0) or 1.0)
        else:
            height_um = 1.0

        img_h, img_w = image.shape[:2]

        scale_x = width_um / float(img_w) if img_w > 0 else 1.0
        scale_y = height_um / float(img_h) if img_h > 0 else 1.0

        img_item = im_widget.getImageItem()
        img_item.setTransform(pg.QtGui.QTransform.fromScale(scale_x, scale_y))
        img_item.setPos(0, 0)

    @Slot(object)
    def on_view_update_requested(self, params):
        params = self._attach_detector_specs(params)
        channels = list(params.get("active_channels", [])) or ["default"]
        params = self._attach_initial_relative_positions(params)

        self._update_estimated_stack_size()
        self.acquisition_manager.set_scan_parameters(params)
        self.start_scan_outputs(params, mode="preview_single")

        pix_x, pix_y, width_um, height_um = self._extract_view_geometry(params)
        empty = np.zeros((pix_y, pix_x), dtype=np.float32)

        self.ui.currentImage = empty
        self.ui.update_scan_layout(channels)

        self.im_widgets = self.ui.im_widgets

        for ch in channels:
            im_widget = self.ui.im_widgets.get(ch) or self.ui.im_widgets.get("default")
            if im_widget is None:
                continue

            im_widget.setImage(empty, autoLevels=False, autoRange=False, autoHistogramRange=False)
            self._apply_physical_scale(im_widget, empty, params)

            autoscale = bool(getattr(self.ui, "channel_autoscale", {}).get(ch, True))
            if autoscale:
                im_widget.autoLevels()

            lock_checked = bool(getattr(self.ui, "channel_lock", {}).get(ch, True))
            im_widget.getView().setAspectLocked(lock_checked)

            self.last_images[ch] = empty

        self._mouse_move_proxies.clear()
        self.connect_image_mouse_tracking()
    
    def _update_controls_enabled(self, running: bool):
        # running=True => on bloque les autres actions
        self.ui.pushButton_previewSingle.setEnabled(not running)
        self.ui.pushButton_previewcontinuous.setEnabled(not running)
        self.ui.pushButton_acquisitionStart.setEnabled(not running)

        # mais on garde Stop toujours actif
        self.ui.pushButton_stop.setEnabled(True)
        # shutter: tu veux pouvoir le fermer pendant l’acq => on le laisse activé
        self.ui.pushButton_shutter.setEnabled(True)
    
    def _update_estimated_stack_size(self):
        sp = self.ui.scan_widget.get_scan_parameters()
        channels = list(self.ui.detector_widget.detectors) or ["default"]

        rows = [row for row in sp.get("rows", []) if row.get("axis") != "None"]

        if len(rows) >= 2:
            dim_x = int(rows[0].get("pixels", 1) or 1)
            dim_y = int(rows[1].get("pixels", 1) or 1)
        else:
            dim_x = 1
            dim_y = 1

        # axes 3/4
        n3 = int(sp["pixel_values"][2]) if len(sp.get("active_axes", [])) >= 3 else 1
        n4 = int(sp["pixel_values"][3]) if len(sp.get("active_axes", [])) >= 4 else 1

        reps = int(sp.get("repetitions", 1))
        C = max(1, len(channels))

        # Hypothèse d’écriture (on sauve float32) : 4 bytes/pixel
        bytes_per_pixel = 4

        # stack = reps * n3 * n4 * C * (shownY * shownX)
        # shown shape = (dim_x, dim_y)
        total_bytes = reps * n3 * n4 * C * dim_x * dim_y * bytes_per_pixel

        def fmt_bytes(n: int) -> str:
            if n < 1024:
                return f"{n} B"
            if n < 1024**2:
                return f"{n/1024:.1f} KB"
            if n < 1024**3:
                return f"{n/1024**2:.1f} MB"
            return f"{n/1024**3:.2f} GB"

        txt = f"{fmt_bytes(total_bytes)}"  #(C={C}, reps={reps}, a3={n3}, a4={n4}, XY={dim_x}×{dim_y})"
        self.ui.save_widget.set_estimated_size_text(txt)
    
    @Slot(int, tuple, object)
    def on_rec_frame(self, rep: int, idx_tuple: tuple, images_by_channel: dict):
        if not self._rec_saving_active:
            return
        try:
            self.save_manager.append_rec_frame(rep, idx_tuple, images_by_channel)
        except Exception as e:
            logger.error(f"[REC] append frame error: {e}")
    
    @Slot(object)
    def on_acquisition_done(self, data):
        logger.debug(f"ACQ DONE. Stored reps: {len(data)}")
        
    @Slot(bool)
    def on_shutter_requested(self, open_: bool):
        """
        Request coming from the acquisition (automatic logic).
        If the user has forced a state, it is not overridden.
        """
        if self.user_shutter_override is not None:
            # L'utilisateur a la main pendant l'acquisition
            open_ = self.user_shutter_override

        self.set_shutter_state(open_)

    def set_shutter_state(self, open_: bool):
        btn = self.ui.pushButton_shutter
        btn.blockSignals(True)
        btn.setChecked(open_)
        btn.blockSignals(False)

        if open_:
            btn.setIcon(QIcon(icon_path("laser_icon_open.svg")))
        else:
            btn.setIcon(QIcon(None))

    def apply_zoom_roi(self):
        """Turn the rectangle drawn on the image into the next scan region.

        The image spans [0, size_um] in view coordinates while the scan is
        centred on its offset, so a view abscissa maps back as
        offset - size/2 + x. The ROI centre therefore gives the new offset, its
        width and height give the new sizes, and the pixel counts stay put: the
        next image covers the drawn region with the same sampling.
        """
        region = self.ui.get_zoom_roi_region()
        if region is None:
            logger.warning("[ROI] no zoom rectangle drawn (Ctrl+R to draw one).")
            return

        scan_parameters = self.ui.scan_widget.get_scan_parameters()
        row_x, row_y = self._get_display_axes_from_scan_params(scan_parameters)
        if row_x is None or row_y is None:
            logger.warning("[ROI] two active axes are needed to apply a zoom.")
            return

        x0, y0, roi_w, roi_h = region
        new_region = {}

        for row, lo_view, new_size in ((row_x, x0, roi_w), (row_y, y0, roi_h)):
            old_size = float(row.get("size_um", 0.0) or 0.0)
            old_rel = float(row.get("relative_offset_um", 0.0) or 0.0)
            centre_view = lo_view + new_size / 2.0
            new_region[row["axis"]] = (
                new_size,
                old_rel - old_size / 2.0 + centre_view,
            )

        if self.ui.scan_widget.apply_region_of_interest(new_region):
            self.ui.clear_zoom_roi()
            for axis, (size_um, rel_off) in new_region.items():
                logger.info(
                    f"[ROI] {axis}: size {size_um:.2f} µm, relative offset {rel_off:.2f} µm"
                )
            # Même effet que de cliquer sur "Update" : le champ de vue est
            # immédiatement recalculé, pour bien voir que la ROI a été prise
            # en compte plutôt que de le découvrir à la prochaine image.
            self.ui.scan_widget.apply_button.click()
        else:
            logger.warning("[ROI] the drawn region could not be applied.")

    def _connect_actions(self):
        """
        Connect the action-bar buttons to the window's own slots.

        These connections used to live in main_window_design.py, which forced the
        layout module to know MainWindow's method names. They belong here.
        """
        ui = self.ui
        ui.pushButton_previewSingle.clicked.connect(self.previewsingleButtonClicked)
        ui.pushButton_previewcontinuous.clicked.connect(self.previewcontinuousButtonClicked)
        ui.pushButton_acquisitionStart.clicked.connect(self.RecButtonClicked)
        ui.pushButton_stop.clicked.connect(self.stopButtonClicked)
        ui.pushButton_shutter.toggled.connect(self.shutterButtonClicked)
        ui.shortcut_zoom_roi_apply.activated.connect(self.apply_zoom_roi)
        ui.shortcut_snapshot_png.activated.connect(self.save_snapshot_png)
        ui.shortcut_snapshot_clipboard.activated.connect(self.copy_snapshot_to_clipboard)

    @Slot(bool)
    def shutterButtonClicked(self, checked: bool):
        """
        Commande utilisateur.
        Si acquisition en cours -> override.
        Sinon -> commande normale.
        """
        if self.acquisition_manager.is_running:
            self.user_shutter_override = checked
        else:
            self.user_shutter_override = None

        # Appliquer immédiatement (UI + hardware plus tard)
        self.set_shutter_state(checked)
        self.hardware.set_shutter(checked)

    @Slot()
    def on_acquisition_started(self):
        """Handle the start of an acquisition/preview run."""
        # Capturé maintenant : par le temps qu'acquisition_stopped s'émette,
        # acquisition_manager.mode est déjà remis à None.
        self._last_acquisition_mode = self.acquisition_manager.mode
        # Une tuile de mosaïque tourne aussi en mode "acquisition" (cf.
        # _start_stitch_preview_single) : sans cette exclusion, une notice
        # "Started"/"Finished" apparaissait à CHAQUE tuile. "Mosaic started."/
        # "Mosaic finished." (_on_stitch_run_started/_finished) couvrent déjà
        # le run complet.
        if self._last_acquisition_mode == "acquisition" and not self.stitching_manager.is_running():
            filename = self.ui.save_widget.filename_line_edit.text().strip() or "(auto name)"
            logger.notice(f"[Acquisition] Started: {filename}")

        # La surface est la première position Z rencontrée : on l'oublie entre
        # deux runs, sinon la rampe repartirait de la profondeur précédente.
        self._depth_surface_rel_um = None

        try:
            self.ui.visu_step_widget.set_running(True)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        # Barre de progression globale (bas du GUI)
        self._scan_samples_done = 0
        self._scan_samples_total = 0
        try:
            plan = self.scan_manager.get_last_execution_plan()
            if plan is not None:
                self._scan_samples_total = int(plan.total_samples)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        # En stitching, la barre globale suit la mosaïque entière : on ne la
        # laisse pas être redémarrée par chaque acquisition tuile.
        if not self.stitching_manager.is_running():
            try:
                self.ui.global_progress_widget.start_task("Scan", total=self._scan_samples_total)
            except Exception as e:
                logger.debug(f"[MainWindow] ignored exception: {e}")

        self.user_shutter_override = None
        self._update_controls_enabled(True)

    @Slot()
    def on_acquisition_stopped(self):
        """Handle the end of the acquisition."""
        # Voir on_acquisition_started : une tuile de mosaïque tourne aussi en
        # mode "acquisition", et le run de stitching reste "running" jusqu'au
        # retour à la base tout à la fin -- donc encore vrai pour la dernière
        # tuile, pas seulement les tuiles intermédiaires.
        if self._last_acquisition_mode == "acquisition" and not self.stitching_manager.is_running():
            if self._user_stop_requested:
                logger.notice("[Acquisition] Stopped manually.")
            else:
                logger.notice("[Acquisition] Finished.")
        self._last_acquisition_mode = None
        self._user_stop_requested = False

        # Ramener le laser à sa puissance de surface : le laisser à la valeur
        # du plan le plus profond exposerait l'échantillon suivant en surface.
        if self._depth_surface_rel_um is not None:
            widget = self.ui.depth_comp_widget
            if widget.get_compensation().enabled:
                base = widget.base_power_percent()
                laser = widget.laser_name()
                self.ui.laser_widget.set_laser_power_value(laser, base)
                widget.powerRampRequested.emit(laser, float(base))
                logger.info(f"[DepthComp] {laser} back to {base:.3g} % after the stack.")
        self._depth_surface_rel_um = None

        # En stitching, la fin d'une acquisition tuile ne clôt PAS la barre
        # globale (elle représente la mosaïque complète, gérée par le run).
        if not self.stitching_manager.is_running():
            try:
                self.ui.global_progress_widget.finish_task("Stopped")
            except Exception as e:
                logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            self.scan_manager.flush_pending_buffers()
        except Exception as e:
            logger.warning(f"[MainWindow] final flush error: {e}")

        try:
            self._visualizer_flush_timer.stop()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            self.ui.visu_step_widget.set_running(False)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            self.scan_manager.stop_stream()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        self.user_shutter_override = None

        self.ui.pushButton_previewSingle.blockSignals(True)
        self.ui.pushButton_previewSingle.setChecked(False)
        self.ui.pushButton_previewSingle.blockSignals(False)

        self.ui.pushButton_previewcontinuous.blockSignals(True)
        self.ui.pushButton_previewcontinuous.setChecked(False)
        self.ui.pushButton_previewcontinuous.blockSignals(False)

        self.ui.pushButton_acquisitionStart.blockSignals(True)
        self.ui.pushButton_acquisitionStart.setChecked(False)
        self.ui.pushButton_acquisitionStart.blockSignals(False)

        self._update_controls_enabled(False)

        if getattr(self, "_rec_saving_active", False):
            try:
                self.save_manager.finish_rec_session()
            except Exception:
                pass    # logged, with its traceback, by the SaveManager
            self._rec_saving_active = False

        # Don't return to pre-scan XY position when stitching is managing the stage.
        if not self.stitching_manager.is_running():
            self._return_xy_to_pre_scan_position()

    def _return_xy_to_pre_scan_position(self):
        x0 = self._stepper_return_targets_rel.get("x")
        y0 = self._stepper_return_targets_rel.get("y")
        if x0 is None and y0 is None:
            return
        try:
            speed = max(0.01, float(self.positioner_manager.get_max_speed("x")))
            x_target = float(x0) if x0 is not None else self.positioner_manager.get_rel_pos("x")
            y_target = float(y0) if y0 is not None else self.positioner_manager.get_rel_pos("y")
            self.positioner_manager.move_xy_to_rel(x_target, y_target, speed, speed)
        except Exception as e:
            logger.warning(f"[MainWindow] XY return after scan failed: {e}")

    @Slot(str, np.ndarray)
    def update_image_views_with_data(self, channel, image_data):
        shown = np.asarray(image_data, dtype=np.float32)
        self.last_images[channel] = shown

        im_widget = self.ui.im_widgets.get(channel)

        if im_widget is None:
            im_widget = self.ui.im_widgets.get("default")
            if im_widget is None:
                return

        autoscale = bool(getattr(self.ui, "channel_autoscale", {}).get(channel, True))

        # On désactive l'autoscale implicite de pyqtgraph ici
        # pour garder une logique unique et cohérente via les helpers UI.
        im_widget.setImage(
            shown,
            autoLevels=False,
            autoRange=False,
            autoHistogramRange=False
        )

        scan_parameters = self.ui.scan_widget.get_scan_parameters()
        self._apply_physical_scale(im_widget, shown, scan_parameters)
        self._update_saturation_indicator(channel, shown, scan_parameters)

        if autoscale:
            self.ui.autoscale_channel_levels(channel)
        else:
            self.ui.sync_channel_lut_axis_from_current_levels(channel)

        # Histogram refresh (uniquement si ROI active et visible)
        try:
            hw = self.ui.histogram_widget
            current_hist_channel = hw.channel_combo.currentText()

            if (
                hw.toggle_btn.isChecked()
                and hw.rect_roi is not None
                and hw.rect_roi.isVisible()
                and str(current_hist_channel) == str(channel)
            ):
                hw.update_histogram()
        except Exception as e:
            logger.warning(f"[MainWindow] histogram refresh error: {e}")

        # Line profile refresh (si activé sur ce canal)
        try:
            lpw = self.ui.line_profile_widget
            current_lp_channel = lpw.channel_combo.currentText()

            if (
                lpw.toggle_btn.isChecked()
                and str(current_lp_channel) == str(channel)
            ):
                lpw.update_profile()
        except Exception as e:
            logger.warning(f"[MainWindow] line profile refresh error: {e}")

        lock_checked = bool(getattr(self.ui, "channel_lock", {}).get(channel, True))
        im_widget.getView().setAspectLocked(lock_checked)

    @Slot(str, np.ndarray)
    def _forward_image_to_frc(self, channel: str, image_data: np.ndarray):
        """
        Relay to the FRC widget.
        It receives exactly the image displayed in the ImageView widgets.
        """
        try:
            if getattr(self.ui, "frc_widget", None) is None:
                return

            shown = np.asarray(image_data, dtype=np.float32)
            self.ui.frc_widget.on_new_image(channel, shown)
        except Exception as e:
            logger.warning(f"[MainWindow] FRC forward error: {e}")
    
    def _update_frc_channels(self):
        """
        Update the Channel combobox of the FRC widget from the detectors that are
        currently active.
        """
        try:
            channels = list(self.ui.detector_widget.detectors) or []
            self.ui.frc_widget.set_active_channels(channels)
        except Exception as e:
            logger.warning(f"[MainWindow] _update_frc_channels error: {e}")

    @Slot(str)
    def on_frc_request_single_frame(self, channel: str):
        """
        Run a single acquisition to give the FRC widget a fresh image.
        """
        scan_parameters = self.ui.scan_widget.get_scan_parameters()

        # mettre à jour la pixel size transmise au FRC
        try:
            step_sizes = scan_parameters.get("step_sizes", {})
            pix_x = 0.0
            pix_y = 0.0

            for axis_name, step_um in step_sizes.items():
                if str(axis_name).startswith("X-"):
                    pix_x = float(step_um or 0.0)
                elif str(axis_name).startswith("Y-"):
                    pix_y = float(step_um or 0.0)

            if pix_x > 0 and pix_y > 0:
                self.ui.frc_widget.set_pixel_size_um(0.5 * (pix_x + pix_y))
            elif pix_x > 0:
                self.ui.frc_widget.set_pixel_size_um(pix_x)
            elif pix_y > 0:
                self.ui.frc_widget.set_pixel_size_um(pix_y)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        # lancer ton single normal
        self.previewsingleButtonClicked()

    @Slot()
    def previewsingleButtonClicked(self, checked: bool = False):
        """Start an acquisition in single-preview mode."""
        self._capture_stepper_return_targets()
        scan_parameters = self.ui.scan_widget.get_scan_parameters()
        scan_parameters = self._attach_detector_specs(scan_parameters)
        scan_parameters = self._attach_initial_relative_positions(scan_parameters)
        if not self._scan_limits_ok(scan_parameters):
            return
        self.acquisition_manager.set_scan_parameters(scan_parameters)
        self.start_scan_outputs(scan_parameters, mode="preview_single")
        self._mouse_move_proxies.clear()
        self.connect_image_mouse_tracking()
        self.acquisition_manager.start_preview_single()

    @Slot(bool)
    def previewcontinuousButtonClicked(self, checked: bool):
        """ preview button clicked event """
        if checked:
            self._capture_stepper_return_targets()
            scan_parameters = self.ui.scan_widget.get_scan_parameters()
            scan_parameters = self._attach_detector_specs(scan_parameters)
            scan_parameters = self._attach_initial_relative_positions(scan_parameters)
            if not self._scan_limits_ok(scan_parameters):
                # Le bouton est bistable : le relâcher, sinon il reste enfoncé
                # sur une acquisition qui n'a jamais démarré.
                self.ui.pushButton_previewcontinuous.blockSignals(True)
                self.ui.pushButton_previewcontinuous.setChecked(False)
                self.ui.pushButton_previewcontinuous.blockSignals(False)
                return
            self.acquisition_manager.set_scan_parameters(scan_parameters)
            self.start_scan_outputs(scan_parameters, mode="preview_continuous")
            self._mouse_move_proxies.clear()
            self.connect_image_mouse_tracking()

            self.acquisition_manager.start_preview_continuous()
        else:
            self.acquisition_manager.stop_acquisition()

    @Slot(str, object)
    def on_image_mouse_moved(self, channel: str, pos):
        im_widget = self.ui.im_widgets.get(channel)
        if im_widget is None:
            return

        img = self.last_images.get(channel)
        if img is None:
            return

        img_item = im_widget.getImageItem()
        if img_item is None:
            return

        view = im_widget.getView()
        vb = view.vb

        if not vb.sceneBoundingRect().contains(pos):
            lbl = self.ui.im_status_labels.get(channel)
            if lbl is not None:
                unit = self._channel_unit_label(channel)
                if unit == "V·µs":
                    lbl.setText("x: -  y: -  V·µs: -")
                elif unit == "counts":
                    lbl.setText("x: -  y: -  counts: -")
                else:
                    lbl.setText("x: -  y: -  value: -")
            return

        # Coordonnées dans le repère affiché de l'image (donc en µm, comme le line profile)
        p_view = vb.mapSceneToView(pos)
        x_um = float(p_view.x())
        y_um = float(p_view.y())

        # Conversion vers indices pixel pour lire la valeur dans le tableau numpy
        tr = img_item.transform()
        scale_x = tr.m11() if tr.m11() != 0 else 1.0
        scale_y = tr.m22() if tr.m22() != 0 else 1.0

        x_px = int(np.floor(x_um / scale_x))
        y_px = int(np.floor(y_um / scale_y))

        unit = self._channel_unit_label(channel)

        if 0 <= x_px < img.shape[1] and 0 <= y_px < img.shape[0]:
            value = float(img[y_px, x_px])

            if unit == "V·µs":
                # Pixel = mean(V) x dwell (see Frame_Builder._reduce): not a
                # voltage, so it is labelled for what it is rather than shown
                # as a bare "value" that invites reading it as volts.
                text = f"x: {x_um:7.2f} µm  y: {y_um:7.2f} µm  {unit}: {value:.4f}"
            elif unit == "counts":
                text = f"x: {x_um:7.2f} µm  y: {y_um:7.2f} µm  counts: {value:.0f}"
            else:
                text = f"x: {x_um:7.2f} µm  y: {y_um:7.2f} µm  value: {value:.4f}"
        else:
            if unit == "V":
                text = "x: -  y: -  V: -"
            elif unit == "counts":
                text = "x: -  y: -  counts: -"
            else:
                text = "x: -  y: -  value: -"

        lbl = self.ui.im_status_labels.get(channel)
        if lbl is not None:
            lbl.setText(text)

    def connect_image_mouse_tracking(self):
        """Connect sigMouseMoved of every ImageView to the MainWindow slot."""
        # structure: channel -> (scene, proxy)
        if not isinstance(self._mouse_move_proxies, dict):
            self._mouse_move_proxies = {}

        for ch, im in self.ui.im_widgets.items():
            try:
                scene = im.getView().scene()
            except RuntimeError:
                # widget déjà détruit
                continue

            # si déjà connecté sur la même scene, rien à faire
            old = self._mouse_move_proxies.get(ch)
            if old is not None:
                old_scene, old_proxy = old
                if old_scene is scene:
                    continue
                # sinon, déconnecter l'ancien
                try:
                    old_scene.sigMouseMoved.disconnect(old_proxy)
                except Exception as e:
                    logger.debug(f"[MainWindow] ignored exception: {e}")

            proxy = lambda pos, c=ch: self.on_image_mouse_moved(c, pos)
            self._mouse_move_proxies[ch] = (scene, proxy)

            try:
                scene.sigMouseMoved.connect(proxy)
            except RuntimeError:
                # scene invalid / détruite pendant l'opération
                self._mouse_move_proxies.pop(ch, None)
                continue

    @Slot()
    def RecButtonClicked(self):
        # Pas d'acquisition sans utilisateur : rien ne doit partir dans "None".
        if not self.ui.save_widget.require_user():
            # Le bouton REC est checkable : le relâcher, rien n'a démarré.
            self.ui.pushButton_acquisitionStart.blockSignals(True)
            self.ui.pushButton_acquisitionStart.setChecked(False)
            self.ui.pushButton_acquisitionStart.blockSignals(False)
            return

        scan_parameters = self.ui.scan_widget.get_scan_parameters()
        scan_parameters = self._attach_detector_specs(scan_parameters)
        channels = list(scan_parameters.get("active_channels", [])) or ["default"]

        # check 2 axes minimum
        if len(scan_parameters.get("active_axes", [])) < 2:
            logger.error("ERROR: Need at least 2 active axes for acquisition.")
            return

        self._capture_stepper_return_targets()
        scan_parameters = self._attach_initial_relative_positions(scan_parameters)

        if not self._scan_limits_ok(scan_parameters):
            return

        # Récupère dossier + filename + comment du SaveWidget
        rec_fmt = self.ui.save_widget.get_rec_format()
        folder = self.ui.save_widget.folder_line_edit.text().strip()
        filename = self.ui.save_widget.filename_line_edit.text().strip()
        comment = self.ui.save_widget.comment_text_edit.toPlainText().strip()

        self._push_save_context()

        ok = self.save_manager.start_rec_session(
            fmt=rec_fmt,
            folder=folder,
            filename=filename,      # vide => REC_HHMMSS auto
            scan_parameters=scan_parameters,
            comment=comment,
            channels=channels
        )

        self._rec_saving_active = bool(ok)

        self._mouse_move_proxies.clear()
        self.connect_image_mouse_tracking()

        try:
            self.ui.positioner_widget.set_keyboard_shortcuts_locked(True)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")
        
        self.start_scan_outputs(scan_parameters, mode="acquisition")
        self.acquisition_manager.start_acquisition(scan_parameters)
    
    @Slot()
    def stopButtonClicked(self):
        """Stop the running acquisition."""
        # Distingue une fin normale d'un arrêt manuel pour la notice de log
        # (cf. on_acquisition_stopped) ; lu et remis à False là-bas.
        self._user_stop_requested = True

        # Séquence dark Brillouin : vérifié en tête de la prochaine frame
        # (_acquire_next_brillouin_dark_frame), pas d'arrêt immédiat ici --
        # ce qui a déjà été acquis reste sauvegardé.
        if self._brillouin_dark_running:
            self._brillouin_dark_stop_requested = True

        self.acquisition_manager.stop_acquisition()

        try:
            self.stitching_manager.stop_run()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

        try:
            self.positioner_manager.stop_all()
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

    def _connect_laser_controls(self):
        lw = self.ui.laser_widget
        lw.laser_power_changed.connect(self.laser_command_manager.enqueue_power)
        lw.laser_power_toggled.connect(self._on_laser_power_toggled)
        lw.laser_gdd_changed.connect(self.laser_command_manager.enqueue_gdd)
        lw.laser_rep_rate_changed.connect(self.laser_command_manager.enqueue_rep_rate)
        lw.alcor_connect_requested.connect(self.laser_command_manager.request_alcor_connect)

        self.laser_command_manager.command_finished.connect(self._on_laser_command_finished)
        self.laser_command_manager.command_failed.connect(self._on_laser_command_failed)

        self.laser_command_manager.gdd_finished.connect(self._on_laser_gdd_finished)
        self.laser_command_manager.gdd_failed.connect(self._on_laser_gdd_failed)

        self.laser_command_manager.rep_rate_finished.connect(self._on_laser_rep_rate_finished)
        self.laser_command_manager.rep_rate_failed.connect(self._on_laser_rep_rate_failed)

        self.laser_command_manager.alcor_connect_finished.connect(self._on_alcor_connect_finished)

    @Slot(str, int)
    def _on_laser_command_finished(self, laser_name: str, value: int):
        try:
            self.statusBar().showMessage(f"{laser_name} set to {int(value)}%", 1500)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

    @Slot(str, int, str)
    def _on_laser_command_failed(self, laser_name: str, value: int, message: str):
        logger.error(f"[MainWindow] laser command failed for {laser_name}={value}%: {message}")
        try:
            self.statusBar().showMessage(f"Laser error ({laser_name}): {message}", 5000)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

    @Slot(str, float)
    def _on_laser_gdd_finished(self, laser_name: str, gdd_fs2: float):
        try:
            self.statusBar().showMessage(f"{laser_name} GDD set to {gdd_fs2:.0f} fs²", 1500)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")


    @Slot(str, float, str)
    def _on_laser_gdd_failed(self, laser_name: str, gdd_fs2: float, message: str):
        logger.error(f"[MainWindow] laser GDD command failed for {laser_name}={gdd_fs2} fs^2: {message}")
        try:
            self.statusBar().showMessage(f"Laser GDD error ({laser_name}): {message}", 5000)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")


    @Slot(str, float)
    def _on_laser_rep_rate_finished(self, laser_name: str, rep_rate_khz: float):
        try:
            self.statusBar().showMessage(
                f"{laser_name} rep rate set to {rep_rate_khz:.3f} kHz",
                1500,
            )
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")


    @Slot(bool, str)
    def _on_alcor_connect_finished(self, success: bool, message: str):
        self.ui.laser_widget.set_alcor_connected(success, message)

    @Slot(str, float, str)
    def _on_laser_rep_rate_failed(self, laser_name: str, rep_rate_khz: float, message: str):
        logger.error(f"[MainWindow] laser rep-rate command failed for {laser_name}={rep_rate_khz} kHz: {message}")
        try:
            self.statusBar().showMessage(f"Laser rep-rate error ({laser_name}): {message}", 5000)
        except Exception as e:
            logger.debug(f"[MainWindow] ignored exception: {e}")

    def _on_laser_power_toggled(self, laser_name: str, enabled: bool):
        laser_name = str(laser_name)

        try:
            # Si tu utilises le Laser_Manager.py asynchrone
            if hasattr(self, "laser_command_manager"):
                self.laser_command_manager.enqueue_enabled(laser_name, bool(enabled))
                return

            # Fallback si tu appelles directement le manager matériel
            self.laser_manager.set_enabled(laser_name, bool(enabled))

        except Exception as e:
            logger.error(f"[MainWindow] laser ON/OFF command failed for {laser_name}={enabled}: {e}")

            try:
                current = self.laser_manager.get_enabled(laser_name)
                self.ui.laser_widget.set_laser_enabled(laser_name, bool(current))
            except Exception:
                self.ui.laser_widget.set_laser_enabled(laser_name, False)