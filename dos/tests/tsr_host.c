/*
 * Deterministic foreground host used by the DOSBox RA-TSR integration test.
 *
 * DOSBox-X's internal command shell suspends guest execution while waiting at
 * its prompt, so hardware-timer TSR hooks do not run there.  This small BIOS
 * keyboard loop keeps the emulated CPU active, echoes commands, and delegates
 * them to COMMAND.COM.  It is test infrastructure, not part of RA-TSR.
 */
#include <bios.h>
#include <dos.h>
#include <i86.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void (__interrupt __far *saved_int1c)(void);

static void __interrupt __far suppress_int1c(void)
{
    /* Deliberately do not chain: exercises RA-TSR's INT 08h watchdog. */
}

int main(void)
{
    char command[128];
    unsigned length = 0;
    int graphics_mode = 0;
    unsigned enhanced_words = 0;
    volatile unsigned short __far *ticks =
        (volatile unsigned short __far *)MK_FP(0x40, 0x6C);
    volatile unsigned char __far *indos;
    unsigned busy_armed_at = 0;
    int busy_armed = 0;
    union REGS indos_call;
    struct SREGS indos_segs;

    int issue_dos_idle = 1;
    int force_invalid_cursor = 0;

    indos_call.h.ah = 0x34;
    segread(&indos_segs);
    intdosx(&indos_call, &indos_call, &indos_segs);
    indos = (volatile unsigned char __far *)MK_FP(indos_segs.es, indos_call.x.bx);

    puts("RA-TSR integration host");
    fputs("TSRHOST> ", stdout);
    fflush(stdout);
    for (;;) {
        unsigned key;
        unsigned char ascii;

        if (busy_armed && (unsigned)(*ticks - busy_armed_at) >= 5) {
            unsigned start = *ticks;
            unsigned char saved = *indos;

            /* Simulate a DOS call from which INT 28h is not invoked. */
            busy_armed = 0;
            *indos = 1;
            while ((unsigned)(*ticks - start) < 30) {
                /* Hardware timer and packet IRQs are still enabled. */
            }
            *indos = saved;
        }
        if (!_bios_keybrd(enhanced_words ? _NKEYBRD_READY : _KEYBRD_READY)) {
            union REGS input;
            union REGS output;

            /*
             * Cooperate like a DOS console wait: resident filesystem calls
             * are serviced only through the chained DOS-idle interrupt.
             */
            if (issue_dos_idle) {
                memset(&input, 0, sizeof(input));
                int86(0x28, &input, &output);
            }
            continue;
        }
        if (enhanced_words) {
            key = _bios_keybrd(_NKEYBRD_READ);
            printf(" WORD:%04X", key);
            fflush(stdout);
            --enhanced_words;
            continue;
        }
        key = _bios_keybrd(_KEYBRD_READ);
        ascii = (unsigned char)key;
        if (ascii == 13) {
            command[length] = 0;
            putchar('\n');
            if (stricmp(command, "EXIT") == 0)
                break;
            if (stricmp(command, "BUSY") == 0) {
                busy_armed_at = *ticks;
                busy_armed = 1;
            } else if (stricmp(command, "MODKEYS") == 0) {
                enhanced_words = 6;
            } else if (stricmp(command, "CUT1C") == 0) {
                if (!saved_int1c) {
                    saved_int1c = _dos_getvect(0x1C);
                    _dos_setvect(0x1C, suppress_int1c);
                }
            } else if (stricmp(command, "REST1C") == 0) {
                if (saved_int1c) {
                    _dos_setvect(0x1C, saved_int1c);
                    saved_int1c = 0;
                }
            } else if (stricmp(command, "NO28") == 0) {
                issue_dos_idle = 0;
            } else if (stricmp(command, "YES28") == 0) {
                issue_dos_idle = 1;
            } else if (stricmp(command, "BADC") == 0) {
                force_invalid_cursor = 1;
            } else if (stricmp(command, "GOODC") == 0) {
                force_invalid_cursor = 0;
            } else if (stricmp(command, "TEXT50") == 0) {
                union REGS input;
                union REGS output;
                unsigned short __far *video =
                    (unsigned short __far *)MK_FP(0xB800, 0);
                unsigned row;

                input.x.ax = 0x0003;
                int86(0x10, &input, &output);
                input.x.ax = 0x1112;  /* VGA ROM 8x8 font; 50 rows. */
                input.x.bx = 0;
                int86(0x10, &input, &output);
                for (row = 0; row < 50; ++row)
                    video[row * 80 + 79] = 0x1E30 + row % 10;
                input.x.ax = 0x0200;
                input.x.bx = 0;
                input.x.dx = 0x314F;  /* zero-based row 49, column 79 */
                int86(0x10, &input, &output);
                length = 0;
                continue;
            } else if (stricmp(command, "GFX13") == 0) {
                union REGS input;
                union REGS output;
                unsigned char __far *video =
                    (unsigned char __far *)MK_FP(0xA000, 0);
                unsigned index;

                input.x.ax = 0x0013;
                int86(0x10, &input, &output);
                for (index = 0; index < 64000U; ++index)
                    video[index] = (unsigned char)(index ^ (index >> 8));
                graphics_mode = 1;
            } else if (stricmp(command, "TEXT") == 0) {
                union REGS input;
                union REGS output;

                input.x.ax = 0x0003;
                int86(0x10, &input, &output);
                graphics_mode = 0;
            } else if (length) {
                system(command);
            }
            length = 0;
            if (!graphics_mode) {
                fputs("TSRHOST> ", stdout);
                fflush(stdout);
                if (force_invalid_cursor) {
                    volatile unsigned char __far *active_page =
                        (volatile unsigned char __far *)MK_FP(0x40, 0x62);
                    volatile unsigned short __far *cursor_positions =
                        (volatile unsigned short __far *)MK_FP(0x40, 0x50);
                    unsigned page = *active_page <= 7 ? *active_page : 0;

                    cursor_positions[page] = 0x1900;
                }
            }
        } else if (ascii == 8) {
            if (length) {
                --length;
                fputs("\b \b", stdout);
            }
        } else if (ascii >= 32 && length + 1 < sizeof(command)) {
            command[length++] = (char)ascii;
            putchar(ascii);
            fflush(stdout);
        }
    }
    if (saved_int1c)
        _dos_setvect(0x1C, saved_int1c);
    return 0;
}
