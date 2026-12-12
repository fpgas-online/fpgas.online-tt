import os

from fpgas_tt import usbinfo
from fpgas_tt.usbinfo import usb_serial_for_tty, vid_pid_for_tty


def _fake_sysfs(tmp_path, tty="ttyACM0", vid="2e8a", pid="0005", depth=1, serial=None):
    """Mirror the real shape: /sys/class/tty/<tty>/device is a symlink to the
    USB *interface* directory, and idVendor/idProduct live on its parent(s).
    """
    usbdev = tmp_path / "devices" / "usb1" / "1-1"
    iface = usbdev
    for i in range(depth):
        iface = iface / f"1-1:1.{i}"
    iface.mkdir(parents=True)
    (usbdev / "idVendor").write_text(vid + "\n")
    (usbdev / "idProduct").write_text(pid + "\n")
    if serial is not None:
        (usbdev / "serial").write_text(serial + "\n")
    root = tmp_path / "class" / "tty"
    (root / tty).mkdir(parents=True)
    os.symlink(iface, root / tty / "device")
    return root


def test_vid_pid_for_tty_reads_sysfs(tmp_path, monkeypatch):
    root = _fake_sysfs(tmp_path)
    monkeypatch.setattr(usbinfo, "SYSFS_TTY_ROOT", str(root))
    assert vid_pid_for_tty("/dev/ttyACM0") == "2e8a:0005"


def test_vid_pid_for_tty_walks_up_for_nested_cdc(tmp_path, monkeypatch):
    root = _fake_sysfs(tmp_path, vid="2E8A", pid="000F", depth=2)
    monkeypatch.setattr(usbinfo, "SYSFS_TTY_ROOT", str(root))
    assert vid_pid_for_tty("/dev/ttyACM0") == "2e8a:000f"


def test_vid_pid_for_tty_follows_symlink(tmp_path, monkeypatch):
    root = _fake_sysfs(tmp_path)
    monkeypatch.setattr(usbinfo, "SYSFS_TTY_ROOT", str(root))
    link = tmp_path / "ttboard"
    os.symlink("/dev/ttyACM0", link)
    assert vid_pid_for_tty(str(link)) == "2e8a:0005"


def test_vid_pid_for_tty_none_for_a_tty_that_is_not_on_usb(tmp_path, monkeypatch):
    """A serial port on the board itself has a sysfs device, but no USB ids above it."""
    root = tmp_path / "class" / "tty"
    (root / "ttyS0").mkdir(parents=True)
    (tmp_path / "devices" / "platform" / "serial8250" / "port").mkdir(parents=True)
    os.symlink(tmp_path / "devices" / "platform" / "serial8250" / "port", root / "ttyS0" / "device")
    monkeypatch.setattr(usbinfo, "SYSFS_TTY_ROOT", str(root))
    assert vid_pid_for_tty("/dev/ttyS0") is None


def test_vid_pid_for_tty_none_when_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(usbinfo, "SYSFS_TTY_ROOT", str(tmp_path / "nope"))
    assert vid_pid_for_tty("/dev/ttyACM0") is None


def test_usb_serial_for_tty_reads_sysfs(tmp_path, monkeypatch):
    root = _fake_sysfs(tmp_path, pid="000f", depth=2, serial="a2961e5cac65b25f")
    monkeypatch.setattr(usbinfo, "SYSFS_TTY_ROOT", str(root))
    link = tmp_path / "ttboard"
    os.symlink("/dev/ttyACM0", link)
    assert usb_serial_for_tty(str(link)) == "a2961e5cac65b25f"


def test_usb_serial_for_tty_none_without_a_serial(tmp_path, monkeypatch):
    root = _fake_sysfs(tmp_path)
    monkeypatch.setattr(usbinfo, "SYSFS_TTY_ROOT", str(root))
    assert usb_serial_for_tty("/dev/ttyACM0") is None


def test_usb_serial_for_tty_none_for_pty(fake_board):
    assert usb_serial_for_tty(str(fake_board.path)) is None
