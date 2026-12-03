# 第三方依赖与版权说明

## SLAMTEC RPLIDAR SDK

- 上游：<https://github.com/Slamtec/rplidar_sdk>
- 固定提交：`99478e5fb90de3b4a6db0080acacd373f8b36869`
- 版本：2.1.0
- 本仓库路径：`rplidar_live/vendor/rplidar_sdk/`
- 许可证及原版权：`rplidar_live/vendor/rplidar_sdk/LICENSE`

本仓库包含 SDK 核心源码和构建文件，保留上游版权及 BSD 许可证；不包含上游 GPL 演示程序。

## ESP-IDF 与 USB Host 组件

ESP32 工程通过 `main/idf_component.yml` 和 `dependencies.lock` 声明 ESP-IDF / Espressif USB Host 组件版本。组件由 ESP-IDF 构建工具下载，不随本源码包分发；各组件遵循其上游许可证。

## 可选串口诊断依赖

`esp32_lidar_probe/capture_serial.py` 使用 pySerial；它是可选开发工具依赖，不是电脑端平台的运行依赖。安装项列于 `esp32_lidar_probe/requirements-tools.txt`，库本身不随此仓库分发。

## 项目自有文件

本次打包保留项目现有状态，未替作者为自有代码、文档或训练数据新增开源许可证。公开可见不表示在此额外授予使用许可。
