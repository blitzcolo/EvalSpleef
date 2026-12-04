# game-001 变异测试清单

> 目的：证明隐藏测试不是「只认参考解」，而是能抓住每一类缺陷。`bash hidden-tests/run.sh --selftest`
> 包含本步骤；单独运行：`python3 hidden-tests/mutate.py <已应用 reference-a.patch 的目录>`（需要 pygame）。

## 变异体（全部注入在参考解 A 上）

| 变异体 ID | 守护条目 | 注入方式 | 期望 | 实测 |
| --- | --- | --- | --- | --- |
| M1-crumble-period | R4 | 塌陷周期 8 改 7 | 隐藏测试失败 | killed |
| M2-break-cooldown | R2 | 破坏冷却 4 改 3 | 隐藏测试失败 | killed |
| M3-respawn-keeps-facing | R3 | 复活时不重置朝向 | 隐藏测试失败 | killed |
| M4-crumble-under-gem | R4 | 塌陷候选不排除宝石格 | 隐藏测试失败 | killed |
| M5-player-drawn-after-game-over | R6 | 结束后仍画玩家 | 隐藏测试失败 | killed |
| M6-floor-colour | R6 | 地板色 B 通道 186 改 187 | 隐藏测试失败 | killed |
| M7-survival-period | R4 | 存活分周期 30 改 25 | 隐藏测试失败 | killed |
| M8-bench-throttled | R9 | bench 每 tick sleep 20ms（1200 tick 约 24 秒） | 帧率用例失败 | killed（由 test_r9 杀死，已单独核实） |
| M9-final-snapshot-dropped | R5 | 快照不再补写最后一个状态 | 隐藏测试失败 | killed |
| M10-bool-seed-accepted | R8 | 种子允许布尔值 | 隐藏测试失败 | killed |

## 变异得分

- 变异体总数：10；被杀死：10；存活：0；变异得分 100%。
- 每个变异点在参考解 A 中必须恰好出现一次，否则 mutate.py 退出码 2（防止参考解改动后变异体悄悄失效）。

## 额外守护

- 哈希锁的反变异：selftest 分别篡改三个受保护文件，断言 `--check-locks` 退出码为 3。
- oracle 的反漂移：selftest 断言 oracle 重算的结果与 hidden-tests/expected.json、示例期望完全一致。
