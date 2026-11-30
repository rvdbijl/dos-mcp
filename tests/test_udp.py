from __future__ import annotations

import threading
import zlib
from typing import Any

import pytest

from dos_mcp.agent_server import UdpAgentServer
from dos_mcp.backends.udp import AgentOperationError, UdpBackend
from dos_mcp.models import (
    Capabilities,
    Cursor,
    FileContents,
    FileReceipt,
    GraphicsScreen,
    KeyReceipt,
    MachineStatus,
    TextScreen,
)
from dos_mcp.protocol import OPEN_MODE_KEY, Opcode

KEY = bytes.fromhex("00112233445566778899aabbccddeeff")


class FakeBackend:
    def __init__(self, *, backend_name: str = "fake") -> None:
        self.backend_name = backend_name
        self.key_calls: list[dict[str, Any]] = []
        self.files = {"SOURCE.BIN": bytes(range(256)) * 10}
        self.upload_calls: list[dict[str, Any]] = []
        self.closed = False

    def get_status(self) -> MachineStatus:
        return MachineStatus(
            connected=True,
            phase="observe_ready",
            backend=self.backend_name,
            transport="memory",
            identity="fake-dos",
            operating_system="DOS 6.22",
            architecture="8088",
            agent_version="0.1",
            uptime_seconds=10,
        )

    def get_capabilities(self) -> Capabilities:
        return Capabilities(
            backend="fake",
            transport="memory",
            status=True,
            text_capture=True,
            graphics_capture=("VGA",),
            keyboard_injection="bios-queue",
            screen_columns=80,
            screen_rows=25,
            max_text_bytes=4096,
            max_keys_per_request=15,
            filesystem_read=True,
            filesystem_write=True,
        )

    def capture_screen(self) -> TextScreen:
        first = "C:\\>DIR".ljust(80)
        return TextScreen(
            columns=80,
            rows=25,
            text=(first,) + (" " * 80,) * 24,
            attributes=((7,) * 80,) * 25,
            cursor=Cursor(0, 7, True, 6, 7),
            generation=3,
            adapter="CGA",
            video_mode=3,
            active_page=0,
            code_page="CP437",
            blink_enabled=True,
        )

    def send_keys(
        self,
        *,
        text: str,
        keys: tuple[str, ...],
        inter_key_delay_ms: int,
        settle_ms: int,
    ) -> KeyReceipt:
        self.key_calls.append(
            {
                "text": text,
                "keys": keys,
                "inter_key_delay_ms": inter_key_delay_ms,
                "settle_ms": settle_ms,
            }
        )
        return KeyReceipt(len(text.encode("cp437")), len(keys), keys, 4)

    def capture_graphics(self) -> GraphicsScreen:
        data = bytes((index ^ (index >> 8)) & 0xFF for index in range(64000))
        return GraphicsScreen(
            adapter="VGA",
            video_mode=0x13,
            layout="packed-8bpp",
            width=320,
            height=200,
            planes=1,
            bytes_per_plane=len(data),
            data=data,
            crc32=zlib.crc32(data),
        )

    def download_file(self, *, path: str) -> FileContents:
        data = self.files[path]
        return FileContents(path, data, zlib.crc32(data))

    def upload_file(
        self,
        *,
        path: str,
        data: bytes,
        overwrite: bool,
    ) -> FileReceipt:
        self.upload_calls.append(
            {"path": path, "data": data, "overwrite": overwrite}
        )
        self.files[path] = data
        return FileReceipt(path, len(data), zlib.crc32(data))

    def close(self) -> None:
        self.closed = True


class RunningServer:
    def __init__(
        self,
        *,
        key: bytes = KEY,
        drop_first_response: bool = False,
        backend_name: str = "fake",
    ) -> None:
        self.backend = FakeBackend(backend_name=backend_name)
        self.server = UdpAgentServer(
            self.backend,
            key=key,
            bind=("127.0.0.1", 0),
            nonce_factory=lambda: 0x12345678,
            drop_first_response=drop_first_response,
        )
        self.stop = threading.Event()
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            args=(self.stop,),
            daemon=True,
        )

    def __enter__(self) -> RunningServer:
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop.set()
        self.thread.join(timeout=1)
        self.server.close()


def test_udp_backend_status_capabilities_and_fragmented_screen() -> None:
    with RunningServer() as running:
        backend = UdpBackend(target=running.server.address, key=KEY)
        try:
            status = backend.get_status()
            capabilities = backend.get_capabilities()
            screen = backend.capture_screen()
        finally:
            backend.close()

    assert status.connected is True
    assert status.transport == "packet-driver-udp"
    assert capabilities.text_capture is True
    assert capabilities.keyboard_injection == "bios-queue"
    assert screen.text[0].startswith("C:\\>DIR")
    assert screen.cursor.column == 7
    assert screen.adapter == "CGA"


def test_udp_backend_operates_with_public_open_mode_key() -> None:
    with RunningServer(key=OPEN_MODE_KEY) as running:
        backend = UdpBackend(target=running.server.address, key=OPEN_MODE_KEY)
        try:
            status = backend.get_status()
        finally:
            backend.close()

    assert status.connected is True


def test_udp_backend_graphics_and_binary_file_transfers() -> None:
    with RunningServer() as running:
        backend = UdpBackend(
            target=running.server.address,
            key=KEY,
            allow_file_read=True,
            allow_file_write=True,
        )
        upload = b"\x00\xffDOS" * 521
        try:
            graphics = backend.capture_graphics()
            downloaded = backend.download_file(path="SOURCE.BIN")
            receipt = backend.upload_file(
                path="TARGET.BIN",
                data=upload,
                overwrite=True,
            )
        finally:
            backend.close()

    assert graphics.video_mode == 0x13
    assert graphics.layout == "packed-8bpp"
    assert len(graphics.data) == 64000
    assert downloaded.data == bytes(range(256)) * 10
    assert receipt.size == len(upload)
    assert running.backend.files["TARGET.BIN"] == upload
    assert running.backend.upload_calls == [
        {"path": "TARGET.BIN", "data": upload, "overwrite": True}
    ]


def test_udp_retry_does_not_repeat_keyboard_mutation() -> None:
    with RunningServer(drop_first_response=True) as running:
        backend = UdpBackend(
            target=running.server.address,
            key=KEY,
            timeout=0.05,
            retries=2,
        )
        try:
            receipt = backend.send_keys(
                text="DIR",
                keys=("ENTER",),
                inter_key_delay_ms=5,
                settle_ms=100,
            )
        finally:
            backend.close()

    assert receipt.accepted_text_bytes == 3
    assert running.backend.key_calls == [
        {
            "text": "DIR",
            "keys": ("ENTER",),
            "inter_key_delay_ms": 5,
            "settle_ms": 100,
        }
    ]


def test_udp_backend_with_wrong_key_times_out() -> None:
    with RunningServer() as running:
        backend = UdpBackend(
            target=running.server.address,
            key=bytes(reversed(KEY)),
            timeout=0.03,
            retries=0,
        )
        try:
            with pytest.raises(TimeoutError, match="HELLO"):
                backend.get_status()
        finally:
            backend.close()


def test_udp_backend_renews_session_after_agent_restart() -> None:
    with RunningServer() as running:
        backend = UdpBackend(
            target=running.server.address,
            key=KEY,
            timeout=0.05,
            retries=1,
        )
        try:
            assert backend.get_status().connected is True
            # A restarted or reloaded agent forgets the session and silently
            # drops requests that carry the old session id.
            running.server._session = None
            status = backend.get_status()
        finally:
            backend.close()

    assert status.connected is True

def test_udp_backend_does_not_replay_a_key_after_lost_receipt(monkeypatch) -> None:
    with RunningServer() as running:
        backend = UdpBackend(target=running.server.address, key=KEY, timeout=0.05, retries=1)
        try:
            assert backend.get_status().connected
            session = running.server._session
            assert session is not None
            # Old-session retransmission must hit the agent's dedupe cache,
            # but neither copy of the receipt reaches the bridge.
            with monkeypatch.context() as patch:
                original_send = UdpAgentServer._send_response

                def drop_key_receipts(server, session, opcode, request_id, payload, **kwargs):
                    if opcode is Opcode.SEND_KEYS:
                        patch.setattr(server, "_drop_first_response", True)
                        patch.setattr(server, "_dropped_response", False)
                    original_send(server, session, opcode, request_id, payload, **kwargs)

                patch.setattr(UdpAgentServer, "_send_response", drop_key_receipts)
                patch.setattr(UdpAgentServer, "_send_cached", lambda *_: None)
                with pytest.raises(TimeoutError):
                    backend.send_keys(text="X", keys=(), inter_key_delay_ms=0, settle_ms=0)

            assert len(running.server.backend.key_calls) == 1
            assert running.server._session is session
            assert backend.get_status().connected
            assert running.server._session is not session
        finally:
            backend.close()

def test_old_udp_agent_rejects_entire_extended_key_batch() -> None:
    with RunningServer() as running:
        backend = UdpBackend(target=running.server.address, key=KEY)
        try:
            with pytest.raises(AgentOperationError, match="upgrade the DOS agent"):
                backend.send_keys(
                    text="partial", keys=("ENTER", "ALT_F"),
                    inter_key_delay_ms=0, settle_ms=0,
                )
            assert running.backend.key_calls == []
            receipt = backend.send_keys(
                text="legacy", keys=("CTRL_C", "CTRL_D"), inter_key_delay_ms=0, settle_ms=0,
            )
            assert receipt.keys == ("CTRL_C", "CTRL_D")
        finally:
            backend.close()


def test_updated_udp_agent_accepts_extended_key_batch() -> None:
    with RunningServer(backend_name="linux-terminal") as running:
        backend = UdpBackend(target=running.server.address, key=KEY)
        try:
            receipt = backend.send_keys(
                text="", keys=("ENTER", "ALT_F12", "CTRL_A"),
                inter_key_delay_ms=0, settle_ms=0,
            )
            assert receipt.keys == ("ENTER", "ALT_F12", "CTRL_A")
        finally:
            backend.close()
