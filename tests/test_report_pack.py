import hashlib
import json
from pathlib import Path

import pymupdf
import pytest
from typer.testing import CliRunner

from invoice_print_layout import report_print_preview
from invoice_print_layout.cli import app
from invoice_print_layout.report_excel import TEMPLATE_NAME
from invoice_print_layout.report_pack import create_pack
from invoice_print_layout.workbench import ExpenseStore
from tests.test_report_print_preview import _pdf, fake_excel


def test_pack_matches_workbench_preview_and_publishes_a_receipt(tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    store = ExpenseStore(tmp_path / 'workbench')
    item = store.create({'title': 'Fixture', 'category': '酒店', 'amount': '12.34', 'expense_date': '2026-11-11'})
    original = _pdf('SYNTHETIC HOTEL INVOICE')
    item = store.add_attachment(item['id'], 'hotel.pdf', original, 'invoice')
    (tmp_path / 'hotel.pdf').write_bytes(original)
    payment = _pdf('SYNTHETIC HOTEL PAYMENT')
    item = store.add_attachment(item['id'], 'paid.pdf', payment, 'payment')
    (tmp_path / 'paid.pdf').write_bytes(payment)
    template = store.root / TEMPLATE_NAME
    template.write_bytes(b'mock template')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({
        'version': 1, 'source': 'fixture', 'project': {'name': item['project'], 'id': 'fixture'},
        'expenses': [{**item, 'source_id': 'fixture:source', 'reimbursement_person_label': '群昵称',
                      'rule_category': '住宿', 'requires_payment': True,
                      'attachments': [{**attachment, 'path': attachment['name'],
                                       'sha256': hashlib.sha256((tmp_path / attachment['name']).read_bytes()).hexdigest()}
                                      for attachment in item['attachments']]}],
    }), encoding='utf-8')
    captured: list[dict[str, object]] = []
    monkeypatch.setattr(report_print_preview, 'create_excel', fake_excel(captured))
    web = report_print_preview.create_report_print_preview(store, [item['id']])
    out = tmp_path / 'pack'
    before = store.get(item['id'])
    args = ['pack', '--manifest', str(manifest), '--out', str(out), '--template', str(template)]
    command = CliRunner().invoke(app, args)
    assert command.exit_code == 0, command.output
    receipt = json.loads((out / 'receipt.json').read_text(encoding='utf-8'))
    assert json.loads(command.stdout) == receipt
    assert receipt['ordered_source_ids'] == ['fixture:source']
    assert (receipt['page_count'], receipt['total_cents']) == (3, 1234)
    assert captured[-1]['reimbursement_person_label'] == '群昵称'
    assert sorted(file.name for file in out.iterdir()) == ['receipt.json', 'report.pdf', 'report.xlsx']
    for name, digest in receipt['artifacts'].items():
        assert hashlib.sha256((out / name).read_bytes()).hexdigest() == digest
    with pymupdf.open(out / 'report.pdf') as packed, pymupdf.open(store.root / '导出' / web['pdf']) as preview:
        assert [page.get_pixmap().samples for page in packed] == [page.get_pixmap().samples for page in preview]
    assert not list(tmp_path.glob('.invoice-pack-*'))
    assert store.get(item['id']) == before
    assert CliRunner().invoke(app, args).exit_code != 0
    assert (out / 'receipt.json').is_file()
    (tmp_path / 'hotel.pdf').write_bytes(b'changed')
    with pytest.raises(ValueError, match='SHA-256'):
        create_pack(manifest, tmp_path / 'failed', template)
    assert not (tmp_path / 'failed').exists()
    assert not list(tmp_path.glob('.invoice-pack-*'))


@pytest.mark.parametrize(('changes', 'error'), [
    ({'rule_category': None}, '请用新版出包清单生成器重做清单'),
    ({'requires_payment': None}, '请用新版出包清单生成器重做清单'),
    ({'rule_category': ' '}, 'rule_category须为有效文本'),
    ({'requires_payment': 'false'}, 'requires_payment 须为布尔值'),
])
def test_pack_rejects_missing_or_invalid_rule_fields(tmp_path: Path, changes: dict[str, object], error: str) -> None:
    row = {'id': 'rail', 'rule_category': '高铁', 'requires_payment': False, **changes}
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({
        'version': 1, 'source': 'fixture', 'project': {'id': 'demo', 'name': 'Demo'},
        'expenses': [{key: value for key, value in row.items() if value is not None}],
    }), encoding='utf-8')
    output = tmp_path / 'pack'
    with pytest.raises(ValueError, match=error):
        create_pack(manifest, output, tmp_path / TEMPLATE_NAME)
    assert not output.exists()
    assert not list(tmp_path.glob('.invoice-pack-*'))
