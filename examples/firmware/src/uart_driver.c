/**
 * uart_driver.c - USART1 telemetry receiver for sensor-hub-revC.
 *
 * RX path: USART1 (2 Mbaud, 16-byte RX FIFO) -> DMA1_Stream0 (normal mode,
 *          1024-byte window) -> rx_ring -> proto.c frame parser.
 * The DMA TC handler (dma.c) closes a full window, bumps g_rx_window_epoch
 * and re-arms the stream. USART1_IRQHandler handles IDLE tail commits and
 * the error flags.
 *
 * Firmware 2.4.0 added the IDLE tail commit (commit 7c1e9ab) to cut latency
 * for short frames. Field issue #247 starts with 2.4.1.
 */
#include "uart.h"

#include <stdarg.h>
#include <stdio.h>

/* Provided by diag.c / board_support.c (not part of this excerpt). */
extern uint32_t SystemCoreClock;
extern void diag_write_line(const char *fmt, ...);

uart_stats_t g_uart_stats;
uart_state_t g_uart_state;
volatile uint32_t g_uart_err_pending = UART_ERR_NONE;

/* 4096-byte software ring drained by proto_task_poll(). */
static uint8_t rx_ring[UART_RX_RING_BYTES];
static volatile uint32_t rx_ring_head;
static uint32_t rx_ring_tail;

void uart_diag(const char *level, const char *event, const char *fmt, ...)
{
    char detail[192];
    va_list ap;

    va_start(ap, fmt);
    vsnprintf(detail, sizeof(detail), fmt, ap);
    va_end(ap);
    diag_write_line("%s uart %s %s", level, event, detail);
}

void uart_rx_ring_write(const uint8_t *src, uint32_t len)
{
    uint32_t head = rx_ring_head;

    for (uint32_t i = 0; i < len; i++) {
        rx_ring[(head + i) % UART_RX_RING_BYTES] = src[i];
    }
    rx_ring_head = (head + len) % UART_RX_RING_BYTES;
    g_uart_stats.rx_bytes += len;
}

uint32_t uart_rx_ring_available(void)
{
    uint32_t head = rx_ring_head;

    return (head + UART_RX_RING_BYTES - rx_ring_tail) % UART_RX_RING_BYTES;
}

uint32_t uart_rx_ring_read(uint8_t *dst, uint32_t max_len)
{
    uint32_t n = 0U;

    while (n < max_len && rx_ring_tail != rx_ring_head) {
        dst[n++] = rx_ring[rx_ring_tail];
        rx_ring_tail = (rx_ring_tail + 1U) % UART_RX_RING_BYTES;
    }
    return n;
}

void uart_init(void)
{
    /* Clock, GPIO, FIFO, BRR and DMA stream setup live in board_support.c. */
    uart_hw_init();

    /* USART1 must stay responsive for IDLE/error handling, so it is allowed to
     * preempt the DMA window bookkeeping. Lower numeric value = higher urgency. */
    HAL_NVIC_SetPriority(USART1_IRQn, UART_IRQ_PRIO, 0U);              /* 5 */
    HAL_NVIC_SetPriority(DMA1_Stream0_IRQn, UART_DMA_RX_IRQ_PRIO, 0U);  /* 6 */
    HAL_NVIC_EnableIRQ(USART1_IRQn);
    HAL_NVIC_EnableIRQ(DMA1_Stream0_IRQn);

    uart_diag("I", "init", "brr=0x%04lX baud=%lu rx_fifo=%u dma_buf=%u nvic_usart1=%u nvic_dma1_s0=%u",
              (unsigned long)UART_BRR_VALUE, (unsigned long)UART_BAUD_RATE,
              (unsigned)UART_RX_FIFO_BYTES, (unsigned)UART_RX_DMA_BUF_BYTES,
              (unsigned)UART_IRQ_PRIO, (unsigned)UART_DMA_RX_IRQ_PRIO);
}

/**
 * Commit the partial window that ends at an IDLE line.
 *
 * In normal mode the DMA stream stops at TC and is re-armed by
 * DMA1_Stream0_IRQHandler, which also bumps g_rx_window_epoch. If TCIF is
 * still set when IDLE fires, the TC handler has not run yet. Wait (bounded)
 * for it to publish the closed window before reading NDTR for the tail.
 */
static void uart_rx_commit_tail(void)
{
    if (DMA1->LISR & DMA_LISR_TCIF0) {
        uint32_t epoch = g_rx_window_epoch;
        uint32_t t0 = DWT->CYCCNT;
        uint32_t elapsed_us;

        g_uart_stats.idle_tc_waits++;
        uart_diag("W", "idle_commit", "tcif=1 ndtr=%lu epoch=%lu fifo=%lu",
                  (unsigned long)UART_DMA_RX_STREAM->NDTR,
                  (unsigned long)epoch,
                  (unsigned long)uart_rx_fifo_level());

        while (g_rx_window_epoch == epoch &&
               (DWT->CYCCNT - t0) <
                   (UART_TC_SETTLE_TIMEOUT_US * (SystemCoreClock / 1000000U))) {
            __NOP();
        }

        elapsed_us = (DWT->CYCCNT - t0) / (SystemCoreClock / 1000000U);
        if (g_rx_window_epoch == epoch) {
            /* The TC handler never got the CPU. Give up on the tail; the
             * full window is published when the DMA handler finally runs. */
            g_uart_stats.idle_wait_tc_timeouts++;
            uart_diag("E", "idle_wait_tc_timeout", "elapsed_us=%lu epoch=%lu",
                      (unsigned long)elapsed_us, (unsigned long)epoch);
            return;
        }
    }

    {
        uint32_t tail = dma_rx_write_index();

        if (tail > 0U) {
            dma_rx_copy_tail(tail);
            g_uart_stats.idle_tail_bytes += tail;
        }
    }
}

void USART1_IRQHandler(void)
{
    uint32_t isr = USART1->ISR;

    if (isr & USART_ISR_IDLE) {
        USART1->ICR = USART_ICR_IDLECF;
        uart_rx_commit_tail();
    }

    if (isr & (USART_ISR_FE | USART_ISR_NE)) {
        /* Framing / noise errors are cleared immediately and only counted. */
        if (isr & USART_ISR_FE) {
            g_uart_stats.fe_events++;
            USART1->ICR = USART_ICR_FECF;
        }
        if (isr & USART_ISR_NE) {
            g_uart_stats.ne_events++;
            USART1->ICR = USART_ICR_NECF;
        }
    }

    if (isr & USART_ISR_ORE) {
        /* The RX DMA owns RDR: reading RDR here would steal a byte from the
         * ring. Mask the error interrupt and let the main loop clear ORE in
         * uart_service_errors() after flushing the FIFO and resyncing. */
        USART1->CR3 &= ~USART_CR3_EIE;
        g_uart_stats.ore_events++;
        if (g_uart_err_pending == UART_ERR_NONE) {
            g_uart_state.ore_first_seen_cycle = DWT->CYCCNT;
        }
        g_uart_err_pending |= UART_ERR_ORE;
        uart_diag("E", "ore_detected", "fifo_level=%lu fifo_thr=2",
                  (unsigned long)uart_rx_fifo_level());
        uart_diag("W", "ore_deferred", "eie=0 pending=ore");
    }
}

/**
 * uart_service_errors - deferred ORE recovery, called from the main loop.
 *
 * ORE is sticky and the error interrupt is masked in USART1_IRQHandler, so
 * nothing clears the overrun until the main loop reaches this function. It
 * runs after flash_log_flush() in app_main.c; a flash log burst can hold the
 * loop for tens of milliseconds.
 */
void uart_service_errors(void)
{
    if (g_uart_err_pending == UART_ERR_NONE) {
        return;
    }

    if (g_uart_err_pending & UART_ERR_ORE) {
        uint32_t flushed = uart_rx_fifo_level();
        uint32_t after_us;

        /* Clear the sticky ORE and drop whatever arrived while EIE was masked. */
        USART1->ICR = USART_ICR_ORECF;
        USART1->RQR = USART_RQR_RXFRQ;
        uart_rx_resync_partial();       /* proto.c: drop the partial frame */

        after_us = (DWT->CYCCNT - g_uart_state.ore_first_seen_cycle) /
                   (SystemCoreClock / 1000000U);
        if (after_us > g_uart_state.ore_clear_max_us) {
            g_uart_state.ore_clear_max_us = after_us;
        }
        g_uart_stats.ore_cleared++;
        uart_diag("I", "ore_cleared", "after_us=%lu source=main_loop fifo_flushed=%lu",
                  (unsigned long)after_us, (unsigned long)flushed);
    }

    g_uart_err_pending = UART_ERR_NONE;
    USART1->CR3 |= USART_CR3_EIE;
}
