# V8.0 开发期测试脚手架（普通用户不需要运行）

这些文件不是自动钓鱼程序的一部分，也不会被启动 BAT 调用。  
`ui_harness.py` 使用**合成捕获 + 真实游戏帧 + FakeClickBackend**：验证状态机、权限检查、UI、日志、CSV 与“点击调用次数/参数”，**不发送真实鼠标点击，也不能代替真机实点验收**。

## 样本（`samples/`）

- `pos_132652.jpg`、`pos_132702.jpg`：真实完整帧，鱼钩可见；
- `neg_132102.jpg`：陆地，无鱼钩，有黄色花朵；
- `neg_132418.jpg`、`neg_132603.jpg`：水边等待，无鱼钩，有黄色玩家标记；
- `labels.json`：样本标签。

样本为 JPEG q92（2560×1600）；检测结果与原 PNG 基本一致。仅用于本项目识别/UI 测试。

## 文件

- `unit_tests.py`：22 项离线测试（不启动 Tk/WGC、不发送点击）：
  - 检测器 2 正/3 负样本、缩放、阈值；
  - 状态机：单帧不点、2 帧确认、持续/闪烁不重复、清空重新布防；延迟/取消点击；
  - 控制器：干跑、每钩一次、跳过、失败自动关闭、命中态拒绝启用、暂停后不点、延迟干跑/点击/取消；
  - 识别线程完整 CSV、真实 max_score；
  - 后端发送前复核、按住时长、只发 LEFTDOWN/LEFTUP、sleep(hold_s)；
  - 权限：本机完整性读取、Low→Medium / Medium→High 判 UIPI 风险、无法读取目标时的判定；
  - preflight UIPI 拦截（Medium 程序→High 目标拒绝；同权限通过）；
  - 默认机制（延迟 0/按住 100）、正式版标题、权限/收杆参考文案、管理员主 BAT 名称；
  - 静态边界、只读 Win32 检查。
- `ui_harness.py`：合成目标窗口 + 合成捕获 + FakeClickBackend；3 个会话，**76 项检查**。
- `target_window.py`：合成目标窗口（标题 `Synthetic Capture Target (Test Only)`，不涉及游戏）。

## 运行（在包根目录）

```powershell
py -3 dev_tests/unit_tests.py
py -3 dev_tests/ui_harness.py
```

- 当前环境：`windows-capture 2.0.1`、`numpy 2.5.5`、`Pillow 13.0.0`、`opencv-python 5.1.0.95`、Python 3.12.2。
- 测试会短暂创建合成窗口、把观察窗口置顶；不会操作《星布谷地》，不会发送鼠标/键盘输入。
- `ui_harness.py` 的点击后端是 `FakeClickBackend`：只记录调用；**不会**调用真实 `SendInput`。
- 输出截图与合成证据在 `dev_tests/artifacts/`；**合成截图/证据不能当作真实识别或真实点击验收证据**。
- 本机（Low 完整性 DSH shell）无法运行真实 WGC；`ui_harness.py` 使用合成捕获。真实验收见 `docs/V8.0稳定性验收.md`（真实游戏管理员模式 32/32）。

## 测试结果摘要（2026-12-15）

- `unit_tests.py`：**22/22 通过**。
- `ui_harness.py`：**76/76 项 true**；合成目标与测试进程同权限 → `UIPI风险=否`；默认 **0 ms 延迟 / 100 ms 按住**；干跑 2 次 `would_click`、启用后 2 次 `click`；每次仅一次；无取消；FakeClickBackend 实际点击调用 2 次；4 张命中 JPG；完整检测 CSV 约 341 行；真实最高分 0.9651；`confirm_ms` 约 38–49 ms、`click_duration_ms=100`；界面显示权限标签，日志含 `收杆参考（本轮）`。
- 权限/输入：本机完整性读取正常；同权限测试窗口真实 `SendInput` 点击被收到 1 次且光标不变（V7.4 阶段自检）；`preflight` 在目标权限更高时拒绝（单元测试模拟）。
- **真实游戏 32/32 自动收杆验收见 `docs/V8.0稳定性验收.md`；合成测试本身不是真机验收。**
