# 命令参考

```text
python "<启动器>" [--app-root APP] [--no-install] COMMAND
check [--setup] [--no-install]
run --pdf FILE [--pdf FILE ...] [--output DIR] [--offline]
inspect --job JOB_ID [--issue ISSUE_ID] [--limit 10]
render-pages --job JOB_ID --pages "6,14-15" [--dpi 180]
retry --job JOB_ID --base-revision N (--overlay JSON | --page-config JSON) [--output DIR] [--offline]
```

`<启动器>` 是本 Skill 目录下 `scripts/launch.py` 的绝对路径。相对路径按调用方当前目录解释，支持中文和空格。
启动选项写在子命令前。`--app-root` 指向包含 `报表模板.xls` 和 `scripts/agent_runner.py` 的目录。
`--no-install` 禁止创建虚拟环境或安装依赖。`run` 和 `retry` 使用 `--offline` 时也禁止自动安装。

所有命令的 stdout 只有一个 UTF-8 JSON 对象。读取 `schema=financial_ocr.agent.v1` 和 `status`。
退出码 0 对应 `ok` 或 `verified`，2 对应 `review`，1 对应 `error`。遇到非零退出码也要解析 stdout。
应用错误看 `error.code` 和 `error.message`。启动器本身的错误看顶层 `code` 和 `message`。

## check

`check --setup` 用共享引导程序准备虚拟环境。`check --no-install` 只检查已有安装。
核实 `app_root`、`python`、`venv.exists`、`venv.healthy`、`template.sha256_ok`、`template.formula_count`、`rules.ok`。
`mineru` 只返回 `configured` 与 `source`。依次读取进程环境、应用 `.env`、WebUI 保存文件和旧文件。
来源依次为 `env`、`dotenv`、`webui_saved`、`token_file`，无凭据时为 `none`。不会请求 MinerU API。

## run

`jobs[]` 顺序与 `--pdf` 一致。记录 `source_pdf`、`status`、`job_id`、`revision`、`summary`、`gate` 和 `deliverables`。
`job_id` 是 32 位小写十六进制。输入路径无效时可能没有任务编号，应先核实路径。
`--offline` 使用应用 `cache/mineru` 中与 PDF 及识别参数匹配的本地缓存。缺失时不会自动转在线。
`--output` 仅接收通过门禁的正式 XLS。省略时使用任务内 `published` 目录，重试可重新指定。
`deliverables[]` 逐口径返回 `scope`、`path`、`published_path`、`sha256` 和下列验算统计。

| 字段 | 含义 |
| --- | --- |
| `formula_total` | 模板公式总数，固定 26 |
| `formula_disclosed` | 原表有独立来源的公式项数 |
| `formula_exact_zero` | 有源项中差额精确等于零的数量 |
| `formula_not_disclosed` | 原表未单独披露的项数 |
| `supplement_total` / `supplement_exact_zero` | 补充资料适用检查数与精确零差数 |

`review` 时看前 5 个 `issues`，各含 `issue_id`、`code`、`scope`、`kind`、`pages`、`difference_yuan`、`next_action`。
解析失败、缺缓存等情况可能没有金额或页码。不得凭空补齐。

## inspect 与 render-pages

`inspect` 返回最新 `revision`、`job_status`、`page_count`、`diagnostics` 和 `rows`。`--limit` 可设置为 1–100。
`--issue` 限定当前修订的问题编号。候选行 `rows[]` 使用以下字段。

- `cell_id`、`row_id` 按原字符串回传，包括其中的 JSON 引号。
- `scope`、`kind`、`subject`、`column_label`、`period_role`、`original_pdf_page_no` 定位原文。
- `raw_text`、`source_value`、`source_unit`、`unit_multiplier`、`effective_value_yuan` 区分原值与当前有效元值。
- `amount_editable`、`subject_editable`、`allowed_actions` 限定允许修改的内容，另看 `unit_defaulted` 风险。
- `expected_yuan`、`actual_yuan`、`difference_yuan` 来自诊断，不可用来推算待填值。

`render-pages` 接受从 1 开始的物理页码与闭区间，每次最多 12 页，72–300 DPI，默认 180。
`pages[]` 中的 `page`、`path`、`dpi`、`sha256` 可直接作为审核证据引用。图片来自任务保存的原始 PDF。

## retry 的页码配置

`--page-config` 接收与 WebUI 相同的 `UploadConfig` 对象，以下按需择一使用。省略项使用默认值。

```json
{"primary_scope":"auto","main_pages":{"auto":"5-15"},"pages":{"auto":{"cash_flow_supplement":"36-37"}}}
```

```json
{"primary_scope":"consolidated","include_parent":true,"main_pages":{"consolidated":"5-10","parent":"11-16"},"pages":{"consolidated":{"cash_flow_supplement":"67-68"}},"no_parent_supplement":true}
```

```json
{"primary_scope":"single","main_pages":{"single":"6-11"},"no_primary_supplement":true}
```

- `primary_scope` 可选 `auto`、`consolidated`、`single`。母公司作为合并报告的附加口径时使用 `parent` 分组和 `include_parent=true`。
- `main_pages` 放四大主表的整体范围。`pages` 按口径放 `cash_flow_supplement` 等单表页码。无需填写审计正文页码。
- 主表单项键为 `balance_sheet`、`income_statement`、`cash_flow`、`equity_changes`。同一口径主表选整体范围或分表页码之一。
- 空白补充资料页码允许自动识别。核实原件确无补充资料后才使用 `no_primary_supplement` 或 `no_parent_supplement`，同时不指定该补充资料页码。
- 页码变化后会启动新一轮识别，重新检查当前单元格 ID。不要沿用上一轮的审核文件。

`--overlay` 的格式、证据、撤销和停止条件见 [审核参考](review.md)。两种重试都直接返回单个任务对象。
