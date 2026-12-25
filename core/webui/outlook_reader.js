// 只读 Outlook 邮件列表。inbox 在用户标签中运行，extra 和 download 只在 me 临时创建的后台页中运行。
async (mode, expected = '', category = '', offsetMinutes) => {
  const nodes = selector => [...document.querySelectorAll(selector)].filter(e => e.getClientRects().length);
  const folders = () => nodes('[role="treeitem"][title]');
  const address = () => {
    const accounts = folders().filter(e => e.getAttribute('aria-level') === '1' && e.title.includes('@'));
    return accounts.length === 1 ? accounts[0].title.match(/[\w.+-]+@[\w.-]+\.[a-z]+/i)?.[0]?.toLowerCase() : '';
  };
  const inbox = /^(inbox\b|收件箱|收件匣)/i, sent = /^(sent items\b|已发送邮件|已发送|寄件備份)/i;
  const isSelected = e => e.getAttribute('aria-selected') === 'true';
  const active = re => folders().some(e => isSelected(e) && re.test(e.title.trim()));
  const tab = re => nodes('[role="tab"]').find(e => re.test(e.innerText.trim()));
  const focus = /^(Focused|重点|焦点|優先)$/i, other = /^(Other|其他|其它)$/i;
  const selected = () => isSelectedTab(tab(other)) ? 'other' : isSelectedTab(tab(focus)) ? 'focus' : '';
  function isSelectedTab(t) { return t && isSelected(t); }
  const options = () => nodes('[role="listbox"] [role="option"][data-convid]');
  const ready = () => options().length || /Nothing in Sent|Nothing left to read|Enjoy your empty inbox|This folder is empty|文件夹为空|没有邮件|沒有郵件|收件箱为空/i.test(document.body.innerText);
  const deadline = Date.now() + 20500;
  async function waitFor(check) {
    while (Date.now() < deadline) {
      if (check()) return true;
      await new Promise(resolve => setTimeout(resolve, 180));
    }
    return false;
  }
  function row(e) {
    const spans = [...e.querySelectorAll('span')].filter(s => !s.children.length && !s.closest('button') && s.innerText.trim());
    const date = spans.find(s => /\d{1,2}:\d{2}/.test(s.title) && /\d{4}/.test(s.title));
    if (!date) return null;
    const parts = spans.filter(s => s.classList[0] === date.classList[0]);
    const pos = parts.indexOf(date);
    const from = pos >= 2 && parts[0].title.includes('@') ? parts[0] : null;
    const stamp = date.title.replace(/[年月]/g,'/').replace('日','').replace(/星期[一二三四五六日天]/,'').trim();
    const local = Date.parse(stamp);
    // 升级中的旧进程只传前三个参数。旧版 UTC 邮箱保留迁移日之前的时间键，新进程显式传偏移或 null。
    const utc = Date.parse(stamp + ' UTC');
    const offset = offsetMinutes === undefined ? (utc >= Date.UTC(2026, 11, 25) ? 0 : null) : offsetMinutes;
    const at = offset === null ? local : utc - offset * 60000;
    if (pos < 1 || !Number.isFinite(at)) return null;
    return {folder:active(sent) ? 'sent' : selected() || 'inbox', id:e.getAttribute('data-convid'), at:Math.floor(at/1000), legacyAt:Math.floor(local/1000),
      sender:(from || parts[0]).innerText.trim().slice(0,120),
      email:from?.title.match(/[\w.+-]+@[\w.-]+\.[a-z]+/i)?.[0]?.toLowerCase() || '',
      subject:parts[pos - 1].innerText.trim().slice(0,300),
      preview:parts[pos + 1]?.innerText.trim().slice(0,1000) || '',
      unread:/^(Unread\b|未读|未讀)/i.test(e.getAttribute('aria-label') || '')};
  }
  const read = () => options().slice(0,100).map(row);
  if (!await waitFor(() => address() && active(inbox) && ready())) {
    return {error: !address() ? 'identity' : !active(inbox) ? 'inbox' : 'loading'};
  }
  const who = address();
  if (expected && who !== expected) return {error:'account'};
  if (mode === 'inbox') {
    const rows = read();
    const current = folders().find(e => isSelected(e) && inbox.test(e.title.trim()));
    const total = current?.title.match(/ - (\d+) items?\b/i)?.[1];
    const complete = Number(total) === rows.length && rows.every(Boolean);
    const emptySent = folders().some(e => sent.test(e.title.trim()) && / - 0 items?$/i.test(e.title));
    return {address:who, rows, other:!!tab(other), category:selected(), complete, emptySent};
  }
  // 在后台页对精确匹配的列表行点右键下载。绝不点开阅读窗格、附件链接或发件人提供的网址。
  async function download(want) {
    if (want.folder === 'sent' || (['focus','other'].includes(want.folder) && selected() !== want.folder)) {
      const isSent = want.folder === 'sent';
      const target = isSent ? folders().find(e => sent.test(e.title.trim())) : tab(want.folder === 'other' ? other : focus);
      if (!target || address() !== who) return {error:'folder'};
      const old = options()[0];
      target.click();
      if (!await waitFor(() => (!old || !old.isConnected) && (isSent ? active(sent) : selected() === want.folder))) return {error:'folder'};
    }
    const find = () => options().find(e => e.getAttribute('data-convid') === want.id);
    if (!await waitFor(find)) return {error:'missing'};
    const matches = () => {
      const e = find(), current = e && row(e);
      return current && ['id','at','email','subject','preview','folder'].every(k => current[k] === want[k]);
    };
    if (address() !== who) return {error:'account'};
    if (!matches()) return {error:'changed'};
    const unread = row(find()).unread;
    const menu = () => nodes('[role="menuitem"]').filter(x => !x.closest('[role="listbox"]') &&
      x.getAttribute('aria-disabled') !== 'true' && !x.closest('a'));
    const label = e => e.innerText.replace(/[\uE000-\uF8FF]/g,'').trim();
    const command = () => menu().find(e => /^(Download|下载|下載|下载邮件|下載郵件)$/i.test(label(e)));
    const el = find(), rect = el.getBoundingClientRect();
    el.dispatchEvent(new MouseEvent('contextmenu', {view:window, bubbles:true, cancelable:true, button:2,
      clientX:Math.round(rect.left + 6), clientY:Math.round(rect.top + 6)}));
    if (!await waitFor(command)) return {error:'menu'};
    let blob, failure;
    const capture = async event => {
      const a = event.target.closest('a');
      if (!a) return;
      event.preventDefault();
      if (a.protocol !== 'blob:' || new URL(a.href).origin !== location.origin || !/\.eml$/i.test(a.download)) {
        failure = 'format';
        return;
      }
      try {
        const file = await (await fetch(a.href)).blob();
        if (!file.size || file.size > 30000000) failure = 'size';
        else blob = file;
      } catch { failure = 'blob'; }
    };
    document.addEventListener('click', capture, true);
    // 监听持续到临时页关闭，防止迟到的下载进入用户的下载目录。
    {
      if (address() !== who || !matches()) return {error:'account'};
      const first = command();
      first.click();
      // Outlook 有时在首次绘制时替换整个菜单，或先要求选择 EML/MSG。
      await new Promise(resolve => setTimeout(resolve, 750));
      if (!blob && !failure && address() === who && matches()) {
        const eml = menu().find(e => /^(?:(?:Download|下载|下載)\s*)?(?:as\s+)?\.?eml(?:\s+file|\s*格式)?$/i.test(label(e)));
        if (eml) eml.click();
        else if (!first.isConnected) command()?.click();
      }
      await waitFor(() => blob || failure);
      if (address() !== who) return {error:'account'};
      if (!blob || !matches() || row(find()).unread !== unread) return {error:failure || 'download'};
      globalThis.__meEml = blob; // 仅存在于 me 的隔离环境，随后分块读取并关闭临时页。
      return {address:who, size:blob.size};
    }
  }
  if (mode === 'download') return download(category);
  if (mode !== 'extra') return {error:'mode'};
  let rows = [];
  if (category) {
    const target = category === 'focus' ? tab(other) : tab(focus);
    if (!target) return {error:'tabs'};
    if (!isSelected(target)) {
      const old = options()[0];
      target.click();
      if (!await waitFor(() => selected() && selected() !== category && (!old || !old.isConnected) && ready())) return {error:address() === who ? 'tabs' : 'account'};
    }
    rows = read();
  }
  const target = folders().find(e => sent.test(e.title.trim()));
  if (address() !== who) return {error:'account'};
  const partial = () => address() === who ? {address:who, rows, sent:[], partial:'sent'} : {error:'account'};
  if (!target) return partial();
  if (/ - 0 items?$/i.test(target.title)) return {address:who, rows, sent:[]};
  const old = options()[0];
  target.click();
  if (!await waitFor(() => active(sent) && (!old || !old.isConnected) && ready())) return partial();
  return {address:address(), rows, sent:read()};
}
