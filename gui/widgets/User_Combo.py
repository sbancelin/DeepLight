"""The "User" menu of the save panels: one entry per user folder of the data root.

"None" first, selected at start-up and refused by every save (see
require_user); then the users, i.e. the folders found under the data root;
then "New user...", which asks for a name, creates that folder and selects
it. The list is read again each time the menu opens, so a folder created
from the other panel -- or in the Explorer -- shows up without a restart.
"""

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QComboBox, QInputDialog, QLineEdit, QMessageBox

from ...config import NEW_USER_ENTRY, NO_USER, create_user, data_root, data_users

NO_USER_PLACEHOLDER = "Select a user first"


def require_user(parent, user: str) -> bool:
    """True if a user is selected; otherwise warn and return False.

    Shared by every save / acquisition entry point: on a microscope used by
    several people, saving under "None" is how data end up lost.
    """
    if str(user or "").strip():
        return True
    QMessageBox.warning(
        parent,
        "No user selected",
        "Please select your name in the \"User\" menu of the save panel "
        "before saving or acquiring.\n\n"
        f"Data are written to {data_root()}\\<user>\\YYYY\\Month\\DD.",
    )
    return False


class UserComboBox(QComboBox):
    """User selector backed by the folders of the data root."""

    sigUserChanged = Signal(str)          # the user selected, "" for None

    def __init__(self, parent=None):
        super().__init__(parent)
        self._current = ""                # last real selection ("" = None)
        self.setToolTip(
            "Who is saving: selects <data root>/<user>/YYYY/Month/DD as folder.\n"
            "Required before any save or acquisition.\n"
            f"\"{NEW_USER_ENTRY}\" creates a user (a folder in the data root)."
        )
        self.refresh()
        self.currentIndexChanged.connect(self._on_index_changed)

    # ---- public --------------------------------------------------------
    def current_user(self) -> str:
        """Selected user, or "" while "None" is selected."""
        return self._current

    def set_user(self, user: str):
        """Select `user` ("" selects None). A user missing from the list is
        looked for again among the folders -- the other panel may just have
        created it -- and ignored if still not there."""
        user = str(user or "")
        index = self.findText(user or NO_USER)
        if index < 0 and user:
            self.refresh()
            index = self.findText(user)
        if index >= 0 and index != self.currentIndex():
            self.setCurrentIndex(index)

    def refresh(self):
        """Read the user folders again, keeping the selection if it still exists."""
        self.blockSignals(True)
        try:
            self.clear()
            self.addItems([NO_USER] + data_users() + [NEW_USER_ENTRY])
            index = self.findText(self._current or NO_USER)
            self.setCurrentIndex(max(0, index))
        finally:
            self.blockSignals(False)
        if self._current and self.findText(self._current) < 0:
            # Its folder was removed meanwhile: back to None, and say so.
            self._current = ""
            self.sigUserChanged.emit("")

    def showPopup(self):
        self.refresh()
        super().showPopup()

    # ---- internals -----------------------------------------------------
    def _on_index_changed(self, index: int):
        text = self.itemText(index)
        if text == NEW_USER_ENTRY:
            # Back to the previous entry at once; the dialog opens once the
            # popup has closed, and selects the new user itself.
            self.blockSignals(True)
            self.setCurrentIndex(max(0, self.findText(self._current or NO_USER)))
            self.blockSignals(False)
            QTimer.singleShot(0, self._ask_new_user)
            return
        user = "" if text == NO_USER else text
        if user != self._current:
            self._current = user
            self.sigUserChanged.emit(user)

    def _ask_new_user(self):
        name = ""
        while True:
            name, ok = QInputDialog.getText(
                self,
                "New user",
                f"Name of the new user.\nA folder of that name is created in {data_root()}.",
                QLineEdit.Normal,
                name,
            )
            if not ok:
                return
            try:
                user = create_user(name)
            except (ValueError, OSError) as e:
                QMessageBox.warning(self, "New user", f"Cannot create this user:\n{e}")
                continue
            self.refresh()
            self.set_user(user)
            return
