/* 工程 / 素材库 / ai库 / 角色库 的导入导出。
 *
 * 页面只要：
 *     Portable.exportBundle('project', {sid: 'PJ-1'})
 *     Portable.exportBundle('library', {clip_ids: ['C1','C2']})   // 只导选中的
 *     Portable.importBundle('library', info => location.reload())
 *
 * 两个设计点，都是踩过坑改出来的：
 *
 * 1) 打包放后台、界面不铺满。老版本盖一层全屏遮罩，1GB 素材库要十几秒，
 *    这十几秒里人什么都不能干，还以为卡死了。现在改成右下角的小卡片：
 *    不拦点击、不锁页面，打包期间照样筛选、剪片、改文案。
 *
 * 2) 打完给「下载」按钮，不指望自动下载。请求是 async 的，等结果回来时早已
 *    不是「用户点击」的上下文，Chrome/Edge 会把这类下载当自动下载直接拦掉，
 *    表现就是「点了导出，什么都没有」。
 *
 * 任务状态写一份进 localStorage：切到别的页面、刷新、关掉再开，进度接着显示。
 */
(function () {
  'use strict';

  var KIND_NAME = { project: '工程', library: '素材库', characters: '角色库',
                    'ai-library': 'ai库' };
  var nameOf = function (k) { return KIND_NAME[k] || k; };

  // ---------------- 样式（内联，四页共用一份，不碰各自的主题变量）
  var CSS = ''
    + '.pe-dock{position:fixed;right:16px;bottom:16px;z-index:9997;display:flex;'
    + 'flex-direction:column;gap:9px;align-items:flex-end;pointer-events:none;'
    + 'max-width:min(340px,calc(100vw - 24px));}'
    // 页面窄的时候批量条（居中，fixed）会和托盘的右端撞上，往上让一让
    + '@media (max-width:1024px){.pe-dock{bottom:82px;}}'
    + '.pe-task{pointer-events:auto;width:min(322px,calc(100vw - 24px));'
    + 'background:var(--panel,#fff);color:var(--text,#1c1a17);'
    + 'border:1px solid var(--line,#e2ded4);border-radius:12px;'
    + 'box-shadow:0 10px 30px rgba(0,0,0,.15);font-size:12.5px;overflow:hidden;}'
    + '.pe-task.ok{border-color:#9dc4ac;box-shadow:0 10px 30px rgba(47,111,78,.16);}'
    + '.pe-task.err{border-color:#d8a4a4;}'
    + '.pe-task .pe-top{display:flex;align-items:center;gap:8px;padding:10px 8px 10px 12px;}'
    + '.pe-task .pe-t{flex:1;min-width:0;font-weight:600;font-size:12.5px;'
    + 'white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}'
    + '.pe-task .pe-i{border:0;background:none;color:var(--faint,#8b857a);font-size:12px;'
    + 'line-height:1;cursor:pointer;padding:3px 5px;border-radius:5px;font-family:inherit;}'
    + '.pe-task .pe-i:hover{background:rgba(0,0,0,.06);color:var(--text,#1c1a17);}'
    + '.pe-task .pe-body{padding:0 12px 12px;}'
    + '.pe-task.mini .pe-body{display:none;}'
    + '.pe-task .pe-line{color:var(--faint,#8b857a);font-size:11.5px;line-height:1.62;}'
    + '.pe-task .pe-line b{color:var(--text,#1c1a17);font-weight:600;}'
    + '.pe-task .pe-file{font-family:ui-monospace,Consolas,monospace;font-size:10.5px;'
    + 'color:var(--faint,#8b857a);opacity:.8;margin-top:3px;white-space:nowrap;'
    + 'overflow:hidden;text-overflow:ellipsis;}'
    + '.pe-task .pe-bar{height:3px;border-radius:2px;background:#EDEAE2;overflow:hidden;'
    + 'margin-top:9px;}'
    + '.pe-task .pe-bar i{display:block;height:100%;width:38%;'
    + 'background:var(--accent,#2F6F4E);border-radius:2px;'
    + 'animation:pe-slide 1.15s ease-in-out infinite;}'
    + '@keyframes pe-slide{0%{margin-left:-38%}100%{margin-left:100%}}'
    + '.pe-task.ok .pe-bar,.pe-task.err .pe-bar{display:none;}'
    + '.pe-task .pe-acts{display:flex;gap:6px;margin-top:10px;flex-wrap:wrap;}'
    + '.pe-btn{display:inline-flex;align-items:center;justify-content:center;height:29px;'
    + 'padding:0 12px;border-radius:7px;border:1px solid var(--line,#ddd8cc);'
    + 'background:var(--panel,#fff);color:var(--text,#1c1a17);font-size:12px;'
    + 'cursor:pointer;text-decoration:none;font-family:inherit;white-space:nowrap;}'
    + '.pe-btn:hover{border-color:var(--faint,#b4ac9d);}'
    + '.pe-btn.primary{background:var(--accent,#2F6F4E);border-color:var(--accent,#2F6F4E);'
    + 'color:#fff;font-weight:600;}'
    + '.pe-btn.primary:hover{filter:brightness(1.08);}'
    + '.pe-toast{position:fixed;left:50%;bottom:26px;transform:translateX(-50%);z-index:9998;'
    + 'background:#2b2926;color:#fff;padding:10px 16px;border-radius:8px;font-size:12.5px;'
    + 'line-height:1.5;max-width:min(680px,90vw);box-shadow:0 8px 24px rgba(0,0,0,.24);}'
    + '.pe-toast.err{background:#A32D2D;}'
    + '.pe-toast .pe-x{opacity:.6;margin-left:10px;cursor:pointer;}'
    // 导入确认弹窗：会新建哪些品类、每个品类加几条，确认后才写库
    // 四边分开写，不用 inset 简写：老一点的 Chromium 不认，窗口会掉到文档流里
    + '.pe-mask{position:fixed;top:0;right:0;bottom:0;left:0;z-index:9999;'
    + 'background:rgba(24,22,19,.45);'
    + 'display:flex;align-items:center;justify-content:center;padding:20px;}'
    + '.pe-modal{background:var(--panel,#fff);color:var(--text,#1c1a17);'
    + 'border:1px solid var(--line,#e2ded4);border-radius:14px;'
    + 'width:min(540px,calc(100vw - 40px));max-height:82vh;'
    + 'display:flex;flex-direction:column;overflow:hidden;'
    + 'box-shadow:0 20px 60px rgba(0,0,0,.3);font-size:13px;}'
    + '.pe-modal .pe-mh{padding:15px 16px 4px;font-size:14px;font-weight:600;}'
    + '.pe-modal .pe-mh em{font-style:normal;color:var(--accent,#2F6F4E);}'
    + '.pe-modal .pe-scroll{padding:2px 16px 8px;overflow:auto;}'
    + '.pe-modal .pe-sub{color:var(--faint,#8b857a);font-size:11.5px;line-height:1.65;}'
    + '.pe-modal .pe-sub b{color:var(--text,#1c1a17);}'
    + '.pe-modal .pe-rows{margin:8px 0 2px;}'
    + '.pe-row{display:flex;align-items:center;gap:7px;padding:7px 0;'
    + 'border-top:1px dashed var(--line,#ece7dc);}'
    + '.pe-row:first-child{border-top:0;}'
    + '.pe-row .pe-cn{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;'
    + 'white-space:nowrap;}'
    + '.pe-row .pe-cq{color:var(--muted,#6b6a64);font-size:12px;white-space:nowrap;}'
    + '.pe-tag{font-size:10.5px;line-height:1.7;padding:0 6px;border-radius:999px;'
    + 'border:1px solid;white-space:nowrap;flex:0 0 auto;}'
    + '.pe-tag.new{color:#92500B;border-color:#e6c9a2;background:#FAEEDA;}'
    + '.pe-tag.old{color:var(--faint,#8b857a);border-color:var(--line,#e2ded4);}'
    + '.pe-modal .pe-sum{margin-top:9px;padding-top:9px;'
    + 'border-top:1px solid var(--line,#e2ded4);color:var(--muted,#6b6a64);'
    + 'font-size:12px;line-height:1.7;}'
    + '.pe-modal .pe-mf{display:flex;justify-content:flex-end;gap:8px;'
    + 'padding:12px 16px;border-top:1px solid var(--line,#e2ded4);}';

  function injectCss() {
    if (document.getElementById('pe-css')) return;
    var st = document.createElement('style');
    st.id = 'pe-css';
    st.textContent = CSS;
    document.head.appendChild(st);
  }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function mb(n) {
    n = Number(n || 0) / 1048576;
    return n >= 1024 ? (n / 1024).toFixed(2) + ' GB' : n.toFixed(1) + ' MB';
  }

  function sleep(ms) {
    return new Promise(function (res) { setTimeout(res, ms); });
  }

  // ---------------- 提示条
  var toastTimer = null;
  function tip(msg, err) {
    injectCss();
    var el = document.getElementById('pe-toast');
    if (!el) {
      el = document.createElement('div');
      el.id = 'pe-toast';
      el.className = 'pe-toast';
      document.body.appendChild(el);
    }
    el.className = 'pe-toast' + (err ? ' err' : '');
    el.innerHTML = '<span>' + esc(msg) + '</span>'
      + '<span class="pe-x" title="关闭">✕</span>';
    el.querySelector('.pe-x').onclick = function () { el.remove(); };
    clearTimeout(toastTimer);
    // 报错不自动消失：用户要能回头看清到底缺了什么
    if (!err) toastTimer = setTimeout(function () { el.remove(); }, 6000);
  }

  // ---------------- 任务托盘
  // 只在右下角，pointer-events 交给卡片自己，页面其余部分照常可点可滚。
  function getDock() {
    injectCss();
    var d = document.getElementById('pe-dock');
    if (!d) {
      d = document.createElement('div');
      d.id = 'pe-dock';
      d.className = 'pe-dock';
      document.body.appendChild(d);
    }
    return d;
  }

  function trimDock() {
    var d = document.getElementById('pe-dock');
    if (!d) return;
    var cards = d.querySelectorAll('.pe-task');
    // 最多留 4 张：先丢已经完成的，还在跑的一律不动
    for (var i = 0; i < cards.length - 4; i++) {
      if (cards[i].classList.contains('ok') || cards[i].classList.contains('err')) {
        cards[i].remove();
      }
    }
  }

  /* 一张任务卡。返回的 handle 是导出/导入两条流程唯一的界面出口。 */
  function makeCard(title, note, tid) {
    var dock = getDock();
    var el = document.createElement('div');
    el.className = 'pe-task';
    if (tid) el.id = 'pe-t-' + tid;
    el.innerHTML = '<div class="pe-top">'
      + '<span class="pe-t">' + esc(title) + '</span>'
      + '<button class="pe-i" data-pe="min" title="收起">—</button>'
      + '<button class="pe-i" data-pe="close" title="关掉这个提示">✕</button>'
      + '</div>'
      + '<div class="pe-body">'
      + '<div class="pe-line">' + esc(note || '') + '</div>'
      + '<div class="pe-file"></div>'
      + '<div class="pe-bar"><i></i></div>'
      + '<div class="pe-acts"></div>'
      + '</div>';
    dock.appendChild(el);
    trimDock();

    var t0 = Date.now();
    var tick = null;
    var h = {el: el, tid: tid || '', runline: esc(note || '保持这样就行。')};

    function part(q) { return el.querySelector(q); }

    function stopTick() {
      if (tick) { clearInterval(tick); tick = null; }
    }

    function stamp(start) {
      var s = Math.round((Date.now() - start) / 1000);
      return '已用 ' + s + ' 秒';
    }

    // 运行时每秒刷一次「已用 N 秒」，让人知道没死
    tick = setInterval(function () {
      if (el.classList.contains('ok') || el.classList.contains('err')) return;
      var l = part('.pe-line');
      if (l) l.innerHTML = h.runline + ' · ' + stamp(t0);
    }, 1000);

    part('[data-pe="min"]').onclick = function () {
      el.classList.toggle('mini');
      this.textContent = el.classList.contains('mini') ? '+' : '—';
    };
    part('[data-pe="close"]').onclick = function () {
      if (!el.classList.contains('ok') && !el.classList.contains('err')) {
        tip('提示收起了，打包还在后台继续；完成后到导出目录取包。');
      } else if (h.onClose) {
        h.onClose();
      }
      el.remove();
    };

    h.note = function (text) {
      h.runline = esc(text);
      part('.pe-line').innerHTML = h.runline;
    };

    // 进度：服务端每往 zip 里写一个文件就 +1，这里显示到「已打包 812.4 MB」
    h.progress = function (st) {
      var line = '已打包 <b>' + Number(st.mb || 0).toFixed(1) + ' MB</b>';
      if (Number(st.mb) >= 1024) line = '已打包 <b>' + (Number(st.mb) / 1024).toFixed(2) + ' GB</b>';
      if (st.files) line += ' · ' + st.files + ' 个文件';
      h.runline = line;
      part('.pe-line').innerHTML = line + ' · ' + stamp(t0);
      var f = part('.pe-file');
      if (f) f.textContent = st.note ? String(st.note).split('/').pop() : '';
    };

    h.ok = function (kind, r, opts) {
      stopTick();
      opts = opts || {};
      el.classList.remove('err');
      el.classList.add('ok');
      part('.pe-t').textContent = (opts.title || (nameOf(kind) + '包已打好'));
      part('.pe-line').innerHTML = (opts.resumed ? '（离开这个页面时打的包）' : '')
        + esc(describe(kind, r));
      // 包已经写在本机磁盘上了。以前这儿放「下载」，点它只是让浏览器再复制
      // 一份到下载文件夹 —— 对本地使用的用户是多余的，还容易以为文件只存在
      // 浏览器里。所以这里改成正路：显示存哪了 + 打开文件夹。
      var full = r.path || r.file || '';
      var short = full;
      if (r.dir && full.indexOf(r.dir) === 0) short = 'data\\exports' + full.slice(r.dir.length);
      var fEl = part('.pe-file');
      fEl.textContent = short;
      fEl.title = full;
      part('.pe-bar').remove();
      var acts = part('.pe-acts');
      acts.innerHTML
        = '<button class="pe-btn primary" data-pe="open" type="button">打开文件夹</button>'
        + '<button class="pe-btn" data-pe="copy" type="button">复制路径</button>'
        + '<button class="pe-btn" data-pe="dismiss" type="button">关闭</button>';
      acts.querySelector('[data-pe="open"]').onclick = function () {
        var b = this;
        b.disabled = true;
        fetch('/api/exports/open', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ file: r.file || '' }),
        }).then(function (res) {
          if (res.ok) return null;
          return res.json().catch(function () { return {}; })
            .then(function (d) { throw new Error(d.detail || '打不开文件夹'); });
        }).catch(function (e) {
          tip(e && e.message ? e.message : '打不开文件夹', true);
        }).then(function () { b.disabled = false; });
      };
      acts.querySelector('[data-pe="copy"]').onclick = function () {
        var b = this;
        function say(ok) {
          b.textContent = ok ? '已复制' : '复制失败';
          setTimeout(function () { b.textContent = '复制路径'; }, 1600);
        }
        if (!full) { say(false); return; }
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(full).then(function () { say(true); },
                                                  function () { say(false); });
          return;
        }
        // 非 https / 老浏览器没有 clipboard API，退回临时 textarea
        try {
          var ta = document.createElement('textarea');
          ta.value = full;
          ta.style.cssText = 'position:fixed;left:-9999px;';
          document.body.appendChild(ta);
          ta.select();
          var ok = document.execCommand('copy');
          ta.remove();
          say(ok);
        } catch (e) { say(false); }
      };
      acts.querySelector('[data-pe="dismiss"]').onclick = function () {
        el.remove();
        if (h.onClose) h.onClose();
      };
    };

    h.fail = function (msg) {
      stopTick();
      el.classList.remove('ok');
      el.classList.add('err');
      part('.pe-t').textContent = '打包失败';
      part('.pe-line').innerHTML = esc(msg || '未知错误');
      part('.pe-file').textContent = '';
      var bar = part('.pe-bar');
      if (bar) bar.remove();
      part('.pe-acts').innerHTML
        = '<button class="pe-btn" data-pe="dismiss" type="button">知道了</button>';
      part('[data-pe="dismiss"]').onclick = function () { el.remove(); };
    };

    h.close = function () { stopTick(); el.remove(); };
    return h;
  }

  // ---------------- 任务记忆（切页面 / 刷新后接着看）
  var LS_RUN = 'pe.run';
  var LS_DONE = 'pe.done';

  function lsGet(k) {
    try { return JSON.parse(localStorage.getItem(k) || 'null') || {}; }
    catch (e) { return {}; }
  }
  function lsSet(k, v) {
    try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* 隐私模式算了 */ }
  }
  function forgetRun(tid) {
    var r = lsGet(LS_RUN);
    if (r[tid]) { delete r[tid]; lsSet(LS_RUN, r); }
  }
  function rememberDone(kind, tid, result) {
    var d = lsGet(LS_DONE);
    var now = Date.now();
    Object.keys(d).forEach(function (k) {                 // 过 24 小时的不留
      if (now - (d[k].t0 || 0) > 86400000) delete d[k];
    });
    d[tid] = { tid: tid, kind: kind, result: result, t0: now };
    var keys = Object.keys(d).sort(function (a, b) { return d[b].t0 - d[a].t0; });
    var keep = {};
    keys.slice(0, 4).forEach(function (k) { keep[k] = d[k]; });
    lsSet(LS_DONE, keep);
  }
  function forgetDone(tid) {
    var d = lsGet(LS_DONE);
    if (d[tid]) { delete d[tid]; lsSet(LS_DONE, d); }
  }

  // ---------------- 请求
  async function postJson(url, body) {
    var res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    var data = await res.json().catch(function () { return {}; });
    if (!res.ok) throw new Error(data.detail || ('请求失败 ' + res.status));
    return data;
  }

  async function postForm(url, file) {
    var fd = new FormData();
    fd.append('file', file, file.name);
    var res = await fetch(url, { method: 'POST', body: fd });
    var data = await res.json().catch(function () { return {}; });
    if (!res.ok) throw new Error(data.detail || ('请求失败 ' + res.status));
    return data;
  }

  async function getJson(url) {
    var res = await fetch(url, { cache: 'no-store' });
    var data = await res.json().catch(function () { return {}; });
    if (!res.ok) throw new Error(data.detail || ('请求失败 ' + res.status));
    return data;
  }

  // ---------------- 后台任务的进度轮询
  async function watch(tid, h) {
    var miss = 0;
    for (;;) {
      await sleep(700);
      var st;
      try {
        st = await getJson('/api/export-task/' + encodeURIComponent(tid));
        miss = 0;
      } catch (e) {
        if (/任务不在了|不存在|404/.test(e.message)) {
          throw new Error('任务不在了（服务重启过），重新导一次');
        }
        if (++miss >= 6) throw new Error('问不到打包进度：' + e.message);
        continue;
      }
      if (st.state === 'running') { h.progress(st); continue; }
      if (st.state === 'error') throw new Error(st.error || '打包失败');
      return st.result || {};
    }
  }

  // ---------------- 导出
  function describe(kind, r) {
    if (kind === 'project') {
      var s = '工程包「' + (r.title || '') + '」：' + mb(r.bytes)
        + '，' + (r.clips || 0) + ' 条素材';
      if (r.audio) s += ' / ' + r.audio + ' 个音频';
      if ((r.missing || []).length) s += '，有 ' + r.missing.length + ' 条素材没切出来（文件不在了）';
      return s + '。';
    }
    if (kind === 'ai-library') {
      return (r.picked ? '选中的 ' + r.picked + ' 条：' : 'ai库包：')
        + mb(r.bytes) + '，' + (r.clips || 0) + ' 条片子'
        + (r.missing ? '，' + r.missing + ' 个文件缺失没打进去' : '')
        + '。';
    }
    if (kind === 'library') {
      return (r.picked ? '选中的 ' + r.picked + ' 条：' : '素材库包：')
        + mb(r.bytes) + '，' + (r.clips || 0) + ' 条片段'
        + (r.sources ? ' / ' + r.sources + ' 个原片' : '')
        + ((r.missing || []).length ? '，' + r.missing.length + ' 个文件缺失没打进去' : '')
        + '。';
    }
    return (r.picked ? '选中的 ' + r.picked + ' 个角色：' : '角色库包：')
      + mb(r.bytes) + '，' + (r.characters || 0) + ' 个角色 / '
      + (r.files || 0) + ' 个文件。';
  }

  // 开始新导出时，先把已经打完的旧卡收掉：文件还在导出目录，不占屏幕也不挡新的
  function dismissFinished() {
    var d = document.getElementById('pe-dock');
    if (!d) return;
    Array.prototype.forEach.call(d.querySelectorAll('.pe-task.ok, .pe-task.err'),
      function (el) {
        var tid = (el.id || '').replace('pe-t-', '');
        if (tid) forgetDone(tid);
        el.remove();
      });
  }

  /* 导出 = 起一个后台任务 + 右下角卡片轮询进度。
     不铺全屏遮罩：打包期间人可以接着干别的。 */
  async function exportBundle(kind, body, label) {
    body = body || {};
    var n = nameOf(kind);
    var cnt = (body.clip_ids && body.clip_ids.length)
      || (body.char_ids && body.char_ids.length) || 0;
    var unit = kind === 'characters' ? '个' : '条';
    dismissFinished();
    var title = cnt
      ? ('正在打包选中的 ' + cnt + ' ' + unit + ' · ' + n)
      : ('正在打包' + n + '…');
    var h = makeCard(title, label || (cnt
      ? '只打你选中的这些，可以继续做别的。'
      : '打包在后台跑，可以继续做别的。'));

    var r0;
    try {
      r0 = await postJson('/api/export-task/' + kind, body);
    } catch (e) {
      h.fail('起不来打包任务：' + e.message);
      throw e;
    }
    var tid = r0.task;
    h.tid = tid;
    var runs = lsGet(LS_RUN);
    runs[tid] = { tid: tid, kind: kind, t0: Date.now() };
    lsSet(LS_RUN, runs);

    try {
      var result = await watch(tid, h);
      forgetRun(tid);
      rememberDone(kind, tid, result);
      h.onClose = function () { forgetDone(tid); };
      h.ok(kind, result);
      return result;
    } catch (e) {
      forgetRun(tid);
      h.fail(e.message);
      throw e;
    }
  }

  // ---------------- 导入（走同一套卡片，只是没有进度可显示）
  function pickFile() {
    return new Promise(function (resolve) {
      var inp = document.createElement('input');
      inp.type = 'file';
      inp.accept = '.zip,application/zip';
      inp.style.display = 'none';
      document.body.appendChild(inp);
      inp.onchange = function () {
        var f = inp.files && inp.files[0];
        inp.remove();
        resolve(f || null);
      };
      inp.click();
    });
  }

  function catsNote(r) {
    var nc = r && r.new_categories;
    return (nc && nc.length) ? '，新建品类 ' + nc.join('、') : '';
  }

  function describeImport(kind, r) {
    if (kind === 'project') {
      var s = '已导入工程「' + (r.title || '') + '」：' + (r.clips || 0) + ' 条素材';
      if (r.audio) s += ' / ' + r.audio + ' 个音频';
      if (r.missing_clips) s += '，有 ' + r.missing_clips + ' 处素材没带上，需要重新挑';
      return s;
    }
    if (kind === 'ai-library') {
      return 'ai库导入完成：新增 ' + (r.clips || 0) + ' 条片子'
        + (r.skipped ? '，跳过已存在的 ' + r.skipped + ' 条' : '')
        + (r.missing ? '，' + r.missing + ' 条文件缺失' : '')
        + catsNote(r) + '。封面在后台补，稍等一下刷新。';
    }
    if (kind === 'library') {
      return '素材库导入完成：新增原片 ' + (r.sources || 0) + '，新增片段 ' + (r.clips || 0)
        + (r.sources_skipped ? '，跳过已有的 ' + r.sources_skipped + ' 个原片' : '')
        + (r.clips_reused ? '，复用已有片段 ' + r.clips_reused : '')
        + catsNote(r);
    }
    return '角色库导入完成：新增 ' + (r.characters || 0) + ' 个角色' + catsNote(r);
  }

  // ---------------- 导入前确认
  // 只显示「将要发生什么」：会新建哪些品类、每个品类加几条、有多少会被跳过。
  // 用户点「确认导入」才真正写库；取消就把暂存包删掉，库一个字都不动。
  function confirmImport(kind, st) {
    return new Promise(function (resolve) {
      injectCss();
      var rows = st.categories || [];
      var t = st.totals || {};

      var list = rows.map(function (r) {
        var q;
        if (kind === 'characters') {
          q = r.count + ' 个角色' + (r.files ? ' · ' + r.files + ' 个文件' : '');
        } else if (kind === 'library') {
          q = r.count + ' 条片段' + (r.sources ? ' · ' + r.sources + ' 个原片' : '');
        } else {
          q = r.count + ' 条片子';
        }
        return '<div class="pe-row"><span class="pe-cn">' + esc(r.name) + '</span>'
          + '<span class="pe-tag ' + (r.exists ? 'old">已有' : 'new">会新建') + '</span>'
          + '<span class="pe-cq">' + esc(q) + '</span></div>';
      }).join('');

      var sum = '合计 <b>' + (t.count || 0) + '</b> ' + esc(st.unit || '条');
      if (kind === 'library' && t.sources) sum += ' · <b>' + t.sources + '</b> 个原片';
      if (t.skipped) sum += '；库里已有同名同大小的 <b>' + t.skipped + '</b> 个，会跳过';
      if (t.missing) sum += '；<b>' + t.missing + '</b> 条文件缺失，导不进来';
      sum += '。现在取消不会动库里的任何东西。';

      var notes = (st.notes || []).length
        ? '<div class="pe-sub" style="margin-top:6px">' + esc(st.notes.join('；')) + '</div>'
        : '';

      var mask = document.createElement('div');
      mask.className = 'pe-mask';
      mask.innerHTML = '<div class="pe-modal" role="dialog" aria-modal="true">'
        + '<div class="pe-mh">导入<em>' + esc(nameOf(kind)) + '</em></div>'
        + '<div class="pe-scroll">'
        + '<div class="pe-sub">文件：' + esc(st.name || '')
        + '（' + mb(st.bytes) + '）'
        + (st.exported_at ? ' · 导出于 ' + esc(st.exported_at) : '') + '</div>'
        + '<div class="pe-sub" style="margin-top:8px">'
        + ((st.new_categories || []).length
            ? '会新建 <b>' + st.new_categories.length + '</b> 个品类：'
              + esc(st.new_categories.join('、'))
            : '品类都已经有了，直接合并进去，不会新建')
        + '</div>'
        + '<div class="pe-rows">'
        + (rows.length ? list : '<div class="pe-sub">包里没有可导入的内容</div>')
        + '</div>'
        + '<div class="pe-sum">' + sum + '</div>' + notes
        + '</div>'
        + '<div class="pe-mf">'
        + '<button class="pe-btn" type="button" data-pe="no">取消</button>'
        + '<button class="pe-btn primary" type="button" data-pe="yes">确认导入</button>'
        + '</div></div>';
      document.body.appendChild(mask);

      function done(v) {
        document.removeEventListener('keydown', onKey, true);
        mask.remove();
        resolve(v);
      }
      function onKey(e) {
        if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); done(false); }
        else if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); done(true); }
      }
      mask.querySelector('[data-pe="no"]').onclick = function () { done(false); };
      mask.querySelector('[data-pe="yes"]').onclick = function () { done(true); };
      mask.onclick = function (e) { if (e.target === mask) done(false); };
      document.addEventListener('keydown', onKey, true);
    });
  }

  async function importBundle(kind, onDone) {
    var n = nameOf(kind);
    var file = await pickFile();
    if (!file) return null;
    if (!/\.zip$/i.test(file.name)) {
      tip('只认 .zip 包，选错文件了', true);
      return null;
    }

    // 工程包不涉及品类对齐，保持一键导入
    if (kind === 'project') {
      var hp = makeCard('正在导入' + n + '…',
        '文件：' + file.name + '（' + mb(file.size) + '）· 上传期间别关页面');
      try {
        var rp = await postForm('/api/import/project', file);
        hp.close();
        tip(describeImport(kind, rp));
        if (typeof onDone === 'function') await onDone(rp);
        return rp;
      } catch (e) {
        hp.fail('导入失败：' + e.message);
        throw e;
      }
    }

    // 1) 上传 + 算预览，不写库
    var h = makeCard('正在读取' + n + '包…',
      '文件：' + file.name + '（' + mb(file.size) + '）· 上传期间别关页面');
    var st;
    try {
      st = await postForm('/api/import/' + kind + '/stage', file);
    } catch (e) {
      h.fail('打不开这个包：' + e.message);
      throw e;
    }
    h.close();

    // 2) 确认：会新建哪些品类、每个品类加几条
    var ok = await confirmImport(kind, st);
    if (!ok) {
      postJson('/api/import/' + kind + '/cancel', { token: st.token })
        .catch(function () {});
      tip('已取消，库里的东西一点没动');
      return null;
    }

    // 3) 用户确认后才真导入
    var h2 = makeCard('正在导入' + n + '…', '按确认的品类写入，重复的自动跳过');
    try {
      var r = await postJson('/api/import/' + kind + '/commit', { token: st.token });
      h2.close();
      tip(describeImport(kind, r));
      if (typeof onDone === 'function') await onDone(r);
      return r;
    } catch (e) {
      h2.fail('导入失败：' + e.message);
      throw e;
    }
  }

  // ---------------- 恢复上次没看完的任务
  // 切到别的页面 / 刷新 / 关掉窗口再开，进度条都还在；打完的包能直接打开所在文件夹。
  function resume() {
    var runs = lsGet(LS_RUN);
    var now = Date.now();
    Object.keys(runs).forEach(function (tid) {
      if (now - (runs[tid].t0 || 0) > 3600000) {           // 一小时后别赖着
        delete runs[tid];
        return;
      }
      if (document.getElementById('pe-t-' + tid)) return;
      var r = runs[tid];
      var h = makeCard('正在打包' + nameOf(r.kind) + '…',
        '接着上次的进度，可以继续做别的。', tid);
      watch(tid, h).then(function (result) {
        forgetRun(tid);
        rememberDone(r.kind, tid, result);
        h.onClose = function () { forgetDone(tid); };
        h.ok(r.kind, result, { resumed: true });
      }).catch(function (e) {
        forgetRun(tid);
        h.fail(e.message);
      });
    });
    lsSet(LS_RUN, runs);

    var dones = lsGet(LS_DONE);
    var list = Object.keys(dones)
      .filter(function (k) { return now - (dones[k].t0 || 0) < 86400000; })
      .map(function (k) { return dones[k]; })
      .sort(function (a, b) { return b.t0 - a.t0; })
      .slice(0, 3);
    list.forEach(function (d) {
      if (document.getElementById('pe-t-' + d.tid)) return;
      var h = makeCard('正在打包' + nameOf(d.kind) + '…', '', d.tid);
      h.onClose = function () { forgetDone(d.tid); };
      h.ok(d.kind, d.result, { resumed: true });
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', resume);
  } else {
    resume();
  }

  // ---------------- 兼容旧签名（有个别页面直接调 busy/done）
  var lastCard = null;
  function busy(title, note) {
    lastCard = makeCard(title, note || '');
    return lastCard;
  }
  function done() {
    if (lastCard) { lastCard.close(); lastCard = null; }
  }

  window.Portable = {
    exportBundle: exportBundle,
    importBundle: importBundle,
    tip: tip,
    busy: busy,
    done: done,
    mb: mb,
  };
})();
