#include "sl_lidar.h"
#include "sl_lidar_driver.h"

#include <chrono>
#include <csignal>
#include <cstdlib>
#include <iomanip>
#include <iostream>
#include <memory>
#include <sstream>
#include <string>
#include <thread>

namespace {
volatile std::sig_atomic_t interrupted = 0;
void onSignal(int) { interrupted = 1; }

std::string quote(const std::string& value) {
    std::ostringstream out;
    out << '"';
    for (unsigned char ch : value) {
        if (ch == '"' || ch == '\\') out << '\\' << ch;
        else if (ch < 0x20) out << "\\u" << std::hex << std::setw(4) << std::setfill('0') << int(ch) << std::dec;
        else out << ch;
    }
    out << '"';
    return out.str();
}

void error(const std::string& stage, sl_result result) {
    std::ostringstream message;
    message << stage << " failed (0x" << std::hex << result << ')';
    std::cout << "{\"type\":\"error\",\"stage\":" << quote(stage)
              << ",\"message\":" << quote(message.str()) << "}\n" << std::flush;
}

struct Session {
    // The channel must outlive the driver.
    std::unique_ptr<sl::IChannel> channel;
    std::unique_ptr<sl::ILidarDriver> driver;
    ~Session() {
        bool stopOK = true, motorOK = true;
        if (driver && driver->isConnected()) {
            stopOK = SL_IS_OK(driver->stop());
            std::this_thread::sleep_for(std::chrono::milliseconds(200));
            motorOK = SL_IS_OK(driver->setMotorSpeed(0));
            driver->disconnect();
        }
        std::cout << "{\"type\":\"stopped\",\"stop_ok\":" << (stopOK ? "true" : "false")
                  << ",\"motor_stop_ok\":" << (motorOK ? "true" : "false") << "}\n" << std::flush;
    }
};
}

int main(int argc, char** argv) {
    if (argc != 3) {
        std::cerr << "Usage: lidar_stream SERIAL_PORT BAUDRATE\n";
        return 2;
    }
    std::signal(SIGINT, onSignal);
    std::signal(SIGTERM, onSignal);
    std::signal(SIGPIPE, onSignal);
    Session session;
    session.channel.reset(*sl::createSerialPortChannel(argv[1], std::atoi(argv[2])));
    session.driver.reset(*sl::createLidarDriver());
    if (!session.channel || !session.driver) {
        error("create_driver", SL_RESULT_INSUFFICIENT_MEMORY);
        return 1;
    }
    auto& driver = *session.driver;
    sl_result result = driver.connect(session.channel.get());
    if (SL_IS_FAIL(result)) { error("connect", result); return 1; }
    if (interrupted) return 0;

    sl_lidar_response_device_info_t info = {};
    result = driver.getDeviceInfo(info);
    if (SL_IS_FAIL(result)) { error("device_info", result); return 1; }
    sl_lidar_response_device_health_t health = {};
    result = driver.getHealth(health);
    if (SL_IS_FAIL(result)) { error("health", result); return 1; }
    if (health.status == SL_LIDAR_STATUS_ERROR) {
        error("device_health_error", SL_RESULT_OPERATION_FAIL);
        return 1;
    }
    std::ostringstream serial;
    for (unsigned char ch : info.serialnum) serial << std::hex << std::setw(2) << std::setfill('0') << int(ch);
    std::ostringstream firmware;
    firmware << (info.firmware_version >> 8) << '.' << (info.firmware_version & 0xff);
    std::cout << "{\"type\":\"device\",\"model_code\":" << int(info.model)
              << ",\"firmware\":" << quote(firmware.str()) << ",\"hardware\":" << int(info.hardware_version)
              << ",\"serial\":" << quote(serial.str()) << ",\"health\":" << int(health.status)
              << ",\"sdk_version\":" << quote(SL_LIDAR_SDK_VERSION) << "}\n" << std::flush;
    if (interrupted) return 0;
    result = driver.setMotorSpeed();
    if (SL_IS_FAIL(result)) { error("start_motor", result); return 1; }
    if (interrupted) return 0;
    sl::LidarScanMode mode = {};
    result = driver.startScan(false, true, 0, &mode);
    if (SL_IS_FAIL(result)) { error("start_scan", result); return 1; }
    std::cout << "{\"type\":\"mode\",\"name\":" << quote(mode.scan_mode)
              << ",\"sample_period_us\":" << mode.us_per_sample << "}\n" << std::flush;

    unsigned long long frameID = 0;
    int timeouts = 0;
    while (!interrupted) {
        sl_lidar_response_measurement_node_hq_t nodes[8192];
        size_t count = sizeof(nodes) / sizeof(nodes[0]);
        sl_u64 scanStartUS = 0;
        result = driver.grabScanDataHqWithTimeStamp(nodes, count, scanStartUS, 1000);
        if (interrupted) break;
        if (result == SL_RESULT_OPERATION_TIMEOUT && ++timeouts < 5) continue;
        if (SL_IS_FAIL(result)) { error("read_scan", result); return 1; }
        timeouts = 0;
        driver.ascendScanData(nodes, count);
        const auto received = std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch()).count();
        size_t zeroCount = 0;
        std::ostringstream out;
        out << std::fixed << std::setprecision(3)
            << "{\"type\":\"frame\",\"id\":" << ++frameID
            << ",\"received_at_ms\":" << received << ",\"estimated_scan_start_us\":" << scanStartUS
            << ",\"raw_count\":" << count << ",\"points\":[";
        bool first = true;
        for (size_t index = 0; index < count; ++index) {
            const auto& node = nodes[index];
            if (!node.dist_mm_q2) { ++zeroCount; continue; }
            if (!first) out << ',';
            first = false;
            out << '[' << node.angle_z_q14 * 90.0 / 16384.0 << ','
                << node.dist_mm_q2 / 4.0 << ',' << int(node.quality) << ']';
        }
        out << "],\"zero_count\":" << zeroCount << "}";
        std::cout << out.str() << '\n' << std::flush;
        if (!std::cout) break;
    }
    return 0;
}
