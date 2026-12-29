"""A per-playback stereo output via the system bus, independent of desktop audio.

Only an owner-selected, already bonded BlueZ audio sink is eligible. No discovery,
pairing, default device, global volume changes, desktop session or shell commands.
"""

from __future__ import annotations

import hashlib
import os
import re
import select
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

_BLUEZ = "org.bluez"
_ALSA = "org.bluealsa"
_SINK = "0000110b-0000-1000-8000-00805f9b34fb"
_ADDRESS = re.compile(r"[0-9A-F]{2}(?::[0-9A-F]{2}){5}")


class SystemBus:
    """Use the same optional PyGObject installation as the radio decoder."""

    def __init__(self, deadline: float):
        from gi.repository import Gio, GLib

        self.gio, self.glib = Gio, GLib
        self.deadline = deadline
        self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)

    def _args(self, service, path, interface, method, params=None):
        remaining = int((self.deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError
        return (service, path, interface, method, params, None, self.gio.DBusCallFlags.NO_AUTO_START, remaining)

    def objects(self, service: str) -> dict:
        path = "/" if service == _BLUEZ else "/org/bluealsa"
        args = self._args(service, path, "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")
        return self.bus.call_sync(*args, None).unpack()[0]

    def connect(self, path: str) -> None:
        params = self.glib.Variant("(s)", (_SINK,))
        args = self._args(_BLUEZ, path, "org.bluez.Device1", "ConnectProfile", params)
        self.bus.call_sync(*args, None)

    def open(self, path: str) -> tuple[int, socket.socket]:
        args = self._args(_ALSA, path, "org.bluealsa.PCM1", "Open")
        reply, fds = self.bus.call_with_unix_fd_list_sync(*args, None, None)
        data, control = reply.unpack()
        if fds.get_length() != 2 or {data, control} != {0, 1}:
            raise OSError("Invalid Bluetooth transport")
        # get() duplicates the FD. The list still owns both original handles.
        with socket.socket(fileno=fds.get(control)) as channel:
            channel.settimeout(0.35)
            fd = fds.get(data)
            try:
                os.set_blocking(fd, False)
                return fd, channel.dup()
            except BaseException:
                os.close(fd)
                raise


@dataclass(frozen=True)
class _Speaker:
    token: str
    name: str
    path: str


def _speakers(bus: SystemBus) -> list[_Speaker]:
    objects = bus.objects(_BLUEZ)
    results = []
    for path, interfaces in objects.items():
        device = interfaces.get("org.bluez.Device1", {})
        adapter_path = device.get("Adapter")
        parent = objects.get(adapter_path, {})
        adapter = parent.get("org.bluez.Adapter1", {})
        address = device.get("Address", "")
        local = adapter.get("Address", "")
        if (device.get("Paired") is not True or device.get("Bonded") is not True
                or _SINK not in device.get("UUIDs", ()) or adapter.get("Powered") is not True
                or "org.bluez.Media1" not in parent or not _ADDRESS.fullmatch(address)
                or not _ADDRESS.fullmatch(local) or path != f"{adapter_path}/dev_{address.replace(':', '_')}"):
            continue
        # Bind the actual pair, not a mutable display name or a transient hci index.
        token = hashlib.sha256(f"{local}/{address}".encode()).hexdigest()[:32]
        label = device.get("Alias") or device.get("Name") or ""
        name = "".join(c for c in label if c.isprintable()).strip()[:60]
        if not name or address in name.upper().replace("-", ":"):
            name = "Bluetooth speaker"
        results.append(_Speaker(token, name, path))
    return results


def choices() -> dict:
    """Read only, and only on explicit owner request. Never take the speaker."""
    try:
        bus = SystemBus(time.monotonic() + 2)
        available = _speakers(bus)
        bus.objects(_ALSA)
    except Exception:
        return {"speakers": [], "notice": "Bluetooth audio needs BlueZ and BlueALSA on the robot host."}
    items = []
    for speaker in available:
        name = speaker.name
        if sum(other.name == name for other in available) > 1:
            name = f"{name} · {speaker.token[:4]}"
        items.append({"id": speaker.token, "name": name})
    return {"speakers": items, "notice": "" if items else "Pair a Bluetooth speaker on the robot host first."}


class StereoOutput:
    """The worker owns the exact BlueALSA socket pair for its lifetime."""

    def __init__(self, rate: int, fd: int, control: socket.socket):
        self.rate, self.fd, self.control = rate, fd, control

    def push(self, samples: np.ndarray, interrupted: Callable[[], bool]) -> None:
        data = memoryview((samples * 32767).astype("<i2")).cast("B")
        deadline = time.monotonic() + 0.5
        while data and not interrupted():
            if time.monotonic() >= deadline:
                raise TimeoutError
            try:
                written = os.write(self.fd, data)
            except BlockingIOError:
                select.select([], [self.fd], [], 0.02)
                continue
            if not written:
                raise BrokenPipeError
            data = data[written:]

    def clear(self) -> None:
        self.control.sendall(b"Drop")
        if self.control.recv(16) != b"OK":
            raise OSError("Bluetooth output did not confirm drop")

    def close(self) -> None:
        try:
            os.close(self.fd)
        finally:
            self.control.close()


def open_speaker(token: str, current: Callable[[], bool]) -> StereoOutput:
    """Connect just A2DP once, outside runtime locks. Never open a fallback sink."""
    deadline = time.monotonic() + 5.5
    bus = SystemBus(deadline)
    target, = [s for s in _speakers(bus) if s.token == token]
    requested = False
    while current() and time.monotonic() < deadline:
        pcms = bus.objects(_ALSA)
        for path, interfaces in pcms.items():
            pcm = interfaces.get("org.bluealsa.PCM1", {})
            if (pcm.get("Device") != target.path or pcm.get("Transport") != "A2DP-source"
                    or pcm.get("Mode") != "sink"):
                continue
            rate = pcm.get("Sampling")
            if pcm.get("Channels") != 2 or rate not in (44100, 48000) or pcm.get("Format") != 0x8210:
                raise OSError("Unsupported Bluetooth PCM")
            if target not in _speakers(bus) or not current():
                raise OSError("Speaker is no longer available")
            return StereoOutput(rate, *bus.open(path))
        if not requested and current():
            bus.connect(target.path)
            requested = True
        else:
            time.sleep(0.05)
    raise TimeoutError
