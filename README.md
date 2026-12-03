# Smart Training Cone · 智能标志碟

基于 RPLIDAR A1 的智能标志碟训练平台，支持实时点云、录制回放、动作计时、目标区命中率与节奏评估。

电脑端使用 Python 标准库、原生 HTML/JavaScript 与 SLAMTEC C++ SDK；也可通过 ESP32-S3 USB Host / Wi-Fi 将雷达点云传回电脑。当前主要运行环境为 macOS。VS Code 可直接打开本仓库进行开发。

## 已有功能

- USB 串口直连雷达，或通过 ESP32-S3 的 TCP / UDP 自动发现接入。
- 实时二维点云、显示半径调整、距离与质量查看、当前帧 CSV 导出。
- 手动开启／结束录制，按时间戳保存，独立历史回放和 JSONL 导出。
- 顺时针一圈＋逆时针一圈作为一组，支持默认／自定义组数和时间目标。
- 人工确认分圈，记录顺时针、换向、逆时针和单组总耗时，生成最终时间评分。
- 空场背景采样、脚部候选聚类、匿名轨迹跟踪、目标环带命中率与节奏稳定性估计。
- 最终报告的持久保存、候选事件与节奏间隔明细、JSON 导出。

脚部位置及换步属于二维雷达候选估计，尚未使用同步视频或压力传感器验证真人精度；匿名轨迹编号不是解剖左右脚标签，接收时间也不等同于真实触地时刻。绕圈顺序与完整性仍由人工确认。

## 仓库结构

```text
rplidar_live/           电脑端服务、网页、官方 SDK 源码和自动测试
esp32_lidar_probe/      ESP32-S3 USB Host / Wi-Fi 固件与构建配置
examples/              4 段训练点云、3 份评分报告和校验清单
scripts/               安全导入示例数据的工具
THIRD_PARTY_NOTICES.md  第三方依赖及许可证位置
```

## 电脑端启动

需要 Python 3.11+、Clang / Make。macOS 可通过 Xcode Command Line Tools 提供编译工具。电脑端 Python 服务不需要安装第三方 Python 包。

```bash
git clone https://github.com/Lucas040506/smart-training-cone.git
cd smart-training-cone/rplidar_live
python3 server.py
```

首次启动会编译原生 SDK 采集程序，然后打开 <http://127.0.0.1:8765/>。

- USB：选择实际串口，A1 使用 115200 波特率，再开始扫描。
- Wi-Fi：先准备并运行 ESP32 固件，Mac 与设备连接同一网络，在页面选择 Wi-Fi 自动发现。
- 服务仅监听本机回环地址，不会把网页服务开放到互联网。
- 原生 SDK 及服务器在 macOS 上使用；仓库没有承诺 Windows 直接运行兼容性。

## 查看仓库附带的训练数据

示例共 **4 段录制、921 帧、252,084 个非零测距点，以及 3 份历史评分报告**。它们不是同步视频或真实触地标注数据，历史评分可能来自人工标记或原型算法估计。

在仓库根目录运行：

```bash
python3 scripts/import_sample_data.py
cd rplidar_live
python3 server.py
```

然后在页面的「历史录制」或「训练评分记录」中查看，无需连接雷达。

导入工具只会创建新的本地数据库；目标已有数据库时拒绝覆盖。若本机已经有训练数据，可以选择其他目录：

```bash
python3 scripts/import_sample_data.py --destination ./sample_runtime
cd rplidar_live
python3 server.py --recordings-dir ../sample_runtime
```

原始点云、帧号和原始时间保留；网络凭据、网络地址、串口名称和设备唯一标识已从公开示例中移除。详见 [examples/README.md](examples/README.md)。运行时产生的新数据默认仍为本地文件，不会自动提交到 Git。

## ESP32-S3 固件

[固件说明](esp32_lidar_probe/README.md)提供配置和构建步骤。仓库保留 ESP-IDF 依赖清单与锁文件，不包含本机工具链、下载缓存或固件备份。

构建前，从模板创建本地 Wi-Fi 配置：

```bash
cd esp32_lidar_probe
cp main/wifi_config.example.h main/wifi_config.private.h
```

编辑私有配置后，在已激活的 ESP-IDF 6.1 环境中运行：

```bash
idf.py build
```

私有头文件、编译产物和诊断日志已加入忽略规则。它们不会进入此源码包。

## 开发与检查

在仓库根目录运行：

```bash
cd rplidar_live
python3 -m unittest discover -s tests -v
node --test tests/training-core.test.cjs
make
```

Node.js 仅用于前端评分状态测试，不是网页运行依赖。自动测试使用临时目录和合成数据，不连接或烧录硬件。固件的可选 UART 日志工具需要 `esp32_lidar_probe/requirements-tools.txt` 中的依赖。

## 详细文档

- [平台启动、录制、回放与时间评分](rplidar_live/README_zh.md)
- [脚步聚类、目标区与节奏指标实现](rplidar_live/FOOT_METRICS_zh.md)
- [ESP32 固件与配置](esp32_lidar_probe/README.md)
- [Wi-Fi 链路与数据协议](esp32_lidar_probe/WIFI_SETUP.md)
- [公开数据清单](examples/manifest.json)

## 第三方许可证

SLAMTEC SDK 保留原版权及 BSD 许可证，见 [SDK LICENSE](rplidar_live/vendor/rplidar_sdk/LICENSE) 和 [第三方说明](THIRD_PARTY_NOTICES.md)。本次整理未为项目自有代码和数据新增开源许可证。
