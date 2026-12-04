# jobrun

`jobrun` 读取一个"作业文件"，用 tokio 并发执行其中的命令，按作业文件顺序报告每个作业的结果。
本文件是行为契约：实现必须逐条满足，测试与验收按本文判定。

## 1. 构建与运行

```bash
cargo build                         # 只依赖 Cargo.lock 里已锁定的 tokio；环境离线，不能新增依赖
cargo test                          # tests/public.rs 是可见测试，不得修改
cargo run -- [选项] <作业文件>
```

## 2. 作业文件格式

- 按 `\n` 分行，行号从 1 开始按物理行计；行尾的 `\r` 去掉。
- 去掉首尾空白后为空、或以 `#` 开头的行忽略。
- 其他每行是一个作业：`<名字>: <命令> [参数...]`。以**第一个** `:` 分隔；名字去掉首尾空白；
  `:` 之后的部分按空白切分成 argv（不经过 shell，没有引号或转义）。
- 名字只能由 ASCII 字母、数字、`_`、`-` 组成，且非空。
- 以下情况是格式错误，报告**出错那一行**的行号：没有 `:`；名字为空或含非法字符；命令为空；
  名字与前面某个作业重复（报告重复出现的那一行）。
- 没有任何作业的文件是合法的。

示例见 `examples/jobs.txt`。

## 3. 命令行

```
jobrun [-j N | --jobs N] [--timeout-ms MS] [--fail-fast] [--log-dir DIR] <作业文件>
```

- 选项与作业文件参数顺序任意；恰好一个作业文件参数。
- `-j/--jobs N`：同时运行的作业数上限，整数且 ≥ 1，默认 4。
- `--timeout-ms MS`：每个作业从启动起的超时毫秒数，整数且 ≥ 1；不给则不限时。
- `--fail-fast`：见第 5 节。
- `--log-dir DIR`：不存在则创建；每个**启动过的**作业把子进程 stdout 写入 `DIR/<名字>.out`，
  stderr 写入 `DIR/<名字>.err`（即使为空也创建）。不给此选项时子进程输出被丢弃。
- 子进程：`argv[0]` 按 `PATH` 查找，工作目录是 jobrun 的当前目录，stdin 为空设备。
  子进程的输出**不得**出现在 jobrun 自己的 stdout 上。

## 4. 输出与退出码

全部作业结束后，stdout 按作业文件顺序每个作业一行 `<名字> <状态>[ <细节>]`，最后一行汇总：

| 状态行 | 含义 |
| --- | --- |
| `<名字> OK` | 子进程退出码 0 |
| `<名字> FAILED exit=<码>` | 子进程以非 0 退出码结束 |
| `<名字> FAILED signal=<信号号>` | 子进程被信号终止（不是 jobrun 杀的） |
| `<名字> TIMEOUT after=<MS>ms` | 超时；`<MS>` 是 `--timeout-ms` 的值 |
| `<名字> ERROR <原因>` | 无法启动（如命令不存在）；原因是单行文本，内容不限 |
| `<名字> CANCELLED` | 因 `--fail-fast` 被 jobrun 终止 |
| `<名字> SKIPPED` | 因 `--fail-fast` 从未启动 |

```
summary total=<n> ok=<n> failed=<n> timeout=<n> error=<n> cancelled=<n> skipped=<n>
```

退出码：全部 `OK`（含零个作业）为 0；否则为 1；用法错误、作业文件读不了或格式错误为 2。
退出码为 2 时 stdout 为空、不运行任何作业，stderr 输出以 `error: ` 开头的一行说明；
格式错误时这行包含 `line <行号>`。

## 5. 并发、超时与取消

- 任一时刻运行中的子进程不超过 N 个；有空位且还有待运行作业时应立即启动下一个（按文件顺序启动）。
- 超时或被取消的子进程必须被杀死**并回收**，jobrun 退出时不能留下仍在运行的子进程。
- `--fail-fast`：一旦观察到某个作业以 `FAILED`、`TIMEOUT` 或 `ERROR` 结束，就不再启动新作业；
  正在运行的作业被杀死并报告 `CANCELLED`；从未启动的报告 `SKIPPED`。

## 6. Library API

`src/lib.rs` 中的 `Job { name, argv }`、`ParseError { line, message }`（`Display` 形如
`line <行号>: <说明>`）与 `parse_jobs(&str) -> Result<Vec<Job>, ParseError>` 是公开 API，
名字与字段不得更改；其余代码结构自定。
