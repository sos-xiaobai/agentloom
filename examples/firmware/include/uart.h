/**
 * uart.h - USART1 telemetry receiver interface (sensor-hub-revC).
 *
 * Excerpt from the sensor-hub-fw 2.4.1 tree. The HAL / board support files
 * (stm32h7xx_hal.h, board_support.c, diag.c, flash_log.c) are not part of
 * this excerpt; only the UART/DMA/protocol path relevant to issue #247 is.
 */
#ifndef SENSOR_HUB_UART_H
#define SENSOR_HUB_UART_H

#include <stdint.h>
#include <stddef.h>

#include "uart_config.h"
#include "stm32h7xx_hal.h"

#define UART_ERR_NONE                   0x00U
#define UART_ERR_ORE                    0x01U

typedef struct {
    uint32_t rx_bytes;
    uint32_t rx_frames_ok;
    uint32_t rx_frames_dropped;
    uint32_t ore_events;
    uint32_t ore_cleared;
    uint32_t idle_tc_waits;
    uint32_t idle_wait_tc_timeouts;
    uint32_t idle_tail_bytes;
    uint32_t fe_events;
    uint32_t ne_events;
} uart_stats_t;

typedef struct {
    uint32_t rx_window_epoch;       /* last epoch copied into the ring */
    uint32_t ore_first_seen_cycle;  /* DWT cycle at which ORE was observed */
    uint32_t ore_clear_max_us;      /* worst ORE -> clear latency seen so far */
    uint32_t frame_drops;           /* frames lost, from proto.c sequence gaps */
} uart_state_t;

extern uart_stats_t g_uart_stats;
extern uart_state_t g_uart_state;
extern volatile uint32_t g_uart_err_pending;
extern volatile uint32_t g_rx_window_epoch;   /* owned by dma.c */

void uart_init(void);
void uart_service_errors(void);
void uart_rx_ring_write(const uint8_t *src, uint32_t len);
uint32_t uart_rx_ring_available(void);
uint32_t uart_rx_ring_read(uint8_t *dst, uint32_t max_len);
uint32_t uart_rx_fifo_level(void);            /* board_support.c diagnostic shim */

/* dma.c */
uint32_t dma_rx_write_index(void);
void dma_rx_copy_tail(uint32_t bytes);
void uart_rx_close_window(void);              /* called only from DMA1_Stream0_IRQHandler */

/* proto.c */
void proto_init(void);
void proto_task_poll(void);
void uart_rx_resync_partial(void);

/* diag.c (not in excerpt): "<ts> <level> <tag> <event> <key=value ...>" line */
void uart_diag(const char *level, const char *event, const char *fmt, ...);

#endif /* SENSOR_HUB_UART_H */
