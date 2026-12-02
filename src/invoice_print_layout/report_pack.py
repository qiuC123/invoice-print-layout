"""Build a reimbursement package from a local manifest and immutable source copies."""
from __future__ import annotations

from datetime import date
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import shutil
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any
from unicodedata import normalize

import pymupdf

from invoice_print_layout.courier_proofs import invoice_waybill_required
from invoice_print_layout.documents import sha256_file
from invoice_print_layout.layout import A4_HEIGHT, A4_WIDTH
from invoice_print_layout.reimbursement import selected_attachments
from invoice_print_layout.report_excel import TEMPLATE_NAME
from invoice_print_layout.report_print_preview import create_report_print_preview
from invoice_print_layout.report_types import infer_report_choice
from invoice_print_layout.workbench import CATEGORIES, ROLES, evaluate

_RULES = json.loads(Path(__file__).with_name('pack_material_rules.json').read_bytes())
_CATEGORIES: dict[str, dict[str, Any]] = {
    name: rule for rule in _RULES['categories'] for name in [rule['name'], *rule.get('aliases', [])]
}
_PATTERNS: list[tuple[re.Pattern[str], dict[str, Any]]] = [
    (re.compile(rule['match'], re.IGNORECASE), rule) for rule in _RULES['categories'] if rule.get('match')
]
_PAYMENT_GAPS = {'付款截图', '支付截图', '微信／支付宝扣费记录', '支付凭证'}


def _expense_rule(category: str, item: dict[str, Any]) -> dict[str, Any]:
    if category == '其他':
        texts = [normalize('NFKC', item[field].strip()) for field in ('title', 'merchant', 'project_name', 'display_name')]
        for pattern, rule in _PATTERNS:
            if any(pattern.search(text) for text in texts):
                return rule
    if category == '外卖' and infer_report_choice({**item, 'category': category})['report_section'] == 'dining':
        return _CATEGORIES['餐饮']
    return _CATEGORIES[category]


def _record(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f'{label}必须为对象')
    return value


def _text(row: dict[str, Any], field: str, *, required: bool = False) -> str:
    value = row.get(field, '')
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError(f'{field}须为有效文本')
    return value


def _id(row: dict[str, Any]) -> str:
    value = _text(row, 'id', required=True)
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value) or PureWindowsPath(value).is_reserved():
        raise ValueError('费用或材料编号不能用作文件名')
    return value


class ManifestSource:
    def __init__(self, root: Path, base: Path, manifest: dict[str, Any]):
        self.root = root
        self.items: dict[str, dict[str, Any]] = {}
        self.files: dict[str, dict[str, str]] = {}
        self.records: dict[str, dict[str, dict[str, str]]] = {}
        self.references: dict[str, str] = {}
        project = _record(manifest.get('project'), 'project')
        project_id = _text(project, 'id', required=True)
        project_name = _text(project, 'name', required=True)
        source = _text(manifest, 'source', required=True)
        rows = manifest.get('expenses')
        if type(manifest.get('version')) is not int or manifest['version'] != 1:
            raise ValueError('仅支持第 1 版出包清单')
        if not isinstance(rows, list) or not 1 <= len(rows) <= 200:
            raise ValueError('清单须包含 1 至 200 笔费用')
        originals = root / 'originals'
        originals.mkdir()
        file_keys: set[str] = set()
        for position, raw in enumerate(rows):
            row = _record(raw, '费用')
            key = _id(row)
            reference = _text(row, 'source_id') or key
            if key.casefold() in file_keys or reference in self.references.values():
                raise ValueError(f'清单中的费用编号重复：{key}')
            file_keys.add(key.casefold())
            cents = row.get('amount_cents')
            category = _text(row, 'category')
            basis = _text(row, 'material_basis') or 'standard'
            if (type(cents) is not int or not 0 <= cents <= 99_999_999_900 or category not in _CATEGORIES or
                    basis not in {'standard', 'invoice_payment', 'payment_only'}):
                raise ValueError(f'费用 {key} 的金额、类别或凭证方式无效')
            fields = ('expense_date', 'merchant', 'display_name', 'report_section', 'report_group',
                      'project_type', 'project_name', 'order_number', 'reimbursement_person_label')
            item: dict[str, Any] = {field: _text(row, field) for field in fields}
            if item['expense_date'] and date.fromisoformat(item['expense_date']).isoformat() != item['expense_date']:
                raise ValueError(f'费用 {key} 的日期须为 YYYY-MM-DD')
            attachments = row.get('attachments')
            if not isinstance(attachments, list):
                raise ValueError(f'费用 {key} 须提供材料列表')
            records = self.records[key] = {}
            views = []
            for entry in attachments:
                material = _record(entry, '材料')
                record = self._material(originals, base, material)
                attachment_id = record['id']
                records[attachment_id] = self.files[attachment_id] = record
                views.append({'id': attachment_id, 'role': record['role'], 'name': record['name'], 'available': True})
            supports = row.get('support_attachment_ids', [])
            if not isinstance(supports, list) or any(not isinstance(a, str) or a not in records for a in supports):
                raise ValueError(f'费用 {key} 的补充材料关联无效')
            legacy = row.get('legacy', False)
            acknowledged = row.get('acknowledged_missing', [])
            if type(legacy) is not bool or not isinstance(acknowledged, list) or not all(
                isinstance(part, str) and part.strip() for part in acknowledged
            ) or (acknowledged and source != 'workbench'):
                raise ValueError(f'费用 {key} 的历史或缺件记录无效')
            identifiers = row.get('transaction_identifiers', [])
            if not isinstance(identifiers, list) or any(not isinstance(value, dict) for value in identifiers):
                raise ValueError(f'费用 {key} 的交易编号列表无效')
            item['title'] = _text(row, 'title', required=True)
            rule = _expense_rule(category, item)
            kind = rule['name']
            category = '酒店' if kind == '住宿' else kind if kind in CATEGORIES else '其他'
            if basis == 'standard' and not legacy:
                basis = {'通行费': 'payment_only', '办证费': 'invoice_payment', '一般': 'invoice_payment'}.get(kind, basis)
            required_payment = ['支付截图'] in (rule['requires'] or []) or basis in {'invoice_payment', 'payment_only'}
            item.update(id=key, version=hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest(),
                        category=category, project_id=project_id,
                        project=_text(row, 'project') or project_name, amount_cents=cents,
                        amount=f'{cents / 100:.2f}', material_basis=basis, legacy=legacy, stage='draft',
                        reimbursement_person_id=item['reimbursement_person_label'],
                        attachments=views, material_match={'support_attachment_ids': supports},
                        transaction_identifiers=identifiers, pack_position=position, pack_payment=required_payment,
                        pack_group=(kind, item['project_name'] or item['report_group'] if kind == '其他' else ''))
            roles = {record['role'] for record in records.values()}
            result = evaluate('快递' if invoice_waybill_required(item) else category, roles,
                              legacy=legacy, material_basis=basis)
            item.update(result, missing_acknowledged=bool(acknowledged), layout='')
            payment_missing = required_payment and (
                'payment' not in roles or item['complete'] and not acknowledged and
                not any(material['role'] == 'payment' for material in selected_attachments(item)))
            if payment_missing:
                if not acknowledged:
                    raise ValueError(f'费用 {key} 缺付款截图')
                acknowledged = ['付款截图', *(part for part in acknowledged if part not in _PAYMENT_GAPS)]
            if not result['complete'] and not acknowledged:
                raise ValueError(f'费用 {key} 缺少：' + '、'.join(result['missing']))
            if acknowledged:
                item.update(complete=False, missing=acknowledged)
            item['pack_missing_payment'] = payment_missing
            self.items[key] = item
            self.references[key] = reference

    def _material(self, originals: Path, base: Path, row: dict[str, Any]) -> dict[str, str]:
        key = _id(row)
        role = _text(row, 'role')
        digest = _text(row, 'sha256')
        source = base / _text(row, 'path', required=True)
        name = _text(row, 'name') or source.name
        if (key in self.files or role not in ROLES or not re.fullmatch('[a-f0-9]{64}', digest) or
                PureWindowsPath(name).name != name or ':' in name or
                source.suffix.lower() not in {'.pdf', '.jpg', '.jpeg', '.png', '.webp'}):
            raise ValueError(f'材料 {key} 的编号、角色、名称、格式或哈希无效')
        destination = originals / (key + source.suffix.lower())
        with source.open('rb') as content, destination.open('xb') as staged:
            shutil.copyfileobj(content, staged)
        if sha256_file(destination) != digest:
            raise ValueError(f'材料 {key} 的 SHA-256 与清单不一致')
        return {'id': key, 'role': role, 'digest': digest, 'path': str(destination), 'name': name}

    def get(self, item_id: str) -> dict[str, Any]:
        return self.items[item_id].copy()

    def get_many(self, item_ids: list[str]) -> list[dict[str, Any]]:
        return [self.get(item_id) for item_id in item_ids]

    def attachment_path(self, key: str) -> tuple[Path, str]:
        record = self.files[key]
        return Path(record['path']), record['name']

    def attachment_records(self, item_id: str) -> dict[str, dict[str, str]]:
        return self.records[item_id]


def _append_missing_payment(pdf: Path, source: ManifestSource, ordered: list[str]) -> int:
    missing = [number for number, key in enumerate(ordered, 1) if source.items[key]['pack_missing_payment']]
    if not missing:
        return 0
    with pymupdf.open(pdf) as document:  # type: ignore[no-untyped-call]
        for start in range(0, len(missing), 40):
            page = document.new_page(width=A4_WIDTH, height=A4_HEIGHT)
            page.insert_text((36, 40), '报销包缺件记录（序号对应报销明细）', fontname='china-s', fontsize=14)
            for line, number in enumerate(missing[start:start + 40]):
                page.insert_text((36, 68 + 18 * line), f'第{number}笔：缺付款截图', fontname='china-s')
        document.saveIncr()
    return (len(missing) + 39) // 40


def create_pack(manifest_path: Path, output: Path, template: Path) -> dict[str, Any]:
    started = perf_counter()
    if output.exists() or output.is_symlink():
        raise ValueError('请选择尚不存在的包目录')
    payload = manifest_path.read_bytes()
    manifest = _record(json.loads(payload), '清单')
    options = {field: _text(manifest, field) for field in ('person', 'period')}
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='.invoice-pack-', dir=output.parent) as temporary:
        root = Path(temporary)
        source = ManifestSource(root, manifest_path.parent, manifest)
        staged_template = root / TEMPLATE_NAME
        shutil.copyfile(template, staged_template)
        result = create_report_print_preview(source, list(source.items), options)
        exports = root / '导出'
        staged = root / 'package'
        staged.mkdir()
        ordered = result['ordered_item_ids']
        extra_pages = _append_missing_payment(exports / result['pdf'], source, ordered)
        artifacts = {}
        for kind in ('pdf', 'xlsx'):
            original = exports / result[kind]
            target = staged / f'report.{kind}'
            original.rename(target)
            artifacts[target.name] = sha256_file(target)
        receipt = {'version': 1, 'source': manifest['source'], 'project': manifest['project'],
                   'manifest_sha256': hashlib.sha256(payload).hexdigest(),
                   'template_sha256': sha256_file(staged_template), 'artifacts': artifacts,
                   'page_count': result['page_count'] + extra_pages, 'total_cents': result['total_cents'],
                   'ordered_source_ids': [source.references[key] for key in ordered],
                   'elapsed_seconds': round(perf_counter() - started, 3)}
        (staged / 'receipt.json').write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        if output.exists() or output.is_symlink():
            raise ValueError('输出目录已存在')
        staged.rename(output)
    return receipt
