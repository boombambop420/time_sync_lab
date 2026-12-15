#if __has_include("wifi_credentials.h")
#include "wifi_credentials.h"   /* local file, ignored by git */
#endif
#include <stdio.h>
#include <stdint.h>
#include <inttypes.h>
#include <sys/time.h>
#include <stdbool.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/event_groups.h"

#include "driver/gpio.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_sntp.h"
#include "nvs_flash.h"

#ifndef WIFI_SSID
#define WIFI_SSID "CHANGE_ME"
#endif
#ifndef WIFI_PASSWORD
#define WIFI_PASSWORD "CHANGE_ME"
#endif
#define NTP_SERVER "172.20.10.8"

#define PULSE_PIN GPIO_NUM_27
#define WIFI_CONNECTED_BIT BIT0
#define SYNC_INTERVAL_MS 15000

static QueueHandle_t pulse_queue;
static EventGroupHandle_t wifi_events;
static bool synchronized = false;

static portMUX_TYPE clock_lock =
    portMUX_INITIALIZER_UNLOCKED;

static int64_t clock_offset_us = 0;

// Wi-Fi event handler
static void wifi_handler(
    void *arg,
    esp_event_base_t event_base,
    int32_t event_id,
    void *event_data)
{
    if (event_base == WIFI_EVENT &&
        event_id == WIFI_EVENT_STA_START) {

        esp_wifi_connect();

    } else if (event_base == WIFI_EVENT &&
               event_id == WIFI_EVENT_STA_DISCONNECTED) {

        xEventGroupClearBits(
            wifi_events, WIFI_CONNECTED_BIT);

        esp_wifi_connect();

    } else if (event_base == IP_EVENT &&
               event_id == IP_EVENT_STA_GOT_IP) {

        xEventGroupSetBits(
            wifi_events, WIFI_CONNECTED_BIT);
    }
}

// Connect to hotspot
static void wifi_init(void)
{
    wifi_events = xEventGroupCreate();

    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(
        esp_event_loop_create_default());

    esp_netif_create_default_wifi_sta();

    wifi_init_config_t cfg =
        WIFI_INIT_CONFIG_DEFAULT();

    ESP_ERROR_CHECK(esp_wifi_init(&cfg));

    ESP_ERROR_CHECK(
        esp_event_handler_register(
            WIFI_EVENT, ESP_EVENT_ANY_ID,
            wifi_handler, NULL));

    ESP_ERROR_CHECK(
        esp_event_handler_register(
            IP_EVENT, IP_EVENT_STA_GOT_IP,
            wifi_handler, NULL));

    wifi_config_t wifi_config = {
        .sta = {
            .ssid = WIFI_SSID,
            .password = WIFI_PASSWORD
        }
    };

    ESP_ERROR_CHECK(
        esp_wifi_set_mode(WIFI_MODE_STA));

    ESP_ERROR_CHECK(
        esp_wifi_set_config(
            WIFI_IF_STA, &wifi_config));

    ESP_ERROR_CHECK(esp_wifi_start());

    ESP_ERROR_CHECK(
        esp_wifi_set_ps(WIFI_PS_NONE));

    printf("Connecting to Wi-Fi...\n");

    xEventGroupWaitBits(
        wifi_events,
        WIFI_CONNECTED_BIT,
        pdFALSE,
        pdTRUE,
        portMAX_DELAY);

    printf("Wi-Fi connected\n");
}

// Called after SNTP updates system time
static void sync_callback(struct timeval *tv)
{
    struct timeval now;

    int64_t before = esp_timer_get_time();
    gettimeofday(&now, NULL);
    int64_t after = esp_timer_get_time();

    int64_t local_us = (before + after) / 2;

    int64_t wall_us =
        (int64_t)now.tv_sec * 1000000LL
        + now.tv_usec;

    int64_t new_offset = wall_us - local_us;

    portENTER_CRITICAL(&clock_lock);

    bool previously_synced = synchronized;

    int64_t correction =
        new_offset - clock_offset_us;

    clock_offset_us = new_offset;
    synchronized = true;

    portEXIT_CRITICAL(&clock_lock);

    if (previously_synced) {
        printf("SYNC,%" PRId64 ",%" PRId64 "\n",
               local_us, correction);
    } else {
        printf("INITIAL_SYNC,%" PRId64 "\n",
               local_us);
    }
}

// Start SNTP
static void sntp_start(void)
{
    esp_sntp_setoperatingmode(
        SNTP_OPMODE_POLL);

    esp_sntp_setservername(0, NTP_SERVER);

    sntp_set_sync_mode(
        SNTP_SYNC_MODE_IMMED);

    sntp_set_time_sync_notification_cb(
        sync_callback);

    sntp_set_sync_interval(
        SYNC_INTERVAL_MS);

    esp_sntp_init();

    printf("SNTP started: %s\n", NTP_SERVER);
}

typedef struct {
    int64_t local_us;
    int64_t wall_us;
    bool synced;
} pulse_sample_t;

// GPIO interrupt
static void pulse_isr(void *arg)
{
    pulse_sample_t sample;

    portENTER_CRITICAL_ISR(&clock_lock);

    sample.local_us = esp_timer_get_time();
    sample.synced = synchronized;

    sample.wall_us = sample.synced
        ? sample.local_us + clock_offset_us
        : 0;

    portEXIT_CRITICAL_ISR(&clock_lock);

    BaseType_t task_woken = pdFALSE;

    xQueueSendFromISR(
        pulse_queue, &sample, &task_woken);

    if (task_woken) {
        portYIELD_FROM_ISR();
    }
}

void app_main(void)
{
    esp_err_t ret = nvs_flash_init();

    if (ret == ESP_ERR_NVS_NO_FREE_PAGES ||
        ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {

        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }

    ESP_ERROR_CHECK(ret);

    pulse_queue = xQueueCreate(
        32, sizeof(pulse_sample_t));

    configASSERT(pulse_queue != NULL);

    wifi_init();
    sntp_start();

    gpio_config_t config = {
        .pin_bit_mask = (1ULL << PULSE_PIN),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_ENABLE,
        .intr_type = GPIO_INTR_POSEDGE
    };

    ESP_ERROR_CHECK(gpio_config(&config));

    ESP_ERROR_CHECK(
        gpio_install_isr_service(0));

    ESP_ERROR_CHECK(
        gpio_isr_handler_add(
            PULSE_PIN, pulse_isr, NULL));

    printf("Waiting for pulses on GPIO27...\n");

    printf("Pulse,Local_us,Wall_us,Synced\n");

    uint32_t count = 0;
    pulse_sample_t sample;

    while (1) {
        if (xQueueReceive(
                pulse_queue,
                &sample,
                portMAX_DELAY)) {

            count++;

            printf(
                "%" PRIu32 ",%" PRId64
                ",%" PRId64 ",%d\n",
                count,
                sample.local_us,
                sample.wall_us,
                sample.synced);
        }
    }
}
