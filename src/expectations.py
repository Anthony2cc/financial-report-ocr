"""Derive expected scopes independently from financial table detection."""
from __future__ import annotations
import json
import re
from pathlib import Path
from collections.abc import Mapping

MAIN_KINDS = ("balance_sheet", "income_statement", "cash_flow", "equity_changes")
KINDS = MAIN_KINDS + ("cash_flow_supplement",)
SCOPES = ("consolidated", "parent", "standalone")


def single_scope_mode(config):
    """Legacy individual_scope and the new single choice mean one non-group set."""
    return bool((config or {}).get('single_scope') or (config or {}).get('individual_scope'))


def resolve_single_scope(audit_text='', titles=()):
    """Only an explicit mother-company title/audited object makes a parent set."""
    compact = lambda value: re.sub(r'\s+', '', value or '').lstrip('#')
    name = r'(?:资产负债表|利润表|损益表|现金流量表(?:补充资料)?|(?:所有者|股东)权益.*?变动(?:情况)?表|财务报表)'
    for title in titles:
        text = compact(title)
        text = re.sub(r'^[一二三四五六七八九十\d、.．()（）]+', '', text)
        if len(text) <= 100 and '附注' not in text and (text == '母公司' or re.fullmatch(
                r'(?:(?:合并|集团)(?:及|和|与|以及))?母公司' + name + r'(?:[（(]续(?:表)?[）)])?', text)):
            return 'parent'
    audited = ''.join(re.findall(r'我们(?:审计|审阅)了[^。；;]{1,1000}', compact(audit_text)))
    if re.search(r'母公司(?:个别)?(?:财务|会计|资产|利润|现金|所有者|股东)|合并(?:及|和|与|以及)母公司', audited):
        return 'parent'
    return 'standalone'


def _statement_key(scope, kind):
    if scope not in SCOPES or kind not in KINDS:
        raise ValueError(f"未知预期报表：{scope!r}/{kind!r}")
    return f"{scope}/{kind}"


def _user_statement_selectors(config):
    """Retain requested table kinds even when their page selector is blank."""
    scopes, keys = set(), set()
    reserved = {"audit_pages", "statements", "expected_scopes", "expected_statements",
                "require_cash_flow_supplement", "no_cash_flow_supplement_scopes",
                "main_pages", "individual_scope", "single_scope", "auto_main_pages", "auto_statements"}
    groups = config.get("main_pages", {})
    if not isinstance(groups, Mapping) or any(scope not in SCOPES for scope in groups):
        raise ValueError("main_pages须为按口径设置的四大主表页码对象")
    for scope in groups:
        scopes.add(scope)
    for selector, values in config.items():
        if selector in reserved:
            continue
        if isinstance(selector, str) and "." in selector:
            scope, kind = selector.split(".", 1)
            keys.add(_statement_key(scope, kind))
            scopes.add(scope)
            continue
        if selector not in SCOPES or not isinstance(values, Mapping):
            raise ValueError(f"未知报表口径或配置结构：{selector!r}")
        scopes.add(selector)
        for kind in values:
            keys.add(_statement_key(selector, kind))
    items = config.get("statements", [])
    if not isinstance(items, list):
        raise ValueError("statements须为报表选择器列表")
    for item in items:
        if not isinstance(item, Mapping):
            raise ValueError("statements中的选择器须包含scope和kind")
        scope, kind = item.get("scope"), item.get("kind")
        keys.add(_statement_key(scope, kind))
        scopes.add(scope)
    return scopes, keys



def _audited_statement_inventory(audit_text):
    """Read statements actually named in the audited-object clause."""
    text = re.sub(r"\s+", "", audit_text or "")
    patterns = (
        ("balance_sheet", r"资产负债表"),
        ("income_statement", r"利润表|损益表"),
        ("cash_flow", r"现金流量表"),
        ("equity_changes", r"(?:所有者|股东)权益.{0,10}变动(?:情况)?表"),
    )
    for sentence in re.split(r"[。；;]", text):
        audited_match = re.search(r"我们(?:审计|审阅)了", sentence)
        if not audited_match:
            continue
        statement = sentence[audited_match.start():]
        inclusion = re.search(r"包括|包含", statement)
        if not inclusion:
            continue
        clause = statement[inclusion.end():]
        found = {kind for kind, pattern in patterns if re.search(pattern, clause)}
        if found:
            return [kind for kind in MAIN_KINDS if kind in found], clause
    return None, None

def derive_expectations(config=None, audit_text=""):
    if config is None:
        config = {}
    if not isinstance(config, Mapping):
        raise ValueError("预期报表配置须为对象")
    for mode in ('individual_scope', 'single_scope'):
        if not isinstance(config.get(mode, False), bool):
            raise ValueError(mode + '须为布尔值')
    no_supplement_scopes = config.get("no_cash_flow_supplement_scopes", [])
    if (not isinstance(no_supplement_scopes, list)
            or any(scope not in SCOPES for scope in no_supplement_scopes)):
        raise ValueError("no_cash_flow_supplement_scopes须为口径列表")
    declared_scopes = config.get("expected_scopes")
    evidence = []
    scopes = set()
    if declared_scopes is not None:
        if not isinstance(declared_scopes, list) or not declared_scopes or any(s not in SCOPES for s in declared_scopes):
            raise ValueError("expected_scopes须为consolidated/parent/standalone的非空列表")
        scopes.update(declared_scopes)
        evidence.append({"raw_text": json.dumps(declared_scopes), "normalized_text": "user_expected_scopes"})
    selector_scopes, requested_keys = _user_statement_selectors(config)
    scopes.update(selector_scopes)
    if selector_scopes:
        evidence.append({"raw_text": json.dumps(sorted(requested_keys or selector_scopes)),
                         "normalized_text": "user_statement_selectors"})
    group_scopes = set(config.get("main_pages", {}))
    explicit_main_scopes = {key.split("/", 1)[0] for key in requested_keys
                            if key.rsplit("/", 1)[-1] in MAIN_KINDS}
    audited_kinds, audited_clause = _audited_statement_inventory(audit_text)
    use_audited_inventory = bool(audited_kinds) and (bool(group_scopes) or not explicit_main_scopes)
    if use_audited_inventory:
        evidence.append({"raw_text": audited_clause, "normalized_text": "audited_statement_inventory"})
    items = config.get("expected_statements", [])
    if not isinstance(items, list):
        raise ValueError("expected_statements须为scope/kind字符串或报表对象的列表")
    explicit_keys = set()
    for item in items:
        if isinstance(item, str) and item.count("/") == 1:
            scope, kind = item.split("/")
        elif isinstance(item, Mapping):
            scope, kind = item.get("scope"), item.get("kind")
        else:
            raise ValueError("expected_statements须使用scope/kind或包含scope和kind的对象")
        explicit_keys.add(_statement_key(scope, kind))
        scopes.add(scope)
    requested_keys.update(explicit_keys)
    if explicit_keys:
        evidence.append({"raw_text": json.dumps(sorted(explicit_keys)),
                         "normalized_text": "user_expected_statements"})
    if not scopes:
        text = re.sub(r"\s+", "", audit_text)
        # Scope comes from the audited-object clause. Searching every OCR page
        # would let notes or table titles masquerade as audit evidence.
        audit_context = "".join(re.findall(r"我们(?:审计|审阅)了[^。；;]{1,1000}", text))
        financial = bool(audit_context and re.search(r"财务报表|会计报表", audit_context))
        consolidated = financial and bool(re.search(r"合并(?:及|和|与|以及|财务|资产|利润|现金|会计)", audit_context))
        parent = financial and bool(re.search(r"母公司(?:个别)?(?:财务|会计|资产|利润|现金)|合并(?:及|和|与|以及)母公司", audit_context))
        if consolidated or parent:
            scopes = (["consolidated"] if consolidated else []) + (["parent"] if parent else [])
        elif financial and re.search(r"单体|单独|个别财务报表", text):
            scopes = ["standalone"]
        elif any(
            "公司" in sentence
            and all(name in sentence for name in ("资产负债表", "利润表", "现金流量表"))
            and not re.search(r"合并|母公司|集团财务报表", sentence)
            for sentence in re.findall(r"我们(?:审计|审阅)了[^。]{1,1000}", text)
        ):
            # A standard single-company audit opinion need not literally say
            # "单体". Its audited-object sentence independently names the
            # company and complete primary statements. Table-title counts or
            # the absence of a consolidated table alone are not evidence.
            scopes = ["standalone"]
        else:
            scopes = []
        if scopes:
            evidence.append({"raw_text": audit_text, "normalized_text": "audit_prose"})
    scopes = sorted(set(scopes or []))
    if single_scope_mode(config):
        if selector_scopes - {'parent', 'standalone'} or set(declared_scopes or []) - {'parent', 'standalone'}:
            raise ValueError('母公司/单体模式只接受单套非合并报表，不能混入合并页码选择')
        resolved = resolve_single_scope(audit_text)
        scopes = [resolved]
        requested_keys = {resolved + '/' + key.split('/', 1)[1] for key in requested_keys}
        group_scopes = {resolved} if group_scopes else set()
        evidence.append({'raw_text': audit_text or '母公司/单体口径',
                         'normalized_text': 'single_nonconsolidated_scope'})
    keys = set(requested_keys)
    for scope in scopes:
        if use_audited_inventory and (scope in group_scopes or not explicit_main_scopes):
            keys.update(f"{scope}/{kind}" for kind in audited_kinds)
    ordered_keys = sorted(keys, key=lambda key: (key.split("/")[0], KINDS.index(key.split("/")[1])))
    return {"expected_scopes": scopes, "expected_statement_keys": ordered_keys,
            "expectation_evidence": evidence, "expectation_status": "confirmed" if scopes else "unresolved"}


def read_audit_text(content_path, manifest, page_map):
    if not content_path or not Path(content_path).is_file():
        return ""
    from .md_parser import _load_content_blocks
    try:
        blocks = _load_content_blocks(Path(content_path), page_map)
    except (OSError, ValueError, TypeError):
        return ""
    audit_pages = set(manifest.get("audit_pages", []))
    return "\n".join(block.text for block in blocks if not block.table_html
                     and (not audit_pages or block.source.original_pdf_page_no in audit_pages))
