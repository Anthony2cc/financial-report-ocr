"""Read the current calibrated revision. No source/rule/hash/repair replay."""
from dataclasses import dataclass, field
from pathlib import Path
from decimal import Decimal
import json
import hashlib

from .artifact_paths import resolve_artifact, path_payload
from .schema import FinancialReport


class AdapterError(ValueError):
    def __init__(self, code, message, diagnostics=None):
        self.code = code
        self.diagnostics = list(diagnostics or [])
        super().__init__(message)


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


@dataclass
class Phase2Bundle:
    directory: Path
    report: object
    registration: dict
    run: dict
    effective: dict
    fingerprints: dict = field(default_factory=dict)  # Historical constructor compatibility.


def load_phase2_bundle(directory, rules_dir='rules'):
    """Trust revision outputs; structural decoding and finite amounts still matter.

    Financial and mapping gates are applied independently for each scope by the
    exporter. It validates the resulting XLS rather than replaying calibration.
    """
    directory = Path(directory).resolve()
    try:
        run = path_payload(read_json(directory / 'run.json'), directory, relative=False)
        summary = run.get('summary')
        if not isinstance(summary, dict):
            raise ValueError('阶段二 run.json 的 summary 必须为对象')
        registration = run.get('input_registration') or path_payload(read_json(directory / 'input_registration.json'), directory, relative=False)
        report_path = resolve_artifact(registration['financial_report_path'], directory)
        expected_hash = registration.get('financial_report_sha256')
        if expected_hash:
            digest = hashlib.new('sha256', Path(report_path).read_bytes()).hexdigest()
            if digest != expected_hash:
                raise AdapterError('INPUT_REJECTED', '阶段二 financial_report.json SHA256 校验失败')
        report = FinancialReport.model_validate(path_payload(read_json(report_path), report_path.parent, relative=False))
        entries = read_json(directory / 'effective_values.json')
        effective = {entry['cell_id']: entry for entry in entries}
        if len(effective) != len(entries):
            raise ValueError('修订版含重复单元格')
        for entry in entries:
            value = entry.get('effective_value_yuan')
            if value is not None and not Decimal(str(value)).is_finite():
                raise ValueError('修订金额必须为有限十进制数')
        return Phase2Bundle(directory, report, registration, run, effective)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise AdapterError('INPUT_REJECTED', str(exc)) from exc
