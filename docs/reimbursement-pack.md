# 从出包清单生成报销包

在有本地公司报销模板、Excel 和工作台 Python 依赖的 Windows 主机运行。调用工作台源码时，将 `PYTHONPATH` 指向该版本的 `src`。

```powershell
python -m invoice_print_layout pack --manifest <manifest.json> --template <报销模板.xlsx> --out <新目录>
```

成功后，新目录包含 `report.pdf`、`report.xlsx` 和 `receipt.json`。回执记录输入清单、模板和产物的 SHA-256，以及合计（分）、PDF 页数、排序后的费用来源编号和耗时。PDF 第一页为 Excel 导出的公司报销主表。主表隐藏未使用的费用行，保留表头、合计和签字栏。后续页按报销明细的顺序排印原件。命令使用临时原件副本和预览缓存，结束时清理。账本和原件只读。输出目录须不存在。

## 清单第 1 版

UTF-8 JSON。每次出一个项目。同类费用的明细和附件连续排列，组内保留同一报表项目的输入顺序。公司主表公式引用排序后的明细行。

```json
{
  "version": 1,
  "source": "expense-ledger",
  "project": {"id": "demo", "name": "示例项目"},
  "person": "示例报销人",
  "period": "2026-11-01至2026-11-30",
  "expenses": [{
    "id": "fee-1",
    "source_id": "ledger:fee-1",
    "expense_date": "2026-11-18",
    "category": "高铁",
    "title": "铁路电子客票",
    "merchant": "示例商户",
    "amount_cents": 12000,
    "reimbursement_person_label": "费用归属人",
    "attachments": [{
      "id": "proof-1",
      "name": "车票.pdf",
      "path": "originals/车票.pdf",
      "role": "invoice",
      "sha256": "<原件的 64 位小写十六进制 SHA-256>"
    }]
  }]
}
```

- 包头需提供来源和项目编号、名称。省略 `period` 或传空字符串时，从消费日期生成期间。`person` 是公司表抬头的报销人，逐笔费用归属人填 `reimbursement_person_label`。二者都可留空。
- 每包 1 至 200 笔。费用和材料的 `id` 分别唯一，使用 ASCII 字母、数字、下划线或连字符，最多 128 个字符，并避开 Windows 保留文件名。来源编号含其他字符时写入 `source_id`，未填时沿用 `id`。金额用整数分，日期用 `YYYY-MM-DD` 或空字符串。
- `category` 可用工作台类别或材料规则的类别和别名。出包识别「其他」里的已知类别，并将标为外卖的咖啡等餐饮费用归入餐饮。可提供 `display_name`、`report_section`、`report_group`、`project_type`、`project_name`、`order_number`，沿用主表项目和名称。原账显示的项目名可用逐笔 `project` 保留。
- 材料 `path` 可用绝对路径，或相对清单所在目录。支持 PDF、PNG、JPEG 和 WebP，`name` 默认用文件名。角色使用 `invoice`、`receipt`、`payment`、`order`、`trip`、`detail`、`purchase`、`other`。历史打印件可用 `package`。程序逐份校验 SHA-256。材料也可带 `source_id` 供回查。
- `material_basis` 默认 `standard`，另有 `invoice_payment` 和 `payment_only`。仅支付凭证的方式应来自现有材料规则或已保存的人工决定。可用 `support_attachment_ids` 关联已匹配的补充材料，用与工作台一致的 `transaction_identifiers` 对象数组保留已知订单身份。
- 工作台只读导出可保留 `legacy: true` 的历史打印件和 `acknowledged_missing` 缺件项数组。后者用于回放工作台已有的人工缺件确认，明细会继续标注缺件并排印仍在的原件。如果该笔缺少必需的付款截图，Excel 明细和 PDF 末尾的缺件记录都标出「缺付款截图」，PDF 按明细序号定位。没有人工确认的缺件会报错并清理临时文件。

## 付款截图规则

出包离线读取 [材料规则](../src/invoice_print_layout/pack_material_rules.json)，该文件逐份同步自 `personal-agent/config/reimburse-materials.json`。每项 `requires` 内部表示任选其一。只有单独一组 `["支付截图"]` 才表示该类别必须附付款截图。显式的发票加付款截图、仅付款凭证方式也要求对应的 `payment` 原件。

上游变更时，复制整个规则文件并运行 `python -m pytest tests/test_pack_properties.py`。测试会比对同级的 `personal-agent` 和 `personal-agent-autoloop` 检出，也可通过 `REIMBURSE_RULES_ROOT` 指定实际使用的上游检出。单仓库 CI 使用随包规则和合成清单执行属性测试。
