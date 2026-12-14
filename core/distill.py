"""首次开通时建技能（core/onboard.py）用的 schema。
规则和新技能的沉淀在每夜整理（core/dream.py）；「10 次原样采纳就放权」改成草稿上的「以后这类直接办」按钮（docs/ALWAYS-ON.md 5.3）。"""

CARD_MIN_ITEMS = 3
CARD_WINDOW = 14 * 86400

CARD_SCHEMA = {"type": "object", "properties": {"cards": {"type": "array", "items": {
    "type": "object", "properties": {
        "name": {"type": "string"}, "title": {"type": "string"}, "when": {"type": "string"},
        "how": {"type": "string"}, "rules": {"type": "array", "items": {"type": "string"}},
        "item_ids": {"type": "array", "items": {"type": "string"}}},
    "required": ["name", "title", "when", "how", "rules", "item_ids"]}}}, "required": ["cards"]}
