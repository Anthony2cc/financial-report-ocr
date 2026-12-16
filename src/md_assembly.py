"""Classify OCR fragments while retaining tables with unresolved semantics."""
from __future__ import annotations
import copy
import re
from .schema import AmountUnit, Scope, StatementKind, ExcludedTable
from .table_structure import compact, terminal_observed, subtable_heading, cash_change_terminal_observed
from .supplement_filter import cash_detail_heading, filter_cash_composition_rows, is_pure_cash_composition
from .table_signatures import income_note_evidence, main_table_signatures


def fragment_tail_type(fragment):
    subtype = fragment.subtable_type or "indirect_reconciliation"
    for row in fragment.rows:
        detected = subtable_heading(row.subject_raw)
        if detected: subtype = detected
    return subtype


def fragment_terminal(fragment):
    labels = [row.subject_normalized for row in fragment.rows]
    if fragment.kind != StatementKind.CASH_FLOW_SUPPLEMENT:
        return terminal_observed(fragment.kind.value, labels)
    subtype = fragment_tail_type(fragment)
    if subtype == "cash_change":
        amount_labels = [
            row.subject_normalized for row in fragment.rows
            if not row.is_section and any(
                compact(cell.raw_text) and cell.missing_reason != "blank"
                for cell in row.cells)
        ]
        return cash_change_terminal_observed(amount_labels)
    if subtype == "cash_composition": return any(re.search(r"(?:年末|期末)现金(?:及|和)现金等价物余额", label) for label in labels)
    return False


def _supplement_continuation_evidence(fragment, body_text, matrix):
    """Require supplement-specific evidence before admitting an OCR continuation."""
    from .md_parser import _supplement_valid

    if _supplement_valid(body_text, matrix):
        return True
    strong_rows = (
        "经营活动产生的现金流量净额", "现金的期末余额", "现金的年末余额",
        "现金的期初余额", "现金的年初余额", "现金等价物的期末余额",
        "现金等价物的年末余额", "现金等价物的期初余额", "现金等价物的年初余额",
        "现金及现金等价物净增加额", "固定资产折旧", "无形资产摊销",
        "长期待摊费用摊销", "存货的减少", "经营性应收", "经营性应付",
        "债务转为资本", "一年内到期的可转换公司债券", "融资租入固定资产",
    )
    return any(any(marker in compact(row.subject_normalized) for marker in strong_rows)
               for row in fragment.rows if not row.is_section)


def _main_statement_note_footer(line):
    text = re.sub(r"\s+", "", line)
    return bool(re.search(r"财务报表附注|财务报告附注|见附注", text)
                and re.search(r"组成部分|载于第|后附|详见|见附注", text))


def _inherit_sibling_main_headers(report, fragment, block, explicit_scope, compact):
    """Recover a fully missing main-table header only from matching report evidence."""
    if fragment.kind not in (StatementKind.BALANCE_SHEET, StatementKind.INCOME_STATEMENT,
                             StatementKind.CASH_FLOW):
        return False
    if not fragment.columns or any(column.header_path for column in fragment.columns):
        return False

    source_indices = [column.matrix_column_index for column in fragment.columns]
    source_index_set = set(source_indices)
    if len(source_index_set) != len(source_indices):
        return False

    paired_title = bool(re.search(
        r"合并(?:及|和|与)(?:母公司|公司)",
        compact((block.text or "") + " " + fragment.title)))
    candidates = {
        StatementKind.CASH_FLOW: (StatementKind.INCOME_STATEMENT, StatementKind.BALANCE_SHEET),
        StatementKind.INCOME_STATEMENT: (StatementKind.CASH_FLOW, StatementKind.BALANCE_SHEET),
        StatementKind.BALANCE_SHEET: (StatementKind.CASH_FLOW, StatementKind.INCOME_STATEMENT),
    }[fragment.kind]

    def column_signature(column, source_kind):
        period = column.period
        if (source_kind == StatementKind.BALANCE_SHEET
                and fragment.kind in (StatementKind.INCOME_STATEMENT, StatementKind.CASH_FLOW)
                and period and re.fullmatch(r"\d{4}-12-31", period)):
            period = period[:4]
        return {
            "label": column.label,
            "header_path": list(column.header_path),
            "scope": column.scope,
            "period_role": column.period_role,
            "period": period,
            "role": column.role,
            "period_evidence": list(column.period_evidence),
            "period_inferred": column.period_inferred,
        }

    for sibling_kind in candidates:
        peers = [statement for statement in report.statements
                 if statement.kind == sibling_kind and statement.columns
                 and all(column.header_path for column in statement.columns)]
        if not peers:
            continue

        if explicit_scope != Scope.UNKNOWN:
            peers = [statement for statement in peers if statement.scope == explicit_scope]
            for peer in peers:
                peer_indices = [column.matrix_column_index for column in peer.columns]
                if peer_indices != source_indices:
                    continue
                source_columns = {column.matrix_column_index: column for column in peer.columns}
                mapping = {index: column_signature(source_columns[index], sibling_kind)
                           for index in source_indices}
                break
            else:
                continue
        elif paired_title:
            groups = {}
            for peer in peers:
                group_key = (tuple(peer.original_pdf_pages), peer.raw_table_html)
                groups.setdefault(group_key, []).append(peer)
            mapping = None
            for group in groups.values():
                scopes = {peer.scope for peer in group}
                if not {Scope.CONSOLIDATED, Scope.PARENT} <= scopes:
                    continue
                by_index = {}
                conflict = False
                for peer in group:
                    for column in peer.columns:
                        index = column.matrix_column_index
                        if index in by_index:
                            conflict = True
                            break
                        by_index[index] = column
                    if conflict:
                        break
                if conflict or set(by_index) != source_index_set:
                    continue
                mapping = {index: column_signature(by_index[index], sibling_kind)
                           for index in source_indices}
                break
            if mapping is None:
                continue
        else:
            continue

        for column in fragment.columns:
            inherited = mapping[column.matrix_column_index]
            column.label = inherited["label"]
            column.header_path = inherited["header_path"]
            column.scope = inherited["scope"]
            column.period_role = inherited["period_role"]
            column.period = inherited["period"]
            column.role = inherited["role"]
            column.period_evidence = inherited["period_evidence"] + [
                "已参考同一报告其他主表的对应金额列，补回缺失的期间、口径和列名"]
            column.period_inferred = inherited["period_inferred"]
            column.semantic_identifier = (
                column.period_role + ":" + (column.period or column.period_role) + ":amount")
        columns_by_id = {column.identifier: column for column in fragment.columns}
        for row in fragment.rows:
            for cell in row.cells:
                column = columns_by_id.get(cell.column_identifier)
                if column:
                    cell.column_label = column.label
                    cell.scope = column.scope or fragment.scope
        fragment.extraction_warnings.append(
            "表头缺失，已参考同一报告其他主表补回期间、口径与列名；原表格和金额保持不变")
        return True
    return False


def _split_mixed_cash_flow_table(block, main_table_valid, supplement_valid, compact):
    """Project a confidently side-by-side cash-flow/supplement OCR table into two blocks.

    The projected matrices retain the original grid width, so parsed cells keep
    the row and column coordinates of the single MinerU source table.
    """
    if not block.table_html:
        return [block]
    matrix = block.matrix
    if not matrix or len(matrix[0]) < 4:
        return [block]
    width = len(matrix[0])
    cash_markers = (
        "销售商品提供劳务收到的现金", "收到的其他与经营活动有关的现金",
        "收到其他与经营活动有关的现金", "购买商品接受劳务支付的现金",
        "支付给职工以及为职工支付的现金", "支付的其他与经营活动有关的现金",
        "支付其他与经营活动有关的现金", "支付的各项税费",
        "购建固定资产无形资产和其他长期资产支付的现金",
        "经营活动现金流入小计", "经营活动现金流出小计",
        "收回投资收到的现金", "收回投资所收到的现金", "取得投资收益收到的现金",
        "投资活动现金流入小计", "投资活动现金流出小计",
        "吸收投资收到的现金", "取得借款收到的现金", "偿还债务支付的现金",
        "筹资活动现金流入小计", "筹资活动现金流出小计",
    )
    supplement_headings = ("现金流量表补充资料", "净利润调节", "将净利润调节", "补充资料")
    supplement_details = (
        "不涉及现金收支", "资产减值准备", "固定资产折旧", "无形资产摊销",
        "长期待摊费用", "递延所得税", "存货的减少", "经营性应收", "经营性应付",
        "固定资产报废损失", "公允价值变动损失", "投资损失",
    )
    def marker_text(value):
        return re.sub(r"[\s，,、．.：:；;（）()【】\[\]]+", "", compact(value))

    cash_markers = tuple(marker_text(marker) for marker in cash_markers)
    supplement_headings = tuple(marker_text(marker) for marker in supplement_headings)
    supplement_details = tuple(marker_text(marker) for marker in supplement_details)
    cash_columns = set()
    supplement_detail_columns = set()
    supplement_heading_columns = set()
    cash_hits = set()
    detail_hits = set()
    heading_hits = set()
    for column in range(width):
        cell_texts = [marker_text(row[column]) for row in matrix if column < len(row)]
        col_text = "".join(cell_texts)
        if any(marker in col_text for marker in cash_markers):
            cash_columns.add(column)
            cash_hits.update(marker for marker in cash_markers if marker in col_text)
        if any(marker in col_text for marker in supplement_details):
            supplement_detail_columns.add(column)
            detail_hits.update(marker for marker in supplement_details if marker in col_text)
        if any(marker in col_text for marker in supplement_headings):
            supplement_heading_columns.add(column)
            heading_hits.update(marker for marker in supplement_headings if marker in col_text)
    # Require multiple cash-flow line items and supplement-only adjustments.
    # Generic phrases such as “经营活动” or “现金净增加额” occur in both tables
    # and cannot establish which side of the grid a row belongs to.
    if len(cash_hits) < 2 or not supplement_detail_columns or not (
            len(detail_hits) >= 2 or (heading_hits and detail_hits)):
        return [block]
    candidates = []
    for main_left in (True, False):
        markers_separated = (max(cash_columns) < min(supplement_detail_columns) if main_left
                             else min(cash_columns) > max(supplement_detail_columns))
        if not markers_separated:
            continue
        lower = max(cash_columns) + 1 if main_left else max(supplement_detail_columns) + 1
        upper = min(supplement_detail_columns) if main_left else min(cash_columns)
        for boundary in range(lower, upper + 1):
            if not 0 < boundary < width:
                continue
            left_columns = range(boundary)
            right_columns = range(boundary, width)
            left_text = "\n".join(" ".join(row[c] for c in left_columns if row[c]) for row in matrix)
            right_text = "\n".join(" ".join(row[c] for c in right_columns if row[c]) for row in matrix)
            main_text, supplement_text = (left_text, right_text) if main_left else (right_text, left_text)
            if not main_table_valid(main_text, StatementKind.CASH_FLOW):
                continue
            if not supplement_valid(supplement_text):
                continue
            supplement_compact = marker_text(supplement_text)
            specific_hits = {marker for marker in supplement_details if marker in supplement_compact}
            if not (len(specific_hits) >= 2 or
                    (any(marker in supplement_compact for marker in supplement_headings) and specific_hits)):
                continue
            # Prefer a unique explicit supplement-title column as the seam.
            # When OCR drops it, prefer a split that gives both panels comparable
            # numeric-column coverage. Ambiguous evidence remains unsplit.
            title_cols = sorted(supplement_heading_columns)
            title_bounds = (title_cols[0], title_cols[-1]) if title_cols else None
            # A spanning title repeats in each expanded grid column. Its left
            # edge marks the supplement start when it is on the right; its
            # right edge marks the split when the supplement is on the left.
            title_match = bool(title_bounds and
                (boundary == title_bounds[0] if main_left else boundary == title_bounds[1] + 1))
            numeric_balance = abs(_count_amount_columns(matrix, left_columns) -
                                  _count_amount_columns(matrix, right_columns))
            candidates.append((title_match, -numeric_balance, boundary, main_left, left_text, right_text))
    if not candidates:
        return [block]
    candidates.sort(reverse=True)
    best = candidates[0]
    tied = [item for item in candidates if item[:2] == best[:2]]
    if len(tied) > 1 and not best[0]:
        return [block]
    _, _, boundary, main_left, left_text, right_text = best

    def projected(columns, text, kind_hint):
        clone = copy.copy(block)
        clone.matrix_override = tuple(
            tuple(cell if index in columns else "" for index, cell in enumerate(row))
            for row in matrix)
        clone.kind_hint = kind_hint
        clone.text = text
        return clone

    left = projected(set(range(boundary)), left_text, StatementKind.CASH_FLOW)
    right = projected(set(range(boundary, width)), right_text, StatementKind.CASH_FLOW_SUPPLEMENT)
    return [left, right] if main_left else [right, left]


def _count_amount_columns(matrix, columns):
    amount_like = re.compile(r"^(?:[（(]\s*)?[+-]?\s*(?:\d[\d,，.]*|[-—–−]+)(?:\s*[）)])?$")
    count = 0
    for column in columns:
        hits = sum(bool(amount_like.fullmatch((row[column] or "").strip()))
                   for row in matrix if row[column])
        if hits >= 2:
            count += 1
    return count


def _equity_periods(columns):
    current = {column.period for column in columns
               if column.period and column.period_role == "current"}
    if current:
        return current
    return {column.period for column in columns if column.period}


def _equity_header_periods(block):
    from .md_parser import _header_boundary, _make_columns
    boundary = _header_boundary(block.matrix, StatementKind.EQUITY_CHANGES)
    columns, _, _ = _make_columns(block.matrix, boundary, StatementKind.EQUITY_CHANGES)
    return _equity_periods(columns)


def _equity_header_scope_supported(report, expected_scopes, periods, *, minority_evidence=False,
                                   exclude_statement=None):
    """A printed parent-equity heading proves consolidation only with report context."""
    if minority_evidence:
        return True
    if any(statement is not exclude_statement
           and statement.scope == Scope.CONSOLIDATED
           and statement.kind == StatementKind.EQUITY_CHANGES
           and (not periods or not _equity_periods(statement.columns)
                or periods & _equity_periods(statement.columns))
           for statement in report.statements):
        return False
    if "consolidated" in expected_scopes:
        return True
    if any(statement.scope == Scope.CONSOLIDATED
           and statement.kind.value in ("balance_sheet", "income_statement", "cash_flow", "equity_changes")
           for statement in report.statements if statement is not exclude_statement):
        return True
    return False


def _infer_report_scopes(report, manifest, markdown):
    """Close scopes from report context, never from a company name or page number."""
    from .expectations import MAIN_KINDS
    from .md_parser import compact
    expected = {getattr(s, "value", s) for s in report.expected_scopes}
    consolidated = any(fragment.scope == Scope.CONSOLIDATED
                       and fragment.kind.value in MAIN_KINDS for fragment in report.statements)
    for fragment in report.statements:
        if fragment.scope != Scope.UNKNOWN or fragment.kind.value not in MAIN_KINDS:
            continue
        compact_title = re.sub(r"\s+", "", fragment.title)
        equity_header = compact(" ".join(part for column in fragment.columns for part in column.header_path))
        equity_header = (fragment.kind == StatementKind.EQUITY_CHANGES
                         and re.search(r"归属于母公司(?:所有者|股东)(?:权益)?", equity_header))
        minority_amount = any(
            "少数股东权益" in row.subject_normalized
            and any(cell.value not in (None, 0) for cell in row.cells.values())
            for row in fragment.rows)
        header_scope_supported = equity_header and _equity_header_scope_supported(
            report, expected, _equity_periods(fragment.columns),
            minority_evidence=minority_amount, exclude_statement=fragment)
        paired_consolidated_equity = (
            fragment.kind == StatementKind.EQUITY_CHANGES
            and any(other is not fragment and other.kind == fragment.kind
                    and other.scope == Scope.CONSOLIDATED
                    and (not _equity_periods(fragment.columns)
                         or not _equity_periods(other.columns)
                         or _equity_periods(fragment.columns) & _equity_periods(other.columns))
                    for other in report.statements)
            and not re.search(r"^(?:合并|母公司)", compact_title))
        single_expected_scope = (next(iter(expected)) if len(expected) == 1
                                 and next(iter(expected)) in (Scope.STANDALONE.value, Scope.PARENT.value)
                                 else None)
        if minority_amount:
            resolved, reason = Scope.CONSOLIDATED, "无母公司标题的权益表通过完整表头归母组成列确认合并口径"
        elif paired_consolidated_equity:
            resolved, reason = Scope.PARENT, "同报告同期间已确认合并权益表，无前缀权益表归入母公司口径"
        elif header_scope_supported:
            resolved, reason = Scope.CONSOLIDATED, "无母公司标题的权益表通过完整表头归母组成列确认合并口径"
        # The plain equity table beside an explicitly consolidated one is the
        # parent table. Existing minority parsing remains the primary proof.
        elif re.fullmatch(r"公司(?:资产负债表|利润表|损益表|现金流量表)", compact_title):
            resolved, reason = Scope.PARENT, "公司报表标题与无合并金额列确认母公司口径"
        elif not consolidated and (single_expected_scope
                                   or manifest.get("user_page_config", {}).get("individual_scope")):
            # A confirmed single-company report has no consolidated evidence.
            resolved = Scope(single_expected_scope or Scope.STANDALONE.value)
            reason = "报告无合并证据，无前缀主表归入单一口径"
        else:
            continue
        if consolidated and fragment.kind == StatementKind.EQUITY_CHANGES and "少数股东权益" in compact_title:
            continue
        fragment.scope = resolved
        for row in fragment.rows:
            for cell in row.cells:
                cell.scope = resolved
        fragment.extraction_warnings = [w for w in fragment.extraction_warnings if w != "表格口径未能确定"]
        fragment.extraction_warnings.append(reason)
    for key in list(report.expected_statement_keys):
        scope, kind = key.split("/", 1)
        if scope == "unknown" and any(f.kind.value == kind and f.scope != Scope.UNKNOWN for f in report.statements):
            matches = {f.scope.value for f in report.statements if f.kind.value == kind}
            if len(matches) == 1:
                report.expected_statement_keys = [k for k in report.expected_statement_keys if k != key]
                replacement = next(iter(matches)) + "/" + kind
                if replacement not in report.expected_statement_keys:
                    report.expected_statement_keys.append(replacement)


def assemble_fragments(report, blocks, manifest, markdown):
    # Helpers live in md_parser to keep its existing public API compatible.
    from .md_parser import (compact, clean_text, detect_unit, _classify, _scope, _parse_table,
        _manifest_candidates, _compatible_columns, _unrelated_table, _inherit_continuation_columns,
        _main_table_valid, _supplement_valid, _cash_flow_supplement_table,
        _structure_problem, _resolve_equity_year_roles, _equity_minority_evidence,
        _equity_consolidated_header_evidence, _unit_matches,
        _split_scope_columns)
    blocks = [part for source_block in blocks for part in _split_mixed_cash_flow_table(
        source_block, _main_table_valid, _supplement_valid, compact)]
    contexts = {"title": "", "kind": None, "scope": Scope.UNKNOWN, "page": None, "subtype": None,
                "note_page":None,"unrelated_page":None,"boundary_title":"",
                "supplement_title":False,"supplement_columns":False}
    from .expectations import single_scope_mode, resolve_single_scope
    config = manifest.get("user_page_config", {})
    single_mode = single_scope_mode(config)
    single_target = None
    if single_mode:
        titles = [line for block in blocks for line in block.text.splitlines() if compact(line) != '母公司']
        for block in blocks:
            if not block.table_html:
                continue
            headers = [cell for row in block.matrix[:4] for cell in row]
            titles.extend(cell for cell in headers if compact(cell) != '母公司')
            # A relationship cell in a related-party note is not a scope heading.
            # A mother-company amount group is evidence only in a main statement.
            if any(re.fullmatch(r'母公司(?:数|金额|报表|口径)?', compact(cell)) for cell in headers) and (
                    main_table_signatures(block.matrix) or any(_main_table_valid(block.table_view.text, kind)
                    for kind in (StatementKind.BALANCE_SHEET, StatementKind.INCOME_STATEMENT,
                                 StatementKind.CASH_FLOW, StatementKind.EQUITY_CHANGES))):
                titles.append('母公司')
        audit_text = markdown + '\n' + '\n'.join(evidence.raw_text for evidence in report.expectation_evidence)
        single_target = Scope(resolve_single_scope(audit_text, titles))
        # Scope selection is a semantic restriction, not a demand that all
        # original headings use one prefix. Candidate pages are remapped to the
        # evidence-resolved non-consolidated scope before fragment admission.
        manifest = copy.deepcopy(manifest)
        for selection in manifest.get('statements', []):
            if selection['scope'] in ('parent', 'standalone'):
                selection['scope'] = single_target.value
        report.expected_scopes = [single_target]
        report.expectation_status = 'confirmed'
        report.expected_statement_keys = [single_target.value + '/' + key.split('/', 1)[1]
                                          for key in report.expected_statement_keys]
        report.expected_subtable_keys = [single_target.value + '/' + key.split('/', 1)[1]
                                         for key in report.expected_subtable_keys]
    full_document = bool(manifest.get("full_document"))
    auto_scope_pages = bool(config.get("auto_main_pages") or config.get("auto_statements"))
    expected_scopes = {getattr(scope, "value", scope) for scope in getattr(report, "expected_scopes", [])}
    def title_scope(text):
        found = _scope(text)
        return single_target if single_mode and found in (Scope.PARENT, Scope.STANDALONE) else found
    global_units = {AmountUnit(m.group(1)) for m in _unit_matches(markdown)}
    global_unit = detect_unit(markdown) if len(global_units) == 1 else (AmountUnit.UNKNOWN, None)
    page_units, prior_units, previous, supplement_tails = {}, {}, {}, {}
    for page, evidence in manifest.get("unit_ocr_evidence", {}).items():
        try:
            unit = AmountUnit(evidence["unit"])
            if unit != AmountUnit.UNKNOWN and evidence.get("raw_text"):
                page_units[int(page)] = (unit, evidence["raw_text"])
        except (KeyError, TypeError, ValueError):
            continue
    admitted_core_pages = set()
    excluded_composition_pages = set()
    canonical = {StatementKind.BALANCE_SHEET: "资产负债表", StatementKind.INCOME_STATEMENT: "利润表",
                 StatementKind.CASH_FLOW: "现金流量表", StatementKind.EQUITY_CHANGES: "所有者权益变动表",
                 StatementKind.CASH_FLOW_SUPPLEMENT: "现金流量表补充资料"}
    table_index = 0
    def retain(block, reason, title=None):
        report.excluded_tables.append(ExcludedTable(source=block.source, reason=reason, title=title,
            raw_table_html=block.table_html, raw_cells=[list(row) for row in block.matrix]))

    for block in blocks:
        page = block.source.original_pdf_page_no
        unit = detect_unit(block.text)
        if unit[0] != AmountUnit.UNKNOWN: page_units[page] = unit
        if not block.table_html:
            for line in block.text.splitlines():
                line = clean_text(line).lstrip("# ")
                if _main_statement_note_footer(line):
                    continue
                subtype = subtable_heading(line)
                if cash_detail_heading(line):
                    contexts.update(subtype='cash_detail', page=page, boundary_title=line)
                    continue
                if subtype:
                    contexts["subtype"], contexts["page"] = subtype, page
                    contexts["unrelated_page"] = None
                    if contexts.get("kind") == StatementKind.CASH_FLOW_SUPPLEMENT:
                        contexts["supplement_title"] = True
                        contexts["supplement_columns"] = False
                kind = _classify(line)
                note_section = bool(re.search(r"财务报表附注|财务报告附注|科目明细", compact(line)))
                note_title = bool(re.search(r"表(?:项目|附注|明细|说明)", compact(line)))
                if note_title and not note_section and kind != StatementKind.CASH_FLOW_SUPPLEMENT:
                    contexts.update(unrelated_page=page, boundary_title=line, kind=None, title="")
                    kind = None
                if note_section:
                    contexts["note_page"] = page
                    contexts.update(kind=None, title="", supplement_title=False, supplement_columns=False)
                if kind and not re.search(r"我们|包括|目录|附注中|科目明细", compact(line)):
                    contexts.update(title=line, kind=kind, page=page)
                    if kind == StatementKind.CASH_FLOW_SUPPLEMENT:
                        contexts.update(supplement_title=True, supplement_columns=False)
                    if kind == StatementKind.CASH_FLOW_SUPPLEMENT and subtype is None:
                        contexts["subtype"] = None
                    found = title_scope(line)
                    if found != Scope.UNKNOWN: contexts["scope"] = found
                    contexts["unrelated_page"] = None
                elif re.search(r"外币货币性|取得子公司|非经常性损益|关联方|账龄|重要会计政策|公司基本情况", compact(line)):
                    contexts["subtype"] = "unrelated_note"
                    contexts["unrelated_page"] = page
                    contexts.update(kind=None, title="", supplement_title=False, supplement_columns=False)
                elif not subtype and not note_section and re.match(r"^(?:[（(][一二三四五六七八九十百零\d]+[）)]|[一二三四五六七八九十百零\d]+[、.])",compact(line)):
                    contexts["unrelated_page"] = page
                    contexts["boundary_title"] = line
                    contexts.update(kind=None, title="", supplement_title=False, supplement_columns=False)
            continue
        table_index += 1
        note_evidence = income_note_evidence(block.matrix)
        if note_evidence:
            # A selected page/buffer is a search region, not permission to merge
            # its segment disclosures into a primary statement's period block.
            retain(block, note_evidence, contexts["boundary_title"] or None)
            continue
        core = _manifest_candidates(manifest, page)
        buffer = [s for s in manifest.get("statements", []) if page in s.get("buffered_pages", []) and page not in s.get("core_pages", [])]
        body_kind = block.kind_hint or _classify(block.text)
        heading_kind = contexts["kind"] if contexts["page"] == page else None
        signatures = main_table_signatures(block.matrix) if not (body_kind or heading_kind) else {}
        signature_kind = next(iter(signatures)) if len(signatures) == 1 else None
        explicit_kind = body_kind or heading_kind or signature_kind
        # The immediately preceding statement title is the strongest scope
        # evidence. Table notes often mention "合并财务报表专用" even on a
        # parent-company form, so incidental body text is only a fallback.
        heading_scope = title_scope(contexts["title"]) if heading_kind else Scope.UNKNOWN
        explicit_scope = heading_scope if heading_scope != Scope.UNKNOWN else title_scope(block.text)
        if auto_scope_pages:
            if expected_scopes:
                core = [selection for selection in core if selection["scope"] in expected_scopes]
                buffer = [selection for selection in buffer if selection["scope"] in expected_scopes]
            if explicit_scope == Scope.UNKNOWN and len(expected_scopes) == 1:
                explicit_scope = Scope(next(iter(expected_scopes)))
        equity_header_evidence = (_equity_consolidated_header_evidence(block)
            if explicit_scope == Scope.UNKNOWN and explicit_kind == StatementKind.EQUITY_CHANGES else [])
        context_expected_scopes = set(expected_scopes)
        if any(selection.get("scope") == Scope.CONSOLIDATED.value for selection in core + buffer):
            context_expected_scopes.add(Scope.CONSOLIDATED.value)
        minority_header_evidence = (_equity_minority_evidence(block)
            if explicit_scope == Scope.UNKNOWN and explicit_kind == StatementKind.EQUITY_CHANGES else [])
        if equity_header_evidence and _equity_header_scope_supported(
                report, context_expected_scopes, _equity_header_periods(block),
                minority_evidence=bool(minority_header_evidence)):
            explicit_scope = Scope.CONSOLIDATED
        minority_evidence = (_equity_minority_evidence(block)
            if explicit_scope == Scope.UNKNOWN and explicit_kind == StatementKind.EQUITY_CHANGES
            and "少数股东权益" in compact(block.text) else [])
        if minority_evidence:
            # Generic single-company forms also print this column. Only a
            # nonzero amount in a proven body column supplies scope evidence.
            explicit_scope = Scope.CONSOLIDATED
        candidates = core or buffer
        grouped = any(s.get("source") in ("manual_group", "auto_main_group") for s in candidates)
        if not single_mode and minority_evidence and candidates and not any(s["scope"] == "consolidated" for s in candidates):
            _structure_problem(report, "SCOPE_CONTENT_CONFLICT",
                "所有者权益变动表已识别，但少数股东权益实际金额与所选单体/母公司口径冲突："
                + "; ".join(minority_evidence), pages=[page] if page else [])
        matches = [s for s in candidates if s["kind"] == (explicit_kind.value if explicit_kind else None)
                   and explicit_scope in (Scope.UNKNOWN, Scope(s["scope"]))]
        chosen = matches[0] if len(matches) == 1 else None
        grouped_supplement = grouped and (
            block.kind_hint == StatementKind.CASH_FLOW_SUPPLEMENT
            or _cash_flow_supplement_table(block.text))
        if grouped_supplement:
            group_scopes = {s["scope"] for s in candidates
                            if s.get("source") in ("manual_group", "auto_main_group")}
            if explicit_scope != Scope.UNKNOWN and explicit_scope.value in group_scopes:
                supplement_scope = explicit_scope.value
            else:
                supplement_scope = next(iter(group_scopes)) if len(group_scopes) == 1 else None
            configured_supplement_pages = {
                selected_page
                for selection in manifest.get("statements", [])
                if selection.get("scope") == supplement_scope
                and selection.get("kind") == StatementKind.CASH_FLOW_SUPPLEMENT.value
                and selection.get("source") == "manual"
                for selected_page in selection.get("core_pages", [])
            } if supplement_scope else set()
            no_supplement_scopes = set(manifest.get("user_page_config", {}).get(
                "no_cash_flow_supplement_scopes", []))
            if supplement_scope in no_supplement_scopes:
                retain(block, "用户已标记该口径无现金流量表补充资料；忽略范围内副本", contexts["title"] or None)
                continue
            if page not in configured_supplement_pages and configured_supplement_pages:
                retain(block, "已单独指定该口径的补充资料页，忽略四大主表范围内的副本", contexts["title"] or None)
                continue
            chosen = {"scope": supplement_scope or Scope.UNKNOWN.value, "kind": StatementKind.CASH_FLOW_SUPPLEMENT.value,
                      "title": canonical[StatementKind.CASH_FLOW_SUPPLEMENT], "source": "manual_group_supplement"}
        if (chosen is None and not grouped_supplement and core and len(core) == 1
                and (block.kind_hint is None or core[0]["kind"] == block.kind_hint.value)):
            chosen = core[0]
        if chosen is None and not grouped_supplement and grouped and explicit_kind is None:
            matches = [s for s in candidates if s.get("source") == "manual_group"
                       and explicit_scope in (Scope.UNKNOWN, Scope(s["scope"]))
                       and StatementKind(s["kind"]) in signatures]
            chosen = matches[0] if len(matches) == 1 else None
        if chosen is None and not grouped_supplement and len(signatures) <= 1 and (buffer or grouped):
            matches = []
            for candidate in candidates:
                prev = previous.get((candidate["scope"], candidate["kind"]))
                if (prev and page is not None and prev.original_pdf_pages
                        and prev.original_pdf_pages[-1] in (page, page - 1)
                        and explicit_scope in (Scope.UNKNOWN, Scope(candidate["scope"]))
                        and (explicit_kind is None or explicit_kind.value == candidate["kind"])
                        and (not grouped or not prev.terminal_observed)):
                    matches.append(candidate)
            chosen = matches[0] if len(matches) == 1 else None
        if (chosen is None and not grouped_supplement and len(signatures) <= 1
                and (full_document or not manifest) and page is not None
                and not _unrelated_table(block)
                and not any(re.search(r"非经常性损益|账龄|关联方|客户名称|供应商名称", compact(part))
                            for row in block.matrix[:4] for part in row)):
            matches = []
            for candidate_key, candidate_previous in previous.items():
                candidate_scope, candidate_kind = candidate_key
                if (candidate_previous.terminal_observed or not candidate_previous.original_pdf_pages
                        or candidate_previous.original_pdf_pages[-1] not in (page, page - 1)
                        or explicit_scope not in (Scope.UNKNOWN, Scope(candidate_scope))
                        or explicit_kind is not None and explicit_kind.value != candidate_kind
                        or contexts["unrelated_page"] in (page, candidate_previous.original_pdf_pages[-1])):
                    continue
                candidate_kind = StatementKind(candidate_kind)
                if (candidate_kind != StatementKind.CASH_FLOW_SUPPLEMENT
                        and contexts["note_page"] == page):
                    continue
                provisional = _parse_table(block, candidate_kind, Scope(candidate_scope),
                    candidate_previous.title, AmountUnit.UNKNOWN, None, table_index)
                if not provisional or not _compatible_columns(candidate_previous, provisional):
                    continue
                content_matches = (_supplement_valid(block.text, block.matrix)
                    if candidate_kind == StatementKind.CASH_FLOW_SUPPLEMENT else
                    _main_table_valid(block.text, candidate_kind) or fragment_terminal(provisional))
                if content_matches:
                    matches.append({"scope": candidate_scope, "kind": candidate_kind.value,
                                    "title": candidate_previous.title, "source": "ocr_continuation"})
            chosen = matches[0] if len(matches) == 1 else None
        if chosen is None and explicit_kind is not None:
            candidate_scopes = {s["scope"] for s in candidates if s["kind"] == explicit_kind.value
                                and s.get("source") not in ("auto_main_group", "auto_manual")}
            resolved_scope = explicit_scope
            if resolved_scope == Scope.UNKNOWN and len(candidate_scopes) == 1:
                resolved_scope = Scope(next(iter(candidate_scopes)))
            chosen = {"scope": resolved_scope.value, "kind": explicit_kind.value,
                      "title": canonical[explicit_kind], "source": "ocr"}
        if chosen is None and core and len({s["kind"] for s in core}) == 1:
            candidate_scopes = {s["scope"] for s in core}
            chosen = dict(core[0], scope=next(iter(candidate_scopes)) if len(candidate_scopes) == 1
                          else explicit_scope.value)
        if manifest and not full_document and chosen is None:
            if grouped and not grouped_supplement and any(_main_table_valid(block.text, StatementKind(s["kind"])) for s in candidates
                               if s["kind"] in {kind.value for kind in (
                                   StatementKind.BALANCE_SHEET, StatementKind.INCOME_STATEMENT,
                                   StatementKind.CASH_FLOW, StatementKind.EQUITY_CHANGES)}):
                # An overlapping range is legitimate (consolidated and parent
                # statements may alternate), but unknown scope is not evidence.
                allowed = explicit_scope == Scope.UNKNOWN or any(s["scope"] == explicit_scope.value for s in candidates)
                if allowed:
                    _structure_problem(report, "UNRESOLVED_GROUP_TABLE", "四大主表范围内的表格类型或口径无法唯一确认", pages=[page] if page else [])
            retain(block, "已提取该页表格，但报表类型或口径暂未确定", contexts["title"] or None)
            continue
        kind = StatementKind(chosen["kind"]) if chosen else explicit_kind or contexts["kind"]
        # A title that names one scope applies to the whole physical table. A
        # candidate/group scope is only a fallback when the printed heading
        # and table title contain no unambiguous scope word, or when a single
        # expected scope supplies the only possible interpretation.
        if explicit_scope != Scope.UNKNOWN:
            scope = explicit_scope
        else:
            chosen_scope = Scope(chosen["scope"]) if chosen else Scope.UNKNOWN
            scope = chosen_scope if chosen_scope != Scope.UNKNOWN else contexts["scope"]
        if scope == Scope.UNKNOWN and len(expected_scopes) == 1:
            scope = Scope(next(iter(expected_scopes)))
        if kind is None:
            retain(block, "附注或其他辅助表格（不参与主表配平）"); continue
        no_supplement = set(config.get('no_cash_flow_supplement_scopes', []))
        if kind == StatementKind.CASH_FLOW_SUPPLEMENT and (
                scope.value in no_supplement or {'consolidated', 'parent', 'standalone'} <= no_supplement
                or single_mode and no_supplement & {'parent', 'standalone'}):
            retain(block, '用户已标记无补充资料；原始 OCR 保留', contexts['title'] or None)
            continue
        key = (scope.value, kind.value)
        prev = previous.get(key)
        adjacent = bool(prev and page is not None and prev.original_pdf_pages and page in (prev.original_pdf_pages[-1], prev.original_pdf_pages[-1] + 1))
        title = contexts["title"] if heading_kind == kind else (chosen or {}).get("title") or {Scope.CONSOLIDATED:"合并",Scope.PARENT:"母公司",Scope.STANDALONE:"单体"}.get(scope,"") + canonical[kind]
        unit, unit_raw = page_units.get(page, prior_units.get(key, global_unit))
        selected_table = bool(core and chosen and chosen.get("source") in ("manual", "auto_manual"))
        if kind == StatementKind.CASH_FLOW_SUPPLEMENT and selected_table:
            from .md_parser import _header_boundary, _make_columns
            boundary = _header_boundary(block.matrix, kind)
            columns, _, _ = _make_columns(block.matrix, boundary, kind)
            headers = [compact(part) for column in columns for part in column.header_path]
            contexts["supplement_columns"] = not any(re.search(
                r"非经常性损益|账龄|关联方|客户名称|供应商名称", part) for part in headers)
        filtered, retained_text = None, block.text
        if kind == StatementKind.CASH_FLOW_SUPPLEMENT:
            previous_tail = supplement_tails.get(key)
            if contexts['page'] == page and contexts['subtype'] == 'cash_detail':
                contexts['subtype'] = None
                retain(block, '现金收支附注明细不参与勾稽与导出', contexts['boundary_title'])
                continue
            initial = (contexts['subtype'] if contexts['page'] == page and contexts['subtype'] != 'unrelated_note'
                       else previous_tail[1] if previous_tail and page is not None
                       and previous_tail[0] in (page, page - 1) else None)
            # Explicit raw titles can identify an entirely broken composition
            # table before its huge merged grid needs expansion/amount parsing.
            pure = is_pure_cash_composition(block.table_html, initial == 'cash_composition' and '现金及现金等价物的构成' or None)
            if pure:
                supplement_tails[key] = (page, 'cash_composition')
                excluded_composition_pages.add((scope.value, kind.value, page))
                retain(block, '现金构成不纳入识别范围；原始OCR保留', title)
                continue
            filtered = filter_cash_composition_rows(block.matrix, initial)
            supplement_tails[key] = (page, filtered.tail_subtype)
            retained_text = '\n'.join(' '.join(block.matrix[i]) for i in filtered.keep_indices)
            if filtered.pure_composition:
                excluded_composition_pages.add((scope.value, kind.value, page))
                retain(block, '现金构成不纳入识别范围；原始OCR保留', title)
                continue
        fragment = _parse_table(block, kind, scope, title, unit, unit_raw, table_index,
                                retained_matrix_rows=filtered.keep_indices if filtered else None)
        if not fragment or not fragment.rows:
            retain(block, "已提取表格，但未发现可核对的金额行", title); continue
        _inherit_sibling_main_headers(report, fragment, block, explicit_scope, compact)
        if (kind == StatementKind.EQUITY_CHANGES and explicit_scope == Scope.UNKNOWN
                and scope == Scope.CONSOLIDATED and prev and Scope.PARENT.value in expected_scopes
                and not _compatible_columns(prev, fragment)):
            # An unprefixed equity matrix whose column structure differs from
            # the consolidated one cannot be its continuation. Leave the scope
            # unresolved so the report context can close the missing parent
            # equity table; the source grid is preserved unchanged.
            scope = Scope.UNKNOWN
            key = (scope.value, kind.value)
            fragment.scope = scope
            fragment.title = canonical[kind]
            for source_row in fragment.rows:
                for cell in source_row.cells: cell.scope = scope
            prev = previous.get(key)
            adjacent = bool(prev and page is not None and prev.original_pdf_pages
                            and page in (prev.original_pdf_pages[-1], prev.original_pdf_pages[-1] + 1))
        _resolve_equity_year_roles(fragment, report.statements)
        matching_title = (body_kind or heading_kind) == kind and explicit_scope in (Scope.UNKNOWN, scope)
        explicit_conflict = explicit_scope != Scope.UNKNOWN and explicit_scope != scope and bool(body_kind or heading_kind)
        if explicit_conflict:
            _structure_problem(report, "SCOPE_TITLE_CONFLICT", "标题口径与选择配置矛盾", pages=[page] if page else [])
            fragment.extraction_warnings.append("标题口径与页码配置不同，已保留表格及原文")
        fragment.subtable_type = (filtered.first_subtype or next((subtable_heading(row.subject_raw)
            for row in fragment.rows if subtable_heading(row.subject_raw) not in (None, 'cash_composition')), None)) if filtered else None
        if kind == StatementKind.CASH_FLOW_SUPPLEMENT:
            declared = {subtable_heading(row.subject_raw) for row in fragment.rows}
            if fragment.subtable_type: declared.add(fragment.subtable_type)
            if any(row.subject_normalized == "净利润" for row in fragment.rows): declared.add("indirect_reconciliation")
            for subtype in sorted(declared - {None,"unrelated_note", "cash_composition"}):
                expected_key = scope.value + "/" + subtype
                if expected_key not in report.expected_subtable_keys: report.expected_subtable_keys.append(expected_key)
        if (kind == StatementKind.CASH_FLOW_SUPPLEMENT and fragment.subtable_type is None
                and adjacent and prev is not None):
            fragment.subtable_type = fragment_tail_type(prev)
        unrelated = _unrelated_table(block)
        schema_ok = bool(prev and _compatible_columns(prev, fragment))
        duplicate = bool(prev and prev.raw_table_html == fragment.raw_table_html)
        new_period = (kind == StatementKind.EQUITY_CHANGES and prev
                      and not any(c.period_inferred or c.period_role == "unknown" for c in fragment.columns)
                      and {c.period_role for c in prev.columns}.isdisjoint({c.period_role for c in fragment.columns}))
        different_explicit_equity_period = False
        if (kind == StatementKind.EQUITY_CHANGES and prev
                and all(c.period and not c.period_inferred for c in prev.columns + fragment.columns)):
            from .periods import periods_match
            previous_periods = {c.period for c in prev.columns}
            fragment_periods = {c.period for c in fragment.columns}
            previous_matches = {left for left in previous_periods
                                if any(periods_match(left, right, allow_endpoint=True)
                                       for right in fragment_periods)}
            fragment_matches = {right for right in fragment_periods
                                if any(periods_match(left, right, allow_endpoint=True)
                                       for left in previous_periods)}
            same_periods = (bool(previous_periods) and bool(fragment_periods)
                            and len(previous_periods) == len(fragment_periods)
                            and previous_matches == previous_periods
                            and fragment_matches == fragment_periods)
            different_explicit_equity_period = bool(previous_periods and fragment_periods and not same_periods)
        continuation_title = matching_title and bool(re.search(r"续|接上", contexts["title"] + block.text[:80]))
        boundary_conflict = contexts["unrelated_page"] is not None and contexts["unrelated_page"] == page or (
            kind != StatementKind.CASH_FLOW_SUPPLEMENT and contexts["note_page"] is not None and contexts["note_page"] == page and not continuation_title)
        # A page may contain the end of another note before the supplement.
        # Require the new table's own title and reconciliation rows; a stale
        # numbered heading elsewhere on the page must not veto that evidence.
        if (kind == StatementKind.CASH_FLOW_SUPPLEMENT and body_kind == kind
                and _supplement_valid(retained_text)
                and any(row.subject_normalized == "净利润" for row in fragment.rows)):
            boundary_conflict = False
        # A table's own title or explicit kind selection can override earlier
        # note context. Shared financial row names alone cannot: notes also
        # print income/profit totals, so an inferred signature is weaker.
        table_evidence = bool(body_kind or heading_kind)
        selected_table = bool(core and chosen and chosen.get("source") in ("manual", "auto_manual"))
        supplement_content = _supplement_valid(retained_text, block.matrix)
        supplement_semantic = (kind == StatementKind.CASH_FLOW_SUPPLEMENT and
                               _supplement_continuation_evidence(fragment, retained_text, block.matrix))
        supplement_continuation = bool(
            kind == StatementKind.CASH_FLOW_SUPPLEMENT and prev and not prev.terminal_observed
            and adjacent and schema_ok and not duplicate and not unrelated and not boundary_conflict
            and supplement_semantic
            and not any(re.search(r"非经常性损益|账龄|关联方|客户名称|供应商名称", compact(part))
                        for row in block.matrix[:4] for part in row)
        )
        supplement_title = (kind == StatementKind.CASH_FLOW_SUPPLEMENT
            and contexts["supplement_title"] and contexts["page"] == page
            and contexts["supplement_columns"] and bool(fragment.columns))
        if kind == StatementKind.CASH_FLOW_SUPPLEMENT and selected_table:
            # A selected page is a search region, never blanket permission for
            # every unrelated note printed above the supplement.
            unrelated = unrelated or (not supplement_content and not supplement_title and not supplement_continuation)
            if not prev and not (supplement_content or supplement_title):
                unrelated = True
        else:
            unrelated = (unrelated or boundary_conflict) and not (table_evidence or selected_table or supplement_continuation)
        if (kind == StatementKind.CASH_FLOW_SUPPLEMENT and prev and adjacent
                and not selected_table and not supplement_semantic and not supplement_title):
            unrelated = True
        declared_subtype = subtable_heading(retained_text) or fragment.subtable_type
        subtable_transition = bool(prev is not None and kind == StatementKind.CASH_FLOW_SUPPLEMENT and
            declared_subtype and declared_subtype != "unrelated_note"
            and declared_subtype != fragment_tail_type(prev))
        income_extension = bool(prev is not None and kind == StatementKind.INCOME_STATEMENT and
            not any(re.search(r"综合收益|每股收益",row.subject_normalized) for row in prev.rows) and
            any(re.search(r"综合收益|每股收益",row.subject_normalized) for row in fragment.rows))
        continuation = (prev is not None and adjacent and schema_ok and not unrelated and not duplicate and (
            (not different_explicit_equity_period)
            and (not prev.terminal_observed or continuation_title
                 or subtable_transition or income_extension)))
        if adjacent and matching_title and not schema_ok and not new_period and not unrelated:
            _structure_problem(report, "COLUMN_STRUCTURE_CONFLICT", "跨页表格的列数或表头与上一页不同，已分别保留",
                               ([prev.statement_id] if prev else []) + [fragment.statement_id],
                               [page] if page else [], severity="warning")
        starter = (supplement_content or supplement_title if kind == StatementKind.CASH_FLOW_SUPPLEMENT
                   else signature_kind == kind or _main_table_valid(block.text, kind))
        if kind != StatementKind.CASH_FLOW_SUPPLEMENT and fragment_terminal(fragment) and fragment.columns:
            starter = True
        starter = starter or (matching_title or selected_table and kind != StatementKind.CASH_FLOW_SUPPLEMENT) and bool(fragment.columns)
        admitted = not unrelated and (continuation or starter)
        if not admitted:
            likely = adjacent and not unrelated and not duplicate and (matching_title or schema_ok)
            if likely:
                _structure_problem(report, "UNRESOLVED_CONTINUATION", "已提取该页表格，但未能确认为主表或跨页续表", [prev.statement_id] if prev else [], [page] if page else [], severity="warning")
            retain(block, "已提取该页表格，但未能确认为主表或跨页续表", title if explicit_kind else None); continue
        if signature_kind == kind:
            fragment.extraction_warnings.append("表内字段组合确认表种：" + "、".join(signatures[kind]))
        if equity_header_evidence:
            fragment.extraction_warnings.extend(equity_header_evidence)
        if minority_evidence:
            fragment.extraction_warnings.append("正文少数股东权益金额确认合并口径：" + "; ".join(minority_evidence))
        if continuation and prev is not None:
            fragment.continuation_of = prev.statement_id
            if kind == StatementKind.CASH_FLOW_SUPPLEMENT and all(
                    not column.period for column in prev.columns + fragment.columns):
                # A continuation with identical semantic amount columns remains
                # one period-role block until primary statements confirm dates.
                # Do not copy a missing date as if it were printed evidence.
                mapping = {old.identifier: new for old, new in zip(prev.columns, fragment.columns)}
                for old, new in mapping.items():
                    new.period_evidence = list(new.period_evidence) + [
                        "相邻未完成补充资料同角色列对齐：" + prev.statement_id + "/" + old]
            else:
                _inherit_continuation_columns(prev, fragment)
        fragment.terminal_observed = fragment_terminal(fragment)
        confirmed_equity_buffer = (kind == StatementKind.EQUITY_CHANGES
                                   and fragment.terminal_observed and bool(fragment.columns))
        fragment.admission = ("confirmed_buffer" if continuation or confirmed_equity_buffer
                              else "detected_buffer") if not core and manifest and not full_document else "core"
        if core: admitted_core_pages.update((s["scope"],s["kind"],page) for s in core if s["scope"] == scope.value and s["kind"] == kind.value)
        if unit != AmountUnit.UNKNOWN: prior_units[key] = (unit, unit_raw)
        split = _split_scope_columns(fragment)
        for projected in split:
            if single_mode:
                if projected.scope == Scope.CONSOLIDATED:
                    retain(block, '母公司/单体模式仅提取非合并报表；合并列原文保留', title)
                    continue
                projected.scope = single_target
                for column in projected.columns:
                    if column.scope is not None:
                        column.scope = single_target
                for source_row in projected.rows:
                    for cell in source_row.cells:
                        cell.scope = single_target
                if len(split) > 1:
                    projected.extraction_warnings.append('母公司/单体模式已仅保留同表非合并金额列')
            projected_key = (projected.scope.value, projected.kind.value)
            prior_projected = previous.get(projected_key)
            if (len(split) > 1 and prior_projected and page is not None
                    and prior_projected.original_pdf_pages
                    and page in (prior_projected.original_pdf_pages[-1],
                                 prior_projected.original_pdf_pages[-1] + 1)
                    and _compatible_columns(prior_projected, projected)):
                projected.continuation_of = prior_projected.statement_id
                _inherit_continuation_columns(prior_projected, projected)
                projected.terminal_observed = fragment_terminal(projected)
            report.statements.append(projected)
            if projected_key != key:
                projected.admission = "core"
                admitted_core_pages.add((projected.scope.value, projected.kind.value, page))
            previous[projected_key] = projected
    _infer_report_scopes(report, manifest, markdown)
    for selected in manifest.get("statements", []):
        if selected.get("source") in ("manual_group", "auto_main_group", "auto_manual"):
            continue  # Group pages are candidate regions; presence is gated per kind.
        for page in selected.get("core_pages", []):
            if ((selected["scope"],selected["kind"],page) not in admitted_core_pages
                    and (selected["scope"],selected["kind"],page) not in excluded_composition_pages):
                if selected["kind"] == StatementKind.CASH_FLOW_SUPPLEMENT.value:
                    scope_name = {"consolidated": "合并", "parent": "母公司", "standalone": "单体"}.get(
                        selected.get("scope"), "未确认")
                    _structure_problem(report, "SUPPLEMENT_CORE_PAGE_UNRESOLVED",
                        scope_name + "口径 · 现金流量表补充资料：所选页码未找到补充资料表格，已跳过补充资料",
                        pages=[page], severity="warning")
                else:
                    _structure_problem(report, "UNRESOLVED_CORE_PAGE", "所选页未发现目标表格，原始 OCR 已保留", pages=[page], severity="warning")
