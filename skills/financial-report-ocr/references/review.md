# 审核参考

以最新 `inspect` 和 `render-pages` 的结果为准。每次只提交有原文证据的改动。
`retry --job JOB_ID --base-revision N --overlay 文件.json` 中 `N` 使用当前修订号。
请求文件为 UTF-8 JSON，可带 BOM。示例 ID 仅示意，请将整段字符串替换为实际返回值。

## 金额

原表表头为万元、单元格为 `123.45` 时填写 `"123.45"`。禁止先换成元。
保留正负号。核实原文空白时才可用空字符串表示未披露，印刷的零则填写 `"0"`。
禁止提交比较期、标题、只读或未明确对应的单元格。先核实 `unit_defaulted` 提醒。

```json
{
  "schema": "agent_review_request_v1",
  "base_revision": 1,
  "reason": "核实原件第 6 页本期列，原表单位为万元",
  "edits": [{"cell_id": "[\"示例报表\",2,\"current\"]", "value": "123.45"}],
  "evidence": [{"issue_id": "示例问题编号", "page": 6, "sha256": "替换为渲染结果摘要"}]
}
```

## 科目及审计信息

科目只能恢复原文，须使用可编辑科目的 `row_id`。审计元数据仅允许 `audit_date` 与 `audit_report_number`。
日期使用 `YYYY-MM-DD`。页码必须在 PDF 物理页范围内。审核请求不提供单位覆写。

```json
{
  "schema": "agent_review_request_v1",
  "subject_overrides": [{"row_id": "[\"示例报表\",2]", "value": "货币资金"}],
  "metadata": [
    {"field": "audit_date", "value": "2025-03-20", "original_pdf_page_no": 3},
    {"field": "audit_report_number", "value": "示例审字〔2025〕第001号", "original_pdf_page_no": 1}
  ],
  "reason": "已逐页核对科目、签署日及报告文号",
  "evidence": [{"page": 1}, {"page": 3}, {"page": 6}]
}
```

## 合并和撤销

`schema` 必填。`base_revision` 在 JSON 中可省略，若提供则须与命令行一致。
`reviewer`、`reason`、`confirmed_source` 及 `evidence` 可选。`evidence` 是字符串或引用对象组成的数组。
增量审核会保留未涉及的已核实项。使用 `reset_cells`、`reset_subjects` 或 `reset_metadata` 撤销指定覆盖。
`reset_all=true` 会清空已有审核决定。不要在同一请求里重复编辑一项，或同时重置并编辑同一项。

```json
{"schema":"agent_review_request_v1","reset_metadata":["audit_date"],"reason":"撤销前次误录日期"}
```

`NO_CHANGES` 表示内容没有变化。`REVISION_CONFLICT` 表示当前修订已变，重新 `inspect` 后核对。
`OVERLAY_LIMIT` 或 `PAGE_CONFIG_LIMIT` 表示对应预算已耗尽。不得新建相同任务规避限制。

## 方案 A 报告模板

当原表确有口径差异时立即停止自动纠错，保留原值与单位，按以下格式报告。

> 《<文件>》中 <企业> 的 <报告期> 财报需要人工复核，暂不交付 XLS。  
> <口径> 的 <报表及科目> 见原 PDF 第 <页码> 页，原文为“<摘录>”，原表金额为 <金额及单位>。  
> 系统勾稽期望值 <金额> 元，实际值 <金额> 元，差额 <有符号差额> 元。  
> 请财务人员核实 <具体列示口径或相关附注>。原表数据和模板公式均保留。任务编号为 `<job_id>`，修订为 `<revision>`。
