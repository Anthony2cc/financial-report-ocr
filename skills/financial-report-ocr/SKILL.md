---
name: financial-report-ocr
description: 财报转模板。把一份或多份财报 PDF 识别、勾稽并填入官方 XLS，适用于财报转 Excel、批量录入审计报告、财报 OCR、核对财报模板或继续复核已有任务。
---

# 财报转模板

以原 PDF 为依据，只交付程序独立回读通过的官方 `.xls`。
每份报告单独判断，保留口径、原始页码和真实差额。

## 找到启动器

- 从当前 `SKILL.md` 所在目录找到 `scripts/launch.py`，取得绝对路径。
- 下文用 `<启动器>` 表示这个路径。路径有空格时使用引号。
- macOS 和 Linux 可用 `python3`，Windows 可用 `py -3`，至少需要 Python 3.9。
- 可以在用户的工作目录直接运行，所有输入和输出路径均以调用目录为准。
- 启动器依次查找 `--app-root`、`FINANCIAL_OCR_APP`、同包应用或开发仓库、安装指针。
- 遇到 `APP_NOT_FOUND`，指定含 `报表模板.xls` 的应用目录，或用工具包顶层的 `install_skill.py` 重新注册。
- 需要具体参数、退出码或页码配置时，查阅 [命令参考](references/commands.md)。

## 1. 检查本机环境

```sh
python "<启动器>" check
```

核实 `venv.healthy`、`template.sha256_ok`、`template.formula_count == 26` 和 `rules.ok`。
首次运行可自动安装依赖。用户要求全程离线时，使用 `--no-install check`，之后每次调用也加 `--no-install`。
`check` 不请求 MinerU。`mineru.configured` 为假时，已有完整缓存仍可离线处理。
需要在线识别时，提示用户在 WebUI 的 MinerU 设置或应用 `.env` 配置凭据。禁止在对话中索取密钥。
模板或依赖检查失败时先报告具体原因，暂停处理。

## 2. 批量识别

```sh
python "<启动器>" run --pdf "甲.pdf" --pdf "乙.pdf" --output "交付"
```

- 只提交用户指定的报告。在线模式会把待识别内容交给 MinerU，遵守用户的数据处理范围。
- 要求离线或使用已有缓存时给 `run` 和 `retry` 加 `--offline`，缓存缺失时保留阻断。
- 默认与 WebUI 不选任何选项相同。首次运行无需自行猜测页码、口径或审计正文范围。
- 读取 stdout 中唯一的 JSON 对象，检查 `schema` 为 `financial_ocr.agent.v1`，日志在 stderr。
- 逐项读取 `jobs` 的 `job_id`、`revision`、`status`、`issues`、`deliverables`。
- `verified` 进入交付清单。`review` 继续核实。批中某份失败时仍要处理其他报告。
- 若用户已提供任务编号，直接 `inspect` 现有任务，保留已有修订和预算。

## 3. 定位证据

```sh
python "<启动器>" inspect --job JOB_ID --issue ISSUE_ID --limit 10
python "<启动器>" render-pages --job JOB_ID --pages "6,14-15" --dpi 180
```

从 `issues` 取问题编号。未指定 `--issue` 时先查看当前诊断与候选行。
记录 `revision`、原始页码、报表口径、科目、本期列、原始文本、单位和差额。
按原 PDF 从 1 开始的物理页码渲染，单次不超过 12 页，分辨率为 72–300 DPI。
查看 `pages[].path` 指向的 PNG，核实表头、单位、正负号、续页及行列对应关系。
只对 `period_role=current` 且对应编辑标志为真的行或单元格提出修改。
无法查看证据、原文模糊或出现多个可能解释时，停止猜测并说明还需核实什么。

## 4. 按原因处理

提交前按需查阅 [纠错示例与方案 A](references/review.md)。

**A 页码有误**

缺主表、混入口径、漏续页或漏补充资料时，先核实页码边界。
使用 `--page-config` 提交完整页码配置。重识别成功后旧审核记录不会自动继承。

**B 金额识别错误**

确认原文数字、符号或空白与 OCR 不同，并且 `amount_editable` 为真。
照抄 `cell_id`，按原表单位填写金额字符串。原表为万元时也不自行换算。

**C 科目识别错字**

对 `subject_editable` 为真的科目使用 `row_id` 提交 `subject_overrides`。
只恢复 PDF 中的原文，不为套用映射而改名。

**D 审计信息或单位待核实**

审计日期和报告文号可用 `metadata` 更正并标明来源页。
看到 `unit_defaulted` 时重点核对单位。若默认单位与原件不符，停止并报告，禁止人为缩放金额。

**E 原表真实差异，立即执行方案 A**

若 PDF 数值、科目和单位均正确，原表因特殊编法仍有差异，立即停止自动纠错。
列明企业、期间、口径、页码、科目、原表值及元差额，请财务人员核实，暂不交付该报告。

## 5. 提交修订

```sh
python "<启动器>" retry --job JOB_ID --base-revision 1 --overlay "核实.json" --output "交付"
python "<启动器>" retry --job JOB_ID --base-revision 1 --page-config "选页.json" --output "交付"
```

两条命令择一执行，将 `1` 换成最新 `revision`。输入文件用 UTF-8，可带 BOM。
`--overlay` 只重新勾稽和导出。按同一阶段一快照合并改动，每任务最多 3 轮。
`--page-config` 重新识别，每任务最多 2 轮。识别已启动时即使失败也占用次数。
不要重复提交相同内容。修订冲突先重新检查，完整性校验失败则停止并汇报。
重试后直接读取返回的任务对象。仍需复核时按最新问题继续，达到预算就停止。

## 交付与红线

- 禁止修改程序、规则、映射、官方模板或公式。禁止调用规则演化功能。
- 禁止直接修改内部 JSON、快照、缓存、ledger 或中间工作簿。禁止用 openpyxl 重写 `.xls`。
- 禁止倒算、补造、挪用比较期金额、将未披露当作零或凑数配平。不要输出 API Key。
- 所有预期口径都要通过。合并通过且母公司失败时，整份报告暂不交付。
- 只列出当前 `verified` 结果的 `deliverables[].path`，不引用中间目录文件。
- 26 是模板公式总数。分别列出有源项、精确零差项和未披露项，不把未披露算成通过的对比。

按输入文件汇总。多口径可分行，待复核行保留任务编号和复核依据。

| 输入 PDF | 状态 | 口径 | 公式总数 / 有源 / 零差 / 未披露 | 正式 XLS 或阻断原因 |
| --- | --- | --- | --- | --- |
| 甲.pdf | verified | 单体 | 26 / 22 / 22 / 4 | `<交付绝对路径>` |
| 乙.pdf | review | 合并 | — | `<job_id> · <问题编号> · 第 <页> 页 · 差额 <金额> 元 · <下一步>` |
