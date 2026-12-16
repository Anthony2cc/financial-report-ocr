"""Command-line phase-one pipeline; no workbook writing or reconciliation."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
from pathlib import Path
import sys
import time
from typing import Any

from .md_parser import explicit_unit_evidence, parse_document
from .mineru_client import MinerUClient, MinerUError, load_token
from .pdf_processor import PDFSelectionError, has_main_page_selection, process_pdf
from .acceptance import assess_report
from .schema import AmountUnit


def _recover_missing_unit_evidence(report, pdf_path, cache_dir, progress):
    pages = sorted({page for statement in report.statements
                    if statement.unit == AmountUnit.UNKNOWN
                    for page in statement.original_pdf_pages if page})
    if not pages:
        return {}

    from .pymupdf_lock import open_document

    evidence = {}
    pages_to_ocr = []
    with open_document(pdf_path) as document:
        for page_number in pages:
            page = document[page_number - 1]
            text = page.get_text("text", sort=True)
            match = explicit_unit_evidence(text)
            if match:
                evidence[str(page_number)] = {**match, "source": "pdf_text"}
            else:
                pages_to_ocr.append(page_number)
        if pages_to_ocr:
            from .local_probe import make_local_probe
            try:
                probe = make_local_probe(pdf_path, cache_dir=Path(cache_dir).parent / "probe")
            except (OSError, RuntimeError, ValueError) as exc:
                progress("缺失金额单位的补充识别无法启动，已保留原有识别结果")
                return evidence
            for page_number in pages_to_ocr:
                try:
                    progress(f"正在补查金额单位，原 PDF 第 {page_number} 页")
                    text = probe(document[page_number - 1], page_number)
                except Exception as exc:
                    progress(f"原 PDF 第 {page_number} 页的金额单位补充识别未完成，已保留原有识别结果")
                    continue
                match = explicit_unit_evidence(text)
                if match:
                    evidence[str(page_number)] = {**match, "source": "local_ocr"}
    return evidence


def run_pipeline(pdf_path: str | Path, output_dir: str | Path, *, page_config=None,
                 token=None, cache_dir="cache/mineru", probe=None, timeout=1800, offline=False, session=None,
                 selection_lock=None, on_ocr_started=None, progress=None,
                 callback=None, callback_fallback_interval=120) -> dict[str, Any]:
    output = Path(output_dir)
    progress = progress or logging.info
    def prepare():
        has_page_ranges = has_main_page_selection(page_config)
        progress("已提供主表页码范围：跳过全书探测并按指定范围切页" if has_page_ranges
                 else "未提供主表页码范围：整本 PDF 直接提交 MinerU")
        started = time.monotonic()
        selected = process_pdf(pdf_path, output, page_config=page_config)
        manifest = selected.manifest
        pages = ', '.join(map(str, manifest['selected_original_pages']))
        progress(f"PDF 准备完成：{manifest['selected_page_count']} / {manifest['total_original_pages']} 页，"
                 f"上传前本地页码探测 0 页，耗时 {time.monotonic() - started:.1f} 秒；原 PDF 物理页：{pages}")
        return selected
    # Serialize local inspection, optional probing, and page merging. Release
    # the lock before remote MinerU processing so preparation for the next PDF
    # can overlap this one waiting for OCR.
    if selection_lock is not None:
        progress("等待本机切页与探测处理位置")
        with selection_lock:
            selection = prepare()
    else:
        selection = prepare()
    logging.info("Selected %s / %s pages.", selection.manifest["selected_page_count"],
                 selection.manifest["total_original_pages"])
    client = MinerUClient(token, cache_dir=cache_dir, timeout=timeout, offline=offline, session=session,
                          progress=progress, callback=callback,
                          callback_fallback_interval=callback_fallback_interval)
    if on_ocr_started is not None:
        on_ocr_started()
    extraction = client.parse(selection.merged_pdf_path)
    progress("MinerU 结果已获取，正在检查识别表格是否完整")
    from .ocr_retry import recover_tables
    extraction, attempts, rotations = recover_tables(client, extraction, selection, output)
    if rotations:
        selection.manifest["ocr_page_rotations"] = rotations
    selection.manifest["ocr_attempts"] = attempts
    selection.selection_path.write_text(json.dumps(selection.manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    progress("正在解析报表类型、口径、期间和原 PDF 页码来源")
    report = parse_document(extraction.markdown_path, selection.page_map_path,
                            content_list_path=extraction.content_list_path, selection_path=selection.selection_path,
                            layout_path=extraction.layout_path, default_unknown_units=False)
    try:
        unit_evidence = _recover_missing_unit_evidence(report, pdf_path, cache_dir, progress)
    except (OSError, ValueError, RuntimeError) as exc:
        unit_evidence = {}
        message = "金额单位补充识别未完成，已保留原有金额和原文"
        report.diagnostics.append(message)
        progress(message)
    if unit_evidence:
        selection.manifest["unit_ocr_evidence"] = unit_evidence
        selection.selection_path.write_text(json.dumps(selection.manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        report = parse_document(extraction.markdown_path, selection.page_map_path,
                                content_list_path=extraction.content_list_path, selection_path=selection.selection_path,
                                layout_path=extraction.layout_path, default_unknown_units=False)
    from .md_parser import apply_unit_defaults
    apply_unit_defaults(report)
    report_path = output / "financial_report.json"
    from .artifact_paths import path_payload
    report_path.write_text(json.dumps(path_payload(report.model_dump(mode='json'), output), ensure_ascii=False, indent=2), encoding="utf-8")
    coverage = report.coverage()
    progress("正在检查必需主表和报告期结构")
    quality = assess_report(report,selection.manifest)
    cells = [cell for statement in report.statements for row in statement.rows for cell in row.cells]
    summary = {
        "source_pdf": str(Path(pdf_path).resolve()),
        "original_pages": selection.manifest["total_original_pages"],
        "selected_pages": selection.manifest["selected_page_count"],
        "pdf_sha256": extraction.pdf_sha256, "mineru_cache_hit": extraction.cache_hit,
        "markdown_path": str(extraction.markdown_path),
        "initial_markdown_path": str(attempts[0].get("markdown_path") or extraction.markdown_path),
        "content_list_path": str(extraction.content_list_path) if extraction.content_list_path else None,
        "layout_path": str(extraction.layout_path) if extraction.layout_path else None,
        "financial_report_path": str(report_path.resolve()),
        "audit_report_number": report.basic_info.audit_report_number,
        "audit_date": str(report.basic_info.audit_date) if report.basic_info.audit_date else None,
        "scope_mode": report.basic_info.scope_mode,
        "coverage": coverage,
        "statement_count": len(report.statements), "cell_count": len(cells),
        "numeric_cell_count": sum(cell.value is not None for cell in cells),
        "unparseable_cell_count": sum(cell.missing_reason == "unparseable" for cell in cells),
        "cells_with_original_page": sum(cell.source.original_pdf_page_no is not None for cell in cells),
        "excluded_table_count": len(report.excluded_tables),
        "retained_table_count": sum(bool(table.raw_table_html) for table in report.excluded_tables),
        "selection_warnings": selection.manifest["warnings"], "parser_diagnostics": report.diagnostics,
        "logical_statement_count":len(getattr(report,"logical_statements",[])),
        "ocr_attempts": attempts,
        **quality,
    }
    (output / "run_summary.json").write_text(json.dumps(path_payload(summary, output), ensure_ascii=False, indent=2), encoding="utf-8")
    resolved = dict(selection.manifest)
    resolved["confirmed_buffer_fragments"] = [{"fragment_id":t.statement_id,"scope":t.scope.value,"kind":t.kind.value,
        "original_pdf_pages":t.original_pdf_pages,"continuation_of":t.continuation_of} for t in report.statements if getattr(t,"admission","") == "confirmed_buffer"]
    (output/"resolved_selection.json").write_text(json.dumps(path_payload(resolved, output),ensure_ascii=False,indent=2),encoding="utf-8")
    # Parsing above used the live selection object. Persist portable references
    # only after consumers of the initial in-memory paths have completed.
    selection.selection_path.write_text(json.dumps(path_payload(selection.manifest, output), ensure_ascii=False, indent=2), encoding='utf-8')
    progress("识别完成，等待串行校准" if quality['phase2_ready']
             else "识别结果已保留，请查看待确认项及原始表格")
    return summary


def main():
    parser = argparse.ArgumentParser(description="财务报告识别：切页、读取 MinerU 结果并保留可追溯数据")
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--output", type=Path, default=Path("output/phase1"))
    parser.add_argument("--pages", type=Path, help="物理页码配置 JSON；未提供主表页码时直接处理整本 PDF")
    parser.add_argument("--token-file", type=Path, help="私人接口示例文件，优先使用 MINERU_API_TOKEN")
    parser.add_argument("--cache", type=Path, default=Path("cache/mineru"))
    from .local_probe import add_probe_arguments
    add_probe_arguments(parser)
    parser.add_argument("--timeout", type=float, default=1800)
    parser.add_argument("--offline",action="store_true",help="只读取现有缓存，禁止网络请求")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        config = json.loads(args.pages.read_text()) if args.pages else None
        probe = None
        summary = run_pipeline(args.pdf, args.output, page_config=config,
                               token=load_token(args.token_file), cache_dir=args.cache,
                               probe=probe, timeout=args.timeout, offline=args.offline)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        if not summary["phase1_structure_pass"]: sys.exit(2)
    except (MinerUError, PDFSelectionError, OSError, ValueError, RuntimeError) as exc:
        logging.error("财务报告识别未完成：%s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
