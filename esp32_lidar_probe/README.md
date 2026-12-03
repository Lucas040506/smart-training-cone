# ESP32-S3 RPLIDAR USB Host / Wi-Fi 固件

本工程使用 ESP32-S3 的原生 USB Host 读取 RPLIDAR A1，通过 TCP 点云流和 UDP 发现接入电脑端 `rplidar_live`。它支持 CP210x、CH340/341、FTDI 和通用 CDC USB 串口设备。

## 构建

使用已配置的 ESP-IDF 6.1 环境。工程的组件版本由 `main/idf_component.yml` 与 `dependencies.lock` 固定。

```bash
cp main/wifi_config.example.h main/wifi_config.private.h
```

将私有头文件中的两个占位值修改为自己的 2.4 GHz Wi-Fi 名称和密码，然后运行：

```bash
idf.py build
```

或在同一 ESP-IDF 环境中运行 `python3 idf_local.py build`。此包装工具读取环境变量，不依赖作者电脑的绝对路径。

仓库不包含私有 Wi-Fi 配置、本机 ESP-IDF 工具链、managed_components 下载缓存、编译产物、原固件备份或串口日志。

## 使用链路

- 雷达的数据接口连接 ESP32 的原生 OTG 接口；ESP32 需要稳定供电。
- Mac 与 ESP32 连接同一 Wi-Fi／热点。
- 在仓库的 `rplidar_live` 目录启动 `python3 server.py`。
- 网页选择「Wi-Fi · 自动发现 ESP32」，再开始扫描。
- 如自动发现不可用，可在网页输入设备实际 IP。

固件 TCP 端口为 8888，UDP 发现端口为 8889。Mac 建立连接后发送 START，停止时发送 STOP；断开连接时固件请求停止扫描和电机。完整协议见 [WIFI_SETUP.md](WIFI_SETUP.md)。

## 可选诊断工具

`capture_serial.py` 仅用于读取诊断 UART 日志；运行时自动创建本地 logs 目录。需要先安装可选依赖：

```bash
python3 -m pip install -r requirements-tools.txt
python3 capture_serial.py --port /dev/cu.usbserial-XXXX --seconds 30
```

替换为实际串口。`--reset` 是显式的开发板复位选项；本次源码整理没有连接、复位或烧录硬件。

## 验证记录

[USB 历史测试摘要](VERIFICATION.md)与 [Wi-Fi 历史测试摘要](WIFI_VERIFICATION.md)保留已有项目的测试结论；其中网络和设备标识已模板化。原始日志及固件备份未公开。这些摘要不表示本次打包重新进行了硬件实测。
