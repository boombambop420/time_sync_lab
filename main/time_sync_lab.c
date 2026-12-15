#if __has_include("wifi_credentials.h")
#include "wifi_credentials.h"   /* local file, ignored by git */
#endif
#include <stdio.h>
#include <stdint.h>
#include <inttypes.h>
#include <stdbool.h>
#include <string.h>
#include <stdlib.h>
#include <sys/time.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/event_groups.h"

#include "driver/gpio.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "nvs_flash.h"

#include "lwip/sockets.h"
#include "lwip/inet.h"

#ifndef WIFI_SSID
#define WIFI_SSID "CHANGE_ME"
#endif
#ifndef WIFI_PASSWORD
#define WIFI_PASSWORD "CHANGE_ME"
#endif

#define PTP_SERVER "172.20.10.8"
#define PTP_PORT 5005

#define PULSE_PIN GPIO_NUM_27
#define WIFI_CONNECTED_BIT BIT0

#define NUM_SAMPLES 10
#define SAMPLE_INTERVAL_MS 200
#define SYNC_INTERVAL_MS 15000

static QueueHandle_t pulse_queue;
static EventGroupHandle_t wifi_events;

static portMUX_TYPE clock_lock =
    portMUX_INITIALIZER_UNLOCKED;

static int64_t min_offset_us = 0;
static int64_t median_offset_us = 0;
static bool synchronized = false;
static int64_t last_sync_local_us = 0;

typedef struct {
    int64_t local_us;
    int64_t min_wall_us;
    int64_t median_wall_us;
    bool synced;
    int64_t sync_age_us;
} pulse_sample_t;

// Convert timestamps to network byte order
static void encode_u64(uint8_t *buf, uint64_t value)
{
    for (int i = 0; i < 8; i++) {
        buf[7-i] = value & 0xFF;
        value >>= 8;
    }
}

// Decode network byte order
static uint64_t decode_u64(const uint8_t *buf)
{
    uint64_t value = 0;

    for (int i = 0; i < 8; i++) {
        value = (value << 8) | buf[i];
    }

    return value;
}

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

// Initialize Wi-Fi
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

// Sorting function for median filter
static int compare_offsets(
    const void *a, const void *b)
{
    int64_t x = *(const int64_t *)a;
    int64_t y = *(const int64_t *)b;

    return (x > y) - (x < y);
}

// PTP-style synchronization task
static void ptp_task(void *arg)
{
    struct sockaddr_in server = {0};

    server.sin_family = AF_INET;
    server.sin_port = htons(PTP_PORT);
    server.sin_addr.s_addr =
        inet_addr(PTP_SERVER);

    int sock = socket(
        AF_INET, SOCK_DGRAM, IPPROTO_UDP);

    if (sock < 0) {
        printf("Socket creation failed\n");
        vTaskDelete(NULL);
        return;
    }

    struct timeval timeout = {
        .tv_sec = 1,
        .tv_usec = 0
    };

    setsockopt(
        sock, SOL_SOCKET, SO_RCVTIMEO,
        &timeout, sizeof(timeout));

    if (connect(sock,
                (struct sockaddr *)&server,
                sizeof(server)) < 0) {
        printf("UDP connect failed\n");
        close(sock);
        vTaskDelete(NULL);
        return;
    }

    uint32_t round = 0;

    printf("PTP client started: %s:%d\n",
           PTP_SERVER, PTP_PORT);

    while (1) {

        TickType_t round_start =
            xTaskGetTickCount();

        round++;

        int64_t offsets[NUM_SAMPLES];
        int64_t best_delay = INT64_MAX;
        int64_t best_offset = 0;

        int valid = 0;

        for (int i = 0; i < NUM_SAMPLES; i++) {

            uint8_t request[8];
            uint8_t response[24];

            // t1: client transmission timestamp
            int64_t t1 = esp_timer_get_time();

            encode_u64(request, (uint64_t)t1);

            int sent = send(
                sock, request, sizeof(request), 0);

            if (sent != sizeof(request)) {
                printf("PTP_SEND_ERROR\n");
                vTaskDelay(pdMS_TO_TICKS(
                    SAMPLE_INTERVAL_MS));
                continue;
            }

            int received;
            int64_t t4 = 0;
            bool matched = false;

            int64_t deadline = t1 + 1000000;

            while (esp_timer_get_time() < deadline) {

                int64_t remaining =
                    deadline - esp_timer_get_time();

                if (remaining <= 0) {
                    break;
                }

                struct timeval rx_timeout = {
                    .tv_sec = remaining / 1000000,
                    .tv_usec = remaining % 1000000
                };

                setsockopt(
                    sock, SOL_SOCKET, SO_RCVTIMEO,
                    &rx_timeout, sizeof(rx_timeout));

                received = recv(
                    sock, response, sizeof(response), 0);

                t4 = esp_timer_get_time();

                if (received < 0) {
                    break;
                }

                if (received != sizeof(response)) {
                    continue;
                }

                int64_t echoed_t1 =
                    (int64_t)decode_u64(response);

                if (echoed_t1 != t1) {
                    printf("PTP_STALE_PACKET_DISCARDED\n");
                    continue;
                }

                if (t4 > deadline) {
                    break;
                }

                matched = true;
                break;
            }

            if (!matched) {
                printf("PTP_TIMEOUT\n");
                vTaskDelay(pdMS_TO_TICKS(
                    SAMPLE_INTERVAL_MS));
                continue;
            }

            int64_t t2 =
                (int64_t)decode_u64(response + 8);

            int64_t t3 =
                (int64_t)decode_u64(response + 16);

            // Round-trip network delay
            int64_t delay =
                (t4 - t1) - (t3 - t2);

            // Server-to-client clock correction
            int64_t offset =
                ((t2 - t1) + (t3 - t4)) / 2;

            if (delay < 0) {
                printf("PTP_INVALID_DELAY\n");
                vTaskDelay(pdMS_TO_TICKS(
                    SAMPLE_INTERVAL_MS));
                continue;
            }

            offsets[valid++] = offset;

            if (delay < best_delay) {
                best_delay = delay;
                best_offset = offset;
            }

            printf(
                "PTP_SAMPLE,%" PRIu32 ",%d,"
                "%" PRId64 ",%" PRId64 ","
                "%" PRId64 ",%" PRId64 ","
                "%" PRId64 ",%" PRId64 "\n",
                round, i + 1,
                t1, t2, t3, t4,
                delay, offset);

            vTaskDelay(pdMS_TO_TICKS(
                SAMPLE_INTERVAL_MS));
        }

        // Require at least half the samples
        if (valid >= NUM_SAMPLES / 2) {

            qsort(offsets, valid,
                  sizeof(int64_t),
                  compare_offsets);

            int64_t median;

            if (valid % 2 == 0) {
                median = offsets[valid/2 - 1]
                    + (offsets[valid/2]
                    - offsets[valid/2 - 1]) / 2;
            } else {
                median = offsets[valid/2];
            }

            portENTER_CRITICAL(&clock_lock);

            min_offset_us = best_offset;
            median_offset_us = median;
            last_sync_local_us = esp_timer_get_time();
            synchronized = true;

            portEXIT_CRITICAL(&clock_lock);

            printf(
                "PTP_SYNC,%" PRIu32 ",%d,"
                "%" PRId64 ",%" PRId64 ","
                "%" PRId64 "\n",
                round, valid, best_delay,
                best_offset, median);

        } else {
            printf("PTP_INSUFFICIENT_SAMPLES\n");
        }

        vTaskDelayUntil(
            &round_start,
            pdMS_TO_TICKS(SYNC_INTERVAL_MS));
    }
}

// GPIO pulse interrupt
static void pulse_isr(void *arg)
{
    pulse_sample_t sample;

    portENTER_CRITICAL_ISR(&clock_lock);

    sample.local_us = esp_timer_get_time();
    sample.synced = synchronized;

    sample.sync_age_us = synchronized
        ? sample.local_us - last_sync_local_us
        : -1;

    sample.min_wall_us = synchronized
        ? sample.local_us + min_offset_us
        : 0;

    sample.median_wall_us = synchronized
        ? sample.local_us + median_offset_us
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

    xTaskCreate(
        ptp_task,
        "ptp_task",
        8192,
        NULL,
        5,
        NULL);

    printf("Waiting for pulses on GPIO27...\n");

    printf(
        "Pulse,Local_us,MinWall_us,"
        "MedianWall_us,Synced,SyncAge_us\n");

    uint32_t count = 0;
    pulse_sample_t sample;

    while (1) {

        if (xQueueReceive(
                pulse_queue,
                &sample,
                portMAX_DELAY)) {

            count++;

            printf(
                "%" PRIu32 ",%" PRId64 ","
                "%" PRId64 ",%" PRId64 ",%d,%" PRId64 "\n",
                count,
                sample.local_us,
                sample.min_wall_us,
                sample.median_wall_us,
                sample.synced,
                sample.sync_age_us);
        }
    }
}
