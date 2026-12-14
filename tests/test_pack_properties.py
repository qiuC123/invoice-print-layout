import hashlib
from itertools import permutations
import json
from pathlib import Path
from random import Random
import re
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pymupdf
import pytest

from invoice_print_layout import report_excel
from invoice_print_layout.reimbursement import selected_attachments
from invoice_print_layout.report_pack import create_pack


NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
SUMMARY = '活动运营费用统计表'
MISSING = '缺付款截图'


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


def fee(path, key, category, roles, *, requires_payment, rule_category=None, pages=1, **fields):
    attachments = []
    for number, role in enumerate(roles):
        name = f'{key}-{number}'
        original = path / f'{name}.pdf'
        marker = name if role == 'other' else key
        with pymupdf.open() as pdf:
            for index in range(pages):
                page = pdf.new_page(width=300, height=400)
                page.insert_text((20, 30), f'{role.upper()} {marker} P{index}')
            pdf.save(original)
        attachments.append({'id': name, 'role': role, 'path': original.name,
                            'sha256': hashlib.sha256(original.read_bytes()).hexdigest()})
    return {'id': key, 'category': category, 'title': key, 'amount_cents': 0,
            'rule_category': rule_category or category, 'requires_payment': requires_payment,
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


def check_summary_order(order, payload):
    rows = payload['snapshot']['rows']
    assert [row['row'] for row in rows] == sorted(row['row'] for row in rows)
    assert [entry['id'] for row in rows for entry in row['items']] == order
    assert [item['id'] for item in payload['items']] == order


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
    meal = fee(tmp_path, 'meal', '餐饮', ['invoice', 'order'], requires_payment=True)
    with pytest.raises(ValueError, match=MISSING):
        package([meal], source='expense-ledger')
    assert not (tmp_path / 'pack-0').exists()
    meal['acknowledged_missing'] = ['微信／支付宝扣费记录']
    output, receipt, payload = package([meal])
    assert payload['items'][0]['pack_missing_payment']
    assert payload['items'][0]['missing'] == ['付款截图']
    with pymupdf.open(output / 'report.pdf') as pdf:
        check_payment('\n'.join(page.get_text() for page in pdf), receipt['ordered_source_ids'], {'meal': False})


@pytest.mark.parametrize(('category', 'detail'), [('材料采购', 'purchase'), ('外卖', 'order')])
def test_shopping_prefers_invoices_and_groups_proofs_by_payment(tmp_path, package, category, detail):
    invoiced = fee(tmp_path, 'billed', category, ['invoice', 'invoice', detail, 'payment'],
                   requires_payment=True, material_basis='invoice_payment',
                   support_attachment_ids=['billed-2'])
    no_invoice = fee(tmp_path, 'no-bill', category, [detail, 'payment'], requires_payment=True)
    output, receipt, payload = package([invoiced, no_invoice])
    assert receipt['page_count'] == 4
    assert [item['proof_label'] for item in payload['items']] == ['发票＋付款截图', '购物明细＋付款截图']
    with pymupdf.open(output / 'report.pdf') as pdf:
        assert pdf[1].get_text().splitlines() == ['INVOICE billed P0', 'INVOICE billed P0']
        assert pdf[2].get_text().strip() == 'PAYMENT billed P0'
        assert set(pdf[3].get_text().splitlines()) == {f'{detail.upper()} no-bill P0', 'PAYMENT no-bill P0'}
    payment_only = fee(tmp_path, 'needs-detail', category, ['payment'], requires_payment=True)
    with pytest.raises(ValueError, match='订单记录|购买明细'):
        package([payment_only], case=1)


@pytest.mark.parametrize('reverse', [False, True])
def test_shopping_without_invoice_keeps_linked_originals_in_any_order(tmp_path, package, reverse):
    rows, expected_pages, expected_ids = [], [], {}
    for key, category, proofs, extras, linked in [
        ('minimal', '外卖', ['order', 'payment'], 1, [0]),
        ('multiple', '外卖', ['payment', 'order'], 4, [3, 1]),
        ('mixed', '材料采购', ['purchase', 'receipt', 'order', 'payment'], 2, [0]),
        ('optional', '材料采购', ['order', 'payment'], 1, []),
    ]:
        supports = [f'{key}-{len(proofs) + i}' for i in linked]
        row = fee(tmp_path, key, category, proofs + ['other'] * extras, requires_payment=True,
                  support_attachment_ids=supports)
        for attachment in row['attachments']:
            attachment['name'] = 'same.pdf'
        if reverse:
            row['attachments'].reverse()
        rows.append(row)
        expected_ids[key] = sorted([f'{key}-{i}' for i in range(len(proofs))] + supports)
        expected_pages.append(sorted(f'{role.upper()} {key} P0' for role in proofs))
        expected_pages.extend([f'OTHER {marker} P0'] for marker in supports)

    output, _, payload = package(rows)
    with pymupdf.open(output / 'report.pdf') as pdf:
        pages = [sorted(page.get_text().splitlines()) for page in list(pdf)[1:]]
        assert sorted(pages) == sorted(expected_pages)
    for item in payload['items']:
        for order in permutations(item['attachments']):
            selected = selected_attachments({**item, 'attachments': order})
            assert sorted(a['id'] for a in selected) == expected_ids[item['id']]


def test_material_rule_cannot_pull_proofs_out_of_summary_order(tmp_path, package):
    rows = [fee(tmp_path, f'F{i}', category, ['payment'], requires_payment=True,
                material_basis='payment_only', **fields)
            for i, (category, fields) in enumerate([
                ('其他', {'title': '合成甲', 'report_section': 'venue', 'rule_category': '办证费'}),
                ('餐饮', {'title': '咖啡'}),
                ('其他', {'title': '合成乙', 'report_section': 'other', 'rule_category': '办证费'}),
                ('餐饮', {'title': '咖啡', 'report_section': 'takeout'}),
                ('外卖', {'title': '外卖', 'merchant': '合成餐厅'}),
            ])]
    output, receipt, payload = package(rows)
    assert receipt['ordered_source_ids'] == ['F0', 'F3', 'F4', 'F1', 'F2']
    check_summary_order(receipt['ordered_source_ids'], payload)
    assert [item['pages'] for item in payload['items']] == ['2', '3', '3', '3', '4']
    assert next(item['category'] for item in payload['items'] if item['id'] == 'F4') == '外卖'
    with pymupdf.open(output / 'report.pdf') as pdf:
        for item in payload['items']:
            assert f"PAYMENT {item['id']} P0" in pdf[int(item['pages']) - 1].get_text()


def test_payment_labels_follow_summary_rows_share_only_their_subset_and_keep_invoice(tmp_path, package):
    def paid(key, **fields):
        return fee(tmp_path, key, '其他', ['payment'], material_basis='payment_only',
                   requires_payment=True, rule_category='合成规则', **fields)

    materials = [paid(f'm{i}', project_type='materials', project_name=f'辅材{i}',
                      title=f'工具{i}', amount_cents=i + 1) for i in range(7)]
    invoice = fee(tmp_path, 'rail', '高铁', ['invoice'], requires_payment=False)
    original = tmp_path / invoice['attachments'][0]['path']
    before = original.read_bytes()
    rows = [paid('last', title='杂项'), materials[0],
            paid('one', title='外请人员金额(附清单)', merchant='示例工人', amount_cents=123456,
                 project_type='personnel', project_name='外请人员金额(附清单)'),
            paid('food', report_section='dining', title='合成餐点'), invoice,
            paid('two', report_section='external_workers', title='外请人员金额(附清单)',
                 reimbursement_person_label='费用归属人', amount_cents=1),
            paid('bus', report_section='bus', title='地铁'), *materials[1:]]
    output, receipt, payload = package(rows)
    order = ['rail', 'bus', 'food', 'one', 'two', *[m['id'] for m in materials], 'last']
    assert receipt['ordered_source_ids'] == order
    check_summary_order(order, payload)
    assert [item['pages'] for item in payload['items']] == ['2', '3', '4', '5', '5', *['6'] * 6, '7', '8']
    with pymupdf.open(output / 'report.pdf') as pdf:
        assert len(pdf) == receipt['page_count'] == 8
        assert pdf[1].get_text().strip() == 'INVOICE rail P0' and not pdf[1].get_images()
        assert '车费 · 地铁 0.00' in pdf[2].get_text() and '生活费 · 合成餐点 0.00' in pdf[3].get_text()
        assert pdf[4].get_text().splitlines() == ['PAYMENT one P0', 'PAYMENT two P0',
                                                  '外请人员 · 示例工人 1,234.56', '外请人员 0.01']
        for i in range(7):
            page = pdf[5 + i // 6]
            assert f'PAYMENT m{i} P0' in page.get_text() and f'现场购材料 · 工具{i} 0.0{i + 1}' in page.get_text()
        assert '其他 · 杂项 0.00' in pdf[7].get_text()
        fonts = [{ref for ref, ext, _, name, *_ in pdf[i].get_fonts() if ext == 'ttf' and '+' in name}
                 for i in range(2, 8)]
        assert len(fonts[0]) == 1 and all(page_fonts == fonts[0] for page_fonts in fonts)
        embedded = pdf.extract_font(next(iter(fonts[0])))[3]
        assert 0 < len(embedded) < len(pymupdf.Font('china-s').buffer)
    assert original.read_bytes() == before


def test_standard_print_can_omit_payment_when_manifest_allows_it(tmp_path, package):
    printing = fee(tmp_path, 'printing', '打印', ['invoice'], requires_payment=False)
    output, _, payload = package([printing], source='expense-ledger')
    assert not payload['items'][0]['pack_missing_payment']
    with pymupdf.open(output / 'report.pdf') as pdf:
        assert 'INVOICE printing P0' in pdf[1].get_text()


def test_legacy_pack_keeps_required_payment(tmp_path, package):
    legacy = fee(tmp_path, 'legacy', '其他', ['package', 'payment'], requires_payment=True, legacy=True)
    output, receipt, _ = package([legacy])
    with pymupdf.open(output / 'report.pdf') as pdf:
        text = '\n'.join(page.get_text() for page in pdf)
        assert 'PACKAGE legacy P0' in text
        check_payment(text, receipt['ordered_source_ids'], {'legacy': True})


def test_front_has_no_unused_template_rows(tmp_path, package):
    rail = fee(tmp_path, 'rail', '高铁', ['invoice'], requires_payment=False)
    output, _, payload = package([rail])
    check_front(output, payload)


@pytest.mark.parametrize('seed', [112, 1701, 20261201])
def test_generated_packages_keep_proofs_groups_and_a_compact_front(seed, tmp_path, package):
    random = Random(seed)
    categories = ['高铁', '其他', '餐饮', '其他', '材料采购', '酒店', '打印', '外卖', '打车', '快递']
    payment_flags = [False, True, True, False, False, True, True, False, False, False]
    for case in range(100):
        required = {}
        rows = []
        count = (200 if seed == 112 else 26) if case == 99 else random.randint(1, 12)
        for index in range(count):
            sample = (case + index) % len(categories) if case < len(categories) else random.randrange(len(categories))
            category, needs_payment = categories[sample], payment_flags[sample]
            kind = f'合成规则类别{sample}'
            fields = {'amount_cents': random.choice([0, 1, 1250, 16356]), 'expense_date': ''}
            can_supply = random.choice([True, False])
            if category == '其他':
                if random.choice([True, False]):
                    fields['report_section'] = 'venue'
                else:
                    fields.update(project_type='other', project_name=random.choice(['样例甲', '样例乙']))
            if needs_payment:
                roles = random.sample(['invoice', 'receipt', 'order', 'purchase'], k=random.randrange(3))
                if can_supply:
                    roles.append('payment')
                    if not roles[:-1] or random.choice([True, False]):
                        fields['material_basis'] = 'payment_only'
                    else:
                        # Preserve complete standard meals, which previously hid a received payment.
                        if category == '餐饮' and index % 2 == 0:
                            roles = ['invoice', 'order', 'payment']
                        else:
                            roles = ['receipt', 'payment']
                            fields['material_basis'] = 'invoice_payment'
                else:
                    fields['acknowledged_missing'] = random.choice([['付款截图'], ['发票'], ['支付截图']])
            elif category == '高铁':
                roles = ['invoice']
            elif category == '材料采购':
                roles = ['purchase', 'invoice']
            else:
                # Missing companion originals exercise replay without making
                # a synthetic invoice masquerade as a valid ride or waybill.
                roles = random.choice([[], ['invoice'], ['other', 'invoice']])
                fields['acknowledged_missing'] = ['材料待补']
            key = f'C{case}F{index}X'
            rows.append(fee(tmp_path, key, category, roles, rule_category=kind, requires_payment=needs_payment,
                            pages=random.randint(1, 3), **fields))
            if needs_payment:
                required[key] = can_supply
        random.shuffle(rows)
        output, receipt, payload = package(rows, case=case)
        order = receipt['ordered_source_ids']
        assert set(order) == {row['id'] for row in rows} and len(order) == count, (seed, case)
        assert receipt['total_cents'] == sum(row['amount_cents'] for row in rows)
        check_summary_order(order, payload)
        assert {item['id'] for item in payload['items'] if item['pack_missing_payment']} == {
            key for key, present in required.items() if not present}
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
