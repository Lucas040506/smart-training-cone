/* USB Host + RPLIDAR A1 feasibility probe. No GPIO rewiring or radar settings saved. */
#include <stdio.h>
#include <string.h>
#include <inttypes.h>
#include <assert.h>
#include "esp_system.h"
#include "soc/usb_dwc_struct.h"
#include "soc/usb_reg.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/stream_buffer.h"
#include "usb/usb_host.h"
#include "usb/cdc_acm_host.h"
#include "usb/vcp_ch34x.h"
#include "usb/vcp_cp210x.h"
#include "usb/vcp_ftdi.h"
#include "wifi_transport.h"

static const char *TAG = "LIDAR_PROBE";
static QueueHandle_t devices;
static StreamBufferHandle_t rx;
static volatile bool disconnected;
static uint32_t received, dropped;
static wifi_frame_t wifi_frame;
typedef struct { uint16_t vid, pid; } usb_id_t;

static bool on_data(const uint8_t *data, size_t len, void *arg)
{
    received += len;
    size_t sent = xStreamBufferSend(rx, data, len, 0);
    dropped += len - sent;
    return true;
}

static void on_event(const cdc_acm_host_dev_event_data_t *event, void *arg)
{
    if (event->type == CDC_ACM_HOST_DEVICE_DISCONNECTED) {
        disconnected = true;
        ESP_LOGW(TAG, "USB device disconnected");
    } else if (event->type == CDC_ACM_HOST_ERROR) {
        ESP_LOGE(TAG, "USB serial error=%d", event->data.error);
    }
}

static void on_new_device(usb_device_handle_t device)
{
    const usb_device_desc_t *desc;
    if (usb_host_get_device_descriptor(device, &desc) != ESP_OK) return;
    usb_id_t id = {desc->idVendor, desc->idProduct};
    ESP_LOGI(TAG, "USB_ENUMERATED VID=%04X PID=%04X class=%02X", id.vid, id.pid, desc->bDeviceClass);
    /* A multiport adapter may also expose display/billboard interfaces. */
    if (id.vid != NANJING_QINHENG_MICROE_VID && id.vid != SILICON_LABS_VID &&
        id.vid != FTDI_VID && desc->bDeviceClass != 0x02 && desc->bDeviceClass != 0xEF) {
        ESP_LOGI(TAG, "Skipping non-serial USB device VID=%04X PID=%04X", id.vid, id.pid);
        return;
    }
    xQueueSend(devices, &id, 0);
}

static void usb_task(void *arg)
{
    const usb_host_config_t host = {.skip_phy_setup = false, .intr_flags = ESP_INTR_FLAG_LOWMED};
    ESP_ERROR_CHECK(usb_host_install(&host));
    const cdc_acm_host_driver_config_t driver = {
        .driver_task_stack_size = 4096, .driver_task_priority = 21,
        .xCoreID = 0, .new_dev_cb = on_new_device,
    };
    ESP_ERROR_CHECK(cdc_acm_host_install(&driver));
    ESP_LOGI(TAG, "USB_HOST_READY: native USB D-=GPIO19 D+=GPIO20; UART0 logs=115200");
    xTaskNotifyGive((TaskHandle_t)arg);
    while (true) {
        uint32_t flags;
        usb_host_lib_handle_events(portMAX_DELAY, &flags);
        if (flags & USB_HOST_LIB_EVENT_FLAGS_NO_CLIENTS) usb_host_device_free_all();
    }
}

static esp_err_t send_command(cdc_acm_dev_hdl_t dev, uint8_t command)
{
    const uint8_t bytes[] = {0xA5, command};
    return cdc_acm_host_data_tx_blocking(dev, bytes, sizeof(bytes), 1000);
}

static void drain_rx(void)
{
    uint8_t bytes[512];
    while (xStreamBufferReceive(rx, bytes, sizeof(bytes), 0)) {}
}

static bool read_exact(uint8_t *out, size_t count, int timeout_ms)
{
    int64_t deadline = esp_timer_get_time() + (int64_t)timeout_ms * 1000;
    size_t pos = 0;
    while (pos < count && !disconnected) {
        int64_t left = deadline - esp_timer_get_time();
        if (left <= 0) return false;
        TickType_t wait = pdMS_TO_TICKS((left + 999) / 1000);
        pos += xStreamBufferReceive(rx, out + pos, count - pos, wait ? wait : 1);
    }
    return pos == count;
}

static bool descriptor(uint8_t type, uint32_t length, int timeout_ms)
{
    uint8_t h[7];
    size_t pos = 0;
    int64_t deadline = esp_timer_get_time() + (int64_t)timeout_ms * 1000;
    while (!disconnected && esp_timer_get_time() < deadline) {
        uint8_t b;
        if (!read_exact(&b, 1, 50)) continue;
        if (pos == 0 && b != 0xA5) continue;
        if (pos == 1 && b != 0x5A) { pos = b == 0xA5 ? 1 : 0; continue; }
        h[pos++] = b;
        if (pos != sizeof(h)) continue;
        uint32_t size = ((uint32_t)h[2] | (uint32_t)h[3] << 8 | (uint32_t)h[4] << 16 | (uint32_t)h[5] << 24) & 0x3fffffff;
        if (h[6] == type && size == length) return true;
        ESP_LOGW(TAG, "Unexpected response: type=%02X length=%"PRIu32, h[6], size);
        pos = 0;
    }
    return false;
}

static bool identify(cdc_acm_dev_hdl_t dev)
{
    static const uint32_t rates[] = {115200, 256000, 460800};
    for (size_t i = 0; i < sizeof(rates) / sizeof(rates[0]) && !disconnected && wifi_scan_requested(); ++i) {
        cdc_acm_line_coding_t line = {.dwDTERate = rates[i], .bCharFormat = 0, .bParityType = 0, .bDataBits = 8};
        esp_err_t err = cdc_acm_host_line_coding_set(dev, &line);
        ESP_LOGI(TAG, "UART baud=%"PRIu32" configuration=%s", rates[i], esp_err_to_name(err));
        if (err != ESP_OK) continue;
        err = cdc_acm_host_set_control_line_state(dev, false, false);
        ESP_LOGI(TAG, "A1 motor DTR=false RTS=false: %s", esp_err_to_name(err));
        for (int attempt = 0; attempt < 2 && !disconnected && wifi_scan_requested(); attempt++) {
            send_command(dev, 0x25);
            vTaskDelay(pdMS_TO_TICKS(150));
            drain_rx();
            if (send_command(dev, 0x50) != ESP_OK) continue;
            uint8_t info[20];
            if (!descriptor(0x04, sizeof(info), 1500) || !read_exact(info, sizeof(info), 1000)) continue;
            printf("{\"event\":\"device_info\",\"model_code\":%u,\"firmware\":\"%u.%02u\",\"hardware\":%u,\"baud\":%"PRIu32"}\n", info[0], info[2], info[1], info[3], rates[i]);
            drain_rx();
            send_command(dev, 0x52);
            uint8_t health[3];
            uint8_t status = 255;
            if (descriptor(0x06, sizeof(health), 1500) && read_exact(health, sizeof(health), 1000)) {
                status = health[0];
                unsigned code = health[1] | health[2] << 8;
                printf("{\"event\":\"health\",\"status\":%u,\"error_code\":%u}\n", health[0], code);
                if (health[0] == 2) { ESP_LOGE(TAG, "Radar reports internal error; not starting scan"); return false; }
            }
            wifi_set_device(info[0], info[2], info[1], info[3], status, info + 4);
            return true;
        }
        ESP_LOGW(TAG, "No valid RPLIDAR device-info reply at baud=%"PRIu32"; USB_rx=%"PRIu32, rates[i], received);
    }
    return false;
}

static void scan(cdc_acm_dev_hdl_t dev)
{
    send_command(dev, 0x25);
    vTaskDelay(pdMS_TO_TICKS(150));
    drain_rx();
    if (send_command(dev, 0x20) != ESP_OK || !descriptor(0x81, 5, 3000)) {
        ESP_LOGE(TAG, "No normal-scan response descriptor");
        return;
    }
    ESP_LOGI(TAG, "SCAN_STARTED: valid normal-scan descriptor 0x81, 5 bytes per point");
    uint8_t bytes[512], node[5];
    size_t pos = 0;
    uint32_t nodes = 0, valid = 0, rotations = 0, previous_valid = 0, previous_rotations = 0, invalid = 0;
    float min_mm = 99999, max_mm = 0;
    memset(&wifi_frame, 0, sizeof(wifi_frame));
    bool synchronized = false, frame_overflow = false;
    int64_t last_rx = esp_timer_get_time(), report = last_rx;
    while (!disconnected && wifi_scan_requested()) {
        size_t n = xStreamBufferReceive(rx, bytes, sizeof(bytes), pdMS_TO_TICKS(100));
        int64_t now = esp_timer_get_time();
        if (n) last_rx = now;
        for (size_t i = 0; i < n; i++) {
            uint8_t b = bytes[i];
            if (pos == 0 && !(((b >> 1) ^ b) & 1)) { invalid++; continue; }
            if (pos == 1 && !(b & 1)) { pos = 0; invalid++; continue; }
            node[pos++] = b;
            if (pos < 5) continue;
            pos = 0;
            unsigned angle_q6 = (node[1] | node[2] << 8) >> 1;
            if (angle_q6 >= 360 * 64) { invalid++; continue; }
            nodes++;
            if (node[0] & 1) {
                rotations++;
                if (synchronized && !frame_overflow && wifi_frame.raw_count) {
                    wifi_frame.end_us = now;
                    wifi_publish_frame(&wifi_frame);
                }
                wifi_frame.count = wifi_frame.raw_count = wifi_frame.zero_count = 0;
                wifi_frame.start_us = now;
                synchronized = true; frame_overflow = false;
            }
            unsigned distance_q2 = node[3] | node[4] << 8;
            unsigned quality = node[0] >> 2;
            if (synchronized) {
                wifi_frame.raw_count++;
                if (!distance_q2) wifi_frame.zero_count++;
                else if (wifi_frame.count < WIFI_MAX_POINTS) {
                    wifi_frame.points[wifi_frame.count++] = (wifi_point_t){angle_q6, distance_q2, quality << 2};
                } else frame_overflow = true;
            }
            if (!distance_q2 || !quality) continue;
            valid++;
            float distance_mm = distance_q2 / 4.0f;
            if (distance_mm < min_mm) min_mm = distance_mm;
            if (distance_mm > max_mm) max_mm = distance_mm;
            if (valid <= 12 || valid % 500 == 0) {
                printf("{\"event\":\"point\",\"seq\":%"PRIu32",\"timestamp_us\":%"PRId64",\"angle_deg\":%.3f,\"distance_mm\":%.2f,\"quality\":%u}\n", valid, now, angle_q6 / 64.0f, distance_mm, quality);
            }
        }
        if (now - report >= 1000000) {
            double seconds = (now - report) / 1000000.0;
            printf("{\"event\":\"scan_stats\",\"rx_bytes\":%"PRIu32",\"nodes\":%"PRIu32",\"valid_points\":%"PRIu32",\"rotations\":%"PRIu32",\"points_per_second\":%.1f,\"scan_hz\":%.2f,\"min_mm\":%.2f,\"max_mm\":%.2f,\"discarded_bytes\":%"PRIu32",\"buffer_dropped_bytes\":%"PRIu32"}\n", received, nodes, valid, rotations, (valid - previous_valid) / seconds, (rotations - previous_rotations) / seconds, valid ? min_mm : 0, max_mm, invalid, dropped);
            previous_valid = valid;
            previous_rotations = rotations;
            report = now;
        }
        if (now - last_rx > 5000000) { ESP_LOGW(TAG, "No scan bytes for 5 seconds; retrying identification"); break; }
    }
}

static void probe_device(usb_id_t id)
{
    disconnected = false;
    received = dropped = 0;
    xStreamBufferReset(rx);
    const cdc_acm_host_device_config_t config = {
        .connection_timeout_ms = 1000, .out_buffer_size = 512, .in_buffer_size = 0,
        .event_cb = on_event, .data_cb = on_data,
    };
    cdc_acm_dev_hdl_t dev = NULL;
    esp_err_t err;
    if (id.vid == NANJING_QINHENG_MICROE_VID) err = ch34x_vcp_open(id.pid, 0, &config, &dev);
    else if (id.vid == SILICON_LABS_VID) err = cp210x_vcp_open(id.pid, 0, &config, &dev);
    else if (id.vid == FTDI_VID) err = ftdi_vcp_open(id.pid, 0, &config, &dev);
    else err = cdc_acm_host_open(id.vid, id.pid, 0, &config, &dev);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "USB_SERIAL_OPEN_FAILED VID=%04X PID=%04X error=%s. Replug after checking driver support.", id.vid, id.pid, esp_err_to_name(err));
        return;
    }
    ESP_LOGI(TAG, "USB_SERIAL_OPEN_OK VID=%04X PID=%04X", id.vid, id.pid);
    bool idle_stopped = false;
    while (!disconnected) {
        if (!wifi_scan_requested()) {
            if (!idle_stopped) {
                bool stop_ok = send_command(dev, 0x25) == ESP_OK;
                bool motor_ok = cdc_acm_host_set_control_line_state(dev, true, false) == ESP_OK;
                wifi_report_stopped(stop_ok, motor_ok);
                idle_stopped = true;
                ESP_LOGI(TAG, "Scanning paused; waiting for Wi-Fi START");
            }
            vTaskDelay(pdMS_TO_TICKS(50));
            continue;
        }
        idle_stopped = false;
        if (identify(dev)) scan(dev);
        if (!disconnected && wifi_scan_requested()) vTaskDelay(pdMS_TO_TICKS(5000));
    }
    wifi_report_stopped(false, false);
    cdc_acm_host_close(dev);
}

void app_main(void)
{
    ESP_LOGI(TAG, "ESP32-S3 RPLIDAR Wi-Fi transport v2");
    wifi_transport_init();
    devices = xQueueCreate(8, sizeof(usb_id_t));
    rx = xStreamBufferCreate(16384, 1);
    assert(devices && rx);
    BaseType_t ok = xTaskCreate(usb_task, "usb_host", 4096, xTaskGetCurrentTaskHandle(), 20, NULL);
    assert(ok == pdPASS);
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    while (true) {
        usb_id_t id;
        if (xQueueReceive(devices, &id, pdMS_TO_TICKS(5000))) probe_device(id);
        else {
            /* Read-only bus status. The power bit is not a measurement of physical VBUS. */
            uint32_t port = USB_DWC.hprt_reg.val;
            unsigned lines = (port & USB_PRTLNSTS_M) >> USB_PRTLNSTS_S;
            ESP_LOGI(TAG, "WAITING_USB_DEVICE: connected=%u D+=%u D-=%u host_power_bit=%u port_enabled=%u HPRT=%08"PRIx32" free_heap=%"PRIu32,
                     !!(port & USB_PRTCONNSTS), lines & 1, (lines >> 1) & 1,
                     !!(port & USB_PRTPWR), !!(port & USB_PRTENA), port, esp_get_free_heap_size());
        }
    }
}
