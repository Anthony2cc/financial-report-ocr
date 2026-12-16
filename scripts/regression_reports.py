#!/usr/bin/env python3
"""Repeatable, serial PDF acceptance using the same three production APIs."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
import sys
import time

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

from scripts.self_evolve import evaluate_report
from src.mineru_client import MinerUError, file_sha256, load_token
from src.pipeline import run_pipeline
from src.reconciler import VALIDATION_PERIOD, VALIDATION_POLICY_VERSION
from src.xls_adapter import export_reports


def timestamp():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def collect_pdfs(inputs):
    """Directory inputs are deliberately nonrecursive; explicit order is kept."""
    result, seen = [], set()
    for value in inputs:
        path = Path(value).expanduser().resolve()
        if path.is_dir():
            candidates = sorted((p for p in path.iterdir() if p.is_file() and p.suffix.lower() == ".pdf"),
                                key=lambda p: p.name)
            if not candidates:
                raise ValueError("目录没有 PDF：" + str(path))
        elif path.is_file() and path.suffix.lower() == ".pdf":
            candidates = [path]
        else:
            raise ValueError("输入不是 PDF 文件或目录：" + str(path))
        for candidate in candidates:
            candidate = candidate.resolve()
            if candidate not in seen:
                result.append(candidate)
                seen.add(candidate)
    return result


def load_configs(path, pdfs):
    """JSON maps a unique filename or a path relative to its file to page_config."""
    resolved = {str(pdf): {} for pdf in pdfs}
    if path is None:
        return resolved
    path = Path(path).expanduser().resolve()
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("--config 须为 PDF 文件名/路径到 page_config 的 JSON 对象")
    assigned = set()
    for key, value in document.items():
        if not isinstance(key, str) or not isinstance(value, dict):
            raise ValueError("每个 PDF 配置须为对象")
        named = Path(key).expanduser()
        if not named.is_absolute() and len(named.parts) == 1:
            matches = [pdf for pdf in pdfs if pdf.name == key]
        else:
            candidate = (named if named.is_absolute() else path.parent / named).resolve()
            matches = [pdf for pdf in pdfs if pdf == candidate]
        if len(matches) != 1:
            raise ValueError("配置必须唯一对应本次输入 PDF：" + key)
        matched = str(matches[0])
        if matched in assigned:
            raise ValueError("同一 PDF 重复配置：" + key)
        assigned.add(matched)
        resolved[matched] = value
    return resolved


def _write_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    temporary.replace(path)


def _safe_text(value):
    return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def save_summary(output, summary):
    counts = Counter(item["status"] for item in summary["reports"])
    codes = [item["exit_code"] for item in summary["reports"]]
    summary["status_counts"] = dict(counts)
    summary["completed_count"] = len(summary["reports"])
    summary["all_passed"] = (summary["completed_count"] == summary["report_count"]
                             and bool(codes) and all(code == 0 for code in codes))
    summary["exit_code"] = 1 if 1 in codes else 2 if 2 in codes else 0
    _write_json(output / "summary.json", summary)
    lines = ["# PDF 批量验收", "", "开始时间：" + summary["started_at"],
             "输出目录：" + str(output),
             "", "校验范围：仅报告期；比较期保留展示，报告期公式所需期初余额仍参与验证。",
             "", "退出码：" + str(summary["exit_code"]), "",
             "| PDF | 状态 | 校准前不平 | 校准后不平 | 修复格数 | 未解决诊断 | XLS 数量 |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for item in summary["reports"]:
        phase2 = item.get("phase2_summary", {})
        baseline = item.get("baseline_status_counts", {})
        lines.append("| " + " | ".join(_safe_text(value) for value in (
            Path(item["source_pdf"]).name, item["status"], baseline.get("unbalanced", 0) if phase2 else "—",
            phase2.get("status_counts", {}).get("unbalanced", 0) if phase2 else "—", phase2.get("repair_count", "—"),
            phase2.get("diagnostic_count", "—"), len(item.get("workbooks", [])))) + " |")
    for item in summary["reports"]:
        lines.extend(["", "## " + _safe_text(Path(item["source_pdf"]).name), "",
                      "源 PDF：" + item["source_pdf"], "SHA-256：" + item.get("source_sha256", "未读取"),
                      "阶段产物：" + item["directory"]])
        if item.get("error"):
            lines.append("失败：" + _safe_text(item["error"]["message"]))
        for blocker in item.get("blockers", []):
            lines.append("- " + _safe_text(blocker.get("code", blocker.get("rule_id", ""))) + "："
                         + _safe_text(blocker.get("message", blocker.get("description", ""))))
        for workbook in item.get("workbooks", []):
            lines.append("XLS：" + workbook["path"])
    lines.extend(["", "本脚本串行调用生产流程；源 JSON、修复记录及失败证据分别保留。"
                  "源文件缺表豁免须在配置中明确记录，脚本不会根据不平结果修改金额或放宽门禁。", ""])
    (output / "report.md").write_text("\n".join(lines), encoding="utf-8")


def run_batch(pdfs, output, configs, *, token=None, cache_dir=PROJECT / "cache/mineru",
              rules_dir=PROJECT / "rules", template=PROJECT / "报表模板.xls",
              vision_probe=False, offline=False, timeout=1800, local_probe=None,
              probe_language='chi_sim+eng', tessdata=None, probe_timeout=45):
    backend = local_probe if local_probe is not None else ('vision' if vision_probe else 'none')
    output, cache_dir, rules_dir, template = [Path(p).expanduser().resolve()
                                             for p in (output, cache_dir, rules_dir, template)]
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError('输出目录非空，请指定新目录或空目录')
    output.mkdir(parents=True, exist_ok=True)
    summary = {"schema_version": "regression_reports.v1", "started_at": timestamp(), "report_count": len(pdfs),
               "validation_period": VALIDATION_PERIOD, "validation_policy_version": VALIDATION_POLICY_VERSION,
               "status": "running",
               "output_directory": str(output), "offline": offline, "vision_probe": backend == 'vision',
               "local_probe": backend, "probe_language": probe_language,
               "tessdata": str(tessdata) if tessdata else None, "probe_timeout": probe_timeout,
               "cache_directory": str(cache_dir), "rules_directory": str(rules_dir),
               "template": str(template), "reports": [],
               "source_code_sha256": {str(path): file_sha256(path)
                   for path in sorted((PROJECT / "src").glob("*.py"))},
               "rules_sha256": {str(path): file_sha256(path) for path in sorted(rules_dir.glob("*.json"))}}
    summary["source_code_sha256"][str(Path(__file__).resolve())] = file_sha256(__file__)
    summary["source_code_sha256"][str(PROJECT / "scripts/self_evolve.py")] = file_sha256(PROJECT / "scripts/self_evolve.py")
    summary["template_sha256"] = file_sha256(template) if template.is_file() else None
    _write_json(output / "input_configs.json", configs)
    save_summary(output, summary)
    for index, pdf in enumerate(pdfs, 1):
        pdf = Path(pdf).resolve()
        suffix = hashlib.sha256(str(pdf).encode("utf-8")).hexdigest()[:8]
        name = re.sub(r"[^\w.-]+", "_", pdf.stem)[:70] or "report"
        directory = output / f"{index:02d}-{name}-{suffix}"
        directory.mkdir()
        phase1, phase2, phase3 = [directory / name for name in ("phase1", "phase2", "phase3")]
        item = {"source_pdf": str(pdf), "directory": str(directory), "started_at": timestamp(),
                "page_config": configs[str(pdf)], "status": "failed", "exit_code": 1,
                "phase1": str(phase1), "phase2": str(phase2), "phase3": str(phase3), "workbooks": [],
                "stage_seconds": {}}
        stage = "phase1"
        report_started = stage_started = time.perf_counter()
        logging.info("[%s/%s] %s", index, len(pdfs), pdf.name)
        try:
            item["source_sha256"] = file_sha256(pdf)
            probe = None
            first = run_pipeline(pdf, phase1, page_config=item["page_config"], token=token,
                                 cache_dir=cache_dir, probe=probe, timeout=timeout, offline=offline)
            item["stage_seconds"][stage] = time.perf_counter() - stage_started
            item["phase1_summary"] = first
            if not first["phase1_structure_pass"] and not first.get('statement_count'):
                item.update(status="blocked", blockers=first.get("structural_blockers", []))
            else:
                stage = "phase2"
                stage_started = time.perf_counter()
                payload = evaluate_report(phase1 / "financial_report.json", rules_dir, output=phase2)
                item["stage_seconds"][stage] = time.perf_counter() - stage_started
                item["phase2_summary"] = payload["summary"]
                item["baseline_status_counts"] = dict(Counter(row["status"] for row in payload.get("baseline", [])))
                if payload["summary"].get("admission_rejected"):
                    item.update(status="blocked", blockers=payload.get("diagnostics", []))
                else:
                    stage = "phase3"
                    stage_started = time.perf_counter()
                    exported = export_reports(phase2, phase3, template=template,
                                              mapping_path=rules_dir / "cas_mapping.json",
                                              rules_dir=rules_dir, task_name=pdf.stem)
                    item["stage_seconds"][stage] = time.perf_counter() - stage_started
                    item["export_summary"] = exported
                    item["workbooks"] = exported["workbooks"]
                    if exported["exit_code"] == 1:
                        item.update(status="blocked", blockers=exported.get("blockers", []))
                    elif payload["summary"]["all_balanced"] and exported["exit_code"] == 0 and item["workbooks"]:
                        item.update(status="passed", exit_code=0)
                    else:
                        item.update(status="review", exit_code=2)
            if file_sha256(pdf) != item["source_sha256"]:
                raise ValueError("验收期间源 PDF 指纹变化")
        except Exception as exc:
            item["stage_seconds"].setdefault(stage, time.perf_counter() - stage_started)
            message = str(exc).replace(token, "[REDACTED]") if token else str(exc)
            item.update(status="failed", exit_code=1,
                        error={"stage": stage, "type": type(exc).__name__, "message": message})
            if stage == "phase3" and getattr(exc, "code", None):
                item.update(status="blocked", blockers=[{"code": exc.code, "message": message}])
        item["finished_at"] = timestamp()
        item["elapsed_seconds"] = time.perf_counter() - report_started
        _write_json(directory / "result.json", item)
        summary["reports"].append(item)
        save_summary(output, summary)
        logging.info("[%s/%s] %s: %s", index, len(pdfs), pdf.name, item["status"])
    summary["finished_at"] = timestamp()
    summary["status"] = "complete"
    save_summary(output, summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description="串行验收多个 PDF，保留各阶段产物并汇总；目录仅取直属 PDF。")
    parser.add_argument("inputs", type=Path, nargs="+", help="PDF 文件或目录，可混用，去重后按输入顺序执行")
    parser.add_argument("--output", type=Path, required=True, help="新目录或已存在的空目录，建议 output/regression/<run>")
    parser.add_argument("--config", type=Path, help="JSON：PDF 唯一文件名或相对配置文件路径 → page_config")
    from src.local_probe import add_probe_arguments
    add_probe_arguments(parser)
    parser.add_argument("--offline", action="store_true", help="仅复用完整 OCR 缓存，禁止在线请求")
    parser.add_argument("--token-file", type=Path, default=PROJECT / "mineru-api.md")
    parser.add_argument("--cache", type=Path, default=PROJECT / "cache/mineru")
    parser.add_argument("--rules", type=Path, default=PROJECT / "rules")
    parser.add_argument("--template", type=Path, default=PROJECT / "报表模板.xls")
    parser.add_argument("--timeout", type=float, default=1800)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        target = args.output.expanduser()
        if target.exists() and (not target.is_dir() or any(target.iterdir())):
            raise ValueError("输出目录非空，请指定新目录或空目录：" + str(args.output.resolve()))
        if args.timeout <= 0:
            raise ValueError("--timeout 必须大于零")
        pdfs = collect_pdfs(args.inputs)
        configs = load_configs(args.config, pdfs)
        token_file = args.token_file.expanduser().resolve()
        token = None if args.offline else load_token(token_file if token_file.is_file() else None)
        summary = run_batch(pdfs, args.output, configs, token=token, cache_dir=args.cache, rules_dir=args.rules,
                            template=args.template, local_probe=args.local_probe, offline=args.offline, timeout=args.timeout,
                            probe_language=args.probe_language, tessdata=args.tessdata, probe_timeout=args.probe_timeout)
    except (OSError, ValueError, MinerUError) as exc:
        logging.error("批量验收未启动：%s", exc)
        return 1
    print(json.dumps({"output": summary["output_directory"], "status_counts": summary["status_counts"],
                      "exit_code": summary["exit_code"]}, ensure_ascii=False))
    return summary["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
