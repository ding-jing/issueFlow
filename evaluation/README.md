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

检查器验证决策标签、必需概念、参数及客户当前值、检查规则/判断、下一步、引用文件和禁断言。它是确定性筛查器，不能替代人工判断语义正确性；正式发布前仍需人工复核失败案例与抽样通过案例。