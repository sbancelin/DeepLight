# DeepLight/gui/widgets/Spectro_Widget.py

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QDoubleSpinBox, QComboBox, QSizePolicy, QCheckBox,
    QDialog, QDialogButtonBox, QFormLayout, QMessageBox, QFrame
)
from PySide6.QtCore import Qt, QRectF, Signal
from PySide6.QtGui import QTransform, QPalette, QColor

import numpy as np
import pyqtgraph as pg


_BUTTON_STYLE_TOGGLE = """
QPushButton {
    background-color: #333;
    color: white;
    border: 1px solid #555;
    border-radius: 3px;
    padding: 2px;
    font-weight: bold;
    min-height: 20px;
}
QPushButton:checked {
    background-color: #2E8B57;
}
QPushButton:hover {
    background-color: #444;
}
QPushButton:checked:hover {
    background-color: #3AB16F;
}
"""

_BUTTON_STYLE = """
QPushButton {
    background-color: #333;
    color: white;
    border: 1px solid #555;
    border-radius: 3px;
    padding: 2px;
    font-weight: bold;
    min-height: 20px;
}
QPushButton:hover {
    background-color: #444;
}
"""

_CHECKBOX_STYLE = """
QCheckBox {
    color: white;
}
QCheckBox::indicator {
    width: 12px;
    height: 12px;
    background-color: #333;
    border: 1px solid #555;
    border-radius: 3px;
}
QCheckBox::indicator:checked {
    background-color: #2E8B57;
    border: 1px solid #555;
    border-radius: 3px;
}
QCheckBox::indicator:checked:hover {
    border: 1px solid #777;
    background-color: #3AB16F;
}
QCheckBox::indicator:unchecked:hover {
    background-color: #444;
    border: 1px solid #777;
}
"""

_PANEL_FRAME_STYLE = """
QFrame {
    background-color: #252525;
    border: 1px solid #444;
    border-radius: 4px;
}
QLabel {
    color: white;
    border: none;
    background: transparent;
}
"""

_STATUS_VALUE_STYLE = "color: #b0b0b0; background: transparent; border: none;"


def _apply_spinbox_palette(spinbox):
    spin_palette = spinbox.palette()
    spin_palette.setColor(QPalette.Base, QColor("#333333"))
    spin_palette.setColor(QPalette.Text, QColor("white"))
    spin_palette.setColor(QPalette.Button, QColor("#333333"))
    spin_palette.setColor(QPalette.ButtonText, QColor("white"))
    spin_palette.setColor(QPalette.WindowText, QColor("white"))
    spin_palette.setColor(QPalette.Highlight, QColor("#2E8B57"))
    spin_palette.setColor(QPalette.HighlightedText, QColor("white"))
    spinbox.setPalette(spin_palette)
    spinbox.setAutoFillBackground(True)
    spinbox.setMinimumHeight(22)


def _apply_combo_style(combo):
    combo.setStyleSheet("""
        QComboBox {
            background-color: #333;
            color: white;
            border: 1px solid #555;
            border-radius: 3px;
            padding: 2px;
            min-height: 20px;
        }
    """)

def ask_levels_min_max(parent=None, title="Levels", lo0=0.0, hi0=255.0):
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)

    form = QFormLayout(dlg)

    sp_lo = QDoubleSpinBox(dlg)
    sp_lo.setDecimals(6)
    sp_lo.setRange(-1e12, 1e12)
    sp_lo.setValue(float(lo0))
    _apply_spinbox_palette(sp_lo)

    sp_hi = QDoubleSpinBox(dlg)
    sp_hi.setDecimals(6)
    sp_hi.setRange(-1e12, 1e12)
    sp_hi.setValue(float(hi0))
    _apply_spinbox_palette(sp_hi)

    form.addRow("Min:", sp_lo)
    form.addRow("Max:", sp_hi)

    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, parent=dlg)
    form.addRow(buttons)

    buttons.accepted.connect(dlg.accept)
    buttons.rejected.connect(dlg.reject)

    if dlg.exec() != QDialog.Accepted:
        return None

    lo = float(sp_lo.value())
    hi = float(sp_hi.value())
    if hi <= lo:
        return None
    return lo, hi


class SpectroWidget(QWidget):
    """
    Spectro widget with two sections visible at the same time:
    - Brillouin: toggle button + compact banner + camera image
    - Raman    : toggle button + compact banner + spectrum plot
    """
    sigBrillouinRoiChanged = Signal(dict)
    sigBrillouinReconnectRequested = Signal()
    sigBrillouinSaveRequested = Signal()
    sigRamanGratingRequested = Signal(int)      # turret position
    sigRamanCenterRequested = Signal(float)     # nm

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("SpectroWidget")

        # =========================
        # Etat Brillouin
        # =========================
        self.brillouin_enabled = True
        self.brillouin_image = np.zeros((512, 512), dtype=np.uint8)
        self.brillouin_autoscale_enabled = True
        self.brillouin_lock_enabled = True
        self.brillouin_grid_enabled = True
        self._brillouin_full_shape = (1200, 1200)   # caméra native H, W
        self._roi_updating_from_ui = False
        self._roi_updating_from_graphics = False

        self.brillouin_roi_enabled = False
        self.brillouin_roi_x = 0
        self.brillouin_roi_y = 0
        self.brillouin_roi_width = 1200
        self.brillouin_roi_height = 1200

        # =========================
        # Etat Raman
        # =========================
        self.raman_enabled = True
        self.raman_x = np.arange(1024, dtype=float)
        self.raman_y = np.zeros_like(self.raman_x, dtype=float)
        self.raman_axis_unit = "pixel"
        self.raman_autoscale_enabled = True
        self.raman_grid_enabled = True

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(6, 6, 6, 6)
        main_layout.setSpacing(8)

        # ==========================================================
        # SECTION BRILLOUIN
        # ==========================================================
        self.brillouin_section = QWidget()
        brillouin_section_layout = QVBoxLayout(self.brillouin_section)
        brillouin_section_layout.setContentsMargins(0, 0, 0, 0)
        brillouin_section_layout.setSpacing(6)

        # ---- Ligne 2 : bandeau compact
        brillouin_controls_frame = QFrame()
        brillouin_controls_frame.setStyleSheet(_PANEL_FRAME_STYLE)

        brillouin_controls_layout = QVBoxLayout(brillouin_controls_frame)
        brillouin_controls_layout.setContentsMargins(8, 6, 8, 6)
        brillouin_controls_layout.setSpacing(4)

        # ---- Rangée 1 : snap / live / stop / save / reconnect / status
        row_1 = QHBoxLayout()
        row_1.setContentsMargins(0, 0, 0, 0)
        row_1.setSpacing(6)
        brillouin_controls_layout.addLayout(row_1)

        # Kuro only supports Mono16 — combo kept as hidden attr for API compatibility
        self.combo_brillouin_pixel_format = QComboBox()
        self.combo_brillouin_pixel_format.addItems(["Mono16"])
        self.combo_brillouin_pixel_format.setVisible(False)

        self.button_brillouin_snap = QPushButton("Snap")
        self.button_brillouin_snap.setStyleSheet(_BUTTON_STYLE)
        self.button_brillouin_snap.setFixedWidth(58)
        row_1.addWidget(self.button_brillouin_snap)

        self.button_brillouin_live = QPushButton("Live")
        self.button_brillouin_live.setCheckable(True)
        self.button_brillouin_live.setStyleSheet(_BUTTON_STYLE_TOGGLE)
        self.button_brillouin_live.setFixedWidth(58)
        row_1.addWidget(self.button_brillouin_live)

        self.button_brillouin_stop = QPushButton("Stop")
        self.button_brillouin_stop.setStyleSheet(_BUTTON_STYLE)
        self.button_brillouin_stop.setFixedWidth(52)
        row_1.addWidget(self.button_brillouin_stop)

        self.button_brillouin_save = QPushButton("Save")
        self.button_brillouin_save.setStyleSheet(_BUTTON_STYLE)
        self.button_brillouin_save.setFixedWidth(52)
        row_1.addWidget(self.button_brillouin_save)

        self.button_brillouin_reconnect = QPushButton("Connect")
        self.button_brillouin_reconnect.setStyleSheet(_BUTTON_STYLE)
        row_1.addWidget(self.button_brillouin_reconnect)

        # Séquence d'images brutes, shutter fermé, enregistrée sur disque comme
        # référence du bruit. Rien n'est soustrait des images : le traitement se
        # fait après, hors DeepLight. Le shutter se ferme tout seul.
        self.button_brillouin_dark = QPushButton("Dark")
        self.button_brillouin_dark.setToolTip(
            "Save a sequence of raw frames with the shutter closed, as a noise\n"
            "reference (TIFF stack in the save folder). Nothing is subtracted\n"
            "from the Brillouin images."
        )
        self.button_brillouin_dark.setStyleSheet(_BUTTON_STYLE)
        self.button_brillouin_dark.setFixedWidth(52)
        row_1.addWidget(self.button_brillouin_dark)

        self.label_brillouin_dark = QLabel("no dark")
        self.label_brillouin_dark.setStyleSheet(_STATUS_VALUE_STYLE)
        self.label_brillouin_dark.setMinimumWidth(64)
        row_1.addWidget(self.label_brillouin_dark)

        self.label_brillouin_status = QLabel("Idle")
        self.label_brillouin_status.setStyleSheet(_STATUS_VALUE_STYLE)
        self.label_brillouin_status.setMinimumWidth(60)
        row_1.addWidget(self.label_brillouin_status)

        row_1.addStretch(1)

        # ---- Rangée 2 : exposure / auto / binning / ROI
        row_2 = QHBoxLayout()
        row_2.setContentsMargins(0, 0, 0, 0)
        row_2.setSpacing(6)
        brillouin_controls_layout.addLayout(row_2)

        row_2.addWidget(QLabel("Exposure"))
        self.spin_brillouin_exposure_ms = QDoubleSpinBox()
        self.spin_brillouin_exposure_ms.setDecimals(3)
        self.spin_brillouin_exposure_ms.setRange(0.001, 1_000_000.0)
        self.spin_brillouin_exposure_ms.setValue(100.0)
        self.spin_brillouin_exposure_ms.setSingleStep(1.0)
        self.spin_brillouin_exposure_ms.setFixedWidth(86)
        _apply_spinbox_palette(self.spin_brillouin_exposure_ms)
        row_2.addWidget(self.spin_brillouin_exposure_ms)

        exp_unit = QLabel("ms")
        exp_unit.setStyleSheet(_STATUS_VALUE_STYLE)
        row_2.addWidget(exp_unit)

        self.cb_brillouin_auto_exposure = QCheckBox("Auto")
        self.cb_brillouin_auto_exposure.setStyleSheet(_CHECKBOX_STYLE)
        row_2.addWidget(self.cb_brillouin_auto_exposure)

        row_2.addWidget(QLabel("Binning"))
        self.combo_brillouin_binning = QComboBox()
        self.combo_brillouin_binning.addItems(["1x1", "2x2", "4x4"])
        _apply_combo_style(self.combo_brillouin_binning)
        self.combo_brillouin_binning.setMinimumWidth(66)
        row_2.addWidget(self.combo_brillouin_binning)

        self.cb_brillouin_roi_enabled = QCheckBox("ROI")
        self.cb_brillouin_roi_enabled.setStyleSheet(_CHECKBOX_STYLE)
        row_2.addWidget(self.cb_brillouin_roi_enabled)

        for label_txt, attr, rng in (
            ("X", "spin_brillouin_roi_x",      (0, 1199)),
            ("Y", "spin_brillouin_roi_y",      (0, 1199)),
            ("W", "spin_brillouin_roi_width",  (1, 1200)),
            ("H", "spin_brillouin_roi_height", (1, 1200)),
        ):
            row_2.addWidget(QLabel(label_txt))
            sp = QDoubleSpinBox()
            sp.setDecimals(0)
            sp.setRange(*rng)
            sp.setValue(rng[1])
            sp.setSingleStep(1)
            sp.setFixedWidth(62)
            _apply_spinbox_palette(sp)
            row_2.addWidget(sp)
            setattr(self, attr, sp)

        self.button_brillouin_full_frame = QPushButton("Full Frame")
        self.button_brillouin_full_frame.setStyleSheet(_BUTTON_STYLE)
        self.button_brillouin_full_frame.setFixedWidth(82)
        row_2.addWidget(self.button_brillouin_full_frame)

        row_2.addStretch(1)

        # kept for API compatibility but hidden
        self.spin_brillouin_gain = QDoubleSpinBox()
        self.spin_brillouin_gain.setValue(0.0)
        self.spin_brillouin_gain.setVisible(False)
        self.cb_brillouin_auto_gain = QCheckBox()
        self.cb_brillouin_auto_gain.setVisible(False)
        self.combo_brillouin_trigger_mode = QComboBox()
        self.combo_brillouin_trigger_mode.addItems(["Internal", "External", "Software"])
        self.combo_brillouin_trigger_mode.setVisible(False)
        brillouin_section_layout.addWidget(brillouin_controls_frame)

        # ---- Vue image
        self.brillouin_plot_item = pg.PlotItem()
        self.brillouin_plot_item.setLabel("left", "y (px)")
        self.brillouin_plot_item.setLabel("bottom", "x (px)")

        self.brillouin_image_view = pg.ImageView(parent=self.brillouin_section, view=self.brillouin_plot_item)
        self.brillouin_image_view.setPredefinedGradient("inferno")
        self.brillouin_image_view.setImage(
            self.brillouin_image,
            autoLevels=False,
            levels=(0, 255),
            autoRange=False,
            autoHistogramRange=False
        )
        self.brillouin_image_view.getView().setAspectLocked(True)
        self.brillouin_image_view.getView().showGrid(True, True)
        self.brillouin_image_view.getView().autoRange()

        self.brillouin_roi_item = pg.RectROI(
            [0, 0],
            [1200, 1200],
            pen=pg.mkPen((80, 220, 120), width=2),
            movable=True,
            removable=False,
            resizable=True,
            rotatable=False,
        )
        self.brillouin_roi_item.setZValue(10)

        for handle_pos in (
            (0, 0), (1, 0), (0, 1), (1, 1),
            (0.5, 0), (0.5, 1), (0, 0.5), (1, 0.5),
        ):
            self.brillouin_roi_item.addScaleHandle(handle_pos, (1 - handle_pos[0], 1 - handle_pos[1]))

        self.brillouin_plot_item.addItem(self.brillouin_roi_item)
        self.brillouin_roi_item.setVisible(False)

        brillouin_section_layout.addWidget(self.brillouin_image_view, stretch=1)

        # ---- Footer Brillouin
        brillouin_footer = QWidget()
        brillouin_footer_layout = QHBoxLayout(brillouin_footer)
        brillouin_footer_layout.setContentsMargins(0, 0, 0, 0)
        brillouin_footer_layout.setSpacing(8)

        self.label_brillouin_pixel_status = QLabel("x: -, y: -, I: -")
        self.label_brillouin_pixel_status.setStyleSheet("color: #aaa; padding: 2px;")
        self.label_brillouin_pixel_status.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.label_brillouin_pixel_status.setMinimumWidth(260)
        self.label_brillouin_pixel_status.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        brillouin_footer_layout.addWidget(self.label_brillouin_pixel_status, stretch=1)

        self.cb_brillouin_autoscale = QCheckBox("Autoscale")
        self.cb_brillouin_autoscale.setChecked(True)
        self.cb_brillouin_autoscale.setStyleSheet(_CHECKBOX_STYLE)
        brillouin_footer_layout.addWidget(self.cb_brillouin_autoscale)

        self.cb_brillouin_lock = QCheckBox("Lock")
        self.cb_brillouin_lock.setChecked(True)
        self.cb_brillouin_lock.setStyleSheet(_CHECKBOX_STYLE)
        brillouin_footer_layout.addWidget(self.cb_brillouin_lock)

        self.cb_brillouin_grid = QCheckBox("Grid")
        self.cb_brillouin_grid.setChecked(True)
        self.cb_brillouin_grid.setStyleSheet(_CHECKBOX_STYLE)
        brillouin_footer_layout.addWidget(self.cb_brillouin_grid)

        self.button_brillouin_set_levels = QPushButton("Set Levels")
        self.button_brillouin_set_levels.setFixedHeight(22)
        brillouin_footer_layout.addWidget(self.button_brillouin_set_levels)

        self.button_brillouin_reset_levels = QPushButton("Reset Levels")
        self.button_brillouin_reset_levels.setFixedHeight(22)
        brillouin_footer_layout.addWidget(self.button_brillouin_reset_levels)

        brillouin_section_layout.addWidget(brillouin_footer)

        main_layout.addWidget(self.brillouin_section, stretch=1)

        # ==========================================================
        # SECTION RAMAN
        # ==========================================================
        self.raman_section = QWidget()
        raman_section_layout = QVBoxLayout(self.raman_section)
        raman_section_layout.setContentsMargins(0, 0, 0, 0)
        raman_section_layout.setSpacing(6)

        # ---- Ligne 2 : bandeau compact, deux rangées comme le Brillouin
        raman_controls_frame = QFrame()
        raman_controls_frame.setStyleSheet(_PANEL_FRAME_STYLE)
        raman_controls_outer = QVBoxLayout(raman_controls_frame)
        raman_controls_outer.setContentsMargins(8, 6, 8, 6)
        raman_controls_outer.setSpacing(4)

        # Rangée 1 : acquisition
        raman_controls_layout = QHBoxLayout()
        raman_controls_layout.setContentsMargins(0, 0, 0, 0)
        raman_controls_layout.setSpacing(6)
        raman_controls_outer.addLayout(raman_controls_layout)

        self.button_raman_snap = QPushButton("Snap")
        self.button_raman_snap.setStyleSheet(_BUTTON_STYLE)
        self.button_raman_snap.setFixedWidth(58)
        raman_controls_layout.addWidget(self.button_raman_snap)

        self.button_raman_live = QPushButton("Live")
        self.button_raman_live.setCheckable(True)
        self.button_raman_live.setStyleSheet(_BUTTON_STYLE_TOGGLE)
        self.button_raman_live.setFixedWidth(58)
        raman_controls_layout.addWidget(self.button_raman_live)

        self.button_raman_stop = QPushButton("Stop")
        self.button_raman_stop.setStyleSheet(_BUTTON_STYLE)
        self.button_raman_stop.setFixedWidth(52)
        raman_controls_layout.addWidget(self.button_raman_stop)

        raman_controls_layout.addWidget(QLabel("Exposure"))

        self.spin_raman_exposure_ms = QDoubleSpinBox()
        self.spin_raman_exposure_ms.setDecimals(3)
        self.spin_raman_exposure_ms.setRange(0.001, 1_000_000.0)
        self.spin_raman_exposure_ms.setValue(100.0)
        self.spin_raman_exposure_ms.setSingleStep(1.0)
        self.spin_raman_exposure_ms.setFixedWidth(86)
        _apply_spinbox_palette(self.spin_raman_exposure_ms)
        raman_controls_layout.addWidget(self.spin_raman_exposure_ms)

        exposure_unit_label = QLabel("(ms)")
        exposure_unit_label.setStyleSheet(_STATUS_VALUE_STYLE)
        raman_controls_layout.addWidget(exposure_unit_label)

        averages_label = QLabel("Avg")
        averages_label.setToolTip("Exposures averaged into each spectrum")
        raman_controls_layout.addWidget(averages_label)

        self.spin_raman_averages = QDoubleSpinBox()
        self.spin_raman_averages.setDecimals(0)
        self.spin_raman_averages.setRange(1, 100000)
        self.spin_raman_averages.setValue(1)
        self.spin_raman_averages.setSingleStep(1)
        self.spin_raman_averages.setFixedWidth(64)
        _apply_spinbox_palette(self.spin_raman_averages)
        raman_controls_layout.addWidget(self.spin_raman_averages)

        self.label_raman_status = QLabel("Idle")
        self.label_raman_status.setStyleSheet(_STATUS_VALUE_STYLE)
        self.label_raman_status.setMinimumWidth(42)
        raman_controls_layout.addWidget(self.label_raman_status)

        raman_controls_layout.addStretch(1)

        # Refroidissement du capteur : vert = "locked" (stable à la consigne),
        # orange = encore en train de refroidir. C'est ce qui dit quand on peut
        # acquérir : tant qu'il refroidit, le niveau de noir dérive.
        self.label_raman_temperature = QLabel()
        self.label_raman_temperature.setToolTip(
            "Detector sensor temperature / set point.\n"
            "Green (locked): stable at the set point, ready to acquire.\n"
            "Orange: still cooling -- the dark level drifts until it locks."
        )
        raman_controls_layout.addWidget(self.label_raman_temperature)
        self.set_raman_temperature(None)

        # Rangée 2 : spectrographe. Le centre n'est envoyé que sur "Go" (ou
        # Entrée) : un tour de molette ne doit pas faire tourner le réseau à
        # chaque cran.
        raman_spectro_layout = QHBoxLayout()
        raman_spectro_layout.setContentsMargins(0, 0, 0, 0)
        raman_spectro_layout.setSpacing(6)
        raman_controls_outer.addLayout(raman_spectro_layout)

        raman_spectro_layout.addWidget(QLabel("Grating"))

        self.combo_raman_grating = QComboBox()
        self.combo_raman_grating.setToolTip("Turret position: turning it takes a few seconds")
        self.combo_raman_grating.setMinimumWidth(110)
        _apply_combo_style(self.combo_raman_grating)
        raman_spectro_layout.addWidget(self.combo_raman_grating)

        raman_spectro_layout.addWidget(QLabel("Center"))

        self.spin_raman_center_nm = QDoubleSpinBox()
        self.spin_raman_center_nm.setDecimals(3)
        self.spin_raman_center_nm.setRange(0.0, 100000.0)
        self.spin_raman_center_nm.setValue(870.0)
        self.spin_raman_center_nm.setSingleStep(1.0)
        self.spin_raman_center_nm.setFixedWidth(86)
        self.spin_raman_center_nm.setKeyboardTracking(False)
        _apply_spinbox_palette(self.spin_raman_center_nm)
        raman_spectro_layout.addWidget(self.spin_raman_center_nm)

        center_unit_label = QLabel("(nm)")
        center_unit_label.setStyleSheet(_STATUS_VALUE_STYLE)
        raman_spectro_layout.addWidget(center_unit_label)

        self.button_raman_center_go = QPushButton("Go")
        self.button_raman_center_go.setStyleSheet(_BUTTON_STYLE)
        self.button_raman_center_go.setFixedWidth(40)
        self.button_raman_center_go.setToolTip("Rotate the grating to centre this wavelength")
        raman_spectro_layout.addWidget(self.button_raman_center_go)

        # Ce que l'axe des spectres représente : pixels bruts, ou nm quand une
        # calibration correspond au réglage courant.
        self.label_raman_axis = QLabel("axis: detector pixels")
        self.label_raman_axis.setStyleSheet(_STATUS_VALUE_STYLE)
        raman_spectro_layout.addWidget(self.label_raman_axis)

        raman_spectro_layout.addStretch(1)
        raman_section_layout.addWidget(raman_controls_frame)

        # ---- Graphe Raman
        self.raman_plot_widget = pg.PlotWidget()
        self.raman_plot_item = self.raman_plot_widget.getPlotItem()
        self.raman_plot_item.setLabel("left", "Intensity (counts)")
        self.raman_plot_item.setLabel("bottom", "Detector pixel")
        self.raman_plot_item.showGrid(True, True)
        self.raman_plot_item.enableAutoRange()

        # Même orange que les autres helpers (profil de ligne, histogramme, FRC).
        self.raman_curve = self.raman_plot_item.plot(
            self.raman_x, self.raman_y, pen=pg.mkPen(color="#FF7700", width=2)
        )

        self.raman_plot_item.setXRange(float(self.raman_x[0]), float(self.raman_x[-1]), padding=0)
        self.raman_plot_item.setYRange(0.0, 1.0, padding=0)

        self.raman_placeholder_text = pg.TextItem(
            text="No spectrum yet",
            color=(140, 140, 140),
            anchor=(0.5, 0.5)
        )
        self.raman_plot_item.addItem(self.raman_placeholder_text)

        raman_section_layout.addWidget(self.raman_plot_widget, stretch=1)

        # ---- Footer Raman
        raman_footer = QWidget()
        raman_footer_layout = QHBoxLayout(raman_footer)
        raman_footer_layout.setContentsMargins(0, 0, 0, 0)
        raman_footer_layout.setSpacing(8)

        self.label_raman_point_status = QLabel("-")
        self.label_raman_point_status.setStyleSheet("color: #aaa; padding: 2px;")
        self.label_raman_point_status.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.label_raman_point_status.setMinimumWidth(260)
        self.label_raman_point_status.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        raman_footer_layout.addWidget(self.label_raman_point_status, stretch=1)

        self.cb_raman_autoscale = QCheckBox("Autoscale")
        self.cb_raman_autoscale.setChecked(True)
        self.cb_raman_autoscale.setStyleSheet(_CHECKBOX_STYLE)
        raman_footer_layout.addWidget(self.cb_raman_autoscale)

        self.cb_raman_grid = QCheckBox("Grid")
        self.cb_raman_grid.setChecked(True)
        self.cb_raman_grid.setStyleSheet(_CHECKBOX_STYLE)
        raman_footer_layout.addWidget(self.cb_raman_grid)

        self.button_raman_set_levels = QPushButton("Set Levels")
        self.button_raman_set_levels.setFixedHeight(22)
        raman_footer_layout.addWidget(self.button_raman_set_levels)

        self.button_raman_reset_levels = QPushButton("Reset Levels")
        self.button_raman_reset_levels.setFixedHeight(22)
        raman_footer_layout.addWidget(self.button_raman_reset_levels)

        raman_section_layout.addWidget(raman_footer)

        main_layout.addWidget(self.raman_section, stretch=1)

        # ==========================================================
        # Connexions
        # ==========================================================
        self.button_brillouin_reconnect.clicked.connect(self.sigBrillouinReconnectRequested.emit)
        self.button_brillouin_save.clicked.connect(self.sigBrillouinSaveRequested.emit)
        self.button_brillouin_full_frame.clicked.connect(self._on_brillouin_full_frame_clicked)
        self.cb_brillouin_auto_exposure.toggled.connect(self._on_brillouin_auto_exposure_toggled)
        self.cb_brillouin_autoscale.toggled.connect(self._on_brillouin_autoscale_toggled)
        self.cb_brillouin_lock.toggled.connect(self._on_brillouin_lock_toggled)
        self.cb_brillouin_grid.toggled.connect(self._on_brillouin_grid_toggled)
        self.button_brillouin_set_levels.clicked.connect(self._on_brillouin_set_levels_clicked)
        self.button_brillouin_reset_levels.clicked.connect(self._on_brillouin_reset_levels_clicked)
        self.cb_brillouin_roi_enabled.toggled.connect(self._on_brillouin_roi_enabled_toggled)
        self.spin_brillouin_roi_x.valueChanged.connect(self._on_brillouin_roi_spin_changed)
        self.spin_brillouin_roi_y.valueChanged.connect(self._on_brillouin_roi_spin_changed)
        self.spin_brillouin_roi_width.valueChanged.connect(self._on_brillouin_roi_spin_changed)
        self.spin_brillouin_roi_height.valueChanged.connect(self._on_brillouin_roi_spin_changed)
        self.brillouin_roi_item.sigRegionChangeFinished.connect(self._on_brillouin_roi_graphics_changed)

        self.cb_raman_autoscale.toggled.connect(self._on_raman_autoscale_toggled)
        self.cb_raman_grid.toggled.connect(self._on_raman_grid_toggled)
        self.button_raman_set_levels.clicked.connect(self._on_raman_set_levels_clicked)
        self.button_raman_reset_levels.clicked.connect(self._on_raman_reset_levels_clicked)
        self.combo_raman_grating.activated.connect(self._on_raman_grating_activated)
        self.button_raman_center_go.clicked.connect(self._on_raman_center_go)
        self.spin_raman_center_nm.lineEdit().returnPressed.connect(self._on_raman_center_go)

        try:
            self.brillouin_image_view.getView().scene().sigMouseMoved.connect(self._on_mouse_moved_brillouin)
        except Exception:
            pass

        try:
            self.raman_plot_widget.scene().sigMouseMoved.connect(self._on_mouse_moved_raman)
            self.raman_plot_item.vb.sigRangeChanged.connect(self._center_raman_placeholder)
        except Exception:
            pass

        self._update_brillouin_roi_controls_enabled()
        self._sync_roi_item_from_controls()
        self._apply_brillouin_levels(0.0, 255.0)
        self._center_raman_placeholder()
        self.set_modes(False, False)

    # ==========================================================
    # API PUBLIQUE
    # ==========================================================
    def set_modes(self, brillouin: bool, raman: bool):
        self.brillouin_section.setVisible(brillouin)
        self.raman_section.setVisible(raman)
    
    def clear_brillouin_image(self):
        roi = self._get_validated_roi_dict()
        if self.cb_brillouin_roi_enabled.isChecked():
            h = int(roi["height"])
            w = int(roi["width"])
        else:
            h, w = self._brillouin_full_shape
        self.set_brillouin_image(np.zeros((h, w), dtype=np.float32))
    
    def set_running(self, running: bool):
        # utilisé pour le mapping spectro global (Acquire panel)
        self.button_brillouin_snap.setEnabled(not bool(running))
        self.button_brillouin_live.setEnabled(not bool(running))
        self.button_brillouin_stop.setEnabled(True)

        self.button_raman_snap.setEnabled(not bool(running))
        self.button_raman_live.setEnabled(not bool(running))
        self.button_raman_stop.setEnabled(True)

        # Le réglage du spectrographe est figé pendant une carte : l'axe
        # enregistré au départ doit rester vrai pour chaque point.
        self._raman_mapping_running = bool(running)
        self._update_raman_spectrograph_controls()

    def get_brillouin_parameters(self):
        roi = self._get_validated_roi_dict()

        return {
            "exposure_ms": self.spin_brillouin_exposure_ms.value(),
            "gain": self.spin_brillouin_gain.value(),
            "pixel_format": self.combo_brillouin_pixel_format.currentText(),
            "binning": self.combo_brillouin_binning.currentText(),
            "trigger_mode": self.combo_brillouin_trigger_mode.currentText(),
            "auto_exposure": self.cb_brillouin_auto_exposure.isChecked(),
            "auto_gain": self.cb_brillouin_auto_gain.isChecked(),
            "roi_enabled": self.cb_brillouin_roi_enabled.isChecked(),
            "roi_x": roi["x"],
            "roi_y": roi["y"],
            "roi_width": roi["width"],
            "roi_height": roi["height"],
            "full_frame_width": self._brillouin_full_shape[1],
            "full_frame_height": self._brillouin_full_shape[0],
        }

    def get_raman_parameters(self):
        """Acquisition parameters. The grating and the centre are not here:
        they are the spectrograph's state, set by moving it, not per spectrum."""
        return {
            "exposure_ms": self.spin_raman_exposure_ms.value(),
            "averages": int(self.spin_raman_averages.value()),
        }

    def set_raman_spectrograph(self, info: dict):
        """Fill the grating list and show the setting the spectrograph reports.

        `info` is {"setting": {...}, "gratings": [...], "axis": {...}}, as the
        spectro manager emits it after connecting or moving.
        """
        info = dict(info or {})
        setting = dict(info.get("setting") or {})
        gratings = list(info.get("gratings") or [])

        self.combo_raman_grating.blockSignals(True)
        try:
            self.combo_raman_grating.clear()
            for grating in gratings:
                index = int(grating.get("index", 0))
                grooves = grating.get("grooves_per_mm")
                label = f"{index}: {grooves:g} l/mm" if grooves else f"{index}"
                blaze = grating.get("blaze")
                if blaze:
                    label += f"  ({blaze})"
                self.combo_raman_grating.addItem(label, index)
            current = setting.get("grating")
            if current is not None:
                position = self.combo_raman_grating.findData(int(current))
                if position >= 0:
                    self.combo_raman_grating.setCurrentIndex(position)
        finally:
            self.combo_raman_grating.blockSignals(False)

        center = setting.get("center_nm")
        if center is not None:
            self.spin_raman_center_nm.blockSignals(True)
            self.spin_raman_center_nm.setValue(float(center))
            self.spin_raman_center_nm.blockSignals(False)

        axis = dict(info.get("axis") or {})
        if axis:
            self._set_raman_axis_label(axis.get("unit", "pixel"), axis.get("note", ""))

    def set_raman_temperature(self, state):
        """Show the detector's cooling state (dict from the Raman chain, or None)."""
        state = state or {}
        temperature = state.get("temperature_c")
        setpoint = state.get("setpoint_c")
        status = state.get("status")

        if temperature is None:
            text, color = "Sensor: -- °C", "#888"
        else:
            text = f"Sensor: {float(temperature):.1f} °C"
            if setpoint is not None:
                text += f" / {float(setpoint):.0f} °C"
            if status == "locked":
                text += "  ✓ locked"
                color = "#4caf50"
            elif status == "faulted":
                text += "  ✗ cooling fault"
                color = "#e53935"
            else:
                text += f"  ({status})" if status else ""
                color = "#ff9800"
        self.label_raman_temperature.setText(text)
        self.label_raman_temperature.setStyleSheet(f"color: {color}; font-weight: bold;")

    def set_raman_spectrograph_busy(self, busy: bool):
        self._raman_spectrograph_busy = bool(busy)
        self._update_raman_spectrograph_controls()
        if busy:
            self.set_raman_status("Moving...")

    def _update_raman_spectrograph_controls(self):
        enabled = not (getattr(self, "_raman_spectrograph_busy", False)
                       or getattr(self, "_raman_mapping_running", False))
        for widget in (self.combo_raman_grating, self.spin_raman_center_nm,
                       self.button_raman_center_go):
            widget.setEnabled(enabled)

    def _set_raman_axis_label(self, unit: str, note: str = ""):
        self.raman_axis_unit = str(unit or "pixel")
        if self.raman_axis_unit == "nm":
            self.label_raman_axis.setText("axis: wavelength (calibrated)")
            self.raman_plot_item.setLabel("bottom", "Wavelength (nm)")
        else:
            self.label_raman_axis.setText("axis: detector pixels")
            self.raman_plot_item.setLabel("bottom", "Detector pixel")
        self.label_raman_axis.setToolTip(str(note or ""))

    def set_brillouin_status(self, text):
        self.label_brillouin_status.setText(str(text))

    def set_raman_status(self, text):
        self.label_raman_status.setText(str(text))

    def set_brillouin_live_button_state(self, live_running: bool):
        self.button_brillouin_live.blockSignals(True)
        self.button_brillouin_live.setChecked(bool(live_running))
        self.button_brillouin_live.blockSignals(False)

    def set_raman_live_button_state(self, live_running: bool):
        self.button_raman_live.blockSignals(True)
        self.button_raman_live.setChecked(bool(live_running))
        self.button_raman_live.blockSignals(False)

    def set_brillouin_pixel_format_list(self, values):
        current = self.combo_brillouin_pixel_format.currentText()
        self.combo_brillouin_pixel_format.blockSignals(True)
        self.combo_brillouin_pixel_format.clear()
        for v in values:
            self.combo_brillouin_pixel_format.addItem(str(v))
        idx = self.combo_brillouin_pixel_format.findText(current)
        if idx >= 0:
            self.combo_brillouin_pixel_format.setCurrentIndex(idx)
        self.combo_brillouin_pixel_format.blockSignals(False)

    def set_brillouin_image(self, img, width_um=None, height_um=None):
        self.brillouin_image = np.asarray(img, dtype=np.float32)

        self.brillouin_image_view.setImage(
            self.brillouin_image,
            autoLevels=self.brillouin_autoscale_enabled,
            autoRange=False,
            autoHistogramRange=False
        )

        img_item = self.brillouin_image_view.getImageItem()

        if width_um is not None and height_um is not None:
            h, w = self.brillouin_image.shape[:2]
            sx = float(width_um) / float(w) if w > 0 else 1.0
            sy = float(height_um) / float(h) if h > 0 else 1.0
            img_item.setTransform(QTransform.fromScale(sx, sy))
            img_item.setPos(0, 0)
            self.brillouin_plot_item.setLabel("left", "y (um)")
            self.brillouin_plot_item.setLabel("bottom", "x (um)")
        else:
            img_item.setTransform(QTransform())
            img_item.setPos(0, 0)
            self.brillouin_plot_item.setLabel("left", "y (px)")
            self.brillouin_plot_item.setLabel("bottom", "x (px)")

        self.brillouin_image_view.getView().setAspectLocked(self.brillouin_lock_enabled)

        if self.brillouin_autoscale_enabled:
            lo, hi = self._get_brillouin_image_minmax()
            self._apply_brillouin_levels(lo, hi)

        self.brillouin_image_view.getView().showGrid(
            self.brillouin_grid_enabled,
            self.brillouin_grid_enabled
        )

    def set_raman_spectrum(self, axis, intensities, unit="pixel", note="", show_placeholder=False):
        """Plot one spectrum against its own axis -- pixels or nm, as it came."""
        x = np.asarray(axis, dtype=float)
        y = np.asarray(intensities, dtype=float)

        if x.ndim != 1 or y.ndim != 1 or x.size != y.size or x.size == 0:
            return

        if str(unit) != self.raman_axis_unit:
            self._set_raman_axis_label(unit, note)

        self.raman_x = x
        self.raman_y = y
        self.raman_curve.setData(self.raman_x, self.raman_y)
        self.raman_placeholder_text.setVisible(bool(show_placeholder))

        if self.raman_autoscale_enabled:
            self.raman_plot_item.enableAutoRange()

        self._center_raman_placeholder()

    def clear_raman_spectrum(self, show_placeholder=True):
        # The axis is kept: it still says what the next spectrum will be on.
        self.raman_x = np.asarray(self.raman_x, dtype=float)
        self.raman_y = np.zeros_like(self.raman_x, dtype=float)
        self.raman_curve.setData(self.raman_x, self.raman_y)
        self.raman_placeholder_text.setVisible(bool(show_placeholder))

        self.raman_plot_item.setXRange(float(self.raman_x[0]), float(self.raman_x[-1]), padding=0)
        self.raman_plot_item.setYRange(0.0, 1.0, padding=0)

        self._center_raman_placeholder()

    def _get_validated_roi_dict(self):
        full_h, full_w = self._brillouin_full_shape

        x = int(round(self.spin_brillouin_roi_x.value()))
        y = int(round(self.spin_brillouin_roi_y.value()))
        w = int(round(self.spin_brillouin_roi_width.value()))
        h = int(round(self.spin_brillouin_roi_height.value()))

        x = max(0, min(x, full_w - 1))
        y = max(0, min(y, full_h - 1))
        w = max(1, min(w, full_w - x))
        h = max(1, min(h, full_h - y))

        return {
            "x": x,
            "y": y,
            "width": w,
            "height": h,
        }

    def _update_brillouin_roi_controls_enabled(self):
        enabled = bool(self.cb_brillouin_roi_enabled.isChecked())
        for w in (
            self.spin_brillouin_roi_x,
            self.spin_brillouin_roi_y,
            self.spin_brillouin_roi_width,
            self.spin_brillouin_roi_height,
        ):
            w.setEnabled(enabled)
        self.brillouin_roi_item.setVisible(enabled)

    def _sync_roi_item_from_controls(self):
        if self._roi_updating_from_graphics:
            return

        self._roi_updating_from_ui = True
        try:
            roi = self._get_validated_roi_dict()

            self.spin_brillouin_roi_x.blockSignals(True)
            self.spin_brillouin_roi_y.blockSignals(True)
            self.spin_brillouin_roi_width.blockSignals(True)
            self.spin_brillouin_roi_height.blockSignals(True)

            self.spin_brillouin_roi_x.setValue(roi["x"])
            self.spin_brillouin_roi_y.setValue(roi["y"])
            self.spin_brillouin_roi_width.setValue(roi["width"])
            self.spin_brillouin_roi_height.setValue(roi["height"])

            self.spin_brillouin_roi_x.blockSignals(False)
            self.spin_brillouin_roi_y.blockSignals(False)
            self.spin_brillouin_roi_width.blockSignals(False)
            self.spin_brillouin_roi_height.blockSignals(False)

            self.brillouin_roi_item.blockSignals(True)
            self.brillouin_roi_item.setPos((roi["x"], roi["y"]))
            self.brillouin_roi_item.setSize((roi["width"], roi["height"]))
            self.brillouin_roi_item.blockSignals(False)
        finally:
            self._roi_updating_from_ui = False

    def _emit_roi_changed(self):
        roi = self._get_validated_roi_dict()
        payload = {
            "enabled": bool(self.cb_brillouin_roi_enabled.isChecked()),
            **roi,
        }
        self.sigBrillouinRoiChanged.emit(payload)

    def set_brillouin_roi(self, enabled: bool, x: int, y: int, width: int, height: int):
        self.cb_brillouin_roi_enabled.blockSignals(True)
        self.cb_brillouin_roi_enabled.setChecked(bool(enabled))
        self.cb_brillouin_roi_enabled.blockSignals(False)

        self.spin_brillouin_roi_x.setValue(int(x))
        self.spin_brillouin_roi_y.setValue(int(y))
        self.spin_brillouin_roi_width.setValue(int(width))
        self.spin_brillouin_roi_height.setValue(int(height))

        self._update_brillouin_roi_controls_enabled()
        self._sync_roi_item_from_controls()
        self._emit_roi_changed()

    # ==========================================================
    # Helpers
    # ==========================================================
    def _get_brillouin_image_minmax(self):
        arr = np.asarray(self.brillouin_image)
        finite = arr[np.isfinite(arr)]
        if finite.size == 0:
            return 0.0, 255.0
        lo = float(np.min(finite))
        hi = float(np.max(finite))
        if hi <= lo:
            hi = lo + 1.0
        return lo, hi

    def _apply_brillouin_levels(self, lo, hi):
        if hi <= lo:
            hi = lo + 1.0

        self.brillouin_image_view.setLevels(lo, hi)

        hist = self.brillouin_image_view.ui.histogram

        try:
            hist.region.setRegion((lo, hi))
        except Exception:
            pass

        try:
            hist.setLevels(lo, hi)
        except Exception:
            pass

        try:
            hist.item.vb.setYRange(lo, hi, padding=0)
        except Exception:
            pass

    def _get_raman_y_minmax(self):
        arr = np.asarray(self.raman_y, dtype=float)
        finite = arr[np.isfinite(arr)]
        if finite.size == 0:
            return 0.0, 1.0
        lo = float(np.min(finite))
        hi = float(np.max(finite))
        if hi <= lo:
            hi = lo + 1.0
        return lo, hi

    def _center_raman_placeholder(self, *args):
        try:
            x_range, y_range = self.raman_plot_item.vb.viewRange()
            x_mid = 0.5 * (x_range[0] + x_range[1])
            y_mid = 0.5 * (y_range[0] + y_range[1])
            self.raman_placeholder_text.setPos(x_mid, y_mid)
        except Exception:
            pass

    # ==========================================================
    # Slots Brillouin
    # ==========================================================
    def _on_brillouin_roi_enabled_toggled(self, checked):
        if checked:
            full_h, full_w = self._brillouin_full_shape
            w_def, h_def = 400, 200
            x_def = max(0, (full_w - w_def) // 2)
            y_def = max(0, (full_h - h_def) // 2)
            for sp in (
                self.spin_brillouin_roi_x,
                self.spin_brillouin_roi_y,
                self.spin_brillouin_roi_width,
                self.spin_brillouin_roi_height,
            ):
                sp.blockSignals(True)
            self.spin_brillouin_roi_x.setValue(x_def)
            self.spin_brillouin_roi_y.setValue(y_def)
            self.spin_brillouin_roi_width.setValue(w_def)
            self.spin_brillouin_roi_height.setValue(h_def)
            for sp in (
                self.spin_brillouin_roi_x,
                self.spin_brillouin_roi_y,
                self.spin_brillouin_roi_width,
                self.spin_brillouin_roi_height,
            ):
                sp.blockSignals(False)
        self._update_brillouin_roi_controls_enabled()
        self._sync_roi_item_from_controls()
        self._emit_roi_changed()

    def _on_brillouin_roi_spin_changed(self, *_args):
        if self._roi_updating_from_ui:
            return
        self._sync_roi_item_from_controls()
        self._emit_roi_changed()

    def _on_brillouin_roi_graphics_changed(self):
        if self._roi_updating_from_ui:
            return

        self._roi_updating_from_graphics = True
        try:
            full_h, full_w = self._brillouin_full_shape

            pos = self.brillouin_roi_item.pos()
            size = self.brillouin_roi_item.size()

            x = int(round(pos.x()))
            y = int(round(pos.y()))
            w = int(round(size.x()))
            h = int(round(size.y()))

            x = max(0, min(x, full_w - 1))
            y = max(0, min(y, full_h - 1))
            w = max(1, min(w, full_w - x))
            h = max(1, min(h, full_h - y))

            self.spin_brillouin_roi_x.setValue(x)
            self.spin_brillouin_roi_y.setValue(y)
            self.spin_brillouin_roi_width.setValue(w)
            self.spin_brillouin_roi_height.setValue(h)
        finally:
            self._roi_updating_from_graphics = False

        self._sync_roi_item_from_controls()
        self._emit_roi_changed()
    
    def _on_brillouin_auto_exposure_toggled(self, checked):
        self.spin_brillouin_exposure_ms.setEnabled(not bool(checked))

    def _on_brillouin_full_frame_clicked(self):
        h, w = self._brillouin_full_shape
        self.spin_brillouin_roi_x.setValue(0)
        self.spin_brillouin_roi_y.setValue(0)
        self.spin_brillouin_roi_width.setValue(w)
        self.spin_brillouin_roi_height.setValue(h)
        self._sync_roi_item_from_controls()
        self._emit_roi_changed()

    def _on_brillouin_autoscale_toggled(self, checked):
        self.brillouin_autoscale_enabled = bool(checked)
        if checked:
            lo, hi = self._get_brillouin_image_minmax()
            self._apply_brillouin_levels(lo, hi)

    def _on_brillouin_lock_toggled(self, checked):
        self.brillouin_lock_enabled = bool(checked)
        self.brillouin_image_view.getView().setAspectLocked(bool(checked))

    def _on_brillouin_grid_toggled(self, checked):
        self.brillouin_grid_enabled = bool(checked)
        self.brillouin_image_view.getView().showGrid(bool(checked), bool(checked))

    def _on_brillouin_set_levels_clicked(self):
        self.brillouin_autoscale_enabled = False
        self.cb_brillouin_autoscale.blockSignals(True)
        self.cb_brillouin_autoscale.setChecked(False)
        self.cb_brillouin_autoscale.blockSignals(False)

        try:
            lo0, hi0 = self.brillouin_image_view.getLevels()
        except Exception:
            lo0, hi0 = self._get_brillouin_image_minmax()

        res = ask_levels_min_max(self, "Brillouin LUT", lo0, hi0)
        if res is None:
            return

        lo, hi = res
        if hi <= lo:
            QMessageBox.warning(self, "Invalid LUT values", "Max must be greater than Min.")
            return

        self._apply_brillouin_levels(float(lo), float(hi))

    def _on_brillouin_reset_levels_clicked(self):
        self.brillouin_autoscale_enabled = False
        self.cb_brillouin_autoscale.blockSignals(True)
        self.cb_brillouin_autoscale.setChecked(False)
        self.cb_brillouin_autoscale.blockSignals(False)

        self._apply_brillouin_levels(0.0, 255.0)

    def _on_mouse_moved_brillouin(self, pos):
        if self.brillouin_image is None:
            self.label_brillouin_pixel_status.setText("x: -, y: -, I: -")
            return

        try:
            vb = self.brillouin_image_view.getView().getViewBox()
            mouse_point = vb.mapSceneToView(pos)

            x = int(mouse_point.x())
            y = int(mouse_point.y())

            img = self.brillouin_image
            if 0 <= x < img.shape[1] and 0 <= y < img.shape[0]:
                intensity = img[y, x]
                self.label_brillouin_pixel_status.setText(
                    f"x: {x:4d}  y: {y:4d}  I: {float(intensity):.2f}"
                )
            else:
                self.label_brillouin_pixel_status.setText("x: -, y: -, I: -")
        except Exception:
            self.label_brillouin_pixel_status.setText("x: -, y: -, I: -")

    # ==========================================================
    # Slots Raman
    # ==========================================================
    def _on_raman_autoscale_toggled(self, checked):
        self.raman_autoscale_enabled = bool(checked)
        if checked:
            self.raman_plot_item.enableAutoRange()

    def _on_raman_grid_toggled(self, checked):
        self.raman_grid_enabled = bool(checked)
        self.raman_plot_item.showGrid(bool(checked), bool(checked))

    def _on_raman_set_levels_clicked(self):
        self.raman_autoscale_enabled = False
        self.cb_raman_autoscale.blockSignals(True)
        self.cb_raman_autoscale.setChecked(False)
        self.cb_raman_autoscale.blockSignals(False)

        try:
            y_range = self.raman_plot_item.vb.viewRange()[1]
            lo0, hi0 = float(y_range[0]), float(y_range[1])
        except Exception:
            lo0, hi0 = self._get_raman_y_minmax()

        res = ask_levels_min_max(self, "Raman Y range", lo0, hi0)
        if res is None:
            return

        lo, hi = res
        if hi <= lo:
            QMessageBox.warning(self, "Invalid range", "Max must be greater than Min.")
            return

        self.raman_plot_item.setYRange(float(lo), float(hi), padding=0)
        self._center_raman_placeholder()

    def _on_raman_reset_levels_clicked(self):
        self.raman_autoscale_enabled = False
        self.cb_raman_autoscale.blockSignals(True)
        self.cb_raman_autoscale.setChecked(False)
        self.cb_raman_autoscale.blockSignals(False)

        lo, hi = self._get_raman_y_minmax()
        self.raman_plot_item.setYRange(lo, hi, padding=0)
        self._center_raman_placeholder()

    def _on_mouse_moved_raman(self, pos):
        try:
            mouse_point = self.raman_plot_item.vb.mapSceneToView(pos)
            x = float(mouse_point.x())

            if self.raman_x is None or self.raman_y is None or len(self.raman_x) == 0:
                self.label_raman_point_status.setText("-")
                return

            idx = int(np.argmin(np.abs(self.raman_x - x)))
            if 0 <= idx < len(self.raman_x):
                intensity = float(self.raman_y[idx])
                if self.raman_axis_unit == "nm":
                    position = f"λ: {float(self.raman_x[idx]):8.3f} nm  (pixel {idx})"
                else:
                    position = f"pixel: {idx}"
                self.label_raman_point_status.setText(f"{position}  I: {intensity:10.1f}")
            else:
                self.label_raman_point_status.setText("-")
        except Exception:
            self.label_raman_point_status.setText("-")

    def _on_raman_grating_activated(self, position: int):
        index = self.combo_raman_grating.itemData(position)
        if index is not None:
            self.sigRamanGratingRequested.emit(int(index))

    def _on_raman_center_go(self):
        self.sigRamanCenterRequested.emit(float(self.spin_raman_center_nm.value()))