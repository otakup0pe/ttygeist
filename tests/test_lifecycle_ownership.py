"""Lifecycle and ownership regressions using real PTYs where appropriate."""

import contextlib
import os
import pty
import queue
import threading
from unittest.mock import MagicMock, patch

import pytest
import serial
from serial.serialutil import SerialException

from ttygeist.buffer_manager import BufferManager
from ttygeist.config import Config, DeviceConfig
from ttygeist.device_registry import DeviceRegistry
from ttygeist.serial_manager import SerialManager

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX PTY and flock semantics")


def _make_pty_manager(port: str, **overrides) -> SerialManager:
    defaults = dict(
        port=port,
        baudrate=115200,
        bytesize=8,
        parity="N",
        stopbits=1,
        timeout=0.05,
        write_timeout=0.1,
        dtr=True,
        rts=False,
        reconnect_delay=0.05,
        max_reconnect_delay=0.2,
        reconnect_backoff_multiplier=1.5,
        buffer_manager=BufferManager(max_size_bytes=4096, line_limit=100),
    )
    defaults.update(overrides)
    return SerialManager(**defaults)


@pytest.fixture
def pty_pair():
    """Keep the terminal end open to simulate a powered USB UART."""
    controller_fd, terminal_fd = pty.openpty()
    terminal_path = os.ttyname(terminal_fd)
    yield controller_fd, terminal_fd, terminal_path
    for fd in (controller_fd, terminal_fd):
        with contextlib.suppress(OSError):
            os.close(fd)


def _open_fds_for(terminal_path: str) -> list[int]:
    """Return open fds in this process referencing the PTY terminal."""
    fd_dir = "/proc/self/fd"
    if not os.path.isdir(fd_dir):
        return []
    matches = []
    for entry in os.listdir(fd_dir):
        fd = int(entry)
        with contextlib.suppress(OSError):
            if os.readlink(f"{fd_dir}/{fd}") == terminal_path:
                matches.append(fd)
    return matches


def _port_info(device: str, serial_number: str):
    info = MagicMock()
    info.device = device
    info.vid = 0x303A
    info.pid = 0x1001
    info.serial_number = serial_number
    info.description = "ESP32"
    info.hwid = "USB"
    info.location = "1-2"
    info.manufacturer = "Espressif"
    return info


class TestPtyOpenBehavior:
    def test_pty_connect_with_configured_modem_lines(self, pty_pair):
        """Measure whether DTR/RTS application on a real PTY succeeds or fails."""
        _, _, terminal_path = pty_pair
        for dtr, rts in ((True, False), (False, True)):
            mgr = _make_pty_manager(terminal_path, dtr=dtr, rts=rts)
            try:
                assert mgr._connect() is True, f"PTY connect failed for dtr={dtr}, rts={rts}: {mgr.last_error}"
                assert mgr.is_connected is True
                assert mgr.serial_port.is_open is True
            finally:
                mgr.stop()

    def test_post_open_modem_failure_closes_descriptor(self, pty_pair):
        """A failure after serial.Serial() opened the fd must close that fd."""
        _, _, terminal_path = pty_pair
        baseline_fds = _open_fds_for(terminal_path)

        class FailingDtrSerial(serial.Serial):
            @serial.Serial.dtr.setter
            def dtr(self, value):
                raise SerialException("simulated DTR failure")

        mgr = _make_pty_manager(terminal_path)
        with patch("ttygeist.serial_manager.serial.Serial", FailingDtrSerial):
            assert mgr._connect() is False

        assert mgr.is_connected is False
        assert mgr.get_status()["connected"] is False
        assert mgr.get_status()["exclusive"] is False
        assert mgr.serial_port is None
        assert _open_fds_for(terminal_path) == baseline_fds

    def test_constructor_configure_failure_does_not_leak_descriptor(self, pty_pair):
        """Measure pyserial cleanup when port setup fails inside Serial()."""
        _, _, terminal_path = pty_pair
        baseline_fds = _open_fds_for(terminal_path)

        def _fail_reconfigure(self, force_update=False):
            raise SerialException("simulated port configure failure")

        mgr = _make_pty_manager(terminal_path)
        with patch.object(serial.Serial, "_reconfigure_port", _fail_reconfigure):
            assert mgr._connect() is False

        assert mgr.is_connected is False
        assert mgr.serial_port is None
        assert _open_fds_for(terminal_path) == baseline_fds

    def test_connect_and_stop_release_descriptor(self, pty_pair):
        _, _, terminal_path = pty_pair
        baseline_fds = _open_fds_for(terminal_path)
        mgr = _make_pty_manager(terminal_path)
        assert mgr._connect() is True
        assert len(_open_fds_for(terminal_path)) == len(baseline_fds) + 1
        mgr.stop()
        assert mgr.is_connected is False
        assert mgr.serial_port is None
        assert _open_fds_for(terminal_path) == baseline_fds


@pytest.mark.skipif(not hasattr(os, "name") or os.name != "posix", reason="flock is POSIX-only")
class TestExclusiveOwnership:
    def test_second_exclusive_opener_refused_until_release(self, pty_pair):
        _, _, terminal_path = pty_pair
        first = _make_pty_manager(terminal_path, exclusive=True)
        second = _make_pty_manager(terminal_path, exclusive=True)
        try:
            assert first._connect() is True
            assert first.get_status()["exclusive"] is True

            assert second._connect() is False
            assert second.is_connected is False
            assert second.serial_port is None
            assert second.get_status()["exclusive"] is False
            assert second.last_error

            with pytest.raises(SerialException):
                serial.Serial(terminal_path, exclusive=True)

            # External tool (esptool) can take the port once first suspends.
            assert first.suspend()["success"] is True
            assert first.get_status()["exclusive"] is False
            external = serial.Serial(terminal_path, exclusive=True)
            external.close()

            # Release/reopen while the fixture keeps the terminal end open.
            assert second._connect() is True
            assert second.get_status()["exclusive"] is True
        finally:
            second.stop()
            first.stop()

    def test_concurrent_open_single_winner_and_handoff(self, pty_pair):
        _, _, terminal_path = pty_pair
        managers = [_make_pty_manager(terminal_path, exclusive=True) for _ in range(2)]
        barrier = threading.Barrier(len(managers) + 1)
        results = queue.Queue()
        release_winner = threading.Event()
        loser_may_retry = threading.Event()

        def _contend(index):
            mgr = managers[index]
            barrier.wait(timeout=2)
            won = mgr._connect()
            results.put((index, won))
            if won:
                assert release_winner.wait(timeout=2)
                mgr.suspend()
                results.put((index, "released"))
            else:
                assert loser_may_retry.wait(timeout=2)
                results.put((index, mgr._connect()))

        threads = [threading.Thread(target=_contend, args=(i,), daemon=True) for i in range(len(managers))]
        try:
            for t in threads:
                t.start()
            barrier.wait(timeout=2)
            outcomes = sorted((results.get(timeout=2) for _ in managers), key=lambda item: item[1])
            assert [won for _, won in outcomes] == [False, True]
            winner_idx = next(i for i, won in outcomes if won)
            loser_idx = 1 - winner_idx

            release_winner.set()
            assert results.get(timeout=2) == (winner_idx, "released")
            loser_may_retry.set()
            assert results.get(timeout=2) == (loser_idx, True)
            assert managers[winner_idx].is_connected is False
            assert managers[loser_idx].get_status()["exclusive"] is True
        finally:
            release_winner.set()
            loser_may_retry.set()
            for t in threads:
                t.join(timeout=2)
            for mgr in managers:
                mgr.stop()

    def test_exclusive_flag_passed_to_pyserial(self, pty_pair):
        _, _, terminal_path = pty_pair
        fake_port = MagicMock(is_open=True, in_waiting=0)
        with patch("ttygeist.serial_manager.serial.Serial", return_value=fake_port) as mock_cls:
            locked = _make_pty_manager(terminal_path, exclusive=True)
            assert locked._connect() is True
            assert mock_cls.call_args.kwargs["exclusive"] is True
            assert locked.get_status()["exclusive"] is True
            locked.stop()

            unlocked = _make_pty_manager(terminal_path, exclusive=False)
            assert unlocked._connect() is True
            assert mock_cls.call_args.kwargs.get("exclusive") is False
            assert unlocked.get_status()["exclusive"] is False
            unlocked.stop()

    def test_unsupported_platform_fails_closed_unless_opted_out(self, pty_pair):
        _, _, terminal_path = pty_pair
        fake_port = MagicMock(is_open=True, in_waiting=0)
        with (
            patch("ttygeist.serial_manager.os.name", "nt"),
            patch("ttygeist.serial_manager.serial.Serial", return_value=fake_port) as mock_cls,
        ):
            mgr = _make_pty_manager(terminal_path, exclusive=True)
            assert mgr._connect() is False
            mock_cls.assert_not_called()
            assert mgr.is_connected is False
            assert mgr.serial_port is None
            assert mgr.get_status()["exclusive"] is False
            assert "exclusive" in mgr.last_error.lower()
            assert "not supported" in mgr.last_error.lower()

            opt_out = _make_pty_manager(terminal_path, exclusive=False)
            assert opt_out._connect() is True
            assert "exclusive" not in mock_cls.call_args.kwargs
            assert opt_out.get_status()["exclusive"] is False
            opt_out.stop()

    def test_backend_rejecting_exclusive_fails_explicitly(self, pty_pair):
        _, _, terminal_path = pty_pair
        mgr = _make_pty_manager(terminal_path, exclusive=True)
        with patch(
            "ttygeist.serial_manager.serial.Serial",
            side_effect=ValueError('"exclusive" not supported on this platform'),
        ):
            assert mgr._connect() is False
        assert mgr.is_connected is False
        assert mgr.serial_port is None
        assert mgr.get_status()["exclusive"] is False
        assert "exclusive" in mgr.last_error.lower()


class TestStickySuspend:
    def test_background_scan_and_serial_replug_stay_suspended_until_resume(self, pty_pair):
        _, _, original_path = pty_pair
        replacement_controller_fd, replacement_terminal_fd = pty.openpty()
        replacement_path = os.ttyname(replacement_terminal_fd)
        cfg = Config(devices={"flashdev": DeviceConfig(name="flashdev", serial="STICKY1")})
        reg = DeviceRegistry(cfg)
        ports = [_port_info(original_path, "STICKY1")]
        connected_once = threading.Event()
        original_connect = SerialManager._connect

        def _signalling_connect(self):
            ok = original_connect(self)
            if ok:
                connected_once.set()
            return ok

        try:
            with (
                patch("ttygeist.device_registry.serial.tools.list_ports.comports", side_effect=lambda: ports),
                patch.object(SerialManager, "_connect", _signalling_connect),
            ):
                reg.connect_all()
                assert connected_once.wait(timeout=2)
                entry = reg.resolve("flashdev")
                assert entry.connected is True

                assert reg.suspend("flashdev")["success"] is True
                assert entry.suspended is True
                assert entry.to_dict()["suspended"] is True
                assert entry.connected is False

                # External flasher can hold an exclusive lock while ttygeist scans.
                external = serial.Serial(original_path, exclusive=True)
                reg.connect_all()
                assert entry.connected is False
                assert entry.suspended is True
                external.close()

                # Background scan cycle must not silently resume either.
                scanned = threading.Event()
                original_scan = reg.scan

                def _signalling_scan():
                    res = original_scan()
                    scanned.set()
                    return res

                with patch.object(reg, "scan", side_effect=_signalling_scan):
                    reg.start_background_scan(interval=0.05)
                    try:
                        assert scanned.wait(timeout=2)
                    finally:
                        reg.stop_background_scan()
                assert entry.suspended is True
                assert entry.connected is False
                external = serial.Serial(original_path, exclusive=True)
                external.close()

                # Unplug seen by scan: entry survives without a SerialManager.
                ports = []
                reg.connect_all()
                assert entry.serial_manager is None
                assert entry.port is None
                assert entry.suspended is True
                assert reg.status()["devices"]["flashdev"]["suspended"] is True

                # Re-enumerate same USB serial on a new PTY path.
                connected_once.clear()
                ports = [_port_info(replacement_path, "STICKY1")]
                reg.connect_all()
                replacement = entry.serial_manager
                assert replacement is not None
                assert replacement.suspended is True
                assert replacement.get_status()["suspended"] is True
                assert connected_once.is_set() is False
                assert entry.connected is False
                external = serial.Serial(replacement_path, exclusive=True)
                external.close()

                # Explicit resume re-acquires the replacement manager on the new path.
                resumed = reg.resume("flashdev")
                assert resumed["success"] is True
                assert resumed["connected"] is True
                assert entry.suspended is False
                assert entry.connected is True
                assert entry.serial_manager.port == replacement_path
        finally:
            reg.disconnect_all()
            for fd in (replacement_controller_fd, replacement_terminal_fd):
                with contextlib.suppress(OSError):
                    os.close(fd)

    def test_auto_discovered_device_stays_suspended_across_replug(self, pty_pair):
        _, _, original_path = pty_pair
        replacement_controller_fd, replacement_terminal_fd = pty.openpty()
        replacement_path = os.ttyname(replacement_terminal_fd)
        cfg = Config(devices={})
        reg = DeviceRegistry(cfg)
        ports = [_port_info(original_path, "AUTO1")]
        connected_once = threading.Event()
        original_connect = SerialManager._connect

        def _signalling_connect(self):
            ok = original_connect(self)
            if ok:
                connected_once.set()
            return ok

        try:
            with (
                patch("ttygeist.device_registry.serial.tools.list_ports.comports", side_effect=lambda: ports),
                patch.object(SerialManager, "_connect", _signalling_connect),
            ):
                result = reg.connect_all()
                assert connected_once.wait(timeout=2)
                name = result["new"][0]
                entry = reg.resolve(name)
                assert entry.connected is True

                reg.suspend(name)
                assert entry.suspended is True

                ports = []
                reg.connect_all()
                assert entry.suspended is True

                ports = [_port_info(replacement_path, "AUTO1")]
                reg.connect_all()
                assert name in reg.devices
                assert entry.suspended is True
                assert entry.connected is False
                external = serial.Serial(replacement_path, exclusive=True)
                external.close()

                assert reg.resume(name)["success"] is True
                assert entry.suspended is False
                assert entry.connected is True
        finally:
            reg.disconnect_all()
            for fd in (replacement_controller_fd, replacement_terminal_fd):
                with contextlib.suppress(OSError):
                    os.close(fd)

    def test_reconnect_does_not_bypass_suspend(self, pty_pair):
        _, _, terminal_path = pty_pair
        mgr = _make_pty_manager(terminal_path)
        try:
            assert mgr._connect() is True
            mgr.suspend()
            result = mgr.reconnect()
            assert result["success"] is False
            assert result["connected"] is False
            assert mgr.suspended is True
            assert mgr.is_connected is False
            external = serial.Serial(terminal_path, exclusive=True)
            external.close()
        finally:
            mgr.stop()
