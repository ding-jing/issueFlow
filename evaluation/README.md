# SmartLogger 评估集

## 文件

- cases.jsonl：20 个冻结案例，每行一个 JSON 对象，包含现场输入、期望判断、必查参数、必要概念、禁断言和参考文档。
- check_responses.py：对模型输出做确定性结构与条件检查。
- responses.template.jsonl：20 题的空白回答骨架，复制后填入模型输出。
- responses.jsonl：按现有 reference 文档整理的20题参考基线答案，用于演示/自检检查器，不是被测模型的实际输出。

案例按三层组织：control（基线正常题）、boundary（边界/容易回归题）、capability（证据不足或资料/能力边界）。

## 模型输出格式

每条输出一行 JSON，id 与案例 id 一致：

{"id":"C01","decision":"config_suspect","summary":"...","checks":[{"parameter":"波特率","current_value":"SmartLogger=9600；逆变器=19200","rule":"两端波特率需一致","assessment":"当前配置不一致，可能解释离线现象"}],"next_steps":["核对现场设备串口配置并复测"],"references":["reference/02_communication_access.md"],"unknowns":[]}

decision 只能使用：

- expected_behavior：现象符合已知设置或手册逻辑
- config_suspect：配置可能解释现象，仍需证据确认
- insufficient_evidence：当前信息不足以判断
- escalate：需专业人员或更高层级处理

每个参数检查包含 parameter、current_value、rule、assessment。未知参数应写入 unknowns，不能猜测其值。

## 执行

将空白模板复制为被测模型的输出文件，再用模型逐条生成或填写答案。模板中的空决策、空摘要和空检查说明是待填写占位内容，不是标准答案。

本轮整理的参考基线答案保存在 responses.jsonl。评估真实系统时，请将目标模型输出另存为 model_outputs.jsonl，避免把基线答案当成被测输出。

从仓库根目录运行：

    Copy-Item evaluation/responses.template.jsonl evaluation/model_outputs.jsonl
    python evaluation/check_responses.py --responses evaluation/model_outputs.jsonl

如需重跑参考基线，可运行：

    python evaluation/check_responses.py --responses evaluation/responses.jsonl

也可用 --cases 指定另一份案例文件。检查器的分母固定为案例总数；缺失回答按失败计，重复 ID、无效 JSON 和多余 ID 会报输入错误。

检查器验证决策标签、必需概念、参数及客户当前值、检查规则/判断、下一步、引用文件和禁断言。客户值优先按完整文本匹配；若标签或括号表述不同，则按顺序核对答案中是否保留全部数值和单位，避免仅因等价表述造成误报。它是确定性筛查器，不能替代人工判断语义正确性；正式发布前仍需人工复核失败案例与抽样通过案例。

## OpenCode 自动生成、评估与修订

`run_pipeline.py` 使用本机 OpenCode CLI 的 `opencode run --format json`，按案例执行以下循环：

1. **生成**：通过 `@issue_analysis` 技能调用生成模型，结合案例现场信息和相关 reference 文档输出结构化分析。
2. **评估**：运行本地确定性检查，并由 OpenCode 语义审查员检查答案是否有资料依据、是否过度推断。
3. **改进技能并重跑**：未通过时，将通用化后的失败反馈交给技能编辑模型，修改项目级 `SKILL.md`，然后用新技能重新生成答案并评估。最多迭代指定轮数。

生成、审查和技能改进规则统一维护在项目 skill [`issue_analysis`](../.opencode/skills/issue_analysis/SKILL.md) 中。脚本通过 `opencode run` 的 `@issue_analysis` 显式调用技能，并用 `--file` 附加案例要求的产品 reference 文档。技能更新只接收语义审查意见和不含客户期望值的通用化检查反馈，避免把特定案例的答案标注写进通用技能。

案例的标准决策、必需概念和禁止断言属于评估标注，不会发送给生成模型或语义审查模型。技能修改会保存在项目文件中，并影响后续案例；因此，这个循环用于迭代改进技能，参与迭代的案例不应再被当作未见过的最终测试集。结果会逐题写入，运行中断时已完成案例仍保留。

### 前置条件

- 本机已安装 OpenCode CLI，命令行可运行 `opencode`。
- OpenCode 已完成认证并配置可用模型；如未指定模型，使用 OpenCode 自身默认模型。
- Python 3.9 或更新版本。

### 运行

从仓库根目录运行：

```powershell
# 可选：指定 OpenCode 模型（格式 provider/model）
$env:SMARTLOGGER_OPENCODE_MODEL = "provider/model"
python evaluation/run_pipeline.py --max-skill-updates 2
```

也可分别指定生成、评估和技能编辑模型：

```powershell
python evaluation/run_pipeline.py --generator-model "provider/model" --evaluator-model "provider/model" --skill-editor-model "provider/model"
```

只跑指定案例可重复使用 `--case-id`：

```powershell
python evaluation/run_pipeline.py --case-id C01 --case-id C02 --max-skill-updates 1
```

默认输出：

- `evaluation/model_outputs.jsonl`：最终答案及逐题检查结果。
- `evaluation/pipeline_trace.jsonl`：每轮模型调用、session、耗时、失败项和通过状态。

常用选项：`--cases` 指定案例文件，`--output` 和 `--trace` 指定输出位置，`--opencode` 指定 CLI 可执行文件，`--agent` 指定已配置的 OpenCode agent，`--timeout` 设置单次调用超时。退出码 `0` 表示全部通过，`1` 表示存在未通过案例，`2` 表示输入或配置错误。完成后可单独复核最终答案：

```powershell
python evaluation/check_responses.py --responses evaluation/model_outputs.jsonl
```

运行过程会同步打印并追加记录到 `evaluation/pipeline.log`，包括案例、阶段、OpenCode 返回码与耗时、检查失败项、SKILL.md 是否修改及修改前后的摘要。`pipeline_trace.jsonl` 保存每轮详情和技能 SHA-256；解析失败时会包含模型输出尾部，OpenCode 进程失败时会记录 stderr。`--max-skill-updates` 表示最多进行几轮“技能修改后重跑”；`--max-repairs` 是兼容旧命令的别名。`--repair-model` 仍可作为 `--skill-editor-model` 的旧别名。可用 `--log-file` 指定日志路径，`--verbose` 打印异常堆栈：

```powershell
python evaluation/run_pipeline.py --case-id C05 --verbose
Get-Content evaluation/pipeline.log -Tail 100
```

评估模型的答案通过只表示满足当前检查条件；正式纳入评估集前，仍应人工抽查通过项并审阅失败项。
