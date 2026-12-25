from core.mask import mask


def test_secret():
    assert mask("key was_ak_abcdefgh1234 ok") == "key was_ak_•••••• ok"


def test_phone():
    assert mask("电话13812345678，座机") == "电话138****5678，座机"


def test_long_number_not_phone():
    assert mask("单号 2138123456789") == "单号 2138123456789"


def test_extra_rule():
    assert mask("单价 ¥12.5 元", extra=[r"¥\s*[\d.]+"]) == "单价 •••• 元"


def test_none():
    assert mask(None) == ""


def test_secret_prefix_needs_boundary():
    assert mask("task-12345678 risk-assessment") == "task-12345678 risk-assessment"
    assert mask("sk-abcdefgh1234") == "sk-••••••"


def test_phone_separators_and_prefix():
    # 带 +86/86 前缀时前缀一起被替换
    assert mask("138-1234-5678") == "138****5678"
    assert mask("138 1234 5678") == "138****5678"
    assert mask("+8613812345678") == "138****5678"
    assert mask("86 13812345678") == "138****5678"


def test_password_with_separator():
    assert mask("密码是 Ab1!xyz") == "密码是 ••••••"
    assert mask("pwd: abc123") == "pwd: ••••••"
    assert mask("口令：Hello") == "口令：••••••"
    assert mask("账号 a 密码=xyz1 谢谢") == "账号 a 密码=•••••• 谢谢"


def test_password_case_insensitive_keywords():
    assert mask("PASSWD=abcd") == "PASSWD=••••••"
    assert mask("Password：x9y8z7") == "Password：••••••"


def test_password_adjacent_needs_letters_and_digits():
    assert mask("密码Ab1xyz") == "密码••••••"
    assert mask("pwd abc123") == "pwd ••••••"


def test_password_ordinary_sentences_untouched():
    assert mask("忘记密码了怎么办") == "忘记密码了怎么办"
    assert mask("请重置密码后再登录") == "请重置密码后再登录"
    assert mask("password reset link") == "password reset link"
    assert mask("passwords are hard") == "passwords are hard"
    assert mask("密码") == "密码"


def test_password_line_boundary():
    assert mask("密码：\n下一行 abc123") == "密码：\n下一行 abc123"


def test_email_followed_by_password_like_token():
    assert mask("a@b.com Abcd1234x") == "a@b.com ••••••"
    assert mask("账号 foo.bar@example.com   Xy12345678!") == "账号 foo.bar@example.com   ••••••"


def test_email_followed_by_token_boundaries():
    assert mask("a@b.com Abcd123") == "a@b.com Abcd123"          # 不足 8 位
    assert mask("a@b.com abcdefgh") == "a@b.com abcdefgh"        # 没有数字
    assert mask("a@b.com 12345678") == "a@b.com 12345678"        # 没有字母
    assert mask("a@b.com\nAbcd1234x") == "a@b.com\nAbcd1234x"    # 不在同一行
    assert mask("a@b.com 请查收 Abcd1234x") == "a@b.com 请查收 Abcd1234x"  # 中间隔了别的话


def test_password_separator_needs_ascii_4plus():
    assert mask("密码是什么") == "密码是什么"
    assert mask("密码为空") == "密码为空"
    assert mask("密码是 Ab1!xyz") == "密码是 ••••••"
    assert mask("pwd: abc123") == "pwd: ••••••"
    assert mask("密码：abc") == "密码：abc"                       # 不足 4 位
    assert mask("密码：abc123，谢谢") == "密码：••••••，谢谢"        # 只打 ASCII 那一段
    assert mask("口令是 请稍等") == "口令是 请稍等"


def test_no_separator_masks_only_adjacent_ascii_run():
    assert mask("密码123456") == "密码••••••"                 # 6 位以上纯数字
    assert mask("密码 123456") == "密码 ••••••"
    assert mask("密码Ab1xyz") == "密码••••••"                 # 字母加数字
    assert mask("密码P@ssw") == "密码••••••"                  # 含特殊字符
    assert mask("密码Ab1xyz，谢谢") == "密码••••••，谢谢"       # 只吃 ASCII 那一段
    assert mask("开机密码1234") == "开机密码1234"              # 4 位纯数字不打（边界）
    assert mask("开机密码12345") == "开机密码12345"            # 5 位也不打
    assert mask("密码学课程") == "密码学课程"
    assert mask("忘记密码了") == "忘记密码了"
    assert mask("password reset") == "password reset"


def test_chinese_sentences_with_ascii_later_not_masked():
    for t in ["密码过期了，请在OA2系统里改一下", "密码错了，ERP3登不上去，帮忙看下", "密码重置后ERP2还是登不进去",
              "pwd命令在Linux2里能用吗", "邮箱 alice@example.com 明天下午3点开会讨论V2方案",
              "发到 a@b.com ERP2024年度报表"]:
        assert mask(t) == t, t


def test_email_token_is_ascii_only_and_8plus():
    assert mask("a@b.com Abcd1234x") == "a@b.com ••••••"
    assert mask("a@b.com Abcd1234年度") == "a@b.com ••••••年度"      # 只吃紧跟的 ASCII 段
    assert mask("a@b.com Abcd123年度") == "a@b.com Abcd123年度"      # ASCII 段不足 8 位


def test_long_unbroken_attachment_text():
    text = "A" * 600000 + " a+b@corp.test Abcd1234"
    assert mask(text) == "A" * 600000 + " a+b@corp.test ••••••"
