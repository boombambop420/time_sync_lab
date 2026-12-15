
#include <stdio.h>
#include <stdint.h>
#include <inttypes.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "driver/gpio.h"
#include "esp_timer.h"
#include "esp_err.h"

#define PULSE_PIN GPIO_NUM_27

static QueueHandle_t pulse_queue;

static void pulse_isr(void *arg)
{
    int64_t timestamp = esp_timer_get_time();

    BaseType_t task_woken = pdFALSE;

    xQueueSendFromISR(pulse_queue, &timestamp, &task_woken);

    if (task_woken) {
        portYIELD_FROM_ISR();
    }
}

void app_main(void)
{
    pulse_queue = xQueueCreate(32, sizeof(int64_t));
    configASSERT(pulse_queue != NULL);

    gpio_config_t config = {
        .pin_bit_mask = (1ULL << PULSE_PIN),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_ENABLE,
        .intr_type = GPIO_INTR_POSEDGE
    };

    ESP_ERROR_CHECK(gpio_config(&config));
    ESP_ERROR_CHECK(gpio_install_isr_service(0));
    ESP_ERROR_CHECK(gpio_isr_handler_add(PULSE_PIN, pulse_isr, NULL));

    int64_t timestamp;
    uint32_t count = 0;

    printf("Waiting for pulses on GPIO 27...\n");
    printf("Pulse,Timestamp_us\n");

    while (1) {
        if (xQueueReceive(pulse_queue, &timestamp, portMAX_DELAY)) {
            count++;
            printf("%" PRIu32 ",%" PRId64 "\n", count, timestamp);
        }
    }
}
