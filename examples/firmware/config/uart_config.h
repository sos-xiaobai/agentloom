/**
 * uart_config.h - USART1 telemetry link configuration (sensor-hub-revC)
 *
 * Firmware : sensor-hub-fw 2.4.1 (git 7c1e9ab)
 * MCU      : STM32H743VI (Cortex-M7 @ 480 MHz)
 * Clock    : SYSCLK 480 MHz, HCLK 240 MHz, APB2 (PCLK2) = 100 MHz.
 *            USART1 kernel clock = PCLK2 = 100 MHz (RCC_CCIPR1.USART1SEL = 00).
 * Link     : 2 Mbaud, 8N1, 64-byte telemetry frames from the sensor aggregator.
 *
 * NOTE: the values below are the ones compiled into the 2.4.1 field build.
 */
#ifndef SENSOR_HUB_UART_CONFIG_H
#define SENSOR_HUB_UART_CONFIG_H

#define UART_INSTANCE                   USART1
#define UART_KERNEL_CLOCK_HZ            100000000UL
#define UART_BAUD_RATE                  2000000UL       /* 2 Mbaud, 8N1 */
#define UART_OVERSAMPLING               16U

/*
 * BRR = 0x0032 -> USARTDIV = 0x32 / 16 = 3.125
 * baud = 100 MHz / (16 * 3.125) = 2.000 Mbaud exactly (0.00 % divider error).
 */
#define UART_BRR_VALUE                  0x0032U

/* RX: 16-byte hardware FIFO, threshold 1/8 (2 bytes), DMA1 Stream0, 1024 B window. */
#define UART_RX_FIFO_BYTES              16U
#define UART_RX_FIFO_THRESHOLD          USART_RXFIFO_THRESHOLD_1_8
#define UART_RX_DMA_BUF_BYTES           1024U           /* 5.12 ms of line time @ 2 Mbaud */
#define UART_DMA_RX_STREAM              DMA1_Stream0
#define UART_DMA_RX_MODE                DMA_NORMAL      /* re-armed from the TC interrupt */

/*
 * IDLE line commit (added in 2.4.0, commit 7c1e9ab):
 * wait for the DMA TC handler to publish the closed window before copying the
 * IDLE tail. Timeout raised from 200 us to 2000 us in 2.4.1.
 */
#define UART_TC_SETTLE_TIMEOUT_US       2000U

/* ORE recovery is deferred to the main loop (see uart_service_errors()). */
#define UART_ORE_RECOVERY_MODE          UART_ORE_RECOVERY_DEFERRED

/* Flash log flush can block the main loop for up to 8 page programs in a row. */
#define FLASH_LOG_PAGE_PROGRAM_US       2800U
#define FLASH_LOG_FLUSH_MAX_PAGES       8U

/* NVIC preemption priorities (lower numeric value = higher urgency). */
#define UART_IRQ_PRIO                   5U
#define UART_DMA_RX_IRQ_PRIO            6U
#define UART_TIM6_IRQ_PRIO              2U              /* 10 kHz control loop */

#define UART_RX_RING_BYTES              4096U
#define UART_FRAME_BYTES                64U

#endif /* SENSOR_HUB_UART_CONFIG_H */
