# DOS reentrancy and resident-work rules

## Core rule

Packet-driver callbacks do not parse requests, allocate, call DOS, touch
video hardware, or run response state machines. They only provide/copy a
bounded preallocated frame, record completion, and return.

RA-TSR's timer entry is a deferred worker, not permission to call arbitrary
DOS services. Every resident operation must have a bounded execution path and
an explicitly reviewed context.

## Contexts

### Packet-driver receive upcall

Implemented in `dmpacket_rx.asm`:

1. allocation phase returns the fixed 1,518-byte buffer in `ES:DI`;
2. an already-ready or oversized frame receives a null buffer and is dropped;
3. completion records the length, ready byte, completion count, and low BIOS tick word;
4. both phases restore the entry flags and return with `RETF`. ODIPKT uses a
   far call and keeps its own data immediately above the return address.

Loss is expected and recovered through modern-host request retries.

### `INT 1Ch` entry (count only)

`ratsr_hooks.asm` counts `INT 1Ch` entries and far-chains the prior handler.
It does not run the worker. The AT BIOS calls `INT 1Ch` from its IRQ0 handler
before sending EOI, so IRQ0 and every lower-priority IRQ (keyboard, NICs behind
the IRQ2 cascade) are still blocked in the PIC there. A packet driver that
waits for its own transmit interrupt inside `send_pkt` (3Com `3C90XPD.COM`)
deadlocks if the worker sends a frame from that context.

### `INT 08h` resident entry

RA-TSR owns the hardware timer vector. It records the current RA `INT 1Ch`
entry generation, invokes the saved `INT 08h` handler first using an
interrupt-compatible far call, and runs the worker after that handler returns,
i.e. after the BIOS has acknowledged IRQ0. On every tick it:

- saves all general/segment registers and loads resident DGROUP;
- if a worker is already active, counts a busy skip and returns;
- saves the interrupted `SS:SP` and switches atomically to the private
  private resident stack (32 KiB by default);
- sets direction forward and enables interrupts;
- calls one bounded non-DOS C worker step;
- disables interrupts, restores the exact original stack, clears active state.

The fallback counter still records ticks where the RA `INT 1Ch` entry was
bypassed by a foreground program. The worker still runs one step per timer
tick. The handler never calls DOS and does not send an extra PIC EOI; the
saved BIOS handler retains responsibility for timer accounting and
acknowledgement.

Nested timer ticks still reach the saved BIOS handler but cannot enter a second
worker. The `INT 08h` and `INT 28h` entries share one active flag. Packet IRQs
may fill the single receive buffer while the worker runs; an already-ready
frame is dropped.

The stock build uses a guarded 32 KiB private stack and retains the exact
linker-derived PSP extent. A custom build can use an even byte count from
4,096 to 32,768, for example `make -C dos WATCOM=/path/to/watcom
RATSR_STACK_SIZE=4096 tsr-core`. The setting changes `RA-RES.EXE`, not the
loader or its startup stack. Check capacity, guard and high-water use with
`RA-TSR` after representative work on the target PC before relying on a
smaller stack.

### `INT 28h` DOS-idle entry

The DOS-idle handler uses the same save/switch/guard/restore sequence and
chains the previous `INT 28h` handler. It passes an explicit DOS-idle flag to
the C worker. Only this entry may dispatch file opcodes or clean up a DOS file
handle; a timer entry leaves the receive buffer queued.

This follows the conventional TSR rule that suitable DOS functions may be
called during DOS's idle interrupt. The critical-error flag is still checked.
The test host explicitly issues `INT 28h` while waiting so emulator file
transfers exercise this path.

### Multiplex and unload entry

`INT 2Fh AX=D05Ah` supports query, unload preparation, packet-handle query,
and diagnostic state. Unload preparation stops resident work. After the
interrupt returns, the transient unloader releases both packet-driver handles
from ordinary process context, then restores the verified `INT 08h`, `INT 1Ch`,
`INT 28h`, and `INT 2Fh` vectors and frees the PSP block. Packet handle zero is valid and
is distinct from the internal `FFFFh` invalid sentinel.
It refuses while a transfer owns a DOS handle, avoiding DOS close/remove
calls from the multiplex interrupt.

If another TSR is above RA-TSR, unload refuses. Removing memory from the
middle of a chain would be unsafe.

## Operation rules

| Work | Resident rule |
|---|---|
| Packet decode/MAC | one bounded received datagram |
| Timer worker | one non-DOS step from `INT 08h` after the BIOS handler (after EOI) |
| Status/capabilities | BDA/cached values only |
| Text capture | metadata snapshot, then ≤256 VRAM bytes per response entry |
| Keyboard insertion | direct validated BIOS ring update with preserved flags |
| Packet response | at most one encoded/sent fragment per entry |
| Graphics | explicit ≤900-byte sequential reads; plane registers restored |
| Abort graphics transfer | timer-safe; no DOS handle or filesystem state |
| File read/write | only from `INT 28h`, with critical-error flag clear |
| Discovery | one bounded TTL-1 broadcast, only disconnected and interval due |
| Timer entry while InDOS ≠ 0 | skipped entirely (no send, no receive processing) |
| Allocation | forbidden while resident |
| Direct execution | not implemented |

Text capture caches mode/page/cursor metadata at begin and streams VRAM
fragments. This avoids the emulator failure observed when a complete 4 KiB
screen was copied and authenticated in one timer invocation.

Graphics transactions read only the requested bounded block. EGA/VGA reads
save the graphics-controller index/read-map state and restore it afterward.
The transfer must complete sequentially and pass final CRC32.

### Shared packet driver

Packet drivers are generally not reentrant. Another resident client of the
same driver (for example the EtherDFS network redirector) calls `send_pkt`
from inside DOS, with InDOS set. A timer tick that lands in the middle of
that call must not enter the driver again, so the timer worker returns
immediately while InDOS is non-zero; the `INT 28h` DOS-idle entry still runs
the worker at the command prompt. During long DOS operations (e.g. a large
copy over EtherDFS) the agent therefore does not answer until DOS is idle.
The resident diagnostics wire format does not change.

## DOS file calls

RA-TSR records DOS's InDOS pointer through `INT 21h AH=34h` during install
and derives the adjacent critical-error flag used by the supported DOS
convention. File opcodes are never dispatched from `INT 1Ch`; they remain
queued until the chained DOS-idle entry and a clear critical-error state.

The file state machine permits one transfer:

- open/create at begin;
- one sequential read/write per request;
- close and verify at end/commit;
- close/remove temporary state at abort or idle-session cleanup.

Unload refuses while a transfer is active rather than calling DOS from
`INT 2Fh`. This strategy is intentionally conservative but still requires
validation of `INT 28h`, critical-error conventions, and the selected file
functions on each DOS family. Emulator success alone is not a universal
reentrancy proof.

## Keyboard notes

Resident insertion uses the original PC/XT BIOS ring at BDA offsets
`40:1A`/`40:1C`, validates head/tail alignment/range, checks full state, writes
one scan/ASCII word, and preserves the caller's interrupt flags. Partial
acceptance is reported.

This works for software using BIOS/DOS console input. Programs reading the
8042/controller or replacing the BIOS ring are outside the guarantee.

## Foreground RAGENT

RAGENT retains the simpler model: its callback only records a frame, and its
main loop performs all protocol and DOS work. It consumes injected BIOS words
as a command shell and invokes `system()` only from foreground context. No TSR
rules are silently applied to it.

## Emulator test host

DOSBox-X's internal command prompt may suspend guest instruction execution
aggressively. `TSRHOST.EXE` is a test-only foreground BIOS keyboard loop that
keeps deterministic timer progress, issues DOS-idle interrupts while
waiting, runs `VER`, switches VGA mode, and exits so the batch file can unload
RA-TSR. It is not installed or exposed as a product endpoint.

## Resident variable addressing

The hook handlers load DS with DGROUP before touching any variable, and
`ratsr_hooks.asm` therefore declares `ASSUME DS:DGROUP`. With `DS:NOTHING`
the assembler encodes the module's own `_BSS` variables (`saved_ss`,
`saved_sp`, `idle_active`) relative to the `_BSS` segment frame; because
`_BSS` does not start on the DGROUP paragraph, those accesses were displaced
into `dm_receive_buffer` and a received frame longer than about 360 bytes
overwrote the saved stack and the worker-active flag. Keep every variable
access in the hook module DGROUP-relative.

## Still requiring hardware verification

- private-stack high-water mark and retained paragraph count;
- worst-case packet decode and 256-byte encode duration at 4.77 MHz;
- timer jitter during text/file/graphics operations;
- DOS version/critical-error behavior;
- packet-driver reentrancy and transmit completion;
- interaction with common memory managers and TSR stacks;
- foreground programs that mask IRQ0, the NIC IRQ, or the AT slave-PIC cascade;
- BIOS ring variations and enhanced keyboard behavior.
