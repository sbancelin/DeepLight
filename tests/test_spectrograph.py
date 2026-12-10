"""The IsoPlane's turret is read as the unit reports it.

The answer below is the bench's own, captured over its USB serial port: the
current position is flagged with an ASCII SUB (0x1A) glued to its index, which
a parser that only expected ">" silently dropped -- the 1800 l/mm grating
vanished from the menu.
"""

from DeepLight.gui.managers.Spectrograph_Manager import parse_gratings

BENCH_ANSWER = (
    " \r\n"
    "\x1a1 1800 g/mm BLZ=  500NM \r\n"
    " 2 1200 g/mm BLZ=  750NM \r\n"
    " 3  600 g/mm BLZ=  1.0UM \r\n"
    " 4  Not Installed     \r\n"
    " 5  Not Installed     \r\n"
    " 9  Not Installed     \r\n"
)


def test_every_installed_grating_is_read_including_the_current_one():
    gratings = parse_gratings(BENCH_ANSWER)

    assert [g["index"] for g in gratings] == [1, 2, 3]
    assert [g["grooves_per_mm"] for g in gratings] == [1800.0, 1200.0, 600.0]
    assert [g["blaze"] for g in gratings] == ["500NM", "750NM", "1.0UM"]


def test_the_older_acton_marker_is_understood_too():
    gratings = parse_gratings(">1 600 g/mm BLZ= 500NM\n 2 1200 g/mm BLZ= 750NM\n")

    assert [g["index"] for g in gratings] == [1, 2]
