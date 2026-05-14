#!/usr/bin/env python3
"""
reMarkable Mouse - Virtual absolute pointer driven by a reMarkable tablet.

Connects to a reMarkable tablet over SSH, reads the pen digitizer, and feeds a
virtual absolute pointer device into the Linux desktop. The device is the same
shape as a QEMU/VirtualBox "usb-tablet" (absolute X/Y + mouse buttons), which
Wayland and X11 both treat reliably as a cursor. Because it is absolute, the
cursor maps 1:1 to the tablet surface with no pointer acceleration - which
makes it usable for drawing.

Highlights:
- One multiplexed SSH connection per session (password entered once).
- Stops `xochitl` on the tablet while running, restarts it on exit.
- Batches pen samples per SYN_REPORT for clean, jitter-free cursor updates.
- Absolute X/Y; pen touch = left click, pen-button + touch = right click.
- Buffered SSH reads for low overhead at high sample rates.
- Auto-reconnect if the stream drops; graceful Ctrl+C shutdown.

Requirements:
- Linux with Wayland or X11 (tested on Ubuntu).
- python3-evdev  (sudo apt install python3-evdev)
- SSH access to the reMarkable; run this script with sudo (needs /dev/uinput).

Usage:
    sudo python3 remarkable_mouse.py [--host root@10.11.99.1] [--rotate 90]
                                     [--stretch] [--area 0.6] [--smoothing 0.5]
                                     [--no-xochitl] [-v]
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import signal
import struct
import subprocess
import sys
from typing import Optional, Tuple

try:
    from evdev import AbsInfo, UInput, ecodes
except ImportError:
    print("ERROR: python3-evdev is required. Install with:")
    print("    sudo apt install python3-evdev")
    sys.exit(1)


log = logging.getLogger("remarkable_mouse")

# Linux input_event layout on the reMarkable (32-bit userspace):
#   struct timeval { long tv_sec; long tv_usec; }  -> 2 x 4 bytes
#   __u16 type; __u16 code; __s32 value
_EVENT_FORMAT = "<llHHi"
_EVENT_SIZE = struct.calcsize(_EVENT_FORMAT)  # 16

# evdev type/code constants used by the pen digitizer.
_EV_SYN = 0x00
_EV_KEY = 0x01
_EV_ABS = 0x03
_SYN_REPORT = 0x00
_ABS_X = 0x00
_ABS_Y = 0x01
_ABS_PRESSURE = 0x18
_BTN_STYLUS = 0x14B  # 331

# reMarkable pen digitizer resolution (identical for rM1 and rM2).
RM_WIDTH = 15725
RM_HEIGHT = 20967

_DEVICE_PATH = {1: "/dev/input/event0", 2: "/dev/input/event1"}


class SSHSession:
    """A single multiplexed SSH connection to the reMarkable.

    Opens one ControlMaster connection - the user types the password once - and
    every later command or stream reuses the shared socket without
    re-authenticating.
    """

    def __init__(self, host: str, connect_timeout: int = 5) -> None:
        self.host = host
        self.connect_timeout = connect_timeout
        safe_host = re.sub(r"[^A-Za-z0-9]", "_", host)
        self.control_path = f"/tmp/rm-mouse-{os.getuid()}-{safe_host}.sock"
        self._master_open = False

    def _base_opts(self) -> list[str]:
        return [
            "-o", f"ControlPath={self.control_path}",
            "-o", f"ConnectTimeout={self.connect_timeout}",
            "-o", "StrictHostKeyChecking=no",
        ]

    def open(self) -> None:
        """Open the master connection.

        Runs synchronously with inherited stdio so the password prompt reaches
        the terminal. `-f` makes ssh background itself after authentication.
        """
        # Drop any previous master / stale socket first.
        subprocess.run(
            ["ssh", "-O", "exit", *self._base_opts(), self.host],
            capture_output=True,
        )
        if os.path.exists(self.control_path):
            try:
                os.unlink(self.control_path)
            except OSError:
                pass

        log.info("Connecting to %s (enter the tablet password if prompted)...", self.host)
        cmd = [
            "ssh", "-M", "-N", "-f",
            *self._base_opts(),
            "-o", "ControlPersist=30",
            "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=3",
            self.host,
        ]
        result = subprocess.run(cmd)
        if result.returncode != 0:
            raise ConnectionError(f"Failed to open SSH connection to {self.host}")

        check = subprocess.run(
            ["ssh", "-O", "check", *self._base_opts(), self.host],
            capture_output=True,
        )
        if check.returncode != 0:
            raise ConnectionError(f"SSH master connection to {self.host} is not alive")

        self._master_open = True
        log.info("SSH connection established (shared for the whole session).")

    def run(self, remote_cmd: str, timeout: int = 10) -> subprocess.CompletedProcess:
        """Run a one-shot command over the shared connection (no password)."""
        return subprocess.run(
            ["ssh", *self._base_opts(), self.host, remote_cmd],
            capture_output=True, text=True, timeout=timeout,
        )

    async def stream(self, remote_cmd: str) -> asyncio.subprocess.Process:
        """Start a long-running remote command; caller reads its stdout."""
        return await asyncio.create_subprocess_exec(
            "ssh", *self._base_opts(), self.host, remote_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    def close(self) -> None:
        """Tear down the master connection."""
        if not self._master_open:
            return
        subprocess.run(
            ["ssh", "-O", "exit", *self._base_opts(), self.host],
            capture_output=True,
        )
        self._master_open = False
        log.info("SSH connection closed.")


class RemarkableMouse:
    """Reads the reMarkable pen and drives a virtual absolute pointer device."""

    def __init__(
        self,
        host: str,
        remarkable_version: int = 2,
        rotate: int = 180,
        stretch: bool = False,
        area: float = 1.0,
        manage_xochitl: bool = True,
        smoothing: float = 0.0,
    ) -> None:
        if remarkable_version not in _DEVICE_PATH:
            raise ValueError(
                f"Invalid reMarkable version: {remarkable_version}. Supported: 1, 2"
            )
        if rotate not in (0, 90, 180, 270):
            raise ValueError(f"Invalid rotation: {rotate}. Supported: 0, 90, 180, 270")
        if not 0.0 < area <= 1.0:
            raise ValueError(f"Invalid area: {area}. Must be in (0.0, 1.0]")
        self.device_path = _DEVICE_PATH[remarkable_version]
        self.rotate = rotate
        self.stretch = stretch
        self.area = area
        self.manage_xochitl = manage_xochitl
        self.smoothing = smoothing

        self.ssh = SSHSession(host)
        self.uinput: Optional[UInput] = None

        self.screen_width = 1920
        self.screen_height = 1080
        # Filled in by _compute_mapping(): logical tablet size after rotation,
        # the active-area origin, per-axis scale, and centering offsets.
        self._logical_w = RM_WIDTH
        self._logical_h = RM_HEIGHT
        self._area_x0 = 0.0
        self._area_y0 = 0.0
        self._scale_x = 1.0
        self._scale_y = 1.0
        self._offset_x = 0.0
        self._offset_y = 0.0

        # Pen state, accumulated between SYN_REPORT events.
        self.x = 0
        self.y = 0
        self.pressure = 0
        self.stylus_button = False

        # Emitted state, used to send button transitions only on change.
        self._button_down = False
        self._held_button = ecodes.BTN_LEFT

        # EMA smoothing state (screen-space).
        self._sx_f: Optional[float] = None
        self._sy_f: Optional[float] = None

        self._xochitl_stopped = False
        self._stop: Optional[asyncio.Event] = None

    # -- setup / teardown ---------------------------------------------------

    def setup(self) -> None:
        """Open SSH, stop xochitl, and create the virtual device."""
        self.ssh.open()
        if self.manage_xochitl:
            log.info("Stopping xochitl on the reMarkable...")
            result = self.ssh.run("systemctl stop xochitl")
            if result.returncode != 0:
                log.warning("Could not stop xochitl: %s", result.stderr.strip())
            else:
                self._xochitl_stopped = True
        self._create_virtual_device()

    def teardown(self) -> None:
        """Close the virtual device, restart xochitl, and close SSH."""
        if self.uinput is not None:
            try:
                self.uinput.write(_EV_KEY, ecodes.BTN_LEFT, 0)
                self.uinput.write(_EV_KEY, ecodes.BTN_RIGHT, 0)
                self.uinput.syn()
            except Exception:
                pass
            self.uinput.close()
            self.uinput = None
            log.info("Virtual device closed.")

        if self._xochitl_stopped:
            log.info("Restarting xochitl on the reMarkable...")
            try:
                result = self.ssh.run("systemctl start xochitl")
                if result.returncode != 0:
                    log.warning("Could not restart xochitl: %s", result.stderr.strip())
            except Exception as exc:
                log.warning("Could not restart xochitl: %s", exc)
            self._xochitl_stopped = False

        self.ssh.close()

    def _detect_screen_resolution(self) -> Tuple[int, int]:
        """Detect screen resolution via xrandr (works on X11 and XWayland)."""
        try:
            result = subprocess.run(
                ["xrandr", "--current"], capture_output=True, text=True, timeout=5
            )
            for line in result.stdout.splitlines():
                if "*" in line and "+" in line:
                    width, height = map(int, line.split()[0].split("x"))
                    log.debug("Detected screen resolution: %dx%d", width, height)
                    return width, height
        except Exception as exc:
            log.debug("Could not detect screen resolution: %s", exc)
        log.debug("Using default resolution: %dx%d", self.screen_width, self.screen_height)
        return self.screen_width, self.screen_height

    def _compute_mapping(self) -> None:
        """Compute the transform from the tablet active area to the screen."""
        # After a 90/270 rotation the tablet's width and height swap.
        if self.rotate in (90, 270):
            self._logical_w, self._logical_h = RM_HEIGHT, RM_WIDTH
        else:
            self._logical_w, self._logical_h = RM_WIDTH, RM_HEIGHT

        # Active area: a centered sub-rectangle of the tablet. Using less than
        # the full surface means a smaller hand movement covers the whole screen.
        area_w = self._logical_w * self.area
        area_h = self._logical_h * self.area
        self._area_x0 = (self._logical_w - area_w) / 2
        self._area_y0 = (self._logical_h - area_h) / 2

        if self.stretch:
            # Fill the whole screen; aspect ratio is not preserved.
            self._scale_x = self.screen_width / area_w
            self._scale_y = self.screen_height / area_h
            self._offset_x = 0.0
            self._offset_y = 0.0
        else:
            # Uniform scale, centered (letterboxed) on the screen.
            scale = min(self.screen_width / area_w, self.screen_height / area_h)
            self._scale_x = self._scale_y = scale
            self._offset_x = (self.screen_width - area_w * scale) / 2
            self._offset_y = (self.screen_height - area_h * scale) / 2

        log.debug(
            "Mapping: rotate=%d stretch=%s area=%.2f -> tablet rect %dx%d at (%d, %d)",
            self.rotate, self.stretch, self.area,
            int(area_w), int(area_h), int(self._area_x0), int(self._area_y0),
        )

    def _create_virtual_device(self) -> None:
        """Create the virtual absolute pointer (QEMU usb-tablet shape)."""
        self.screen_width, self.screen_height = self._detect_screen_resolution()
        self._compute_mapping()

        # Absolute X/Y plus mouse buttons, with no BTN_TOOL_* keys: libinput
        # classifies this as an absolute pointer (not a tablet), so Wayland
        # compositors move the cursor with it without any per-device mapping.
        capabilities = {
            _EV_KEY: [ecodes.BTN_LEFT, ecodes.BTN_RIGHT, ecodes.BTN_MIDDLE],
            _EV_ABS: [
                (ecodes.ABS_X, AbsInfo(0, 0, self.screen_width - 1, 0, 0, 0)),
                (ecodes.ABS_Y, AbsInfo(0, 0, self.screen_height - 1, 0, 0, 0)),
            ],
        }
        try:
            self.uinput = UInput(
                capabilities,
                name="reMarkable Virtual Mouse",
                vendor=0x1234,
                product=0x5678,
                version=0x0001,
                bustype=ecodes.BUS_VIRTUAL,
            )
        except Exception as exc:
            log.error("Failed to create virtual device: %s", exc)
            log.error("Check that you are running as root and /dev/uinput exists.")
            raise

        log.info("Virtual absolute pointer created: %s", self.uinput.device.path)

    # -- coordinate mapping -------------------------------------------------

    def _map_coordinates(self, rm_x: int, rm_y: int) -> Tuple[int, int]:
        """Map reMarkable digitizer coordinates to screen pixels.

        Rotate the raw point into the logical orientation, shift it relative to
        the active-area origin, then scale and offset it onto the screen.
        """
        if self.rotate == 0:
            lx, ly = rm_x, rm_y
        elif self.rotate == 90:
            lx, ly = RM_HEIGHT - rm_y, rm_x
        elif self.rotate == 180:
            lx, ly = RM_WIDTH - rm_x, RM_HEIGHT - rm_y
        else:  # 270
            lx, ly = rm_y, RM_WIDTH - rm_x

        sx = int((lx - self._area_x0) * self._scale_x + self._offset_x)
        sy = int((ly - self._area_y0) * self._scale_y + self._offset_y)
        sx = max(0, min(sx, self.screen_width - 1))
        sy = max(0, min(sy, self.screen_height - 1))
        return sx, sy

    def _apply_smoothing(self, sx: int, sy: int) -> Tuple[int, int]:
        """Exponential moving average to damp digitizer jitter (opt-in)."""
        a = self.smoothing
        if self._sx_f is None:
            self._sx_f, self._sy_f = float(sx), float(sy)
        else:
            self._sx_f = a * self._sx_f + (1.0 - a) * sx
            self._sy_f = a * self._sy_f + (1.0 - a) * sy
        return int(round(self._sx_f)), int(round(self._sy_f))

    # -- event handling -----------------------------------------------------

    def _handle_event(self, etype: int, ecode: int, evalue: int) -> None:
        """Accumulate one input event; emit a pointer update on SYN_REPORT."""
        if etype == _EV_ABS:
            if ecode == _ABS_X:
                self.x = evalue
            elif ecode == _ABS_Y:
                self.y = evalue
            elif ecode == _ABS_PRESSURE:
                self.pressure = evalue
        elif etype == _EV_KEY:
            if ecode == _BTN_STYLUS:
                self.stylus_button = evalue == 1
        elif etype == _EV_SYN and ecode == _SYN_REPORT:
            self._emit()

    def _emit(self) -> None:
        """Emit exactly one batched pointer update (called per SYN_REPORT)."""
        ui = self.uinput
        if ui is None:
            return

        sx, sy = self._map_coordinates(self.x, self.y)
        if self.smoothing > 0.0:
            sx, sy = self._apply_smoothing(sx, sy)

        ui.write(_EV_ABS, ecodes.ABS_X, sx)
        ui.write(_EV_ABS, ecodes.ABS_Y, sy)

        # Pen touching the surface = button press. The pen-side button held
        # at touch-down turns it into a right click. The button held when the
        # click started is the one released, even if the side button changes
        # mid-stroke.
        touching = self.pressure > 0
        if touching and not self._button_down:
            self._held_button = (
                ecodes.BTN_RIGHT if self.stylus_button else ecodes.BTN_LEFT
            )
            ui.write(_EV_KEY, self._held_button, 1)
            self._button_down = True
            log.debug(
                "Pen DOWN (%s) at (%d, %d)",
                "right" if self.stylus_button else "left", sx, sy,
            )
        elif not touching and self._button_down:
            ui.write(_EV_KEY, self._held_button, 0)
            self._button_down = False
            log.debug("Pen UP at (%d, %d)", sx, sy)

        ui.syn()

    async def _process_stream(self, proc: asyncio.subprocess.Process) -> None:
        """Read the SSH stdout stream and dispatch complete input events."""
        assert proc.stdout is not None
        buf = bytearray()
        while not self._stop.is_set():
            try:
                chunk = await asyncio.wait_for(proc.stdout.read(4096), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            if not chunk:
                if self._stop.is_set():
                    # Expected: we asked the stream to stop.
                    break
                log.warning("reMarkable closed the connection.")
                if proc.stderr is not None:
                    try:
                        raw = await asyncio.wait_for(proc.stderr.read(), timeout=1.0)
                        err = raw.decode(errors="replace").strip()
                        if err:
                            log.warning("Remote stderr: %s", err)
                    except asyncio.TimeoutError:
                        pass
                break

            buf.extend(chunk)
            usable = len(buf) - (len(buf) % _EVENT_SIZE)
            for offset in range(0, usable, _EVENT_SIZE):
                etype, ecode, evalue = struct.unpack_from(
                    _EVENT_FORMAT, buf, offset
                )[2:]
                self._handle_event(etype, ecode, evalue)
            del buf[:usable]

    # -- main loop ----------------------------------------------------------

    def _request_stop(self) -> None:
        if self._stop is not None and not self._stop.is_set():
            log.info("Shutting down...")
            self._stop.set()

    async def stream_forever(self) -> None:
        """Stream pen input, reconnecting automatically until asked to stop."""
        self._stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._request_stop)

        remote_cmd = f"cat {self.device_path}"
        while not self._stop.is_set():
            proc = await self.ssh.stream(remote_cmd)
            log.info("Streaming pen input - move the stylus. Press Ctrl+C to stop.")
            try:
                await self._process_stream(proc)
            finally:
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()

            if self._stop.is_set():
                break
            log.info("Stream ended; reconnecting in 2s...")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="reMarkable Mouse - virtual absolute pointer from a reMarkable tablet"
    )
    parser.add_argument(
        "--host", default="root@10.11.99.1",
        help="reMarkable SSH host (default: root@10.11.99.1)",
    )
    parser.add_argument(
        "--remarkable-version", type=int, choices=[1, 2], default=2,
        help="reMarkable version: 1 or 2 (default: 2)",
    )
    parser.add_argument(
        "--rotate", "-r", type=int, choices=[0, 90, 180, 270], default=180,
        help="Rotate the tablet mapping clockwise, in degrees (default: 180). "
             "Use 90 or 270 for landscape / Type Folio use.",
    )
    parser.add_argument(
        "--stretch", action="store_true",
        help="Stretch the tablet to fill the whole screen (ignores aspect ratio)",
    )
    parser.add_argument(
        "--area", type=float, default=1.0, metavar="FRACTION",
        help="Fraction of the tablet surface to use, centered (default: 1.0 = "
             "whole tablet; e.g. 0.5 = the middle half, so less hand movement)",
    )
    parser.add_argument(
        "--smoothing", type=float, default=0.0, metavar="FACTOR",
        help="EMA smoothing factor 0.0-0.95 (0 = off; higher = smoother but more lag)",
    )
    parser.add_argument(
        "--no-xochitl", action="store_true",
        help="Do not stop/start xochitl on the tablet while running",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true",
        help="Enable verbose (debug) output",
    )
    args = parser.parse_args()
    if not 0.0 <= args.smoothing < 1.0:
        parser.error("--smoothing must be in the range [0.0, 1.0)")
    if not 0.0 < args.area <= 1.0:
        parser.error("--area must be in the range (0.0, 1.0]")
    return args


def main() -> None:
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(message)s",
    )

    print("reMarkable Mouse - Virtual Mouse from reMarkable Tablet")
    print("===================================================================")

    if os.geteuid() != 0:
        log.warning(
            "Not running as root - creating the virtual device will likely fail. "
            "Re-run with sudo."
        )

    mouse = RemarkableMouse(
        host=args.host,
        remarkable_version=args.remarkable_version,
        rotate=args.rotate,
        stretch=args.stretch,
        area=args.area,
        manage_xochitl=not args.no_xochitl,
        smoothing=args.smoothing,
    )

    try:
        mouse.setup()
        asyncio.run(mouse.stream_forever())
    except KeyboardInterrupt:
        pass
    except (ConnectionError, OSError, ValueError) as exc:
        log.error("%s", exc)
        sys.exit(1)
    finally:
        mouse.teardown()


if __name__ == "__main__":
    main()
