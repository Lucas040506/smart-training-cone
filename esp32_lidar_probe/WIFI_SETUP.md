# 手机热点无线点云

## 当前链路

A1 Type-C 数据口 → ESP32-S3 原生 OTG → 手机热点 YOUR_WIFI_SSID → Mac → 本机前端 http://127.0.0.1:8765/ 。
充电宝的稳定 5V USB 输出连接 ESP32 的 TTL/COM Type-C 口，OTG 口保持连接雷达。
Mac 和 ESP32 必须连接同一热点；手机支持 2.4 GHz，iPhone 可开启最大兼容性。
从 `main/wifi_config.example.h` 复制生成被 Git 忽略的 `main/wifi_config.private.h`，填入自己的热点名称与密码，再构建固件。仓库不包含真实凭据。

## 使用

保持本机服务运行，在前端选择「Wi-Fi · 自动发现 ESP32」，设备 IP 留空，然后开始扫描。
如果服务未启动：在 `rplidar_live` 目录运行 `python3 server.py --serial wifi://auto --autostart`。
手动地址也可填入前端的设备 IP 框。设备地址由当前网络分配；192.0.2.10 仅为文档示例，连接时请填写实际地址。

充电宝启动后，ESP32 自动连接热点。Mac 自动发现设备并尝试重连；收到 START 指令后启动雷达扫描。
页面停止按钮会发送 STOP，ESP32 执行停止扫描和 DTR 电机控制后返回结果。
断网或 Mac 连接断开时，请求停止雷达；网络恢复后由 Mac 重连并发送 START。
保持至少一个实时页面开启；未录制时关闭全部页面约 10 秒，平台会自动停止扫描。

历史录制沿用原有「开始录制／结束录制」和时间戳列表。Wi-Fi 断开时，已录制帧自动保存为中断的会话；不会把断线后的新设备会话混写进同一段录制。

## 数据与接口

- ESP32 TCP 8888：每行一个 JSON 消息，握手 `rplidar_wifi_v1`。
- Mac 建立连接后发 `START\n`；停止时发 `STOP\n`，等待 stopped 确认。
- ESP32 UDP 8889：广播设备发现消息，Mac 保存最近地址以用于自动连接。
- 帧包含完整的一圈：`id`、`raw_count`、`zero_count`、`points`、ESP32 端扫描起止时间与网络队列丢帧计数。
- points 为 `[角度°, 距离mm, 质量0–255]`；所有非零距离点都会传输，不是串口日志中的抽样点。
- 使用 A1 普通扫描模式；点密度与之前 SDK 的 Sensitivity 模式不同。
- Mac 接收程序添加 `received_at_ms`；保留 ESP32 时间戳。ESP32 时间为 USB 接收估计，不代表精确触地时刻。
- 网络发送采用独立任务和有界队列，USB 回调不等待 Wi-Fi。

## 文件

- ESP32：`main/main.c`、`main/wifi_transport.c`、`main/wifi_transport.h`
- Mac：`rplidar_live/wifi_stream.py`；前端和 server.py 已支持 Wi-Fi 来源。
- `backup/usb_probe_working.bin`：增加 Wi-Fi 前的可用 USB 测试固件。
- `backup/original_first_1mb.bin`：最初固件的前 1 MiB。本次写入和 NVS 区域均在该备份内，未执行整片擦除。

本文的网络名称、地址与设备标识已经模板化；原始日志及固件备份未公开。
