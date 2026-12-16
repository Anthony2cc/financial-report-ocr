"""Lightweight period and column-reference checks on the parsed structure.

HTML expansion and header recovery belong to the parser, not a second DOM pass
at each calibration/export. Comparative-only content is not a delivery gate.
"""
from .validation_scope import column_period_confirmed, column_is_comparative, block_is_comparative


def validate_semantics(report):
    errors = []
    fragments = {f.statement_id: f for f in report.statements}

    def problem(code, message, fragment=None):
        item = {'code': 'SEMANTIC_' + code, 'message': message, 'severity': 'blocking',
                'fragment_ids': [fragment.statement_id] if fragment else [],
                'original_pdf_pages': fragment.original_pdf_pages if fragment else []}
        if item not in errors:
            errors.append(item)

    if len(fragments) != len(report.statements):
        problem('FRAGMENT_ID', '分页表格编号重复，请重新识别')
    if not report.logical_statements:
        problem('LOGICAL_MISSING', '未能整理出完整的报告期报表，请核对所选页码后重新识别')
    for fragment in report.statements:
        columns = {c.identifier: c for c in fragment.columns}
        for column in fragment.columns:
            if not column_period_confirmed(report, fragment, column):
                problem('PERIOD_UNKNOWN', '部分金额列未能确认所属年份/期间，或表头期间文字与日期不一致', fragment)
        for row in fragment.rows:
            for cell in row.cells:
                column = columns.get(cell.column_identifier)
                if column is not None and column_is_comparative(report, fragment, column):
                    continue
                if column is None or cell.column_label != column.label or cell.source.table_column_index != column.matrix_column_index:
                    problem('SOURCE_COLUMN', '表格列头与金额列未能对齐，请对照原 PDF 核对表头', fragment)
    for logical in report.logical_statements:
        containers = [logical.period_blocks] + [s.period_blocks for s in logical.subtables]
        for blocks in containers:
            for block in blocks:
                if block_is_comparative(report, logical, block):
                    continue
                declared = {c.semantic_identifier for c in block.columns}
                for row in block.rows:
                    for key, ref in row.cells.items():
                        fragment = fragments.get(ref.fragment_id)
                        if fragment is None or not 0 <= ref.fragment_row_index < len(fragment.rows):
                            problem('REFERENCE', '跨页表格行关联异常，请重新识别', fragment)
                            continue
                        column = next((c for c in fragment.columns if c.identifier == ref.cell.column_identifier), None)
                        if column is None or key not in declared or key != ref.semantic_column_identifier:
                            problem('COLUMN_KEY', '表格列头与金额列未能对齐，请对照原 PDF 核对表头', fragment)
                        elif column.period_role != block.period_role:
                            problem('PERIOD', '金额列的年份/期间归类异常，请核对表头', fragment)
    return errors
