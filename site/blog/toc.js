/* 文章增強與目錄（toc.js）：
   1. 自動產生右側／底部文章目錄（保留原有樹狀摺疊邏輯）
   2. 頂部閱讀進度條
   3. 自動估算閱讀時間並補入 .post-meta
   4. h2/h3 標題旁加上 # 錨點連結（點擊複製段落網址）
   5. 程式碼區塊（<pre>）加上語言標籤與一鍵複製（Copy）按鈕 */
(() => {
  const post = document.querySelector('.post');
  if (!post) return;

  // 1. 閱讀進度條
  const bar = document.createElement('div');
  bar.className = 'read-progress';
  bar.setAttribute('aria-hidden', 'true');
  document.body.appendChild(bar);
  const updateBar = () => {
    const doc = document.documentElement;
    const max = doc.scrollHeight - window.innerHeight;
    const pct = max > 0 ? Math.min(100, Math.max(0, (window.scrollY / max) * 100)) : 0;
    bar.style.width = pct.toFixed(1) + '%';
  };

  // 2. 自動計算閱讀時間並補入 .post-meta
  const meta = post.querySelector('.post-meta');
  if (meta && !meta.querySelector('.meta-readtime')) {
    const text = post.textContent.replace(/\s+/g, '');
    const mins = Math.max(1, Math.round(text.length / 450));
    const span = document.createElement('span');
    span.className = 'meta-item meta-readtime';
    span.innerHTML = '<span class="meta-label">閱讀</span><span>約 ' + mins + ' 分鐘</span>';
    meta.appendChild(span);
  }

  // 3. 為 h2 / h3 加上 # 錨點連結
  post.querySelectorAll('h2[id], h3[id]').forEach((h) => {
    if (h.querySelector('.heading-anchor')) return;
    const a = document.createElement('a');
    a.className = 'heading-anchor';
    a.href = '#' + h.id;
    a.textContent = '#';
    a.setAttribute('aria-label', '複製此段落連結');
    a.addEventListener('click', (e) => {
      e.preventDefault();
      const url = location.origin + location.pathname + '#' + h.id;
      history.replaceState(null, '', '#' + h.id);
      if (navigator.clipboard) navigator.clipboard.writeText(url).catch(() => {});
      a.textContent = '✓';
      setTimeout(() => { a.textContent = '#'; }, 1200);
    });
    h.appendChild(a);
  });

  // 4. 為所有 <pre> 加上工具列與一鍵複製按鈕
  const detectLang = (codeText, pre) => {
    if (pre.dataset.lang) return pre.dataset.lang;
    const t = codeText.trim();
    if (/^(ChatGPT|Spaceship|┌|│)/.test(t)) return 'diagram';
    if (/^\$[A-Z]|Set-Content|oci network/.test(t) && t.includes('`')) return 'powershell';
    if (/^(sudo |curl |cloudflared |git |python|oci |ssh )/.test(t)) return 'bash';
    if (/^\[Unit\]|^\[Service\]/.test(t)) return 'systemd';
    if (/^(protocol:|tunnel:|ingress:)/.test(t)) return 'yaml';
    if (/^[a-z0-9.-]+\s*\{\s*$/m.test(t) && t.includes('reverse_proxy')) return 'caddyfile';
    if (/^\{/.test(t)) return 'json';
    if (/^[A-Z0-9_]+=/.test(t)) return 'env';
    return 'code';
  };

  post.querySelectorAll('pre').forEach((pre) => {
    if (pre.parentElement && pre.parentElement.classList.contains('code-block')) return;
    const codeEl = pre.querySelector('code');
    const rawText = codeEl ? codeEl.textContent : pre.textContent;
    const wrap = document.createElement('div');
    wrap.className = 'code-block';

    const head = document.createElement('div');
    head.className = 'code-head';
    const lang = document.createElement('span');
    lang.textContent = detectLang(rawText, pre);

    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'code-copy';
    copyBtn.textContent = 'Copy';
    copyBtn.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(rawText);
        copyBtn.textContent = 'Copied!';
        copyBtn.classList.add('copied');
        setTimeout(() => {
          copyBtn.textContent = 'Copy';
          copyBtn.classList.remove('copied');
        }, 1500);
      } catch {
        copyBtn.textContent = 'Failed';
        setTimeout(() => { copyBtn.textContent = 'Copy'; }, 1500);
      }
    });

    head.append(lang, copyBtn);
    pre.parentNode.insertBefore(wrap, pre);
    wrap.append(head, pre);
  });

  // 5. 文章目錄（TOC）
  const heads = [...post.querySelectorAll('h1[id], h2[id], h3[id], h4[id], h5[id], h6[id]')];
  if (heads.length < 3) {
    window.addEventListener('scroll', updateBar, { passive: true });
    updateBar();
    return;
  }

  const nav = document.createElement('nav');
  nav.className = 'toc';
  nav.setAttribute('aria-label', '文章目錄');

  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'toc-toggle';
  btn.setAttribute('aria-expanded', 'false');
  btn.setAttribute('aria-controls', 'toc-panel');
  btn.textContent = '☰ 目錄';

  const panel = document.createElement('div');
  panel.id = 'toc-panel';
  panel.className = 'toc-panel';
  const root = document.createElement('ol');
  root.className = 'toc-root';

  const nodes = [];
  const stack = [];
  heads.forEach((head) => {
    const level = Number(head.tagName[1]);
    while (stack.length && stack[stack.length - 1].level >= level) stack.pop();
    const parent = stack[stack.length - 1] || null;

    // 排除標題末尾動態插入的 '#' 錨點文字
    const clone = head.cloneNode(true);
    clone.querySelectorAll('.heading-anchor').forEach((el) => el.remove());
    const labelText = clone.textContent.trim();

    const li = document.createElement('li');
    li.className = 'toc-item toc-l' + level;
    li.dataset.level = String(level);
    const row = document.createElement('div');
    row.className = 'toc-row';
    const a = document.createElement('a');
    a.href = '#' + head.id;
    a.textContent = labelText;
    row.appendChild(a);
    li.appendChild(row);

    const node = { head, level, li, row, a, parent, children: [], list: null, fold: null, userOpen: undefined };
    if (parent) {
      if (!parent.list) {
        parent.list = document.createElement('ol');
        parent.list.className = 'toc-children';
        parent.li.appendChild(parent.list);
        const f = document.createElement('button');
        f.type = 'button';
        f.className = 'toc-fold';
        f.setAttribute('aria-label', '展開或收合「' + parent.a.textContent + '」');
        f.addEventListener('click', () => {
          parent.userOpen = !isOpen(parent);
          render();
        });
        parent.row.prepend(f);
        parent.fold = f;
        parent.li.classList.add('has-children');
      }
      parent.children.push(node);
      parent.list.appendChild(li);
    } else {
      root.appendChild(li);
    }
    nodes.push(node);
    stack.push(node);
  });

  panel.append(root);
  nav.append(btn, panel);
  document.body.appendChild(nav);

  let current = nodes[0];
  const inPath = (n) => { for (let x = current; x; x = x.parent) if (x === n) return true; return false; };
  const isOpen = (n) => (n.userOpen !== undefined ? n.userOpen : inPath(n));

  const render = () => {
    for (const n of nodes) {
      n.li.classList.toggle('active', n === current);
      n.li.classList.toggle('in-path', inPath(n) && n !== current);
      if (n.a) {
        if (n === current) n.a.setAttribute('aria-current', 'location');
        else n.a.removeAttribute('aria-current');
      }
      if (n.fold) {
        const open = isOpen(n);
        n.li.classList.toggle('open', open);
        n.fold.setAttribute('aria-expanded', String(open));
      }
    }
  };

  const keepVisible = () => {
    const box = panel.getBoundingClientRect();
    const r = current.a.getBoundingClientRect();
    if (r.height && (r.top < box.top + 40 || r.bottom > box.bottom - 8)) {
      panel.scrollTop += r.top - box.top - box.height / 2;
    }
  };

  const update = () => {
    updateBar();
    let found = nodes[0];
    for (const n of nodes) {
      if (n.head.getBoundingClientRect().top <= 130) found = n;
      else break;
    }
    if (window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2) found = nodes[nodes.length - 1];
    if (found === current && nav.dataset.ready) return;
    current = found;
    nav.dataset.ready = '1';
    render();
    keepVisible();
  };

  const setOpen = (open) => {
    nav.classList.toggle('open', open);
    btn.setAttribute('aria-expanded', String(open));
    if (open) keepVisible();
  };
  btn.addEventListener('click', () => setOpen(!nav.classList.contains('open')));
  panel.addEventListener('click', (e) => {
    if (e.target.closest('a')) {
      if (nav.classList.contains('open')) btn.focus({ preventScroll: true });
      setOpen(false);
    }
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && nav.classList.contains('open')) { setOpen(false); btn.focus(); }
  });
  document.addEventListener('click', (e) => {
    if (!nav.contains(e.target)) setOpen(false);
  });

  let ticking = false;
  window.addEventListener('scroll', () => {
    if (ticking) return;
    ticking = true;
    requestAnimationFrame(() => { ticking = false; update(); });
  }, { passive: true });
  window.addEventListener('resize', update);
  update();
})();
