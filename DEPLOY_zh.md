# 部署与使用手册

适用版本：2.0.0（自动绕圈识别版，算法版本 `auto-laps-v2`）。本文面向部署人员和自动化部署工具（如 Codex）；每一步都给出可直接执行的命令和判断成功的标准。

---

## 一、部署前须知

| 项目 | 要求 |
|---|---|
| 操作系统 | **macOS**（主要使用环境）；**Linux** 可用（已在 Linux 上完成编译与全部自动测试）。Windows 不支持直接运行。 |
| Python | 3.11 或更高。**只用标准库，不需要 `pip install`、不需要虚拟环境。** |
| 编译工具 | `clang++` 和 `make`。macOS：`xcode-select --install`；Debian/Ubuntu：`sudo apt-get install -y clang make`。 |
| Node.js | 可选，仅用于运行前端测试；运行时不需要。 |
| 网络 | 服务只监听本机 `127.0.0.1`，网页必须在运行服务的同一台电脑上打开。 |
| 硬件 | SLAMTEC RPLIDAR A1。USB 直连，或经 ESP32-S3 固件走 Wi-Fi（可选）。部署和自检不需要连接雷达。 |

目录结构：

```text
smart-training-cone/
├── DEPLOY_zh.md            本文件
├── AGENTS.md               给自动化部署工具的简明指令
├── README.md               项目概览
├── rplidar_live/           电脑端服务（Python）、网页、SLAMTEC SDK 源码
│   ├── server.py           入口
│   ├── recordings/         运行数据目录（首次启动自动创建，含 SQLite 数据库）
│   ├── README_zh.md        功能与接口说明
│   └── ALGORITHM_zh.md     自动识别算法与参数说明
├── esp32_lidar_probe/      ESP32-S3 固件（仅 Wi-Fi 方案需要）
├── examples/               示例录制与评分
└── scripts/
    ├── verify_install.py   部署自检
    └── import_sample_data.py  导入示例数据
```

---

## 二、全新部署（电脑端）

以下命令均在**解压后的项目根目录**执行。

### 1. 检查环境

```bash
python3 --version
```

```bash
clang++ --version && make --version
```

成功标准：Python 显示 3.11 或更高；两个编译工具都能输出版本号。

### 2. 编译雷达采集程序

```bash
make -C rplidar_live
```

成功标准：生成 `rplidar_live/bin/lidar_stream`，命令退出码为 0。在 macOS 上约需几秒到一分钟。（服务启动时如发现该程序缺失也会自动编译，提前编译是为了尽早发现问题。）

### 3. 运行部署自检

```bash
python3 scripts/verify_install.py
```

自检内容：环境、编译、全部自动测试、在临时端口和临时数据目录启动服务、检查网页与主要接口。**不连接雷达，不改动正式数据目录。** 约需 1 分钟。

成功标准：最后一行为 `N/N checks passed`，退出码为 0。若只想快速检查（跳过自动测试）：

```bash
python3 scripts/verify_install.py --quick
```

### 4. （可选）导入示例数据

仅在正式数据目录还不存在时使用；已有数据库时脚本会拒绝覆盖。

```bash
python3 scripts/import_sample_data.py
```

### 5. 启动服务

```bash
cd rplidar_live && python3 server.py
```

成功标准：终端输出 `Local: http://127.0.0.1:8765/`。在同一台电脑的浏览器打开该地址。按 `Ctrl+C` 停止（会先保存正在进行的录制）。macOS 也可以双击 `rplidar_live/start.command` 启动。

常用参数：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--port` | 8765 | 网页端口 |
| `--recordings-dir` | `rplidar_live/recordings` | 数据目录（录制、评分、训练者、参数都在其中的 SQLite 数据库里） |
| `--serial` | `/dev/cu.usbserial-120` | 默认串口（页面中可再选） |
| `--baudrate` | 115200 | A1 使用 115200 |
| `--autostart` | 关 | 启动后立即用默认串口开始扫描 |

### 6. 连接雷达

- **USB**：插入雷达 USB 转接板，页面「连接方式」选择对应串口（macOS 通常为 `/dev/cu.usbserial-*`，Linux 为 `/dev/ttyUSB*`），波特率 115200，点「开始扫描」。
  - Linux 若提示无权限：`sudo usermod -aG dialout $USER` 后重新登录。
- **Wi-Fi（ESP32）**：见第五节。

### 7.（可选）开机自动运行

macOS（launchd）。把 `/项目绝对路径` 替换为实际路径后保存为 `~/Library/LaunchAgents/com.smarttrainingcone.server.plist`：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.smarttrainingcone.server</string>
  <key>ProgramArguments</key><array><string>/usr/bin/python3</string><string>server.py</string></array>
  <key>WorkingDirectory</key><string>/项目绝对路径/rplidar_live</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/tmp/smart-training-cone.log</string>
  <key>StandardErrorPath</key><string>/tmp/smart-training-cone.log</string>
</dict></plist>
```

```bash
launchctl load ~/Library/LaunchAgents/com.smarttrainingcone.server.plist
```

Linux（systemd 用户服务）。保存为 `~/.config/systemd/user/smart-training-cone.service`：

```ini
[Unit]
Description=Smart Training Disk
[Service]
WorkingDirectory=/项目绝对路径/rplidar_live
ExecStart=/usr/bin/python3 server.py
Restart=on-failure
KillSignal=SIGINT
[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload && systemctl --user enable --now smart-training-cone
```

注意：`/usr/bin/python3` 必须是 3.11+；若不是，改为实际路径（`which python3`）。同一个数据目录同一时间只能有一个服务在运行。

---

## 三、从旧版本升级

旧版本指「人工确认分圈」版本。数据库结构会在首次启动时**自动升级**，旧的录制和评分报告都保留并可查看。

1. 停止正在运行的旧服务（`Ctrl+C`，或停止 launchd / systemd 服务）。
2. **备份数据目录**（服务停止后整体复制，包括 `-wal`、`-shm` 文件）：

   ```bash
   cp -R 旧项目路径/rplidar_live/recordings ~/smart-training-cone-backup-$(date +%Y%m%d)
   ```

3. 解压新版本源码包。若放在新目录，把旧的 `rplidar_live/recordings/` 整个复制到新目录的同一位置，或启动时用 `--recordings-dir` 指向旧目录。**不要只复制 `.sqlite3` 文件。**
4. 在新目录执行第二节的第 2、3、5 步。
5. 打开页面，在「训练评分记录」中确认旧报告仍在（旧报告会标注「人工确认分圈（旧版记录）」）。

---

## 四、首次现场使用与校准（必须做）

自动识别目前只在合成点云上验证过。正式使用前请按以下顺序完成一次现场校准。

1. **摆放**：雷达放在标志碟中心，水平放置，周围约 2.5 m 内尽量没有会移动的物体。
2. **开始扫描**，前约 2 秒让检测范围内**无人**，等页面提示背景学习完成。
3. **确认方向**：进入「动作训练」，开始一次训练，让训练者站在目标环上约 0.6 秒，然后**顺时针**（从上往下看）走一圈。面板应显示「顺时针」且角度增长。若显示反了：页面「算法参数 → 雷达安装方向」切换为「倒装」并保存。
4. **确认目标环半径**：在训练设置里填入实际的目标环内、外半径（默认 0.6–1.0 m）。
5. **录制标定数据**：勾选「训练期间自动录制原始点云」，完成 2–3 段真实训练（不同速度，其中一组故意漏圈）。
6. **评估与调参**：在「历史录制」打开这些录制，切到「点云观测」，用「真值标注」标出若干落脚位置和分圈时刻，在「算法参数」中调整后点「用参数编辑器中的值评估」，满意后「保存为当前参数」。参数含义见 `rplidar_live/ALGORITHM_zh.md`。

---

## 五、（可选）ESP32 Wi-Fi 方案

仅在雷达需要无线连接时部署。需要 ESP-IDF 6.1 开发环境。

```bash
cd esp32_lidar_probe && cp main/wifi_config.example.h main/wifi_config.private.h
```

编辑 `main/wifi_config.private.h`，把 `YOUR_WIFI_SSID`、`YOUR_WIFI_PASSWORD` 改为实际的 2.4 GHz Wi-Fi 名称和密码（**该文件已被 git 忽略，不要提交**）。然后在 ESP-IDF 环境中：

```bash
idf.py build
```

烧录需要连接实际开发板，由现场人员执行 `idf.py -p <串口> flash`。之后电脑与 ESP32 连接同一 Wi-Fi，页面「连接方式」选择「Wi-Fi · 自动发现 ESP32」（或输入设备 IP）。端口：TCP 8888、UDP 发现 8889，需在电脑防火墙中放行。

Wi-Fi 链路点云较稀疏，脚步指标会出现较多「未评估」；绕圈识别受影响较小。详见 `esp32_lidar_probe/README.md` 与 `WIFI_SETUP.md`。

---

## 六、日常使用流程

1. 启动服务，打开 `http://127.0.0.1:8765/`。
2. 选择串口，点「开始扫描」；前 2 秒保持场地无人。
3. 切换到「动作训练」：选择训练者（或「＋ 新建训练者」）、组数和每组目标时间，点「开始训练」。
4. 训练者在目标环上站定后开始跑：顺时针一圈 → 换向 → 逆时针一圈为一组，组间在环上停下休息即可。**全程无需操作**，达到计划组数后自动出报告。
5. 报告页：查看每组时间、得分、动作结果、命中率与节奏；识别有误时在「识别有误？直接修正」中修改并保存。
6. 「训练评估」查看成绩趋势或生成 AI 分析；「历史数据」可按训练日期或姓名筛选、批量导出。
7. 结束时点「停止」，或直接 `Ctrl+C` 停止服务。

---

## 七、数据与备份

- 所有数据都在数据目录（默认 `rplidar_live/recordings/`）的 `recordings.sqlite3` 中：原始点云录制、评分报告、训练者、算法参数、真值标注。
- 备份：停止服务后复制整个数据目录。服务运行时不要单独移动数据库或 WAL 文件。
- 报告导出：页面「导出结果」（单份 JSON）或「历史数据 / 训练评估」中的 CSV / JSON 批量导出。

---

## 八、常见问题

| 现象 | 原因与处理 |
|---|---|
| 启动时 `make` 报错 | 未安装编译工具，见第一节。 |
| 页面没有串口可选 | 检查 USB 线；Linux 检查 `dialout` 权限；点串口旁的刷新按钮。 |
| 页面显示「正在学习场地背景」不结束 | 确认雷达在转、有点云；可在「算法参数」点「重新学习场地背景」，期间让场地无人。 |
| 站着不动的训练者识别不到 | 开始扫描时场地里有人，被学进了背景。让训练者离开检测范围后点「重新学习场地背景」。 |
| 顺／逆时针反了 | 「算法参数 → 雷达安装方向」切换。 |
| 一直不开始第一组 | 训练者需在目标环附近（不超过外半径 + 0.6 m）静止约 0.6 秒才进入就绪。 |
| 显示「等待重试本组」 | 训练者丢失或采集中断超过 3 秒（`max_gap_ms` 的默认值）。数据恢复后重新站定，再从顺时针开始本组。 |
| 设备断开 | USB：服务每 2 秒自动重连，最多 5 次；之后需手动点「开始扫描」。Wi-Fi：30 秒内恢复则录制不中断。 |
| 用反向代理或局域网其他电脑访问失败 | 设计如此：服务只接受 `127.0.0.1` / `localhost` 的请求，以防网页被外部网站调用。请在本机访问。 |
| 端口被占用 | `python3 server.py --port 8766`。 |
| 服务异常退出后重启 | 进行中的实时训练会把已识别的组保存为报告；历史分析会自动重新运行。 |
