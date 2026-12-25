"""设置页的规则列表、编辑和记录共用同一个入口。"""
import re
from pathlib import Path

PAGE = (Path(__file__).parents[1] / "core/webui/index.html").read_text(encoding="utf-8")
RULES = re.search(r'<section id="set-rules".*?</section>', PAGE, re.DOTALL)[0]


def test_rules_replace_global_reply_controls():
    assert "{id: 'rules', t: '规则'" in PAGE
    assert "{id: 'auto'," not in PAGE
    assert "data-automode" not in PAGE and "/api/settings/auto" not in PAGE
    assert 'id="rule-new"' in PAGE
    assert 'id="rules-list"' in RULES and "允许自动回复" in RULES
    assert 'id="auto-scope"' in RULES and 'id="rules-error"' in RULES
    assert "data-rule-toggle" in PAGE and "data-rule-edit" in PAGE


def test_rule_edit_and_restore_controls():
    for key in ("rule-form", "rules-text", "rule-allow", "rules-save", "rules-cancel",
                "rule-delete", "rules-version", "rules-restore"):
        assert RULES.count(f'id="{key}"') == 1
    switch = re.search(r'<input id="rule-allow"[^>]*>', RULES)[0]
    assert 'role="switch"' in switch and "checked" not in switch
    assert "'/api/rules/restore'" in PAGE and "base: P.rules.hash" in PAGE
    assert 'data-cap=' not in RULES


def test_rule_history_and_corrections():
    assert "data-rule-log" in PAGE and "执行记录" in RULES
    assert "'/api/auto'" in PAGE and 'data-act="wrong"' in PAGE
    assert "/api/humans/${enc(id)}/auto" in PAGE
