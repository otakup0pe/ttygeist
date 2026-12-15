import codecs
import contextlib
import errno
import logging
import os
import queue
import threading
import time
from collections.abc import Callable

import serial
from serial.serialutil import SerialException

from ttygeist.buffer_manager import BufferManager

logger = logging.getLogger(__name__)


class SerialManager:
    """Manages serial port connection with automatic reconnection.

    Provides both line-buffered storage (via BufferManager) and a raw byte
    streaming facility for interactive terminal use.
    """

    def __init__(
        self,
        port: str,
        baudrate: int,
        bytesize: int,
        parity: str,
        stopbits: float,
        timeout: float,
        write_timeout: float,
        dtr: bool,
        rts: bool,
        reconnect_delay: float,
        max_reconnect_delay: float,
        reconnect_backoff_multiplier: float,
        buffer_manager: BufferManager,
        exclusive: bool = True,
        suspended: bool = False,
        on_suspend_change: Callable[[bool], None] | None = None,
    ):
        """Initialize serial manager."""
        self.port = port
        self.baudrate = baudrate
        self.bytesize = bytesize
        self.parity = parity
        self.stopbits = stopbits
        self.timeout = timeout
        self.write_timeout = write_timeout
        self.dtr = dtr
        self.rts = rts
        self.reconnect_delay = reconnect_delay
        self.max_reconnect_delay = max_reconnect_delay
        self.reconnect_backoff_multiplier = reconnect_backoff_multiplier

        self.buffer_manager = buffer_manager
        self.serial_port: serial.Serial | None = None
        self.lock = threading.RLock()

        # State tracking
        self.is_connected = False
        self.is_running = False
        self.connection_start_time: float | None = None
        self.last_error: str | None = None
        self.error_count = 0
        self.reconnect_count = 0

        # Threads
        self.read_thread: threading.Thread | None = None
        self.monitor_thread: threading.Thread | None = None

        # Suspend flag: when True, monitor loop will not auto-reconnect.
        # Used to release the port for external tools (e.g. esptool).
        self._suspended = bool(suspended)
        self._on_suspend_change = on_suspend_change

        # OS-level exclusive ownership (pyserial POSIX flock)
        self.exclusive = exclusive
        self._exclusive_active = False

        # Raw stream listeners (each is a queue.Queue of bytes objects)
        self._raw_listeners: list[queue.Queue] = []
        self._raw_listeners_lock = threading.Lock()

    # ---------------------- Lifecycle ----------------------
    def start(self):
        if self.is_running:
            logger.warning("Serial manager already running")
            return
        self.is_running = True
        self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self.monitor_thread.start()
        logger.info(f"Serial manager started for port {self.port}")

    def stop(self):
        logger.info("Stopping serial manager...")
        with self.lock:
            self.is_running = False
            self.is_connected = False
        if self.monitor_thread and self.monitor_thread.is_alive():
            self.monitor_thread.join(timeout=5)
        if self.read_thread and self.read_thread.is_alive():
            self.read_thread.join(timeout=5)
        self._disconnect()
        logger.info("Serial manager stopped")

    # ---------------------- Raw listener management ----------------------
    def add_raw_listener(self) -> queue.Queue:
        """Register a raw byte stream listener.

        Returns a queue which will receive raw byte chunks as they are read.
        """
        q = queue.Queue(maxsize=1000)  # generous backlog
        with self._raw_listeners_lock:
            self._raw_listeners.append(q)
        return q

    def remove_raw_listener(self, q: queue.Queue):
        with self._raw_listeners_lock:
            if q in self._raw_listeners:
                self._raw_listeners.remove(q)
        # Drain queue to allow garbage collection
        with contextlib.suppress(queue.Empty):
            while True:
                q.get_nowait()

    def _broadcast_raw(self, data: bytes):
        if not data:
            return
        with self._raw_listeners_lock:
            listeners = list(self._raw_listeners)
        for q in listeners:
            try:
                q.put_nowait(data)
            except queue.Full:
                # Drop if listener is too slow
                logger.debug("Raw listener queue full; dropping chunk")

    # ---------------------- Connection handling ----------------------
    @staticmethod
    def _supports_exclusive_lock() -> bool:
        return os.name == "posix"

    @property
    def suspended(self) -> bool:
        return self._suspended

    def _apply_modem_lines(self, port: serial.Serial):
        """Apply configured DTR/RTS, tolerating drivers without modem ioctls.

        PTYs and some USB-serial drivers reject TIOCMBIS/TIOCMBIC with
        ENOTTY or EINVAL; data I/O still works on those descriptors.
        """
        for line, value in (("dtr", self.dtr), ("rts", self.rts)):
            try:
                setattr(port, line, value)
            except OSError as e:
                if e.errno not in (errno.ENOTTY, errno.EINVAL):
                    raise
                logger.debug(f"Modem line {line.upper()} unsupported on {self.port}: {e}")

    def _connect(self) -> bool:
        with self.lock:
            if self._suspended:
                logger.info(f"Not connecting to {self.port}: device is suspended")
                return False
            if self.serial_port and self.serial_port.is_open:
                self.is_connected = True
                return True
            self._disconnect_locked()

            if self.exclusive and not self._supports_exclusive_lock():
                self.last_error = f"Exclusive serial port locking is not supported on platform '{os.name}'"
                self.error_count += 1
                self.is_connected = False
                logger.error(f"Failed to connect to {self.port}: {self.last_error}")
                return False

            logger.info(f"Connecting to {self.port} at {self.baudrate} baud...")
            serial_kwargs = {
                "port": self.port,
                "baudrate": self.baudrate,
                "bytesize": self.bytesize,
                "parity": self.parity,
                "stopbits": self.stopbits,
                "timeout": self.timeout,
                "write_timeout": self.write_timeout,
                "dsrdtr": False,
                "rtscts": False,
            }
            if self._supports_exclusive_lock():
                serial_kwargs["exclusive"] = self.exclusive

            port = None
            try:
                port = serial.Serial(**serial_kwargs)
                self._apply_modem_lines(port)
            except (OSError, ValueError) as e:
                if port is not None:
                    with contextlib.suppress(OSError):
                        port.close()
                self.serial_port = None
                self.is_connected = False
                self._exclusive_active = False
                self.last_error = str(e)
                self.error_count += 1
                logger.error(f"Failed to connect to {self.port}: {e}")
                return False

            self.serial_port = port
            self._exclusive_active = self.exclusive
            self.is_connected = True
            self.connection_start_time = time.time()
            self.last_error = None
            logger.info(f"Connected to {self.port}")
            if self.read_thread and self.read_thread.is_alive():
                self.read_thread.join(timeout=2)
            self.read_thread = threading.Thread(target=self._read_loop, daemon=True)
            self.read_thread.start()
            return True

    def _disconnect(self):
        with self.lock:
            self._disconnect_locked()

    def _disconnect_locked(self):
        port = self.serial_port
        self.serial_port = None
        self.is_connected = False
        self._exclusive_active = False
        if port is not None:
            try:
                if port.is_open:
                    port.close()
                    logger.info(f"Disconnected from {self.port}")
            except OSError as e:
                logger.error(f"Error closing serial port: {e}")

    def _monitor_loop(self):
        current_delay = self.reconnect_delay
        while self.is_running:
            if self._suspended:
                time.sleep(1)
                continue
            if not self.is_connected:
                if self._connect():
                    current_delay = self.reconnect_delay
                    self.reconnect_count += 1
                elif self._suspended:
                    continue
                else:
                    logger.info(f"Retrying connection in {current_delay:.1f}s...")
                    time.sleep(current_delay)
                    current_delay = min(current_delay * self.reconnect_backoff_multiplier, self.max_reconnect_delay)
            else:
                with self.lock:
                    if self.serial_port and not self.serial_port.is_open:
                        logger.warning("Serial port closed unexpectedly")
                        self._disconnect_locked()
                time.sleep(1)

    # ---------------------- Reading & buffering ----------------------
    def _read_loop(self):
        logger.info("Read loop started")
        line_buffer = b""
        # UTF-8 decoder state to handle multi-byte sequences across chunks
        utf8_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        last_data_time = time.time()
        partial_line_timeout = 1.0
        connection_stable_time = time.time() + 0.5  # Grace period for device initialization

        while self.is_running and self.is_connected:
            try:
                with self.lock:
                    if not self.serial_port or not self.serial_port.is_open:
                        break
                    serial_port = self.serial_port
                chunk = serial_port.read(1)
                if chunk:
                    waiting = serial_port.in_waiting
                    if waiting > 0:
                        chunk += serial_port.read(waiting)

                    # Filter out garbage during initial connection
                    # Many devices send null bytes, initialization sequences, or garbage
                    # when first connecting. Wait for connection to stabilize.
                    current_time = time.time()
                    if current_time < connection_stable_time and all(
                        b == 0 or (b < 0x20 and b not in (0x08, 0x09, 0x0A, 0x0D, 0x1B)) for b in chunk
                    ):
                        # During grace period, filter out garbage bytes
                        # Keep printable ASCII, common control chars, and valid UTF-8
                        logger.debug(f"Filtered {len(chunk)} garbage bytes during connection init")
                        continue

                    # Broadcast raw chunk BEFORE line parsing
                    self._broadcast_raw(chunk)
                    line_buffer += chunk
                    last_data_time = current_time

                    # Process complete lines
                    while b"\n" in line_buffer or b"\r" in line_buffer:
                        if b"\r\n" in line_buffer:
                            line, line_buffer = line_buffer.split(b"\r\n", 1)
                        elif b"\n" in line_buffer:
                            line, line_buffer = line_buffer.split(b"\n", 1)
                        elif b"\r" in line_buffer:
                            line, line_buffer = line_buffer.split(b"\r", 1)
                        else:
                            break
                        if line:
                            try:
                                # Use incremental decoder for proper multi-byte UTF-8 handling
                                decoded = utf8_decoder.decode(line, final=False)
                                if decoded:
                                    # Strip any remaining control characters except common ones
                                    decoded = "".join(
                                        c for c in decoded if c >= " " or c in "\t\n\r\x1b" or ord(c) >= 0x80
                                    )
                                    if decoded:
                                        self.buffer_manager.append(decoded)
                                        logger.debug(f"Buffered line: {decoded[:100]}")
                            except UnicodeError as e:
                                logger.error(f"Error decoding serial data: {e}")
                else:
                    # No data; defensive throttle in case the driver returns
                    # immediately from read() despite the configured timeout.
                    time.sleep(0.01)
                    # Handle partial line flush
                    current_time = time.time()
                    if line_buffer and (current_time - last_data_time) > partial_line_timeout:
                        # Partial line timeout reached. We do NOT rebroadcast raw data here
                        # to avoid duplicating prompts or static fragments (e.g. CircuitPython '>>> ').
                        # Raw bytes were already streamed incrementally when first read.
                        try:
                            # Flush any remaining bytes in the decoder
                            decoded = utf8_decoder.decode(line_buffer, final=True)
                            # Reset decoder for next sequence
                            utf8_decoder.reset()
                            if decoded:
                                # Strip control characters
                                decoded = "".join(c for c in decoded if c >= " " or c in "\t\n\r\x1b" or ord(c) >= 0x80)
                                if decoded:
                                    self.buffer_manager.append(decoded)
                                    logger.debug(f"Buffered partial line (no raw re-broadcast): {decoded[:100]}")
                        except UnicodeError as e:
                            logger.error(f"Error decoding partial line: {e}")
                            # Reset decoder on error
                            utf8_decoder.reset()
                        line_buffer = b""
                        last_data_time = current_time
            except SerialException as e:
                if not self.is_running or not serial_port.is_open:
                    break
                logger.error(f"Serial read error: {e}")
                with self.lock:
                    self.last_error = str(e)
                    self.error_count += 1
                self._disconnect()
                break
            except (OSError, ValueError, TypeError) as e:
                # pyserial's POSIX read() dereferences self.fd again after
                # select(); a concurrent suspend/stop close sets fd=None.
                if not self.is_running or not self.is_connected or not serial_port.is_open:
                    break
                logger.error(f"Unexpected error in read loop: {e}")
                with self.lock:
                    self.last_error = str(e)
                    self.error_count += 1
                self._disconnect()
                break
        logger.info("Read loop stopped")

    # ---------------------- Writing ----------------------
    def write(self, data: str, add_newline: bool = True) -> dict:
        if not self.is_connected:
            return {"success": False, "error": "Not connected", "bytes_written": 0}
        try:
            with self.lock:
                if not self.serial_port or not self.serial_port.is_open:
                    return {"success": False, "error": "Serial port not open", "bytes_written": 0}
                write_data = data
                if add_newline and not write_data.endswith("\n") and not write_data.endswith("\r\n"):
                    write_data += "\r\n"
                bytes_written = self.serial_port.write(write_data.encode("utf-8"))
                self.serial_port.flush()
                return {"success": True, "bytes_written": bytes_written, "data_sent": write_data}
        except SerialException as e:
            self.last_error = str(e)
            self.error_count += 1
            logger.error(f"Serial write error: {e}")
            self._disconnect_locked()
            return {"success": False, "error": str(e), "bytes_written": 0}
        except (OSError, UnicodeError) as e:
            self.last_error = str(e)
            self.error_count += 1
            logger.error(f"Write error: {e}")
            return {"success": False, "error": str(e), "bytes_written": 0}

    # ---------------------- Reconnect & Status ----------------------
    def suspend(self) -> dict:
        """Release serial port for external tool use (e.g. esptool flash).

        Sets a flag that prevents the monitor loop from auto-reconnecting,
        then disconnects the port. The MCP server stays running and the
        buffer is preserved. Call resume() to re-acquire the port.
        """
        with self.lock:
            already = self._suspended
            if not already:
                logger.info("Suspending serial port for external tool use")
            self._suspended = True
            self.is_connected = False
            reader = self.read_thread
        # Wait for an in-flight read/select to drop its kernel reference to the
        # open file description so closing the fd releases flock before return.
        if reader is not None and reader.is_alive() and reader is not threading.current_thread():
            reader.join(timeout=5)
        with self.lock:
            self._disconnect_locked()
        if not already and self._on_suspend_change is not None:
            self._on_suspend_change(True)
        return {"success": True, "already_suspended": already, "connected": False}

    def resume(self) -> dict:
        """Re-acquire serial port after external tool use.

        Clears the suspend flag and reconnects immediately.
        """
        with self.lock:
            if not self._suspended:
                return {"success": True, "already_resumed": True, "connected": self.is_connected}
            logger.info("Resuming serial port after external tool use")
            self._suspended = False
        if self._on_suspend_change is not None:
            self._on_suspend_change(False)
        success = self._connect()
        return {"success": success, "connected": self.is_connected, "error": self.last_error if not success else None}

    def reconnect(self) -> dict:
        with self.lock:
            if self._suspended:
                return {
                    "success": False,
                    "connected": False,
                    "error": "Device is suspended; resume before reconnecting",
                }
            self._disconnect_locked()
        logger.info("Manual reconnection requested")
        time.sleep(0.5)
        success = self._connect()
        return {"success": success, "connected": self.is_connected, "error": self.last_error if not success else None}

    def get_status(self) -> dict:
        with self.lock:
            uptime = None
            if self.connection_start_time:
                uptime = round(time.time() - self.connection_start_time, 2)
            return {
                "connected": self.is_connected,
                "suspended": self._suspended,
                "exclusive": self._exclusive_active,
                "port": self.port,
                "baudrate": self.baudrate,
                "bytesize": self.bytesize,
                "parity": self.parity,
                "stopbits": self.stopbits,
                "uptime_seconds": uptime,
                "error_count": self.error_count,
                "reconnect_count": self.reconnect_count,
                "last_error": self.last_error,
            }
