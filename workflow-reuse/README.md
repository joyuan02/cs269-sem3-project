# Workflow reuse: development pilot

本目录是收到两位教授反馈后的工作流试验。已完成查询程序的合成与更新，在一条 24 题任务流上比较了缓存和程序版本，随后在抽取 12 项新请求前作出一次更新决策。最近两项实验核查了并行回归的成本，并在总题数相同的条件下检验了不同组合数对回退次数的影响。原计划中的四策略、多流、多轮实验待运行。

- [用代码复现：本机命令、便携环境与结果核对](REPRODUCE.md)
- [研究对象与实验边界](PROTOCOL.md)
- [本步结果和下一步](STEP_1_STATUS.md)
- [四任务模型试跑与回放](STEP_2_STATUS.md)
- [首个可复用查询程序](STEP_3_STATUS.md)
- [一次更新的覆盖与成本比较](STEP_4_STATUS.md)
- [改名对照与迁移范围](STEP_5_STATUS.md)
- [映射缓存与更新版程序的增量收益](STEP_6_STATUS.md)
- [24 个新数据库上的首次请求、重复请求和累计成本](STEP_7_STATUS.md)
- [初版与更新版的直接对照及更新成本](STEP_8_STATUS.md)
- [抽题前的更新决策与 12 题随机任务流](STEP_9_STATUS.md)
- [更新是否回本：缓存命中后的查询、模型等待和并行验证](STEP_10_STATUS.md)
- [固定八题，比较两种与四种组合的回退次数](STEP_11_STATUS.md)
- [在完整更新之前，局部 SQL 编辑能否回本](STEP_12_STATUS.md)
- [早期四策略实验计划与黑盒自检](DETAILED_PLAN.md)
- `fixtures.py`：16 个可见开发/诊断任务、SQLite 数据库和独立 Python oracle。
- `engine.py`：公开观察、只读执行、布尔验证、逐项计时和精确代码缓存。
- `reference_queries.py`：开发者编写的 SQL 校准参考，不是学习产物。
- `calibrate.py`：可解性、16 个错误查询、缓存新数据/新参数验证。
- `test_engine.py`：接口隔离、只读限制、超时和计时边界检查。
- `run_dynamic_pilot.py`：四个开发任务的模型请求、隔离 SQL 执行和本地验证。默认只保存初始请求预览。加 `--execute` 才会通过已配置的 API 实际生成查询。
- `run_builder_pilot.py`：从四条验证记录合成候选程序，完成初始回归后冻结候选，再做开发诊断。默认只保存请求预览。
- `run_update_pilot.py`：先验证四条新结构查询，尝试一次更新，再比较缓存、冻结与更新策略。默认只离线校准规则对照。
- `run_rename_pilot.py`：固定数据和规则，对比改表名、改字段名及只改说明。默认只运行本地对照，`--execute` 会额外执行四项动态求解。

从本目录运行（使用现有研究环境）：

```powershell
& '../skill-reuse/.venv/Scripts/python.exe' -m unittest -v test_engine
& '../skill-reuse/.venv/Scripts/python.exe' calibrate.py --output runs/my-new-calibration
```

每次校准必须使用一个尚不存在的输出目录，避免覆盖已有结果。过程不读取密钥、不联网。生成数据库和逐项记录保存在 `runs/`，源文件之外的运行数据未纳入 Git。
