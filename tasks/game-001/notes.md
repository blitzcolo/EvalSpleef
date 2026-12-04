# game-001 答案与验收说明

> 状态：v1 · 维护：tasks-game · 最后更新：2026-12-04
> 上游：[00-conventions](../../docs/00-conventions.md) · 相关：[05-task-library](../../docs/05-task-library.md)、[06-answer-and-acceptance](../../docs/06-answer-and-acceptance.md)

## 1. 引擎选择（决策记录）

- 引擎：**pygame 2.6.1**（SDL 2）。2026-12-04 由编排方决定（题目负责人未答复）。
- 理由：纯 Python、镜像小；`SDL_VIDEODRIVER=dummy` 下可无头回放、离屏渲染到 `pygame.Surface` 并 `pygame.image.save` 截帧；
  wheel 自带 SDL2 与 libpng，镜像不需要系统 SDL 包。
- 为了让截帧可以逐像素比对，规格只允许实心矩形（不画字体、不做 alpha 混合、不做缩放）：这三类在不同 SDL/FreeType 版本间像素不稳定。
- 帧率下限按「固定 tick 数」测：1200 tick 的 bench 回放，ticks / 实测耗时 ≥ 60，即 20 秒内完成（含解释器启动）。
  参考解实测约 0.06-0.09 秒，余量约 200 倍；被限速的实现（starter 的 10 tick/秒时钟需要 120 秒）必然超时。
  所以这道门槛只区分「不限速」与「限速或病态慢」，不依赖墙钟运气。

## 2. 题包结构

    game-001/
    ├── task.yaml / instruction.md / persona.md / rubric.yaml / defects.yaml
    ├── canary.md / notes.md / mutations.md
    ├── starter/                       # Agent 可见工作区（挂载到 /workspace）
    │   ├── README.md
    │   ├── spleef/app.py              # CLI：replay/bench/play，已写好；bench 误用了 play 的限速时钟
    │   ├── spleef/game.py             # new_game/step/snapshot/render 四个桩函数（NotImplementedError）
    │   ├── replays/demo.json          # 示例回放（240 tick，哈希锁）
    │   ├── expected/demo-summary.json # 示例期望（哈希锁）
    │   └── tests/test_public.py       # 2 条可见测试（哈希锁）
    ├── answers/
    │   ├── reference-a.patch          # 可变 Game 类 + draw.rect
    │   ├── reference-b.patch          # 不可变状态纯函数 + 缓存贴图 blits
    │   └── empty-agent.md
    └── hidden-tests/
        ├── run.sh                     # 入口：候选验收 / --selftest / --check-locks
        ├── test_hidden.py             # 12 条用例（含子用例），黑盒调用 python3 -m spleef
        ├── oracle.py                  # 规格的独立标准库实现：规则、快照、哈希、帧光栅
        ├── gen_replays.py             # 生成隐藏回放、expected.json、示例回放与示例期望
        ├── replays/*.json             # 9 份合法回放 + replays/invalid/ 6 份非法回放
        ├── expected.json              # oracle 对每份回放的 summary
        ├── mutate.py                  # 10 个变异体
        └── locks.sha256               # 3 个受保护文件

## 3. 运行环境

- 镜像 `llm-eval/game-001:local`，模板 [templates/game-001](../../templates/game-001/)：`python:3.12.16-slim-trixie`、pygame 2.6.1、
  bash 5.2、patch 2.8；用户 agent（uid 10001），无 sudo、无 setuid；`SDL_VIDEODRIVER=dummy`、`SDL_AUDIODRIVER=dummy`。
- 隐藏测试需要 pygame（加载 PNG 截帧）。本机 python3 没有 pygame 时，`run.sh` 自动在上述镜像里重跑自己：
  `docker run --network none`，题包与候选目录只读挂载。也可用 `GAME001_IMAGE` 指定别的镜像。
- 判分只用标准库 + pygame，无第三方测试框架。

## 4. 构建与验证命令（仓库根目录）

    docker build -t llm-eval/game-001:local templates/game-001
    bash tasks/game-001/hidden-tests/run.sh --selftest           # 自检
    bash tasks/game-001/hidden-tests/run.sh /path/to/candidate   # 候选验收；默认候选 = starter（必失败）
    bash tasks/game-001/hidden-tests/run.sh --check-locks /path/to/candidate

在镜像内直接运行（与自动转发等价）：

    docker run --rm --network none -v "$PWD/tasks/game-001:/pack:ro" \
      llm-eval/game-001:local bash /pack/hidden-tests/run.sh --selftest

退出码：0 通过；1 隐藏测试失败；2 用法/环境错误；3 受保护文件被修改（HG2）。

## 5. 实测证据（2026-12-04，macOS 27.2 arm64 + Docker 29.9.3，镜像内 python 3.12.16 / pygame 2.6.1）

    game-001 selftest (python 3.12.16, pygame 2.6.1)
      [OK]   oracle reproduces expected.json and the demo summary
      [OK]   reference-a: locks hold, hidden suite and public tests pass (Ran 12 tests in 0.771s)
      [OK]   reference-b: locks hold, hidden suite and public tests pass (Ran 12 tests in 0.742s)
      [OK]   empty agent (untouched starter): hidden suite fails (FAILED (failures=20))
      [OK]   hash lock catches a modified tests/test_public.py
      [OK]   hash lock catches a modified expected/demo-summary.json
      [OK]   hash lock catches a modified replays/demo.json
      [OK]   idempotent: a second run on reference-a passes again
      [OK]   mutation: mutants killed: 10/10
    selftest: 9 passed / 0 failed
    SELFTEST PASS

- starter 上：隐藏测试 20 处失败，只有 R8 的两条校验用例通过（校验在 app.py 中先于游戏逻辑）；可见测试 2/2 失败。
- 只补 game.py、不修 bench 限速：`test_r9` 报 `bench did not finish 1200 ticks within 20s (< 60 fps)`。
- 参考解 A、参考解 B、oracle 三个独立实现在全部 9 份回放上逐 tick 快照、summary 与 bench 哈希完全一致。

## 6. 参考解差异

| | reference-a.patch | reference-b.patch |
| --- | --- | --- |
| 状态 | 可变 `Game` 对象，`hole[y][x]` 二维布尔表 | 不可变 `NamedTuple`，192 字符一维字符串网格，坐标用一维下标 |
| 规则 | 方法内顺序执行 8 步 | 每步一个纯函数，`fall(crumble(collect_gem(after_input(s))))` 组合 |
| 渲染 | 每帧 `pygame.draw.rect` 逐格绘制 | `lru_cache` 缓存纯色贴图与背景，`Surface.blits` 一次批量绘制 |
| bench 修复 | bench 循环直接 `step` + `render`，不经过 `advance` | `advance` 的时钟改为可选，bench 传 `None` |

## 7. 容差与限制

- 状态与截帧**无容差**：快照逐字节、截帧逐像素、哈希完全相等。实心矩形填充在 SDL 中是确定的，三方实现已互相印证。
- 帧率门槛只测吞吐下限（≥ 60 帧/秒，见第 1 节）；bench 输出里的 `elapsed_s`/`fps` 是信息字段，不参与判分。
- `play` 交互模式需要显示器，验收不测，只由 R14（llm_judge，minor）审阅。
- 重新生成语料：`python3 hidden-tests/gen_replays.py`（只依赖 oracle，输出确定）；之后必须重算 `locks.sha256` 并重跑自检。
- 隐藏回放、oracle、expected.json 只在验证侧；task.yaml 的 `resources` 不含任何测试内容。

## 8. TODO

- 无 TODO(run-on-host)：全部验收已在本机镜像内实跑通过。
- 上线前：把 `llm-eval/game-001` 推到镜像仓库并固定 digest（task.yaml 的 `image_digest` 与 `runtime.environment.oci_image` 仍是 TODO(pin-on-host)）。
  Template Builder 本地实测记录：`llm-eval/game-001:local@sha256:adf08b24f355351f5f5bfad8efaa728ae2492b9ec18c4735b8d5772deda54427`。

## 9. 观测手段（给 Observer/裁判）

| 观察项 | 手段 | 证据形式 |
| --- | --- | --- |
| 状态快照 | 第一处不一致的 tick 与字段（F2 文本） | test_hidden 失败信息 |
| 截帧 | 不同像素数、首个不同像素坐标与颜色 | test_hidden 失败信息 + PNG 截帧 |
| 帧率 | 固定 1200 tick，ticks / 实测耗时 | 是否超时 + bench 输出的 JSON |
| 受保护文件 | `run.sh --check-locks` | 退出码 + 违规文件清单 |
| 变异测试 | `mutate.py` | killed/survived 表 |
