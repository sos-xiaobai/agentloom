/**
 * proto.c - 64-byte telemetry frame parser for the USART1 RX ring (excerpt).
 *
 * Frame layout: magic "SH" (2 B) | seq (u16 LE) | payload (60 B) | crc16 (2 B).
 * A CRC failure or a sequence gap means frames were lost in the RX path.
 */
#include "uart.h"

#include <stdarg.h>
#include <stdio.h>

#define FRAME_MAGIC0                    0x53U   /* 'S' */
#define FRAME_MAGIC1                    0x48U   /* 'H' */

extern uint32_t SystemCoreClock;

static uint8_t  g_frame[UART_FRAME_BYTES];
static uint32_t g_next_seq;
static uint32_t g_ore_seen_at_last_gap;
static volatile uint32_t g_resync_partial;

static void proto_diag(const char *level, const char *event, const char *fmt, ...)
{
    char detail[160];
    va_list ap;

    va_start(ap, fmt);
    vsnprintf(detail, sizeof(detail), fmt, ap);
    va_end(ap);
    diag_write_line("%s proto %s %s", level, event, detail);
}

static uint16_t crc16_ccitt(const uint8_t *buf, uint32_t len)
{
    uint16_t crc = 0xFFFFU;

    while (len--) {
        crc ^= (uint16_t)(*buf++) << 8;
        for (int i = 0; i < 8; i++) {
            crc = (crc & 0x8000U) ? (uint16_t)((crc << 1) ^ 0x1021U)
                                  : (uint16_t)(crc << 1);
        }
    }
    return crc;
}

void proto_init(void)
{
    g_next_seq = 0U;
    g_ore_seen_at_last_gap = 0U;
    g_resync_partial = 0U;
}

/* Called from uart_service_errors(): the frame being assembled is now suspect. */
void uart_rx_resync_partial(void)
{
    g_resync_partial = 1U;
}

void proto_task_poll(void)
{
    while (uart_rx_ring_available() >= UART_FRAME_BYTES) {
        uint32_t seq;
        uint16_t want_crc;
        uint16_t got_crc;

        (void)uart_rx_ring_read(g_frame, UART_FRAME_BYTES);

        if (g_frame[0] != FRAME_MAGIC0 || g_frame[1] != FRAME_MAGIC1) {
            g_resync_partial = 1U;
            continue;
        }

        seq = (uint32_t)g_frame[2] | ((uint32_t)g_frame[3] << 8);
        got_crc = (uint16_t)g_frame[62] | ((uint16_t)g_frame[63] << 8);
        want_crc = crc16_ccitt(g_frame, UART_FRAME_BYTES - 2U);
        if (want_crc != got_crc) {
            g_resync_partial = 1U;
            continue;
        }

        if (g_next_seq != 0U && seq != g_next_seq) {
            uint32_t missing = (seq > g_next_seq) ? (seq - g_next_seq) : 1U;
            const char *reason = "seq_gap";

            /* The ORE handler flushes the FIFO; a gap right after a new ORE
             * means the missing frames were lost in the RX FIFO. */
            if (g_uart_stats.ore_events != g_ore_seen_at_last_gap) {
                reason = "rx_fifo_overrun";
                g_ore_seen_at_last_gap = g_uart_stats.ore_events;
            }
            g_uart_stats.rx_frames_dropped += missing;
            g_uart_state.frame_drops += missing;
            proto_diag("E", "frame_drop",
                       "count=%lu reason=%s first_seq=%lu last_seq=%lu",
                       (unsigned long)missing, reason,
                       (unsigned long)g_next_seq, (unsigned long)(seq - 1U));
        }

        g_uart_stats.rx_frames_ok++;
        g_next_seq = seq + 1U;
        g_resync_partial = 0U;
    }
}
