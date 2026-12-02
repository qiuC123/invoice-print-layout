from itertools import groupby
import hashlib
import json
import os
from pathlib import Path
from random import Random
import re
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pymupdf
import pytest

from invoice_print_layout import report_excel
from invoice_print_layout.report_pack import create_pack


RULES = Path(__file__).parents[1] / 'src/invoice_print_layout/pack_material_rules.json'
NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
SUMMARY = '活动运营费用统计表'
MISSING = '缺付款截图'


def payment_rule(rule):
    return ['支付截图'] in (rule['requires'] or [])


def test_pack_rules_match_available_upstream():
    upstream = os.environ.get('REIMBURSE_RULES_ROOT')
    roots = [Path(upstream)] if upstream else [
        RULES.parents[3] / repo for repo in ('personal-agent', 'personal-agent-autoloop')]
    for root in roots:
        source = root / 'config/reimburse-materials.json'
        if upstream or source.is_file():
            assert json.loads(RULES.read_bytes()) == json.loads(source.read_bytes()), source


@pytest.fixture
def package(tmp_path, monkeypatch):
    # Fake Node's workbook and Excel's PDF renderer. Keep the real snapshot,
    # workbook print settings, PDF assembly, source hashes and publish path.
    payload = {}

    def write_xlsx(args, **kwargs):
        payload.update(json.loads(Path(args[2]).read_bytes()))
        with ZipFile(payload['output'], 'w') as workbook:
            workbook.writestr('xl/workbook.xml', f'<workbook xmlns="{NS}"><sheets><sheet name="Main"/></sheets></workbook>')
            main = ET.Element(f'{{{NS}}}worksheet')
            rows = ET.SubElement(main, f'{{{NS}}}sheetData')
            for number in range(1, 37):
                attr = {'r': str(number)}
                if number == 12:  # Simulate a template that even hides a populated row.
                    attr['hidden'] = '1'
                ET.SubElement(rows, f'{{{NS}}}row', attr)
            workbook.writestr('xl/worksheets/sheet1.xml', ET.tostring(main))
        return SimpleNamespace(returncode=0)

    def write_summary(input_path):
        with pymupdf.open() as document:
            page = document.new_page(width=595.28, height=841.89)
            page.insert_text((30, 40), SUMMARY + ' 费用合计 ' + f"{payload['total_cents']/100:.2f}",
                             fontname='china-s')
            document.save(payload['summary_pdf'])

    monkeypatch.setattr(report_excel, 'validate_template', lambda path: None)
    monkeypatch.setattr(report_excel, 'spreadsheet_runtime', lambda: (Path('node'), Path('modules')))
    monkeypatch.setattr(report_excel, 'subprocess', SimpleNamespace(run=write_xlsx))
    monkeypatch.setattr(report_excel, '_export_summary_pdf', write_summary)
    # Preview PNGs are disposable in the CLI. The generated vector PDFs are still read.
    def save_preview(path):
        Path(path).write_bytes(b'preview')
    monkeypatch.setattr(pymupdf.Page, 'get_pixmap', lambda *args, **kw: SimpleNamespace(save=save_preview))
    template = tmp_path / 'template.xlsx'
    template.write_bytes(b'fixture')
    manifest = tmp_path / 'manifest.json'

    def run(rows, *, source='workbench', case=0):
        manifest.write_text(json.dumps({'version': 1, 'source': source,
                                        'project': {'id': 'demo', 'name': 'Demo'}, 'expenses': rows}),
                            encoding='utf-8')
        output = tmp_path / f'pack-{case}'
        receipt = create_pack(manifest, output, template)
        return output, receipt, payload

    return run


def fee(path, key, category, roles, *, pages=1, **fields):
    attachments = []
    for number, role in enumerate(roles):
        name = f'{key}-{number}'
        original = path / f'{name}.pdf'
        with pymupdf.open() as pdf:
            for index in range(pages):
                page = pdf.new_page(width=300, height=400)
                page.insert_text((20, 30), f'{role.upper()} {key} P{index}')
            pdf.save(original)
        attachments.append({'id': name, 'role': role, 'path': original.name,
                            'sha256': hashlib.sha256(original.read_bytes()).hexdigest()})
    return {'id': key, 'category': category, 'title': key, 'amount_cents': 0,
            'attachments': attachments, **fields}


def check_payment(text, ordered, expected):
    compact = ''.join(text.split())
    for number, key in enumerate(ordered, 1):
        if key in expected:
            marker = f'第{number}笔：{MISSING}'
            if expected[key]:
                assert f'PAYMENT {key} P0' in text, key
                assert marker not in compact, key
            else:
                assert marker in compact, key


def check_grouping(order, groups):
    runs = [group for group, _ in groupby(groups[key] for key in order)]
    assert len(runs) == len(set(runs)), runs


def check_front(output, payload):
    with pymupdf.open(output / 'report.pdf') as pdf:
        assert SUMMARY in ''.join(pdf[0].get_text().split())
    with ZipFile(output / 'report.xlsx') as workbook:
        main = ET.fromstring(workbook.read('xl/worksheets/sheet1.xml'))
    visible = {int(row.attrib['r']) for row in main.iter(f'{{{NS}}}row')
               if 8 <= int(row.attrib['r']) <= 34 and row.get('hidden') != '1'}
    occupied = {row['row'] for row in payload['snapshot']['rows']}
    assert visible == occupied, (visible - occupied, occupied - visible)


def test_missing_payment_cannot_publish_silently(tmp_path, package):
    meal = fee(tmp_path, 'meal', '餐饮', ['invoice', 'order'])
    with pytest.raises(ValueError, match=MISSING):
        package([meal], source='expense-ledger')
    assert not (tmp_path / 'pack-0').exists()
    meal['acknowledged_missing'] = ['微信／支付宝扣费记录']
    output, receipt, _ = package([meal])
    with pymupdf.open(output / 'report.pdf') as pdf:
        check_payment('\n'.join(page.get_text() for page in pdf), receipt['ordered_source_ids'], {'meal': False})


def test_same_kind_across_template_rows_is_contiguous(tmp_path, package):
    rows = [fee(tmp_path, f'F{i}', category, ['payment'], material_basis='payment_only', **fields)
            for i, (category, fields) in enumerate([
                ('其他', {'title': '办证费', 'report_section': 'venue'}),
                ('餐饮', {'title': '咖啡'}),
                ('其他', {'title': '办证单号', 'report_section': 'other'}),
                ('外卖', {'title': '咖啡'}),
                ('外卖', {'title': '外卖', 'merchant': '合成餐厅'}),
            ])]
    output, receipt, payload = package(rows)
    groups = {f'F{i}': kind for i, kind in enumerate(('badge', 'dining', 'badge', 'dining', 'takeout'))}
    check_grouping(receipt['ordered_source_ids'], groups)
    check_grouping([item['id'] for item in payload['items']], groups)
    assert next(item['category'] for item in payload['items'] if item['id'] == 'F4') == '外卖'
    with pymupdf.open(output / 'report.pdf') as pdf:
        for item in payload['items']:
            assert f"PAYMENT {item['id']} P0" in pdf[int(item['pages']) - 1].get_text()


def test_front_has_no_unused_template_rows(tmp_path, package):
    rail = fee(tmp_path, 'rail', '高铁', ['invoice'])
    output, _, payload = package([rail])
    check_front(output, payload)


@pytest.mark.parametrize('seed', [112, 1701, 20261201])
def test_generated_packages_keep_proofs_groups_and_a_compact_front(seed, tmp_path, package):
    random = Random(seed)
    rules = json.loads(RULES.read_bytes())['categories']
    for case in range(100):
        groups, required = {}, {}
        rows = []
        count = (200 if seed == 112 else 26) if case == 99 else random.randint(1, 12)
        for index in range(count):
            rule = rules[(case + index) % len(rules)] if case < len(rules) else random.choice(rules)
            kind = rule['name']
            category = random.choice([kind, *rule.get('aliases', [])])
            fields = {'amount_cents': random.choice([0, 1, 1250, 16356]), 'expense_date': ''}
            needs_payment = payment_rule(rule)
            can_supply = random.choice([True, False])
            if kind == '其他':
                fields.update(project_type='other', project_name=random.choice(['样例甲', '样例乙']))
            if kind == '办证费' and random.choice([True, False]):
                category = '其他'
                fields.update(title='办证单号', report_section=random.choice(['venue', 'other']))
            if kind == '餐饮' and random.choice([True, False]):
                category = '外卖'
                fields.update(title='咖啡')
            if needs_payment:
                roles = random.sample(['invoice', 'receipt', 'order', 'purchase'], k=random.randrange(3))
                if can_supply:
                    roles.append('payment')
                    if not roles[:-1] or random.choice([True, False]):
                        fields['material_basis'] = 'payment_only'
                    else:
                        # Preserve complete standard meals, which previously hid a received payment.
                        if kind == '餐饮' and index % 2 == 0:
                            roles = ['invoice', 'order', 'payment']
                        else:
                            roles = ['receipt', 'payment']
                            fields['material_basis'] = 'invoice_payment'
                else:
                    fields['acknowledged_missing'] = random.choice([['付款截图'], ['发票'], ['支付截图']])
            elif kind == '高铁':
                roles = ['invoice']
            elif kind == '材料采购':
                roles = ['purchase', 'invoice']
            else:
                # Missing companion originals exercise replay without making
                # a synthetic invoice masquerade as a valid ride or waybill.
                roles = random.choice([[], ['invoice'], ['other', 'invoice']])
                fields['acknowledged_missing'] = ['材料待补']
            key = f'C{case}F{index}X'
            rows.append(fee(tmp_path, key, category, roles, pages=random.randint(1, 3), **fields))
            groups[key] = (kind, fields.get('project_name', ''))
            if needs_payment:
                required[key] = can_supply
        random.shuffle(rows)
        output, receipt, payload = package(rows, case=case)
        order = receipt['ordered_source_ids']
        assert set(order) == set(groups) and len(order) == count, (seed, case)
        assert receipt['total_cents'] == sum(row['amount_cents'] for row in rows)
        check_grouping(order, groups)
        assert [item['id'] for item in payload['items']] == order
        for row in payload['snapshot']['rows']:
            for entry in row['items']:
                assert order[entry['detail_row'] - 2] == entry['id']
        check_front(output, payload)
        with pymupdf.open(output / 'report.pdf') as pdf:
            texts = [page.get_text() for page in pdf]
            assert len(texts) == receipt['page_count']
            check_payment('\n'.join(texts), order, required)
            previous_end = 2
            for item in payload['items']:
                if item['pages'] != '无材料':
                    references = [int(page) for page in re.findall(r'\d+', item['pages'])]
                    assert previous_end <= references[0] <= references[-1] <= len(texts)
                    assert item['id'] in texts[references[0] - 1], item['id']
                    previous_end = references[-1]
