import logging
from typing import Optional
from .bluetoothcoordinator import BluetoothCoordinator
from .deviceevidence import BluetoothDeviceEvidence

logger = logging.getLogger(__name__)

# The default time in seconds bumble is given to establish a connection.
DEFAULT_CONNECT_TIMEOUT = 10.0

# The extra time in seconds the caller waits beyond the connect timeout, so bumble's own timeout (which
# cancels the pending connection on the controller) fires before the coordinator stops waiting.
CONNECT_WAIT_MARGIN = 5.0

class BluetoothDevice:
    """
    Represents a specific Bluetooth device.
    """
    def __init__(self, address: str, coordinator: BluetoothCoordinator):
        self.address = address
        self.coordinator = coordinator
        self.connection = None
        self._evidence: Optional[BluetoothDeviceEvidence] = None

    @property
    def evidence(self) -> Optional[BluetoothDeviceEvidence]:
        return self._evidence

    def update_evidence(self, evidence: BluetoothDeviceEvidence):
        """
        Updates the key evidence for the device (RSSI, name, etc.)
        """
        self._evidence = evidence

    def connect(self, timeout: float = DEFAULT_CONNECT_TIMEOUT):
        """
        Connects to the device.

        :param timeout: The time in seconds bumble is given to establish the connection; the
                        coordinator waits slightly longer than this for the result.

        :returns: The connection.
        """
        logger.info(f"Connecting to device {self.address}")
        # Execute the connection on the coordinator's loop
        self.connection = self.coordinator.submit_coroutine(self._async_connect(timeout=timeout),
                                                            timeout=timeout + CONNECT_WAIT_MARGIN)
        logger.info(f"Connected to {self.address}")
        return self.connection

    async def _async_connect(self, timeout: float = DEFAULT_CONNECT_TIMEOUT):
        if not self.coordinator.device:
             raise RuntimeError("Coordinator not initialized. Call startup() on coordinator first.")
        return await self.coordinator.device.connect(self.address, timeout=timeout)

    def disconnect(self):
        """
        Disconnects from the device.
        """
        if self.connection:
            logger.info(f"Disconnecting from {self.address}")
            self.coordinator.submit_coroutine(self._async_disconnect())
            self.connection = None

    async def _async_disconnect(self):
        if self.connection:
            await self.connection.disconnect()

    def pair(self):
        """
        Pairs with the device.
        """
        logger.info(f"Pairing with {self.address}")
        self.coordinator.submit_coroutine(self._async_pair())

    async def _async_pair(self):
        if not self.connection:
            # Capture the connection: _async_connect() returns it but does not
            # assign self.connection (only the sync connect() wrapper does), so
            # without this the pair() call below dereferences None.
            self.connection = await self._async_connect()
        await self.connection.pair()
