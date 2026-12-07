/* 提示词对照浮层
 *
 * 一条 AI 出画面任务会存两版提示词：
 *   orig —— 你自己写（或按分镜起稿）的那版，AI 优化之前
 *   used —— 真正提交给模型的那版，H3 官方格式，写在 <Picture 1> 这套写法里
 * 抽卡不满意时，要能一眼看出是「原话没说清」还是「优化把你意思改歪了」，
 * 所以两版并排摆，各自能复制，原稿还能一键拿回去重开弹窗改。
 *
 * 分镜页的「AI 出画面任务」面板和任务页都用它，所以单独放一份，
 * 不要复制成两份代码（改一边忘另一边是这类小工具的经典死法）。
 */
(function () {
  if (window.PromptView) return;

  const CSS = `
  .pv-bg{position:fixed;inset:0;background:rgba(30,30,28,.42);z-index:200;
    display:flex;align-items:center;justify-content:center;padding:20px}
  .pv-card{background:var(--panel);border-radius:12px;width:1040px;max-width:100%;
    max-height:88vh;display:flex;flex-direction:column;padding:16px 18px 14px;
    box-shadow:0 14px 44px rgba(0,0,0,.2)}
  .pv-head{display:flex;align-items:baseline;gap:10px;padding-right:30px}
  .pv-head h2{font-size:15px;margin:0}
  .pv-head .pv-who{font-size:12px;color:var(--faint)}
  .pv-x{position:absolute;top:10px;right:10px;width:26px;height:26px;border:1px solid transparent;
    border-radius:6px;background:transparent;color:var(--faint);font-size:17px;line-height:1;
    font-family:inherit;cursor:pointer}
  .pv-x:hover{background:#f1f1ec;border-color:var(--line);color:var(--text)}
  .pv-card{position:relative}
  .pv-body{flex:1;min-height:0;overflow:auto;margin-top:10px;padding-right:2px}
  .pv-blk{border:1px solid var(--line);border-radius:8px;margin-bottom:10px;background:#fff}
  .pv-blk:last-child{margin-bottom:0}
  .pv-bh{display:flex;align-items:center;gap:8px;padding:7px 10px;border-bottom:1px solid var(--line);
    background:#fbfaf7;border-radius:8px 8px 0 0}
  .pv-bh .lb{font-size:12.5px;font-weight:600;color:var(--text)}
  .pv-bh .tg{font-size:10.5px;color:var(--muted);border:1px solid var(--line);border-radius:999px;
    padding:1px 7px;background:#fff}
  .pv-bh .tg.opt{color:var(--accent);border-color:#c9ddf0;background:var(--accent-bg)}
  .pv-bh .n{font-size:11px;color:var(--faint);font-variant-numeric:tabular-nums}
  .pv-bh .sp{flex:1}
  .pv-tx{padding:10px 12px;font:12.5px/1.85 inherit;color:var(--text);
    white-space:pre-wrap;word-break:break-word;max-height:34vh;overflow:auto}
  .pv-tx.mono{font-family:inherit}
  .pv-empty{padding:14px 12px;font-size:12px;color:var(--faint);line-height:1.7}
  .pv-foot{display:flex;gap:8px;align-items:center;padding-top:12px;margin-top:2px;
    border-top:1px solid var(--line)}
  .pv-foot .sp{flex:1}
  .pv-foot .pv-tip{font-size:11.5px;color:var(--faint)}
  .pv-btn{padding:6px 12px;border:1px solid var(--line);border-radius:6px;background:#fff;
    color:var(--text);font:12.5px inherit;cursor:pointer}
  .pv-btn:hover{border-color:var(--line2);background:#faf9f6}
  .pv-btn.primary{background:var(--accent);border-color:var(--accent);color:#fff}
  .pv-btn.primary:hover{filter:brightness(1.06)}
  .pv-btn.mini{padding:2px 8px;font-size:11.5px}
  .pv-btn:disabled{opacity:.6;cursor:default}
  `;

  function injectCSS() {
    if (document.getElementById("pvCSS")) return;
    const s = document.createElement("style");
    s.id = "pvCSS";
    s.textContent = CSS;
    document.head.appendChild(s);
  }

  // 两版都原文照搬，不做任何「<Subject 1> → @图像1」的反解。
  // 这两套写法在 H3 里分工不同（<Subject N> 是主体定义，<Picture N> 是第 N 张图本身，
  // Image N 只在定义句里指图），硬换会毁掉定义句，也会让对照失去意义——
  // 这一块的价值就在于它跟你写的那版为什么会不一样。

  function copyText(text, btn) {
    const done = (ok) => {
      if (!btn) return;
      const old = btn.textContent;
      btn.textContent = ok ? "已复制" : "复制失败";
      btn.disabled = true;
      setTimeout(() => { btn.textContent = old; btn.disabled = false; }, 1400);
    };
    const fallback = () => {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.cssText = "position:fixed;left:-9999px;top:0";
      document.body.appendChild(ta);
      ta.select();
      let ok = false;
      try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
      ta.remove();
      done(ok);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(() => done(true), fallback);
    } else {
      fallback();
    }
  }

  function block(label, tag, text, extraClass) {
    const blk = document.createElement("div");
    blk.className = "pv-blk";

    const head = document.createElement("div");
    head.className = "pv-bh";
    const lb = document.createElement("span");
    lb.className = "lb";
    lb.textContent = label;
    head.appendChild(lb);
    if (tag) {
      const tg = document.createElement("span");
      tg.className = "tg" + (extraClass ? " " + extraClass : "");
      tg.textContent = tag;
      head.appendChild(tg);
    }
    const n = document.createElement("span");
    n.className = "n";
    n.textContent = text ? text.length + " 字" : "";
    head.appendChild(n);
    const sp = document.createElement("span");
    sp.className = "sp";
    head.appendChild(sp);
    if (text) {
      const btn = document.createElement("button");
      btn.className = "pv-btn mini";
      btn.type = "button";
      btn.textContent = "复制";
      btn.onclick = () => copyText(text, btn);
      head.appendChild(btn);
    }
    blk.appendChild(head);

    const body = document.createElement("div");
    if (text) {
      body.className = "pv-tx";
      body.textContent = text;          // 提示词里常有 <Subject 1>，必须按文本塞
    } else {
      body.className = "pv-empty";
      body.textContent = "这条任务没留下这一版（旧版本提交的任务只存了一份提示词）。";
    }
    blk.appendChild(body);
    return blk;
  }

  /**
   * opts = {
   *   title, subtitle,          // 「AI 生成这个镜头」 / 「PJ-… · S03」
   *   orig, used,               // 两版文本，used 是平台写法，这里会反解成 @图像N
   *   optimized,                // 这次提交前有没有走 AI 优化
   *   onUseOrig, onUseUsed      // 给了就出对应按钮
   * }
   */
  function show(opts) {
    injectCSS();
    const o = opts || {};
    const old = document.getElementById("pv");
    if (old) old.remove();

    const used = String(o.used || "");
    const orig = String(o.orig || "");

    const bg = document.createElement("div");
    bg.id = "pv";
    bg.className = "pv-bg";

    const card = document.createElement("div");
    card.className = "pv-card";

    const x = document.createElement("button");
    x.className = "pv-x";
    x.type = "button";
    x.title = "关闭";
    x.textContent = "×";
    card.appendChild(x);

    const head = document.createElement("div");
    head.className = "pv-head";
    const h = document.createElement("h2");
    h.textContent = o.title || "这次用的提示词";
    head.appendChild(h);
    if (o.subtitle) {
      const who = document.createElement("span");
      who.className = "pv-who";
      who.textContent = o.subtitle;
      head.appendChild(who);
    }
    card.appendChild(head);

    const body = document.createElement("div");
    body.className = "pv-body";

    // 原稿在上、提交版在下：从上往下读就是「我写的 → 它变成了什么」
    body.appendChild(block("你写的", "AI 优化前", orig, ""));
    body.appendChild(block("提交给模型的", orig && used !== orig ? "优化后" : "直接提交",
                           used, orig && used !== orig ? "opt" : ""));
    card.appendChild(body);

    const foot = document.createElement("div");
    foot.className = "pv-foot";
    const tip = document.createElement("span");
    tip.className = "pv-tip";
    tip.textContent = orig && used !== orig
      ? "两版不一样：不满意先看原稿有没有说清，再看优化有没有写歪。"
      : "这次没走 AI 优化，提交的就是你写的这版。";
    foot.appendChild(tip);
    const sp = document.createElement("span");
    sp.className = "sp";
    foot.appendChild(sp);

    const close = () => {
      bg.remove();
      document.removeEventListener("keydown", onKey);
    };
    const onKey = (e) => { if (e.key === "Escape") close(); };

    if (o.onUseOrig && orig) {
      const b = document.createElement("button");
      b.className = "pv-btn";
      b.type = "button";
      b.textContent = "用原稿再改一版";
      b.title = "带着你写的这一版打开生成弹窗，改两句再抽";
      b.onclick = () => { close(); o.onUseOrig(); };
      foot.appendChild(b);
    }
    if (o.onUseUsed) {
      const b = document.createElement("button");
      b.className = "pv-btn";
      b.type = "button";
      b.textContent = "用提交版再改一版";
      b.title = "带着实际提交的那版打开生成弹窗";
      b.onclick = () => { close(); o.onUseUsed(); };
      foot.appendChild(b);
    }
    const ok = document.createElement("button");
    ok.className = "pv-btn primary";
    ok.type = "button";
    ok.textContent = "知道了";
    ok.onclick = close;
    foot.appendChild(ok);
    card.appendChild(foot);

    bg.appendChild(card);
    bg.onclick = (e) => { if (e.target === bg) close(); };
    x.onclick = close;
    document.addEventListener("keydown", onKey);
    document.body.appendChild(bg);
  }

  window.PromptView = { show };
})();
