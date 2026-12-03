#include "wifi_transport.h"
#include "wifi_config.private.h"
#include <stdio.h>
#include <string.h>
#include <errno.h>
#include <inttypes.h>
#include <stdlib.h>
#include <assert.h>
#include <unistd.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "esp_event.h"
#include "esp_wifi.h"
#include "esp_netif.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_random.h"
#include "nvs_flash.h"
#include "lwip/sockets.h"
#include "lwip/tcp.h"

static const char *TAG = "LIDAR_WIFI";
static volatile bool online, requested;
static QueueHandle_t frames;
static portMUX_TYPE state_lock = portMUX_INITIALIZER_UNLOCKED;
static char device_json[512], device_id[48];
static uint32_t device_version, frame_sequence, frame_drops;
static bool stopped_pending, stopped_ok, motor_stopped_ok;
static esp_netif_t *station;

bool wifi_scan_requested(void) { return requested; }

void wifi_report_stopped(bool stop_ok, bool motor_ok)
{
    portENTER_CRITICAL(&state_lock);
    stopped_ok = stop_ok; motor_stopped_ok = motor_ok; stopped_pending = true;
    portEXIT_CRITICAL(&state_lock);
}

void wifi_set_device(uint8_t model, uint8_t major, uint8_t minor, uint8_t hardware, uint8_t health, const uint8_t *serial)
{
    char sid[33], text[512];
    for (unsigned i = 0; i < 16; i++) snprintf(sid + i * 2, 3, "%02x", serial[i]);
    snprintf(text, sizeof(text), "{\"type\":\"device\",\"model_code\":%u,\"firmware\":\"%u.%02u\",\"hardware\":%u,\"health\":%u,\"serial\":\"%s\",\"transport\":\"esp32_wifi\",\"device_id\":\"%s\"}\n", model, major, minor, hardware, health, sid, device_id);
    portENTER_CRITICAL(&state_lock);
    memcpy(device_json, text, strlen(text) + 1); device_version++;
    portEXIT_CRITICAL(&state_lock);
}

void wifi_publish_frame(wifi_frame_t *frame)
{
    frame->id = ++frame_sequence;
    if (!requested || !online) return;
    if (xQueueSend(frames, frame, 0) != pdTRUE) frame_drops++;
}

static void wifi_event(void *arg, esp_event_base_t base, int32_t event, void *data)
{
    if (base == WIFI_EVENT && event == WIFI_EVENT_STA_START) esp_wifi_connect();
    else if (base == WIFI_EVENT && event == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_event_sta_disconnected_t *info = data;
        online = false; requested = false;
        ESP_LOGW(TAG, "Wi-Fi disconnected, reason=%u; reconnecting", info->reason);
        esp_wifi_connect();
    } else if (base == IP_EVENT && event == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *info = data;
        online = true;
        ESP_LOGI(TAG, "WIFI_CONNECTED IP="IPSTR" TCP=8888 SSID=%s", IP2STR(&info->ip_info.ip), LIDAR_WIFI_SSID);
    }
}

static void announce_task(void *arg)
{
    int fd = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP), enable = 1;
    if (fd < 0) { vTaskDelete(NULL); return; }
    setsockopt(fd, SOL_SOCKET, SO_BROADCAST, &enable, sizeof(enable));
    while (true) {
        if (online) {
            esp_netif_ip_info_t ip;
            if (esp_netif_get_ip_info(station, &ip) == ESP_OK) {
                char text[256];
                int n = snprintf(text, sizeof(text), "{\"type\":\"rplidar_esp32\",\"protocol\":1,\"device_id\":\"%s\",\"port\":8888,\"ip\":\""IPSTR"\"}", device_id, IP2STR(&ip.ip));
                struct sockaddr_in dest = {.sin_family = AF_INET, .sin_port = htons(8889)};
                dest.sin_addr.s_addr = ip.ip.addr | ~ip.netmask.addr;
                sendto(fd, text, n, 0, (struct sockaddr *)&dest, sizeof(dest));
                dest.sin_addr.s_addr = htonl(INADDR_BROADCAST);
                sendto(fd, text, n, 0, (struct sockaddr *)&dest, sizeof(dest));
            }
        }
        vTaskDelay(pdMS_TO_TICKS(2000));
    }
}

static bool send_all(int fd, const char *text, size_t length)
{
    while (length) {
        int n = send(fd, text, length, 0);
        if (n <= 0) return false;
        text += n; length -= n;
    }
    return true;
}

static bool send_frame(int fd, const wifi_frame_t *f, char *out, size_t capacity)
{
    int n = snprintf(out, capacity, "{\"type\":\"frame\",\"id\":%"PRIu32",\"estimated_scan_start_us\":%"PRId64",\"device_scan_end_us\":%"PRId64",\"raw_count\":%"PRIu32",\"zero_count\":%"PRIu32",\"transport_dropped_frames\":%"PRIu32",\"time_source\":\"esp32_usb_receive\",\"points\":[", f->id, f->start_us, f->end_us, f->raw_count, f->zero_count, frame_drops);
    if (n < 0 || (size_t)n >= capacity) return false;
    size_t used = n;
    for (unsigned i = 0; i < f->count; i++) {
        const wifi_point_t *p = &f->points[i];
        n = snprintf(out + used, capacity - used, "%s[%.3f,%.2f,%u]", i ? "," : "", p->angle_q6 / 64.0f, p->distance_q2 / 4.0f, p->quality);
        if (n < 0 || (size_t)n >= capacity - used) return false;
        used += n;
    }
    if (used + 4 > capacity) return false;
    memcpy(out + used, "]}\n", 3); used += 3;
    return send_all(fd, out, used);
}

static void tcp_task(void *arg)
{
    wifi_frame_t *frame = malloc(sizeof(*frame));
    char *out = malloc(32768);
    assert(frame && out);
    int server = socket(AF_INET, SOCK_STREAM, IPPROTO_IP), yes = 1;
    assert(server >= 0);
    setsockopt(server, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    struct sockaddr_in address = {.sin_family = AF_INET, .sin_port = htons(8888), .sin_addr.s_addr = htonl(INADDR_ANY)};
    ESP_ERROR_CHECK(bind(server, (struct sockaddr *)&address, sizeof(address)) == 0 ? ESP_OK : ESP_FAIL);
    assert(listen(server, 1) == 0);
    ESP_LOGI(TAG, "TCP_SERVER_READY port=8888; UDP discovery=8889");
    while (true) {
        struct sockaddr_in peer; socklen_t size = sizeof(peer);
        int client = accept(server, (struct sockaddr *)&peer, &size);
        if (client < 0) { vTaskDelay(pdMS_TO_TICKS(500)); continue; }
        struct timeval timeout = {.tv_sec = 1};
        setsockopt(client, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
        setsockopt(client, IPPROTO_TCP, TCP_NODELAY, &yes, sizeof(yes));
        ESP_LOGI(TAG, "Mac connected: %s", inet_ntoa(peer.sin_addr));
        xQueueReset(frames);
        char text[768];
        int n = snprintf(text, sizeof(text), "{\"type\":\"hello\",\"protocol\":\"rplidar_wifi_v1\",\"device_id\":\"%s\"}\n", device_id);
        bool alive = send_all(client, text, n);
        uint32_t sent_version = 0;
        int64_t heartbeat = esp_timer_get_time();
        char commands[128]; size_t used = 0;
        while (alive && online) {
            int got = recv(client, commands + used, sizeof(commands) - used - 1, MSG_DONTWAIT);
            if (got == 0) break;
            if (got < 0 && errno != EAGAIN && errno != EWOULDBLOCK) break;
            if (got > 0) {
                used += got; commands[used] = 0;
                char *newline;
                while ((newline = strchr(commands, '\n'))) {
                    *newline = 0;
                    if (!strcmp(commands, "START")) {
                        portENTER_CRITICAL(&state_lock); stopped_pending = false; portEXIT_CRITICAL(&state_lock);
                        requested = true;
                    } else if (!strcmp(commands, "STOP")) {
                        requested = false;
                    }
                    size_t consumed = newline - commands + 1;
                    memmove(commands, commands + consumed, used - consumed);
                    used -= consumed; commands[used] = 0;
                }
                if (used == sizeof(commands) - 1) break;
            }
            bool ack, scan_ok, motor_ok; uint32_t version;
            portENTER_CRITICAL(&state_lock);
            ack = stopped_pending; scan_ok = stopped_ok; motor_ok = motor_stopped_ok;
            if (ack) stopped_pending = false;
            version = device_version;
            if (version != sent_version) memcpy(text, device_json, sizeof(device_json));
            portEXIT_CRITICAL(&state_lock);
            if (ack) {
                char ack_json[128];
                n = snprintf(ack_json, sizeof(ack_json), "{\"type\":\"stopped\",\"stop_ok\":%s,\"motor_stop_ok\":%s}\n", scan_ok ? "true" : "false", motor_ok ? "true" : "false");
                alive = send_all(client, ack_json, n);
            }
            if (alive && version != sent_version) {
                alive = send_all(client, text, strlen(text));
                const char *mode = "{\"type\":\"mode\",\"name\":\"Normal · ESP32 Wi-Fi\",\"sample_period_us\":0}\n";
                if (alive) alive = send_all(client, mode, strlen(mode));
                sent_version = version;
            }
            if (alive && xQueueReceive(frames, frame, pdMS_TO_TICKS(40)) == pdTRUE && requested)
                alive = send_frame(client, frame, out, 32768);
            int64_t now = esp_timer_get_time();
            if (alive && now - heartbeat > 2000000) {
                n = snprintf(text, sizeof(text), "{\"type\":\"heartbeat\",\"device_time_us\":%"PRId64",\"transport_dropped_frames\":%"PRIu32"}\n", now, frame_drops);
                alive = send_all(client, text, n); heartbeat = now;
            }
        }
        requested = false;
        shutdown(client, SHUT_RDWR); close(client);
        ESP_LOGI(TAG, "Mac disconnected; requesting motor stop");
    }
}

void wifi_transport_init(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase()); err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    station = esp_netif_create_default_wifi_sta();
    ESP_ERROR_CHECK(esp_netif_set_hostname(station, "esp32-rplidar"));
    uint8_t mac[6];
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_wifi_get_mac(WIFI_IF_STA, mac));
    snprintf(device_id, sizeof(device_id), "a1-%02x%02x%02x-%08"PRIx32, mac[3], mac[4], mac[5], esp_random());
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, wifi_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, wifi_event, NULL));
    wifi_config_t config = {0};
    memcpy(config.sta.ssid, LIDAR_WIFI_SSID, strlen(LIDAR_WIFI_SSID));
    memcpy(config.sta.password, LIDAR_WIFI_PASSWORD, strlen(LIDAR_WIFI_PASSWORD));
    config.sta.threshold.authmode = WIFI_AUTH_WPA2_PSK;
    config.sta.pmf_cfg.capable = true;
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &config));
    frames = xQueueCreate(2, sizeof(wifi_frame_t));
    assert(frames);
    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    assert(xTaskCreate(tcp_task, "lidar_tcp", 6144, NULL, 5, NULL) == pdPASS);
    assert(xTaskCreate(announce_task, "lidar_discovery", 4096, NULL, 4, NULL) == pdPASS);
    ESP_LOGI(TAG, "Connecting to configured hotspot %s", LIDAR_WIFI_SSID);
}
