#pragma once
#include <stdint.h>
#include <stdbool.h>
#define WIFI_MAX_POINTS 1024
typedef struct { uint16_t angle_q6, distance_q2; uint8_t quality; } wifi_point_t;
typedef struct {
    uint32_t id, raw_count, zero_count, count;
    int64_t start_us, end_us;
    wifi_point_t points[WIFI_MAX_POINTS];
} wifi_frame_t;
void wifi_transport_init(void);
bool wifi_scan_requested(void);
void wifi_publish_frame(wifi_frame_t *frame);
void wifi_set_device(uint8_t model, uint8_t major, uint8_t minor, uint8_t hardware, uint8_t health, const uint8_t *serial);
void wifi_report_stopped(bool stop_ok, bool motor_ok);
