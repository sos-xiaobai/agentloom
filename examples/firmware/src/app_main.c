/**
 * app_main.c - sensor-hub-revC main loop (excerpt, firmware 2.4.1).
 *
 * The loop is deliberately simple; the ordering below is what matters for
 * issue #247: ORE recovery (uart_service_errors) runs only after the blocking
 * flash log flush and telemetry pack.
 */
#include "uart.h"

#include <stdarg.h>
#include <stdio.h>

extern uint32_t SystemCoreClock;
extern void diag_write_line(const char *fmt, ...);

/* Board / application functions (not part of this excerpt). */
extern void board_init(void);
extern void app_poll_sensors(void);
extern void telemetry_pack(void);
extern void app_idle(void);
extern void flash_log_flush(void);
extern uint32_t flash_log_pending_pages(void);

static void main_diag(const char *level, const char *event, const char *fmt, ...)
{
    char detail[160];
    va_list ap;

    va_start(ap, fmt);
    vsnprintf(detail, sizeof(detail), fmt, ap);
    va_end(ap);
    diag_write_line("%s main %s %s", level, event, detail);
}

int main(void)
{
    board_init();
    uart_init();
    proto_init();

    for (;;) {
        app_poll_sensors();
        flash_log_flush();          /* blocking; up to 8 page programs in a burst */
        telemetry_pack();
        uart_service_errors();      /* ORE is only cleared here, after the flush */
        proto_task_poll();
        app_idle();
    }
}

/**
 * flash_log_flush - write queued diagnostic records to the QSPI log partition.
 *
 * The page program is polled (HAL_QSPI_Command + wait for TC). One page takes
 * up to FLASH_LOG_PAGE_PROGRAM_US; a burst of queued pages holds the main loop
 * (and therefore uart_service_errors / proto_task_poll) for tens of ms.
 */
void flash_log_flush(void)
{
    uint32_t pages = flash_log_pending_pages();
    uint32_t t0;
    uint32_t elapsed_us;

    if (pages == 0U) {
        return;
    }
    if (pages > FLASH_LOG_FLUSH_MAX_PAGES) {
        pages = FLASH_LOG_FLUSH_MAX_PAGES;
    }

    t0 = DWT->CYCCNT;
    flash_log_program_pages(pages);         /* blocking page program + verify */
    elapsed_us = (DWT->CYCCNT - t0) / (SystemCoreClock / 1000000U);
    main_diag("I", "flash_log_flush", "elapsed_us=%lu pages=%lu",
              (unsigned long)elapsed_us, (unsigned long)pages);
}
