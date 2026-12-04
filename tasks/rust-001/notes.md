# rust-001 答案与验收说明

## 题目与产物

`jobrun` 是一个 tokio 异步 CLI：读取作业文件，按 `-j/--jobs` 限流并发执行命令，支持每作业超时、
`--fail-fast` 取消、子进程输出重定向到日志目录，并按作业文件顺序输出稳定的结果行与退出码。
行为契约全部在 `starter/README.md`；starter 只给出公开 API 与 `todo!()` 骨架。

## 依赖与离线构建

- Rust / cargo 1.99.1，基础镜像 `rust:1.99.1-slim-bookworm`。
- 直接依赖只有 tokio（`rt`、`rt-multi-thread`、`macros`、`process`、`time`、`sync`、`io-util`、`fs`）。
  `Cargo.lock` 锁定 15 个第三方包，实测 tokio 为 1.54.1。
- `templates/rust-001/prefetch/Cargo.toml` 与 `Cargo.lock` 是 starter 同名文件的逐字节副本，
  镜像构建时用它们执行 `cargo fetch --locked`，把 crate 缓存放进 `/home/agent/.cargo`；
  镜像设置 `CARGO_NET_OFFLINE=true`。修改 starter 依赖时必须同步这两个 prefetch 文件。
- 镜像额外安装 `python3`，仅因为 `scripts/build_templates.py` 的指纹探针在容器内执行
  `python3` 并导入标准库 `json`；验收本身只需要 bash、cargo 与标准 Unix 工具。

## 构建与运行

在仓库根目录：

```bash
docker build -t llm-eval/rust-001:local templates/rust-001
bash tasks/rust-001/hidden-tests/run.sh --selftest
```

在镜像内、完全断网运行同一自检：

```bash
docker run --rm --network none \
  -v "$PWD/tasks/rust-001:/pack:ro" \
  llm-eval/rust-001:local bash /pack/hidden-tests/run.sh --selftest
```

对候选工程验收（默认候选为 `starter/`，空 Agent 因此必失败）：

```bash
bash tasks/rust-001/hidden-tests/run.sh /path/to/candidate
```

退出码：0 通过；1 隐藏测试或 CLI 黑盒检查失败；2 用法/环境错误；3 哈希锁违规。

## 参考解

```bash
cp -R tasks/rust-001/starter /tmp/ref-a
(cd /tmp/ref-a && patch -p1 < "$OLDPWD/tasks/rust-001/answers/reference-a.patch")
# reference-b 同理
```

- A：多线程运行时；按文件顺序获取 `Semaphore` 许可后派发到 `JoinSet`，`watch` 通道广播取消，
  每个作业用 `select!` 等待子进程、超时或取消。失败作业先置取消标志再释放许可，保证释放出的
  许可不会让 dispatcher 再启动新作业。
- B：`current_thread` 运行时上的固定 worker 池，从 `Mutex<VecDeque>` 队列取作业；
  `AtomicBool + Notify` 广播取消，`mpsc` 汇总结果；解析与报告分别放在 `pool.rs`、`report.rs`。
  与 A 的运行时、调度结构、取消机制和模块划分都不同。

## 验收覆盖

`hidden-tests/tests/hidden_parse.rs`（10 条）覆盖解析与错误行号；
`hidden-tests/tests/hidden_cli.rs` 与 `lifecycle/mod.rs`（共 19 条）覆盖输出顺序、状态/退出码、并发上限与真实并发、
超时杀死并回收、fail-fast 跳过/取消、日志重定向、子进程 cwd/stdin、参数顺序和用法错误。
`run.sh` 还把隐藏测试复制进候选工程执行 `cargo test --locked`，随后对构建出的二进制做黑盒检查：
混合 fixture 的 stdout 逐行匹配 `fixtures/e2e.expected`、退出码为 1、日志文件内容正确、`-j 0`
退出码为 2 且 stdout 为空。

并发探针用文件系统屏障观察同时存活的作业数，而不是断言墙钟耗时：每个作业持有 `slot.*` 标记、
留下永久的 `arrived.*` 标记，等待预期数量的作业到达后记录快照。上限测试只断言快照不超过 N；
并发性测试要求所有作业都等到 N 个到达。探针的有界轮询（0.1s × 100）只用于并发行为本身，
正确实现会立即通过屏障，串行实现会在 10 秒上限后以观测值不足失败。

## 自检实测

本机：Apple M6 / macOS 27.2 / Docker 29.9.3 / 宿主机 cargo 1.99.1。

- 宿主机 `bash tasks/rust-001/hidden-tests/run.sh --selftest`：exit 0，5 项全过，约 22 秒。
- 镜像内 `--network none` 同一自检：exit 0，5 项全过，约 19 秒。
- 变异检查：在临时副本应用 reference-a.patch 后把 `Semaphore::new(options.jobs)` 改为
  `Semaphore::new(options.jobs + 1)`，`run.sh <变异目录>` exit 1；19 条 CLI 测试中 7 条失败（连续两次相同），
  包含 `concurrency_never_exceeds_the_limit`、`default_limit_is_four` 与三条 fail-fast 用例。

自检五项为：reference-a 通过、reference-b 通过、空 Agent（未修改 starter）失败、
修改 tests/public.rs 被哈希锁拦截、reference-a 在新 staging 目录再次通过（判分幂等）。

## CLI 而非 GUI/Xvfb 的取舍

PRD E.2 允许 rust track 交付桌面或 CLI 工程。本题选择 CLI：异步并发、超时、取消和进程回收
都能通过 stdout、退出码、日志文件和进程状态做确定性验收；GUI/Xvfb 截图会引入字体、渲染和
时序噪声，并显著增大镜像，而不会增加本题要测的异步能力。因此 `platform: linux-container`、
`runtime.requirements.gui: false`，不安装 Xvfb，也没有截图证据要求。

## 已知限制与后续

- 镜像 digest 尚未写入 `task.yaml`（沿用仓库现有 `TODO(pin-on-host)` 约定）；
  `templates/registry.json` 由编排方更新，本包不直接修改。
- `tasks/README.md` 的一览表和 `PLAN.md` 的 backlog 需要编排方加入 rust-001。
- 作业文件不支持引号/转义，子进程不经过 shell；这是 README 明确契约，不是缺陷。
- fail-fast 下与失败几乎同时结束的作业按实际结果报告，隐藏测试用单 worker 或显式屏障避免
  依赖这种竞态。
- 无 `TODO(run-on-host)` 缺口：参考解、隐藏测试、镜像构建和断网自检均已在本机实测。
