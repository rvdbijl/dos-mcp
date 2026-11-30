"""Exercise RA-TSR through DOSBox-X, including file transfer and unload."""

from __future__ import annotations

import os
import socket
import time
from contextlib import suppress

from dos_mcp.backends.udp import AgentOperationError, UdpBackend
from dos_mcp.protocol import (
    GraphicsBeginResponse,
    MessageKind,
    Opcode,
    Packet,
    ResidentDiagnosticFlag,
    TransferEndRequest,
    derive_password_key,
)


def connect(deadline: float) -> UdpBackend:
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        backend = UdpBackend(
            target=("127.0.0.1", 21300),
            key=derive_password_key("dosbox-test"),
            timeout=1.0,
            retries=3,
            allow_file_read=True,
            allow_file_write=True,
        )
        try:
            backend.get_status()
            return backend
        except (OSError, TimeoutError) as exc:
            last_error = exc
            backend.close()
            time.sleep(0.1)
    raise RuntimeError("RA-TSR did not become ready") from last_error


def type_all(backend: UdpBackend, text: str, *, enter: bool = False) -> None:
    remaining = text
    stalled = 0
    while remaining:
        receipt = backend.send_keys(
            text=remaining,
            keys=(),
            inter_key_delay_ms=0,
            settle_ms=100,
        )
        if receipt.accepted_text_bytes == 0:
            stalled += 1
            if stalled == 10:
                raise AssertionError("BIOS keyboard queue did not accept input")
            time.sleep(0.1)
            continue
        stalled = 0
        remaining = remaining[receipt.accepted_text_bytes :]
    if enter:
        backend.send_keys(
            text="",
            keys=("ENTER",),
            inter_key_delay_ms=0,
            settle_ms=500,
        )


def check_memory(backend: UdpBackend, label: str) -> None:
    diagnostics = backend.get_resident_diagnostics()
    if diagnostics.version == 1:
        print(f"MEM {label}: legacy diagnostics")
        return
    if diagnostics.version != 2:
        raise AssertionError("unsupported resident memory diagnostics")
    if diagnostics.stack_size != int(os.environ.get("EXPECTED_STACK_SIZE", "32768")):
        raise AssertionError(f"unexpected private stack capacity: {diagnostics.stack_size}")
    if not 0 < diagnostics.stack_used < diagnostics.stack_size - 32:
        raise AssertionError("private stack high-water mark is outside the safe range")
    print(
        f"MEM {label}: {diagnostics.resident_paragraphs * 16} bytes resident, "
        f"stack {diagnostics.stack_used}/{diagnostics.stack_size}, "
        f"workspace {diagnostics.workspace_size}"
    )


def send_invalid_deferred_packet(backend: UdpBackend) -> None:
    """Ensure an unauthenticated file opcode cannot occupy the RX slot."""
    packet = Packet(
        kind=MessageKind.REQUEST,
        opcode=Opcode.FILE_WRITE_BLOCK,
        session_id=1,
        request_id=1,
        fragment_index=0,
        fragment_count=1,
        payload=b"",
    ).encode(bytes(16))
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.sendto(packet, backend.target)
    finally:
        sock.close()
    time.sleep(0.1)


def main() -> None:
    backend = connect(time.monotonic() + 30)
    backend._timeout = 5.0
    content = b"small-transfer"
    try:
        status = backend.get_status()
        assert status.agent_version == "0.6"
        capabilities = backend.get_capabilities()
        if status.phase != "observe_ready":
            raise AssertionError(f"unexpected TSR phase: {status.phase}")
        if not capabilities.filesystem_read or not capabilities.filesystem_write:
            raise AssertionError("TSR file capabilities were not advertised")
        if not capabilities.graphics_capture:
            raise AssertionError("TSR graphics capability was not advertised")
        diagnostics = backend.get_resident_diagnostics()
        expected_vectors = (
            ResidentDiagnosticFlag.OWNS_INT08
            | ResidentDiagnosticFlag.OWNS_INT1C
            | ResidentDiagnosticFlag.OWNS_INT28
            | ResidentDiagnosticFlag.OWNS_INT2F
        )
        if diagnostics.flags & expected_vectors != expected_vectors:
            raise AssertionError("TSR does not own all installed interrupt vectors")
        check_memory(backend, "startup")
        send_invalid_deferred_packet(backend)
        if backend._request(Opcode.PING, b"after-invalid") != b"after-invalid":
            raise AssertionError("invalid file packet occupied the receive slot")
        backend.send_keys(
            text="",
            keys=(),
            inter_key_delay_ms=0,
            settle_ms=0,
        )
        if backend._request(Opcode.PING, b"x" * 32) != b"x" * 32:
            raise AssertionError("32-byte TSR response failed")
        if backend._request(Opcode.PING, b"y" * 256) != b"y" * 256:
            raise AssertionError("256-byte TSR response failed")
        before = backend.capture_screen()
        if not any("TSRHOST>" in row for row in before.text):
            raise AssertionError("foreground TSR test host was not captured")
        type_all(backend, "VER", enter=True)
        after = backend.capture_screen()
        if not any("DOS version" in row for row in after.text):
            raise AssertionError("VER output was not captured through the TSR")

        type_all(backend, "BUSY", enter=True)
        saved_timeout, saved_retries = backend._timeout, backend._retries
        backend._timeout, backend._retries = 0.2, 0
        try:
            backend._request(Opcode.PING, b"during-busy")
        except TimeoutError:
            pass
        else:
            raise AssertionError("timer processed a request while InDOS was set")
        finally:
            backend._timeout, backend._retries = saved_timeout, saved_retries
        assert backend._request(Opcode.PING, b"after-busy") == b"after-busy"
        assert backend.get_resident_diagnostics().version == 2
        print("PASS: timer defers work while InDOS is set; v2 diagnostics still decode")
        type_all(backend, "MODKEYS", enter=True)
        requested = ("ALT_F", "CTRL_A", "SHIFT_F4", "ALT_F12", "CTRL_F12", "ALT_0")
        receipt = backend.send_keys(
            text="", keys=requested, inter_key_delay_ms=0, settle_ms=300
        )
        assert receipt.accepted_keys == 6, receipt
        words = " ".join(backend.capture_screen().text)
        for value in ("2100", "1E01", "5700", "8C00", "8A00", "8100"):
            assert f"WORD:{value}" in words, words.strip()
        print("PASS: enhanced BIOS read returned the six expected key words")
        type_all(backend, "BADC", enter=True)
        hidden_cursor = backend.capture_screen().cursor
        if hidden_cursor.visible or hidden_cursor.row or hidden_cursor.column:
            raise AssertionError("off-screen DOS cursor was not normalized")
        type_all(backend, "GOODC", enter=True)

        type_all(backend, "CUT1C", enter=True)
        cut_before = backend.get_resident_diagnostics()
        time.sleep(0.25)
        if backend._request(Opcode.PING, b"watchdog") != b"watchdog":
            raise AssertionError("INT 08h watchdog did not service a request")
        cut_after = backend.get_resident_diagnostics()
        if cut_after.flags & ResidentDiagnosticFlag.OWNS_INT1C:
            raise AssertionError("INT 1Ch suppression fixture did not take ownership")
        if not cut_after.flags & ResidentDiagnosticFlag.OWNS_INT08:
            raise AssertionError("RA-TSR lost INT 08h during watchdog test")
        if cut_after.int1c_entries != cut_before.int1c_entries:
            raise AssertionError("suppressed INT 1Ch unexpectedly continued")
        if cut_after.fallback_runs <= cut_before.fallback_runs:
            raise AssertionError("INT 08h watchdog fallback did not run")
        type_all(backend, "REST1C", enter=True)
        restored = backend.get_resident_diagnostics()
        if not restored.flags & ResidentDiagnosticFlag.OWNS_INT1C:
            raise AssertionError("INT 1Ch was not restored after watchdog test")
        check_memory(backend, "watchdog")

        type_all(backend, "NO28", enter=True)
        type_all(backend, "TEXT50", enter=True)
        assert backend.get_capabilities().screen_rows == 50
        # Exercise all 32 fragments using the ordinary retry budget and
        # timer-only delivery; no INT 28h calls accelerate the response.
        backend._timeout = 0.35
        tall = backend.capture_screen()
        backend._timeout = 5.0
        assert (tall.columns, tall.rows) == (80, 50)
        assert "".join(row[-1] for row in tall.text) == "0123456789" * 5
        assert all(row[-1] == 0x1E for row in tall.attributes)
        assert (tall.cursor.row, tall.cursor.column) == (49, 79)
        type_all(backend, "GFX13", enter=True)
        time.sleep(0.2)
        begun = GraphicsBeginResponse.decode(
            backend._request(Opcode.GRAPHICS_BEGIN)
        )
        if backend._request(
            Opcode.FILE_ABORT,
            TransferEndRequest(begun.transfer_id).encode(),
        ):
            raise AssertionError("graphics abort returned an unexpected payload")
        if backend._request(Opcode.PING, b"after-abort") != b"after-abort":
            raise AssertionError("graphics abort wedged the receive queue")
        graphics = backend.capture_graphics()
        expected_graphics = bytes(
            (index ^ (index >> 8)) & 0xFF for index in range(64000)
        )
        if (
            graphics.video_mode != 0x13
            or graphics.layout != "packed-8bpp"
            or graphics.width != 320
            or graphics.height != 200
            or graphics.data != expected_graphics
        ):
            raise AssertionError("VGA mode 13h framebuffer capture failed")
        type_all(backend, "TEXT", enter=True)
        assert backend.capture_screen().rows == 25
        type_all(backend, "YES28", enter=True)
        time.sleep(0.2)
        check_memory(backend, "graphics")

        try:
            backend.download_file(path="ROUNDTRP.BIN")
        except AgentOperationError:
            pass
        else:
            raise AssertionError("ALL mode accepted a relative DOS path")
        path = "C:\\REMOTE\\ROUNDTRP.BIN"
        try:
            receipt = backend.upload_file(
                path=path,
                data=content,
                overwrite=True,
            )
        except TimeoutError:
            try:
                check_memory(backend, "file-transfer-timeout")
            except Exception as diagnostic_error:
                print(f"MEM file-transfer-timeout: unavailable ({diagnostic_error})")
            raise
        downloaded = backend.download_file(path=path)
        if receipt.size != len(content) or downloaded.data != content:
            raise AssertionError("TSR binary file round trip failed")
        check_memory(backend, "file-transfer")

        type_all(backend, "EXIT")
        # TSRHOST exits as soon as it consumes ENTER. The enclosing batch
        # immediately unloads RA-TSR, so its key receipt may intentionally
        # disappear with the resident network endpoint.
        with suppress(TimeoutError):
            backend.send_keys(
                text="",
                keys=("ENTER",),
                inter_key_delay_ms=0,
                settle_ms=0,
            )
        print(
            "PASS: resident status, INT08 watchdog, text/VGA capture, BIOS keys, "
            "binary upload/download, and unload"
        )
    finally:
        backend.close()


if __name__ == "__main__":
    main()
