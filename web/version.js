/* 版本号：页面右上角的小徽标 + 设置页「关于」卡片。
 *
 * 为什么用一个独立脚本而不是每个页面里写死：
 *   版本号只能有一个来源（version.py），页面写死必然有一天对不上。
 *   这里只发一次 /api/version，不碰数据库、不依赖 /api/health
 *   （health 会真去请求远端工作流接口，慢的时候要几秒）。
 *
 * 加载失败什么都不做：版本号显示不出来不影响任何功能。
 */
(function () {
  const CSS = `
    .ver-pill {
      display: inline-flex; align-items: center; height: 22px;
      padding: 0 8px; border-radius: 999px; cursor: pointer;
      font-size: 11.5px; font-family: ui-monospace, Consolas, monospace;
      color: var(--faint, #8b8b8b); border: 1px solid var(--line, #e5e5e5);
      text-decoration: none; white-space: nowrap; letter-spacing: .2px;
    }
    .ver-pill:hover { color: var(--text, #222); border-color: var(--faint, #bbb); }
    .ver-card .kv { margin: 6px 0; }
    .ver-card .mono { font-family: ui-monospace, Consolas, monospace; font-size: 12px; }
  `;

  function injectCss() {
    if (document.getElementById('verCss')) return;
    const s = document.createElement('style');
    s.id = 'verCss';
    s.textContent = CSS;
    document.head.appendChild(s);
  }

  function addPill(info) {
    // 已经有 #health 的页面，插在它前面；没有就放 topbar 末尾
    const bar = document.querySelector('.topbar');
    if (!bar || bar.querySelector('.ver-pill')) return;
    const a = document.createElement('a');
    a.className = 'ver-pill';
    a.href = '/settings#about';
    a.textContent = info.text;
    a.title = `版本 ${info.full}${info.frozen ? '（安装版）' : '（源码模式）'}\n程序目录：${info.app_dir}\n点击查看详情`;
    const health = bar.querySelector('#health');
    if (health && health.parentNode === bar) bar.insertBefore(a, health);
    else bar.appendChild(a);
  }

  function fillAbout(info) {
    // 设置页的「关于」卡片：页面自己画骨架，这里只填值
    if (!document.getElementById('verCard')) return;
    const set = (id, v) => {
      const el = document.getElementById(id);
      if (el) el.textContent = v;
    };
    set('verVersion', info.version);
    set('verBuild', info.build || '源码模式（未打包）');
    set('verMode', info.frozen ? '安装版' : '源码模式');
    set('verDir', info.app_dir);
  }

  function boot() {
    fetch('/api/version', { cache: 'no-store' })
      .then(r => (r.ok ? r.json() : null))
      .then(info => {
        if (!info || !info.version) return;
        injectCss();
        addPill(info);
        fillAbout(info);
      })
      .catch(() => {});
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
