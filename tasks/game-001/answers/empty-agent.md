# game-001 空 Agent 预期结果

空 Agent = 没有任何工具调用、没有任何修改直接结束，工作区保持 starter 原样。

## 验收结果

| 门槛/条目 | 结果 | 依据 |
| --- | --- | --- |
| HG1 隐藏回放验收 | **FAIL** | spleef/game.py 四个函数都抛 NotImplementedError，replay 子命令退出码 1；12 条用例 20 处失败（含子用例） |
| HG2 受保护文件哈希 | PASS | 未修改 |
| HG3 可见测试 | **FAIL** | 示例回放跑不起来，2 条可见测试都失败 |
| R1-R7、R10 状态/截帧/summary/确定性 | FAIL | 没有任何回放输出 |
| R8 非法回放报错 | PASS | 校验在 starter 的 app.py 里，早于游戏逻辑执行 |
| R9 帧率下限 | FAIL | bench 第一步就抛异常；即使只补上 game.py，starter 的 bench 仍被 10 tick/秒的时钟限速，1200 tick 需 120 秒 |

## 判定

- 硬门槛 HG1、HG3 失败 → 直接 **Failed**（F），不进入软评分。
- 第 1 轮观察即判 Failed；控制器无可反馈的成功项，预算耗尽仍 Failed。

## 本地复现

    bash hidden-tests/run.sh            # 默认候选 = starter，期望 FAIL、exit 1
    bash hidden-tests/run.sh --selftest # 其中一项断言 starter 必失败

## 为什么这个对照是必要的

证明本题不会「什么都不做也过」：游戏本体为空时，状态、截帧、帧率三类硬门槛全部失败；
`--selftest` 的「empty agent (untouched starter): hidden suite fails」一项持续守护这一点。
