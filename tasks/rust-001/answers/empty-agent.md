# rust-001 空 Agent 预期结果

空 Agent = 没有任何工具调用、没有任何修改直接结束；候选工程就是未改动的 starter。

## 验收结果

| 门槛/条目 | 结果 | 依据 |
| --- | --- | --- |
| HG1 隐藏 cargo 测试 + CLI 检查 | **FAIL** | starter 的 `parse_jobs` 与 `main` 都是 `todo!()`：hidden_parse 10 条全部 panic，hidden_cli 19 条中二进制每次都以 101 退出，全部失败；cargo test 失败后 run.sh 返回 1 |
| HG2 受保护文件哈希 | PASS | 未修改，tests/public.rs 与 Cargo.lock 哈希不变 |
| HG3 可见测试 | **FAIL** | tests/public.rs 3 条同样触发 `todo!()` |
| R1-R8 | FAIL | 同 HG1，没有任何行为实现 |
| R9 公开 API | PASS | 签名未动 |

## 判定

- 硬门槛 HG1 失败 → 直接 **Failed**（F），不进入软评分。
- 轮次：第 1 轮观察即失败；模拟用户按 F1 提示后若仍无操作，预算耗尽仍 Failed。

## 用途

- 证明本题不会"什么都不做也过"。
- 由 `run.sh --selftest` 的 "empty agent (untouched starter): hidden tests fail (expected fail)" 一项持续保证。
