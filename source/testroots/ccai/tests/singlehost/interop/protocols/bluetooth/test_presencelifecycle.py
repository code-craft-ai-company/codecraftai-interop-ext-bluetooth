"""
    Regression tests for the presence and coordinator lifecycle (MYT-148, MYT-553, MYT-554, MYT-730).

    The tests drive the real :class:`BluetoothCoordinator` (its own asyncio loop thread and
    ``submit_coroutine``) with a stand-in bumble device in place of the transport, so the
    threading between the caller, the presence lock and the loop thread is exercised for real;
    no radio, transport or controller is used.
"""

import asyncio
import concurrent.futures
import time

from typing import Any, Callable, Dict, List, Optional, Sequence

from bumble.core import InvalidStateError

from ccai.interop.bluetooth.bluetoothcoordinator import BluetoothCoordinator
from ccai.interop.bluetooth.bluetoothdevice import CONNECT_WAIT_MARGIN, DEFAULT_CONNECT_TIMEOUT, BluetoothDevice
from ccai.interop.bluetooth.bluetoothpresence import BluetoothPresence
from ccai.interop.bluetooth.bluetoothsearchwindow import BluetoothSearchWindowState

from ccai.testshared.bluetooth.advertisements import make_advertisement
from ccai.testshared.bluetooth.recordingcoordinator import RecordingBumbleDevice, RecordingCoordinator


TARGET_ADDRESS = "AA:BB:CC:DD:EE:FF"

# bumble keys public addresses with a type qualifier.
TARGET_KEY = TARGET_ADDRESS + "/P"


class ControllerModelDevice:
    """
        Stand-in for bumble's ``Device``, driven on the coordinator's loop thread.

        * ``start_scanning`` models the controller: with duplicate filtering it reports each
          advertiser once per scan session; without it the advertiser keeps being reported.
        * ``connect`` models bumble's LE connect: it never completes for an absent peer and
          refuses a second attempt while one is pending ('connection already pending').
    """

    def __init__(self, advertise: Sequence[str] = (), report_inside_start: bool = False,
                 stop_error: Optional[Exception] = None):
        """
            :param advertise: The addresses the modelled controller reports.
            :param report_inside_start: Report the advertisers on the loop thread before
                                        ``start_scanning`` returns.
            :param stop_error: An exception ``stop_scanning`` raises.
        """
        self.listeners: Dict[str, List[Callable[[Any], None]]] = {}
        self.advertise = list(advertise)
        self.report_inside_start = report_inside_start
        self.stop_error = stop_error
        self.filter_duplicates_requested: List[bool] = []
        self.le_connecting = False
        self._repeater = None
        return

    def on(self, event_name: str, listener: Callable[[Any], None]) -> None:
        self.listeners.setdefault(event_name, []).append(listener)
        return

    def _emit(self, address: str) -> None:
        for listener in self.listeners.get("advertisement", []):
            listener(make_advertisement(address))
        return

    async def start_scanning(self, filter_duplicates: bool = False, **kwargs) -> None:
        self.filter_duplicates_requested.append(filter_duplicates)
        if self.report_inside_start:
            # A report processed on the loop thread before the start coroutine resumes.
            for address in self.advertise:
                self._emit(address)
            return
        loop = asyncio.get_running_loop()
        for address in self.advertise:
            loop.call_later(0.05, self._emit, address)
        if not filter_duplicates:
            self._repeater = loop.create_task(self._repeat())
        return

    async def _repeat(self) -> None:
        while True:
            await asyncio.sleep(0.1)
            for address in self.advertise:
                self._emit(address)

    async def stop_scanning(self) -> None:
        if self._repeater is not None:
            self._repeater.cancel()
        if self.stop_error is not None:
            raise self.stop_error
        return

    async def connect(self, address: str, **kwargs) -> Any:
        if self.le_connecting:
            raise InvalidStateError("connection already pending")
        self.le_connecting = True
        try:
            await asyncio.sleep(3600)
        finally:
            self.le_connecting = False


class ModelledCoordinator(BluetoothCoordinator):
    """
        The real coordinator (loop thread, ``submit_coroutine``) with the transport replaced by a
        :class:`ControllerModelDevice`.
    """

    def __init__(self, model_device: ControllerModelDevice, wait_limit: Optional[float] = None):
        """
            :param model_device: The stand-in bumble device.
            :param wait_limit: When given, caps every ``submit_coroutine`` wait so a deadlock
                               fails fast instead of after the default ten seconds.
        """
        super().__init__(transport_address="model")
        self._model_device = model_device
        self._wait_limit = wait_limit
        return

    def submit_coroutine(self, coro, timeout=10.0):
        if self._wait_limit is not None:
            timeout = min(timeout, self._wait_limit)
        rtnval = super().submit_coroutine(coro, timeout=timeout)
        return rtnval

    async def _async_startup(self):
        self.device = self._model_device
        return

    async def _async_shutdown(self):
        self.device = None
        return


def test_window_finds_device_that_advertised_before_it_opened() -> None:
    """
        MYT-148: the presence scans without duplicate filtering, so a device already reported
        (and listed in ``discovered_devices``) is found by a search window opened afterwards.
    """
    model_device = ControllerModelDevice(advertise=[TARGET_ADDRESS])
    coordinator = ModelledCoordinator(model_device)
    presence = BluetoothPresence(coordinator)
    presence.start()
    try:
        time.sleep(0.3)
        if TARGET_KEY not in presence.discovered_devices:
            raise AssertionError("precondition: target not in the presence cache")

        window = presence.discover_devices(limit_to=[TARGET_ADDRESS], window_length=1.5, monitor_interval=0.1)
        window.wait(timeout=5)

        if model_device.filter_duplicates_requested != [False]:
            raise AssertionError("presence should scan without duplicate filtering, requested={}".format(
                model_device.filter_duplicates_requested))

        if window._window_state != BluetoothSearchWindowState.COMPLETED or not window.matching_devices:
            raise AssertionError("window state={} matching={}".format(window._window_state, window.matching_devices))
    finally:
        presence.stop()

    return


def test_timed_out_coroutine_is_cancelled() -> None:
    """
        MYT-553: when ``submit_coroutine`` times out, the coroutine is cancelled on the loop, so a
        later connect is not refused with 'connection already pending'.
    """
    model_device = ControllerModelDevice()
    coordinator = ModelledCoordinator(model_device)
    coordinator.startup()
    try:
        raised = None
        try:
            coordinator.submit_coroutine(coordinator.device.connect(TARGET_ADDRESS), timeout=0.2)
        except (TimeoutError, concurrent.futures.TimeoutError) as terr:
            raised = terr

        if raised is None:
            raise AssertionError("submit_coroutine() should raise a timeout")

        time.sleep(0.3)
        if model_device.le_connecting:
            raise AssertionError("the timed-out connect is still pending on the loop")
    finally:
        coordinator.shutdown()

    return


def test_device_connect_gives_bumble_a_timeout_inside_the_wait() -> None:
    """
        MYT-553: ``BluetoothDevice.connect`` passes its timeout to bumble's ``connect`` so bumble
        cancels the pending connection itself, and waits a little longer than that for the result.
    """
    bumble_device = RecordingBumbleDevice()
    coordinator = RecordingCoordinator(device=bumble_device)
    waits = []
    original_submit = coordinator.submit_coroutine

    def recording_submit(coro, timeout=10.0):
        waits.append(timeout)
        rtnval = original_submit(coro, timeout=timeout)
        return rtnval

    coordinator.submit_coroutine = recording_submit
    device = BluetoothDevice(TARGET_KEY, coordinator)

    device.connect()
    device.disconnect()
    device.connect(timeout=2.5)

    if bumble_device.connect_timeouts != [DEFAULT_CONNECT_TIMEOUT, 2.5]:
        raise AssertionError("bumble connect timeouts were {!r}".format(bumble_device.connect_timeouts))

    expected_waits = [DEFAULT_CONNECT_TIMEOUT + CONNECT_WAIT_MARGIN, 10.0, 2.5 + CONNECT_WAIT_MARGIN]
    if waits != expected_waits:
        raise AssertionError("coordinator waits were {!r}, expected {!r}".format(waits, expected_waits))

    return


def test_start_does_not_stall_when_a_report_arrives_during_start() -> None:
    """
        MYT-554: an advertisement dispatched on the loop thread while ``start()`` is starting the
        scan does not deadlock ``start()`` against the presence lock, and is not lost.
    """
    model_device = ControllerModelDevice(advertise=[TARGET_ADDRESS], report_inside_start=True)
    coordinator = ModelledCoordinator(model_device, wait_limit=2.0)
    presence = BluetoothPresence(coordinator)
    began = time.monotonic()
    try:
        try:
            presence.start()
        except (TimeoutError, concurrent.futures.TimeoutError):
            raise AssertionError("start() timed out after {:.1f}s; is_running={}".format(
                time.monotonic() - began, presence.is_running))

        if TARGET_KEY not in presence.discovered_devices:
            raise AssertionError("the report delivered during start() was lost")
    finally:
        presence.stop()

    return


def test_failed_scan_start_rolls_back_running() -> None:
    """
        MYT-554: when starting the scan fails, the error propagates, the presence is not left
        running and the coordinator is shut down (its loop thread ends).
    """
    model_device = ControllerModelDevice()

    async def failing_start(filter_duplicates: bool = False, **kwargs):
        raise RuntimeError("scan start refused")

    model_device.start_scanning = failing_start
    coordinator = ModelledCoordinator(model_device)
    presence = BluetoothPresence(coordinator)

    raised = None
    try:
        presence.start()
    except RuntimeError as rerr:
        raised = rerr
    finally:
        loop_thread = coordinator._loop_thread
        presence.stop()
        coordinator.shutdown()

    if raised is None:
        raise AssertionError("start() should propagate the scan start failure")

    if presence.is_running:
        raise AssertionError("presence reports running after the scan failed to start")

    if loop_thread is not None:
        raise AssertionError("the coordinator should have been shut down by the failed start()")

    return


def test_stop_shuts_coordinator_down_when_stop_scanning_fails() -> None:
    """
        MYT-730: ``stop()`` shuts the coordinator down (loop thread ends, loop closed) even when
        ``stop_scanning()`` fails.
    """
    model_device = ControllerModelDevice(stop_error=RuntimeError("controller gone"))
    coordinator = ModelledCoordinator(model_device)
    presence = BluetoothPresence(coordinator)
    presence.start()
    thread = coordinator._loop_thread
    loop = coordinator._loop
    presence.stop()
    try:
        if thread is not None and thread.is_alive():
            raise AssertionError("coordinator loop thread still alive after stop(); coordinator._running={}".format(
                coordinator._running))

        if coordinator._running is not False:
            raise AssertionError("coordinator should not report running after stop()")

        if loop.is_closed() is not True:
            raise AssertionError("coordinator loop should be closed once its thread has exited")
    finally:
        coordinator.shutdown()

    return
