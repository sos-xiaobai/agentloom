/**
 * dma.c - RX DMA window management for USART1 (DMA1_Stream0, normal mode).
 *
 * The stream is armed for UART_RX_DMA_BUF_BYTES. When TC fires, the handler
 * copies the full window into the software ring, reloads NDTR and enables
 * the stream again. UART_RX_DMA_IRQ_PRIO is 6, below USART1_IRQ_PRIO (5).
 */
#include "uart.h"

#include <stdarg.h>
#include <stdio.h>

extern void diag_write_line(const char *fmt, ...);

volatile uint32_t g_rx_window_epoch;       /* bumped after a full window is closed */
static uint8_t rx_dma_buf[UART_RX_DMA_BUF_BYTES] __attribute__((aligned(32)));

static void dma_diag(const char *level, const char *event, const char *fmt, ...)
{
    char detail[160];
    va_list ap;

    va_start(ap, fmt);
    vsnprintf(detail, sizeof(detail), fmt, ap);
    va_end(ap);
    diag_write_line("%s dma  %s %s", level, event, detail);
}

static void dma_rx_init(void)
{
    /* NDTR = 1024, memory pointer = rx_dma_buf, peripheral = USART1->RDR,
     * direction peripheral-to-memory, circular bit cleared (DMA_NORMAL).
     * DMAMUX request = USART1_RX. See board_support.c. */
    uart_hw_dma_rx_setup(rx_dma_buf, UART_RX_DMA_BUF_BYTES);
    UART_DMA_RX_STREAM->NDTR = UART_RX_DMA_BUF_BYTES;
    UART_DMA_RX_STREAM->CR |= DMA_SxCR_EN;
    __DSB();
}

uint32_t dma_rx_write_index(void)
{
    return UART_RX_DMA_BUF_BYTES - UART_DMA_RX_STREAM->NDTR;
}

void dma_rx_copy_tail(uint32_t bytes)
{
    if (bytes > UART_RX_DMA_BUF_BYTES) {
        bytes = UART_RX_DMA_BUF_BYTES;
    }
    uart_rx_ring_write(rx_dma_buf, bytes);
}

/**
 * Close a full 1024-byte window and re-arm the normal-mode stream.
 * Runs only in DMA1_Stream0_IRQHandler context.
 */
void uart_rx_close_window(void)
{
    uart_rx_ring_write(rx_dma_buf, UART_RX_DMA_BUF_BYTES);

    /* Normal mode stops the stream at TC: reload NDTR and enable it again. */
    UART_DMA_RX_STREAM->NDTR = UART_RX_DMA_BUF_BYTES;
    UART_DMA_RX_STREAM->CR |= DMA_SxCR_EN;
    __DSB();

    g_rx_window_epoch++;
    dma_diag("I", "window_closed", "bytes=%u epoch=%lu rearm=normal",
             (unsigned)UART_RX_DMA_BUF_BYTES, (unsigned long)g_rx_window_epoch);
}

void DMA1_Stream0_IRQHandler(void)
{
    uint32_t lisr = DMA1->LISR;

    if (lisr & DMA_LISR_TCIF0) {
        DMA1->LIFCR = DMA_LIFCR_CTCIF0;
        uart_rx_close_window();
    }
    if (lisr & DMA_LISR_DMEIF0) {
        DMA1->LIFCR = DMA_LIFCR_CDMEIF0;
        uart_diag("E", "dma_error", "direct_mode_err lisr=0x%08lX", (unsigned long)lisr);
    }
    if (lisr & DMA_LISR_TEIF0) {
        DMA1->LIFCR = DMA_LIFCR_CTEIF0;
        uart_diag("E", "dma_error", "transfer_err lisr=0x%08lX", (unsigned long)lisr);
    }
}

/* Called once from board bring-up, after uart_hw_init(). */
void dma_rx_start(void)
{
    dma_rx_init();
}
