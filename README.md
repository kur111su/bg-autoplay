# Hearthstone Battlegrounds macOS Autoplay

基于实时 `Power.log` 解析 + 模拟器对齐 + RL 策略顾问的 macOS 酒馆战棋自动鼠标执行器（纯 `ctypes` 调用 CoreGraphics / CoreFoundation，无第三方 GUI 自动化依赖）。

## 文件结构

| 文件 | 说明 |
| --- | --- |
| `autoplay.py` | 自动打牌主循环：全自动连打（`--loop`）、模型/坐标/源码热重载、时空扭曲酒馆与锁定手牌识别、战绩统计与未实现步骤黑匣子 |
| `macinput.py` | macOS Quartz 底层鼠标模拟：平滑贝塞尔弧线拖拽、Unity 按钮防吞点击、自动焦点拉起、屏幕左上角急停（Failsafe） |
| `layout.json` | 16:9 客户端归一化坐标表（含 1–10 张手牌扇形表、右下角安全归位区 `park`、2–5 选 1 间距） |
| `hero_rank.json` | 英雄优先级打分表（开局自动选英雄） |
| `advise.py` | RL 模型推理子进程桥接：动态扫描最新权重、自动生成推理配置、异常自动重启恢复、真实对手写入 |
| `bg_powerlog.py` / `actions.py` / `replay.py` | `Power.log` 实时解析、动作提取与状态对齐 |
| `calib_shots.py` | 客户端坐标自动截屏标定工具 |
| `save_games.py` / `export_live_boards.py` | 局间自动归档对局日志并导出真实对手场面库 |

## 核心特性

- **操作精准与容错**：操作完自动归位右下角安全区防悬停遮挡；超时自动右键复位并慢速重试；自动留档带红点标注的错误截图到 `errors/`；记录未实现/受阻步骤到 `unfulfilled.jsonl`。
- **完整交互支持**：买/卖/打出/磁力/刷新/冻结/升本/英雄技能/战吼与主动随从目标、发现与饰品确认、时空扭曲酒馆（`BG34_BlackMarket`）、锁定手牌（`LITERALLY_UNPLAYABLE`）过滤、结束回合前换位站位。
- **无缝热更新**：局间自动监测并热切换新模型、热重载 `layout.json`、源码改动自动原地 `os.execv` 重启（保留终端「辅助功能」权限）。
- **安全急停**：随时把鼠标甩到屏幕左上角 `(x ≤ 8, y ≤ 8)` 或按 `Ctrl-C` 立即停止。

## 快速使用

前提：macOS 终端已开启「系统设置 → 隐私与安全性 → 辅助功能」，且炉石客户端开启 `Power.log`。

```bash
# 1. 检查标定坐标（鼠标依次停在各按钮和槽位上）
python3 autoplay.py --probe

# 2. 只打印建议与坐标，不动鼠标
python3 autoplay.py --dry

# 3. 逐步确认执行
python3 autoplay.py --confirm

# 4. 全自动连续打牌（推荐先用 --speed safe，可选 fast / normal / safe）
python3 autoplay.py --loop --speed safe

# 5. 查看历史挂机战绩统计
python3 autoplay.py --stats
```
