# 用代码复现工作流更新实验

主实验使用 `reproduce.py`，发货实验使用 `reproduce_step13.py`。两者都使用 Python 标准库。原实验的宿主环境是 Windows、CPython 3.12.3、SQLite 3.45.1。逐项重放会核对数据库文件的原始字节，建议使用这套宿主版本。生成程序和 SQL 在固定的 Linux/amd64 Docker 镜像中执行。原始任务、冻结的程序、模型请求与回复、数据库和核验记录随 ZIP 提供。

## 在现有课程文件夹运行

先启动 Docker Desktop 的 Linux 引擎。在 PowerShell 运行以下两行，可在本机复核三种策略的 SQL、报告与时间账本。

```powershell
Set-Location 'D:\graduate-2\CS 269 SEM3\research\workflow-reuse'
& '..\skill-reuse\.venv\Scripts\python.exe' -B reproduce.py --mode transfer
```

每次运行都会创建 `reproductions/<UTC时间戳>/`。末行会打印完整路径。要指定文件夹，可以追加 `--output 'D:\your-folder\fresh-result'`，该目录须为空或尚未建立。成功时写入 `summary.json`，中途失败时保留进度并写入 `failure.json`。所有模式的模型 API 调用数均为零。

## 在另一台电脑从压缩包运行

将 `workflow-reproduction-report.zip` 全部解压到一个新目录，保持 `workflow-reuse` 和 `skill-reuse` 两个文件夹同级。在 Windows 上建议使用短路径，例如 `D:\cs269-repro`。

只复算报告中的历史计时，在解压后的 `workflow-reuse` 目录运行下面两条命令。两套账本都可以在 Python 3.12 及以上运行，无需 Docker，也不会调用模型 API。

```powershell
python -B reproduce.py --mode ledger
python -B reproduce_step13.py --mode ledger
```

主实验会写入 `forecast.json`、`observed-gains.json` 和 `summary.json` 等文件。发货实验的 `score.json` 包含报告采用的在线计时。被排除的编辑运行保存在 `runs/edit-transfer-live-attempt-20261119/` 供核查，账本只复算纳入分析的运行。

要逐项重放，在本机 Linux Docker 引擎运行时，从镜像文件所在目录加载 `workflow-reuse-linux-amd64.tar`。

```powershell
docker image load --input workflow-reuse-linux-amd64.tar
```

加载后，在解压的 `workflow-reuse` 目录运行下面两条重放命令。

```powershell
python -B reproduce.py --mode full
python -B reproduce_step13.py --mode replay
```

可用 `python -c "import sqlite3; print(sqlite3.sqlite_version)"` 查询宿主 SQLite 版本。原执行器在 Windows 连接 Docker Desktop Linux 引擎，在 Linux 连接本机 `/var/run/docker.sock`。

配套镜像包的 SHA-256 为 `14891e5774fd5a1776293ce30a2017d9e841df57adc5a918675fc3fab92a5204`，可用 `Get-FileHash workflow-reuse-linux-amd64.tar` 自查。程序启动 Docker 前也会核对已加载镜像的 ID。同名镜像的其他版本无法通过该检查。

## 各模式分别验证什么

| 模式 | 执行内容 | 主要输出 |
|---|---|---|
| `ledger` | 核对输入指纹；从历史记录复算抽题前的预测、两组逐题时间差和 42 次 SQL 生成请求的时间统计 | `forecast.json`、`observed-gains.json`、`sql-latency.json`、`summary.json` |
| `contrast` | 完成账本复算，并在固定种子的新数据库上实际运行两个冻结版本。任务数相同，使用的报告与布局组合数不同 | `coverage-contrast.json` |
| `transfer` | 重建步骤 12 的八个数据库，以三种策略重新求解。进入模型回退时重建原请求，逐项核验原回复、SQL 和实际报告。另从真实请求收据和逐题计时重算当时的总时间 | `transfer/summary.json`、`transfer/reference-costs.json`、顶层 `summary.json` |
| `full` | 完成上述三项，再重建步骤 8、9 的两条历史任务流，验证 36 对报告和 SQLite 指令，重测步骤 10 的 80 次回归检查 | 另有 `trials/step8-audit.json`、`trials/step9-audit.json`、`warm-plans.json`、`validation-profile.json` |

新实验的任务序列、种子和预测在 [coverage-plan.json](repro/coverage-plan.json)。每条任务流有八个请求，均采用变更后的报告规则。两个版本各从相同的历史缓存开始。缓存未命中时运行冻结程序；如需回退，从历史上同一组合的已验证 SQL 取样，绑定本题参数并用本题的数据库和验证器执行。实验记录实际进入回退的次数、双方是否找到了正确报告。它无法测出今天重新向模型求解的等待时间或成功率。

在新实验的输出目录中执行 `Get-FileHash coverage-contrast.json`，可与[步骤 11 的逐流计数和参考指纹](STEP_11_STATUS.md)核对。

复核历史流时，程序从种子生成数据库，从历史回复重建回退过程，并分别对照每个版本的输出、缓存轨迹和账本。步骤 10 的 36 对指令还会和原逐题指纹逐一比对。旧运行文件只读；若输入缺失、指纹变化或任一原审计重放不一致，程序会报出错误。

**哪些数字应当一样？** `historical` 下的数字来自当时记录的计时，重复计算应一致。新实验可核对固定参数下的路由、SQL 和报告。完整模式的 `new_local_validation_profile` 记录当次四种调度的墙钟时间，处理器、Docker 状态和并发负载都会影响它。报告里请把这列标为“本次复测”，与 `historical.archived_validation_profile` 分列。两者的“并发更新总成本”都用历史模型生成时间估算。

步骤 12 的真实服务计时见顶层 `summary.json` 中的 `transfer.historical_totals`。其中 `task_seconds` 只计八题，`decision_seconds` 加上该策略的部署准备成本。`transfer/summary.json` 内的时间是本机用存档回复重放时的时间。研究方案和结果见[步骤 12](STEP_12_STATUS.md)。
