from pathlib import Path
from typing import Any

import pymupdf
import pytest

from invoice_print_layout.workbench import ExpenseStore, evaluate
from invoice_print_layout.workbench_export import export_items
import invoice_print_layout.reimbursement as report
from invoice_print_layout.report_print_preview import create_report_print_preview
from tests.test_rail_report_integration import install_excel


def payment(store: ExpenseStore, i: int, pages: int = 1) -> dict[str, Any]:
    item = store.create({'title': f'Payment {i}', 'project': 'A', 'category': '餐饮',
                         'amount': '10', 'material_basis': 'payment_only'})
    with pymupdf.open() as pdf:
        for number in range(pages):
            page = pdf.new_page(width=300, height=700)
            label = f'{i}.{number}'
            page.insert_text((15, 25), f'TOP {label}')
            page.insert_text((15, 690), f'BOTTOM {label}')
        store.add_attachment(item['id'], f'{i}.pdf', pdf.tobytes(), 'payment')
    return store.transition(item['id'], 'verify')


def test_payment_approval_is_explicit_and_needs_existing_file(tmp_path: Path) -> None:
    assert not evaluate('餐饮', {'payment'})['complete']
    assert not evaluate('其他', {'payment'})['complete']
    assert not evaluate('餐饮', {'invoice'}, material_basis='payment_only')['complete']
    store = ExpenseStore(tmp_path)
    item = payment(store, 1)
    assert item['ready'] and item['stage'] == 'draft'
    values = {k: v for k, v in item.items() if k != 'material_basis'}
    values['note'] = 'Updated note'
    changed = store.update(item['id'], values)
    assert changed['material_basis'] == 'payment_only' and not changed['verified']
    store.transition(item['id'], 'verify')
    store.attachment_path(item['attachments'][0]['id'])[0].unlink()
    assert not store.get(item['id'])['ready']
    with pytest.raises(ValueError):
        store.transition(item['id'], 'verify')


@pytest.mark.parametrize('count', [6, 7])
def test_separate_expenses_share_six_slots_per_sheet(tmp_path: Path, count: int) -> None:
    store = ExpenseStore(tmp_path)
    items = [payment(store, i) for i in range(count)]
    originals = {p: p.read_bytes() for p in store.files.iterdir()}
    result = export_items(store, [x['id'] for x in items])
    with pymupdf.open(store.root / '导出' / result['pdf']) as pdf:
        assert len(pdf) == (count + 5) // 6
        for number, page in enumerate(pdf):
            labels = range(number * 6, min(number * 6 + 6, count))
            assert page.get_text().splitlines() == [f'{edge} {i}.0' for i in labels for edge in ('TOP', 'BOTTOM')]
            assert len(page.get_xobjects()) == 2 * len(labels)
            assert not page.get_images(), 'PDF originals must remain vector-based'
            tops = [page.search_for(f'TOP {i}.0')[0] for i in labels]
            assert [int(rect.x0 // 190) for rect in tops] == [slot % 3 for slot in range(len(tops))]
            assert [int(rect.y0 > 421) for rect in tops] == [int(slot >= 3) for slot in range(len(tops))]
    assert all(x['stage'] == 'draft' and x['ready'] for x in store.list_items())
    assert all(p.read_bytes() == content for p, content in originals.items())


def test_preview_and_formal_report_keep_payment_order_and_all_page_numbers(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ExpenseStore(tmp_path)
    items = [payment(store, i, pages=3 if i == 5 else 1) for i in range(7)]
    ids = [item['id'] for item in items]
    captured: list[dict[str, Any]] = []
    install_excel(store, monkeypatch, captured)
    preview = create_report_print_preview(store, ids)
    result = report.create_report(store, ids, include_table=True)
    expected_pages = ['2'] * 5 + ['2,3', '3']
    assert [item['pages'] for item in captured] == expected_pages * 2
    assert [item['id'] for item in captured] == ids * 2
    with pymupdf.open(store.root / '导出' / preview['pdf']) as draft, \
         pymupdf.open(store.root / '导出' / result['pdf']) as final:
        assert len(draft) == len(final) == 3
        assert [page.get_text() for page in draft] == [page.get_text() for page in final]
        assert draft[1].get_text().splitlines()[-2:] == ['TOP 5.0', 'BOTTOM 5.0']
        assert draft[2].get_text().splitlines()[::2] == ['TOP 5.1', 'TOP 5.2', 'TOP 6.0']
        assert [page.get_pixmap(dpi=36).samples for page in draft] == [
            page.get_pixmap(dpi=36).samples for page in final]
    assert all(x['stage'] == 'submitted' for x in store.list_items())
