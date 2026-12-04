# AGENTS.md — 部署与维护指令（供 Codex 等编码代理使用）

完整的人工说明见 `DEPLOY_zh.md`。本文件只列出代理需要执行和遵守的内容。

## 项目是什么

智能标志碟训练平台：电脑端 Python 服务（`rplidar_live/server.py`）读取 RPLIDAR A1 点云，网页（`rplidar_live/web/`）自动识别绕圈训练并评分。原生采集程序由 SLAMTEC SDK 源码（`rplidar_live/vendor/`）编译。`esp32_lidar_probe/` 是可选的 ESP32-S3 Wi-Fi 固件。

## 部署步骤（按顺序执行，在仓库根目录）

1. 检查环境：`python3 --version` 必须 ≥ 3.11；`clang++ --version` 与 `make --version` 必须可用。
   - 缺编译器时：macOS 请用户运行 `xcode-select --install`（需图形确认）；Debian/Ubuntu 为 `sudo apt-get install -y clang make`。
2. 编译：`make -C rplidar_live`。成功标准：存在 `rplidar_live/bin/lidar_stream`。
3. 自检：`python3 scripts/verify_install.py`。成功标准：最后一行为 `N/N checks passed`，退出码 0。只有它通过，才能向用户报告部署成功。
4. 启动：`cd rplidar_live && python3 server.py`（前台运行，`Ctrl+C` 停止）。成功标准：输出 `Local: http://127.0.0.1:8765/`。
   - 若用户要求开机自启动，使用 `DEPLOY_zh.md` 第二节第 7 步的 launchd / systemd 模板，替换实际绝对路径。

升级旧版本时，先停止旧服务并备份 `rplidar_live/recordings/` 整个目录（含 `-wal`、`-shm`），再按 `DEPLOY_zh.md` 第三节执行。数据库结构会自动迁移。

## 必须遵守

- **不要 `pip install` 任何东西，不要创建虚拟环境。** 服务端只用 Python 标准库；不存在 requirements 文件是正常的。
- **不要删除、移动或覆盖 `rplidar_live/recordings/`**（或 `--recordings-dir` 指定的目录）。那里是用户的全部训练数据。测试和自检只使用临时目录。
- **不要修改 `server.py` 的监听地址（127.0.0.1）和 Host / Origin 校验**，不要为了"能远程访问"而改成 0.0.0.0 或加反向代理。这是有意的安全设计。
- 同一数据目录同一时间只能有一个服务进程。启动前确认没有旧进程占用（`lsof -i :8765` 或检查端口）。
- 不要提交 `esp32_lidar_probe/main/wifi_config.private.h`、数据目录、`rplidar_live/bin/`、SDK `output/` 等（已在 `.gitignore`）。
- 不要替用户烧录 ESP32 或操作实际硬件；需要时给出命令由用户执行。
- `node` 只用于前端测试，不是运行依赖；没有 Node 时自检会跳过该项，不算失败。
- Windows 不受支持。

## 修改代码后的检查

在 `rplidar_live/` 目录：

```bash
python3 -m unittest discover -s tests -v
node --test tests/training-core.test.cjs
```

识别算法在 `rplidar_live/analysis/`；测试数据由 `rplidar_live/tests/sim.py` 合成（不需要硬件）。算法参数的定义、范围和默认值集中在 `analysis/params.py`，改动参数时同步更新 `rplidar_live/ALGORITHM_zh.md` 的参数表。

## 部署后需要告知用户的事项

- 首次在真实场地使用前必须校准：确认顺／逆时针方向（必要时在「算法参数」切换雷达安装方向），并用「真值标注」评估参数。见 `DEPLOY_zh.md` 第四节。
- 开始扫描后前约 2 秒场地内不能有人（背景学习）。
- 网页只能在运行服务的电脑上打开：`http://127.0.0.1:8765/`。
