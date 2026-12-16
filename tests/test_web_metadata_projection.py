import json
from types import SimpleNamespace

from src.schema import Scope
from webapp.views import _project_workbook_metadata


def _report(*, scopes=(), scope_mode='unknown'):
    info = SimpleNamespace(included_scopes=list(scopes), scope_mode=scope_mode)
    statements = [SimpleNamespace(scope=scope) for scope in scopes]
    return SimpleNamespace(basic_info=info, expected_scopes=list(scopes), statements=statements)


def _plan(tmp_path, metadata):
    path = tmp_path / 'standalone.xls'
    path.write_bytes(b'placeholder')
    (tmp_path / 'mapping_plan.json').write_text(json.dumps({'metadata': metadata}, ensure_ascii=False))
    return str(path)


def test_workbook_metadata_uses_only_report_basic_info_sheet(tmp_path):
    workbook = _plan(tmp_path, [
        {'sheet': '报表基本信息', 'field': 'report_period_title', 'value': '2025年', 'status': 'write'},
        {'sheet': '利润表', 'field': 'report_period_title', 'value': '利润表第[2025年]期', 'status': 'write'},
        {'sheet': '财务指标', 'field': 'report_period_title', 'value': '财务指标第[2025年]期', 'status': 'write'},
        {'sheet': '报表基本信息', 'field': 'report_scope', 'value': '单体报表', 'status': 'write'},
    ])
    view = {'basic_info': {}}
    result = {'workbooks': [{'scope': 'standalone', 'path': workbook}]}

    _project_workbook_metadata(view, _report(scopes=(Scope.STANDALONE,), scope_mode='standalone'), result)

    assert view['basic_info']['report_period_title'] == '2025年'
    assert view['basic_info']['report_scope'] == '单体报表'


def test_dual_scope_keeps_task_scope_when_only_one_workbook_is_exported(tmp_path):
    workbook = _plan(tmp_path, [
        {'sheet': '报表基本信息', 'field': 'report_period_title', 'value': '2025年', 'status': 'write'},
        {'sheet': '报表基本信息', 'field': 'report_scope', 'value': '母公司报表', 'status': 'write'},
    ])
    view = {'basic_info': {'report_scope': '合并及母公司报表'}}
    result = {'workbooks': [{'scope': 'parent', 'path': workbook}]}

    _project_workbook_metadata(
        view,
        _report(scopes=(Scope.CONSOLIDATED, Scope.PARENT), scope_mode='consolidated_and_parent'),
        result,
    )

    assert view['basic_info']['report_period_title'] == '2025年'
    assert view['basic_info']['report_scope'] == '合并及母公司报表'


def test_dual_scope_mode_does_not_infer_scope_from_single_export(tmp_path):
    workbook = _plan(tmp_path, [
        {'sheet': '报表基本信息', 'field': 'report_scope', 'value': '母公司报表', 'status': 'write'},
    ])
    view = {'basic_info': {}}
    result = {'workbooks': [{'scope': 'parent', 'path': workbook}]}

    _project_workbook_metadata(
        view,
        _report(scopes=(Scope.PARENT,), scope_mode='consolidated_and_parent'),
        result,
    )

    assert view['basic_info']['report_scope'] == '合并报表、母公司报表'
