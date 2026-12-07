/* 分类管理（共享）
 *
 * 素材库的两个页面（/library 列表、/library/upload 标注）都要能加/改/删分类，
 * 所以抽成一份：谁用谁引 /static/tagadmin.js，调 TagAdmin.open({...})。
 *
 * 用法：
 *   TagAdmin.open({
 *     tags:  S.tags,            // 当前标签列表（含 n 使用条数）
 *     axes:  S.axes,            // 维度列表 [{key,name}]
 *     axis:  "subject",         // 打开时停在哪个维度
 *     onChanged(tags, axes) {}  // 增删改之后回调，调用方据此刷新自己的状态
 *   })
 */
(function () {
  if (window.TagAdmin) return;

  const CSS = `
  .ta-mask{position:fixed;inset:0;z-index:120;display:flex;align-items:center;
    justify-content:center;padding:24px;background:rgba(24,24,20,.42)}
  .ta-mask[hidden]{display:none}
  .ta-dlg{width:min(560px,100%);max-height:82vh;display:flex;flex-direction:column;
    background:var(--panel,#fff);border-radius:12px;overflow:hidden;
    box-shadow:0 18px 50px rgba(0,0,0,.22)}
  .ta-hd{position:relative;padding:15px 46px 12px 18px;border-bottom:1px solid var(--line,#e5e4de)}
  .ta-hd b{font-size:15px}
  .ta-hd .ta-sub{display:block;margin-top:5px;font-size:12px;line-height:1.6;
    color:var(--muted,#6b6a64)}
  .ta-hd .ta-x{position:absolute;right:10px;top:9px;width:28px;height:28px;border:0;
    border-radius:6px;background:transparent;cursor:pointer;font-size:20px;line-height:1;
    color:var(--faint,#9a998f)}
  .ta-hd .ta-x:hover{background:var(--line,#e5e4de);color:var(--text,#22211e)}
  .ta-tabs{display:flex;flex-wrap:wrap;gap:6px;padding:10px 18px;
    border-bottom:1px solid var(--line,#e5e4de)}
  .ta-tabs .ta-tb{border:1px solid var(--line,#e5e4de);background:#fbfbfa;
    color:var(--muted,#6b6a64);border-radius:20px;padding:4px 12px;font:inherit;
    font-size:12.5px;cursor:pointer}
  .ta-tabs .ta-tb:hover{border-color:var(--line2,#cfcec6);color:var(--text,#22211e)}
  .ta-tabs .ta-tb.on{background:var(--accent-bg,#E6F1FB);border-color:#b9d5ec;
    color:var(--accent,#185FA5)}
  .ta-tabs .ta-gear{margin-left:auto;border-style:dashed;background:transparent}
  .ta-tabs .ta-gear.on{background:var(--accent-bg,#E6F1FB);border-style:solid;
    border-color:#b9d5ec;color:var(--accent,#185FA5)}
  .ta-row .ta-meta{flex:0 0 auto;font-size:11.5px;color:var(--faint,#9a998f)}
  .ta-list{flex:1;overflow:auto;padding:4px 18px 12px}
  .ta-row{display:flex;align-items:center;gap:8px;padding:7px 0;
    border-bottom:1px solid var(--line,#e5e4de)}
  .ta-row:last-child{border-bottom:0}
  .ta-row.dragging{opacity:.42}
  .ta-row.drop-b{box-shadow:inset 0 2px 0 var(--accent,#185FA5)}
  .ta-row.drop-a{box-shadow:inset 0 -2px 0 var(--accent,#185FA5)}
  .ta-grip{flex:0 0 auto;width:9px;height:15px;cursor:grab;user-select:none;
    background-image:radial-gradient(circle,#a5a49a 1.1px,transparent 1.3px);
    background-size:4.5px 4.5px;background-position:0 1.5px;background-repeat:repeat}
  .ta-row:hover .ta-grip{background-image:radial-gradient(circle,#7d7c73 1.1px,transparent 1.3px)}
  .ta-row .ta-nm{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .ta-row .ta-n{flex:0 0 auto;font-size:12px;color:var(--faint,#9a998f);
    font-variant-numeric:tabular-nums}
  .ta-row .ta-n.hot{color:var(--accent,#185FA5)}
  .ta-row button{flex:0 0 auto;padding:3px 9px;font-size:12px;border-radius:6px;
    border:1px solid var(--line,#e5e4de);background:#fff;color:var(--muted,#6b6a64);
    cursor:pointer;font-family:inherit}
  .ta-row button:hover{border-color:var(--line2,#cfcec6);color:var(--text,#22211e)}
  .ta-row button.rm:hover{border-color:#e8b9b9;background:var(--danger-bg,#FCEBEB);
    color:var(--danger,#A32D2D)}
  .ta-row button.rm.armed{border-color:#e0a0a0;background:var(--danger-bg,#FCEBEB);
    color:var(--danger,#A32D2D);font-weight:600}
  .ta-warn{display:flex;align-items:center;gap:10px;padding:9px 11px;margin:0 0 8px;
    background:var(--danger-bg,#FCEBEB);border:1px solid #f0c9c9;border-radius:7px;
    font-size:12px;line-height:1.55;color:var(--danger,#A32D2D)}
  .ta-warn span{flex:1;min-width:0}
  .ta-warn button{flex:0 0 auto;padding:4px 11px;font-size:12px;border-radius:6px;
    border:1px solid #e0b4b4;background:#fff;color:var(--danger,#A32D2D);cursor:pointer;
    font-family:inherit}
  .ta-warn button:hover{background:#fff6f6}
  .ta-warn button.go{background:var(--danger,#A32D2D);border-color:var(--danger,#A32D2D);
    color:#fff;font-weight:600}
  .ta-warn button.go:hover{background:#8d2424}
  .ta-edit{flex:1;min-width:0;padding:3px 8px;border:1px solid var(--accent,#185FA5);
    border-radius:5px;font:inherit;font-size:13px;background:#fff;outline:none}
  .ta-list .ta-none{padding:22px 0;text-align:center;font-size:13px;color:var(--faint,#9a998f)}
  .ta-add{display:flex;gap:8px;padding:12px 18px;border-top:1px solid var(--line,#e5e4de);
    background:#fbfbfa}
  .ta-add input{flex:1;min-width:0;padding:7px 10px;border:1px solid var(--line,#e5e4de);
    border-radius:7px;font:inherit;font-size:13px;background:#fff}`;

  const HTML = `
  <div class="ta-mask" id="taMask" hidden>
    <div class="ta-dlg">
      <div class="ta-hd">
        <b id="taTitle">分类管理</b>
        <button class="ta-x" id="taClose" title="关闭">×</button>
        <span class="ta-sub" id="taSub"></span>
      </div>
      <div class="ta-tabs" id="taTabs"></div>
      <div class="ta-list" id="taList"></div>
      <div class="ta-add">
        <input id="taNew" placeholder="新分类名，回车即添加">
        <button class="btn small primary" id="taAddBtn">添加</button>
      </div>
    </div>
  </div>`;

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  // lib：'mat' 素材库 / 'ai' ai库。两边的标签和维度是两套，接口都按它分开取。
  let st = { tags: [], axes: [], axis: "subject", mode: "tags", lib: "mat",
             onChanged: null, mounted: false };
  let armedDel = "";        // 已经点过「删除」、正在等确认的 tid
  let armedAxis = "";       // 维度模式下等确认的 axis key
  let dragTid = "";         // 正在拖的分类
  let dragAKey = "";        // 正在拖的维度

  // 和后端 list_tags 的排序保持一致：手动 sort 优先，同序按名字
  function rowsOf(axis) {
    return st.tags.filter((t) => t.axis === axis)
      .sort((a, b) => ((a.sort || 0) - (b.sort || 0))
        || String(a.name).localeCompare(String(b.name), "zh"));
  }

  function inject() {
    if (st.mounted) return;
    const style = document.createElement("style");
    style.textContent = CSS;
    document.head.appendChild(style);
    const box = document.createElement("div");
    box.innerHTML = HTML;
    document.body.appendChild(box.firstElementChild);
    st.mounted = true;

    document.getElementById("taClose").onclick = close;
    document.getElementById("taMask").onclick = (e) => {
      if (e.target.id === "taMask") close();
    };
    document.getElementById("taAddBtn").onclick = addItem;
    document.getElementById("taNew").onkeydown = (e) => {
      if (e.key === "Enter") { e.preventDefault(); addItem(); }
    };
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !document.getElementById("taMask").hidden) close();
    });
  }

  function close() {
    const m = document.getElementById("taMask");
    if (m) m.hidden = true;
    armedDel = "";
  }

  async function refetch() {
    const r = await fetch("/api/library/tags?lib=" + encodeURIComponent(st.lib));
    if (!r.ok) return;
    const t = await r.json();
    st.tags = t.tags || [];
    st.axes = t.axes || [];
    if (!st.axes.some((a) => a.key === st.axis)) {
      st.axis = (st.axes[0] || {}).key || "";
    }
    if (st.onChanged) st.onChanged(st.tags, st.axes);
  }

  const SUB_TAGS = "改名会立刻同步到所有已用它标注的素材。拖动行首的点阵可以调顺序。"
    + "删除会把素材上的这个标注一起解绑（素材本身不会删）。";
  const SUB_AXES = "这些是素材标签的大类型。可以自己加（比如「光线」「场景」），"
    + "拖动行首的点阵调顺序，也可以用不上的删掉。删掉一个维度会连它下面的分类一起删。";

  function render() {
    const tabs = document.getElementById("taTabs");
    const list = document.getElementById("taList");
    if (!tabs || !list) return;

    const axesMode = st.mode === "axes";
    document.getElementById("taTitle").textContent = axesMode ? "维度管理" : "分类管理";
    document.getElementById("taSub").textContent = axesMode ? SUB_AXES : SUB_TAGS;
    const newInp = document.getElementById("taNew");
    newInp.placeholder = axesMode ? "新维度名，比如 光线 / 场景，回车即添加"
      : "新分类名，回车即添加";
    document.getElementById("taAddBtn").textContent = axesMode ? "加维度" : "添加";

    tabs.innerHTML = st.axes.map((a) => `
      <button class="ta-tb ${!axesMode && a.key === st.axis ? "on" : ""}" data-tax="${esc(a.key)}">${esc(a.name)}</button>`
    ).join("") + `<button class="ta-tb ta-gear ${axesMode ? "on" : ""}" data-axes="1"
      title="增加 / 删除 / 重排大类型">⚙ 管理维度</button>`;

    tabs.onclick = (e) => {
      if (e.target.closest("[data-axes]")) {
        st.mode = st.mode === "axes" ? "tags" : "axes";
        armedDel = ""; armedAxis = "";
        render();
        return;
      }
      const tb = e.target.closest("[data-tax]");
      if (tb) { st.mode = "tags"; st.axis = tb.dataset.tax; armedDel = ""; render(); }
    };

    if (axesMode) { renderAxes(list); return; }

    const rows = rowsOf(st.axis);

    list.innerHTML = rows.length ? rows.map((t) => `
      <div class="ta-row" data-tid="${esc(t.id)}" draggable="true">
        <span class="ta-grip" title="拖动调整顺序"></span>
        <span class="ta-nm" title="${esc(t.name)}">${esc(t.name)}</span>
        <span class="ta-n ${t.n ? "hot" : ""}">${t.n || 0} 条</span>
        <button data-trn="${esc(t.id)}">改名</button>
        <button class="rm ${armedDel === t.id ? "armed" : ""}" data-trm="${esc(t.id)}">${armedDel === t.id ? "待确认" : "删除"}</button>
      </div>
      ${armedDel === t.id ? `
      <div class="ta-warn" data-warn="${esc(t.id)}">
        <span>${t.n
          ? `「${esc(t.name)}」下还有 <b>${t.n}</b> 条素材在用。删除后这 ${t.n} 条素材会一起失去这个标注（素材本身不删，秒数和画面都不动）。`
          : `「${esc(t.name)}」还没有素材在用，确定删掉这个分类？`}</span>
        <button data-cancel="${esc(t.id)}">取消</button>
        <button class="go" data-confirm="${esc(t.id)}">仍然删除</button>
      </div>` : ""}`).join("") : '<div class="ta-none">这个维度下还没有分类，在下面加一个</div>';

    // 用事件委托，行内的 DOM 被重建也不会丢绑定
    list.onclick = (e) => {
      const rn = e.target.closest("[data-trn]");
      if (rn) { startRename(rn.dataset.trn); return; }
      const rm = e.target.closest("[data-trm]");
      if (rm) { armDelete(rm.dataset.trm); return; }
      const cxl = e.target.closest("[data-cancel]");
      if (cxl) { armedDel = ""; render(); return; }
      const ok = e.target.closest("[data-confirm]");
      if (ok) { const id = ok.dataset.confirm; armedDel = ""; doDelete(id); return; }
    };
    bindSortable(list, {
      rowSel: "[data-tid]", attr: "tid",
      keys: () => rowsOf(st.axis).map((t) => t.id),
      commit: async (ids) => {
        // 先把本地 sort 排好，界面立刻响应；存不上再回滚成服务端的顺序
        ids.forEach((id, k) => {
          const t = st.tags.find((x) => x.id === id);
          if (t) t.sort = (k + 1) * 10;
        });
        render();
        const r = await fetch("/api/library/tags/order", {
          method: "PATCH", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ axis: st.axis, ids }),
        });
        if (!r.ok) { toastMsg("顺序没保存上"); await refetch(); render(); }
      },
    });
  }

  // 维度管理模式：一行一个维度，可以改名、删（连带下面分类）、拖动换位
  function renderAxes(list) {
    list.innerHTML = st.axes.map((a) => {
      const warn = armedAxis === a.key;
      return `<div class="ta-row" data-akey="${esc(a.key)}" draggable="true">
        <span class="ta-grip" title="拖动调整顺序"></span>
        <span class="ta-nm" title="${esc(a.name)}">${esc(a.name)}</span>
        <span class="ta-meta">${a.n_tags || 0} 分类 · ${a.n_used || 0} 条</span>
        <button data-arn="${esc(a.key)}">改名</button>
        <button class="rm ${warn ? "armed" : ""}" data-adel="${esc(a.key)}">${warn ? "待确认" : "删除"}</button>
      </div>
      ${warn ? `
      <div class="ta-warn" data-awarn="${esc(a.key)}">
        <span>删掉「${esc(a.name)}」会连它下面 <b>${a.n_tags || 0}</b> 个分类一起删，
          <b>${a.n_used || 0}</b> 条素材上的标注会解除（素材本身不删，秒数和画面都不动）。
          ${a.hint ? `<br><span style="opacity:.85">${esc(a.hint)}</span>` : ""}</span>
        <button data-acancel="${esc(a.key)}">取消</button>
        <button class="go" data-aconfirm="${esc(a.key)}">仍然删除</button>
      </div>` : ""}`;
    }).join("") || '<div class="ta-none">还没有维度，在下面加一个</div>';

    list.onclick = (e) => {
      const rn = e.target.closest("[data-arn]");
      if (rn) { startAxisRename(rn.dataset.arn); return; }
      const rm = e.target.closest("[data-adel]");
      if (rm) { armedAxis = rm.dataset.adel; render(); return; }
      const cxl = e.target.closest("[data-acancel]");
      if (cxl) { armedAxis = ""; render(); return; }
      const ok = e.target.closest("[data-aconfirm]");
      if (ok) { const k = ok.dataset.aconfirm; armedAxis = ""; doDeleteAxis(k); return; }
    };
    bindSortable(list, {
      rowSel: "[data-akey]", attr: "akey",
      keys: () => st.axes.map((a) => a.key),
      commit: async (keys) => {
        st.axes = keys.map((k) => st.axes.find((a) => a.key === k)).filter(Boolean);
        render();
        const r = await fetch("/api/library/axes/order", {
          method: "PATCH", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ keys }),
        });
        if (!r.ok) { toastMsg("顺序没保存上"); await refetch(); render(); }
      },
    });
  }

  // 拖动排序（分类和维度共用一套）
  //
  // 早先只把「命中某一行」当有效落点：拖到行间缝隙、删除确认条、列表空白处时
  // 不 preventDefault，浏览器认为这里放不下，松手就白拖。新加的维度总在最后一行，
  // 要往前拖必然跨好几行，最容易掉进缝隙 —— 所以「新加维度之后」感觉最明显。
  // 现在整块列表都是放置区，用鼠标 Y 落在行的上半/下半决定插到前面还是后面，
  // 并在目标行上描一条蓝线预览，松手前就能看清会插到哪。
  function bindSortable(list, opts) {
    list._sort = opts;            // 每次 render 换一份取数 / 提交方式
    if (list._sortBound) return;
    list._sortBound = true;

    let dragEl = null;
    let place = null;

    const rows = () => [...list.querySelectorAll(list._sort.rowSel)]
      .filter((r) => r !== dragEl);

    const calcPlace = (y) => {
      const rs = rows();
      for (const r of rs) {
        const b = r.getBoundingClientRect();
        if (y < b.top + b.height / 2) return { before: true, row: r };
      }
      return { before: false, row: rs[rs.length - 1] || null };
    };

    const paint = (p) => {
      list.querySelectorAll(".ta-row").forEach((x) => x.classList.remove("drop-b", "drop-a"));
      if (p && p.row) p.row.classList.add(p.before ? "drop-b" : "drop-a");
    };

    const clean = () => {
      dragEl = null;
      place = null;
      list.querySelectorAll(".ta-row").forEach((x) =>
        x.classList.remove("dragging", "drop-b", "drop-a"));
    };

    list.addEventListener("dragstart", (e) => {
      const row = e.target.closest(list._sort.rowSel);
      // 从按钮/输入框上起手不算拖动，否则点「改名」手一抖整行就跟着走了
      if (!row || e.target.closest("button,input")) { e.preventDefault(); return; }
      dragEl = row;
      row.classList.add("dragging");
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = "move";
        try { e.dataTransfer.setData("text/plain", "x"); } catch (_) { /* 忽略 */ }
      }
    });

    list.addEventListener("dragover", (e) => {
      if (!dragEl) return;
      e.preventDefault();           // 整个列表都能放，不再要求精确命中某一行
      if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
      place = calcPlace(e.clientY);
      paint(place);
    });

    list.addEventListener("dragleave", (e) => {
      if (!list.contains(e.relatedTarget)) { place = null; paint(null); }
    });

    list.addEventListener("dragend", clean);

    list.addEventListener("drop", async (e) => {
      if (!dragEl) return;
      e.preventDefault();
      // 落手时按最终鼠标位置重算：拖动过程中列表若自动滚动过，旧 place 已经偏了
      const p = e.clientY ? calcPlace(e.clientY) : (place || calcPlace(0));
      const from = dragEl.dataset[list._sort.attr];
      // 先摘出来再按「插到目标前/后」算位置，避免往下拖时偏一位
      const keys = list._sort.keys().filter((k) => k !== from);
      let idx = keys.length;
      if (p.row) {
        const ti = keys.indexOf(p.row.dataset[list._sort.attr]);
        if (ti >= 0) idx = p.before ? ti : ti + 1;
      }
      keys.splice(idx, 0, from);
      clean();
      await list._sort.commit(keys);
    });
  }

  async function addItem() {
    if (st.mode === "axes") return addAxis();
    return addTag();
  }

  async function addAxis() {
    const inp = document.getElementById("taNew");
    const name = (inp.value || "").trim();
    if (!name) { inp.focus(); return; }
    if (st.axes.some((a) => a.name === name)) {
      toastMsg(`已经有「${name}」这个维度了`);
      return;
    }
    const r = await fetch("/api/library/axes", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, lib: st.lib }),
    });
    if (!r.ok) {
      let msg = "添加失败";
      try { msg = (await r.json()).detail || msg; } catch (_) { /* 忽略 */ }
      toastMsg(msg);
      return;
    }
    inp.value = "";
    await refetch();
    render();
    inp.focus();
  }

  // 维度改名：行内编辑，和分类改名同一套手感
  function startAxisRename(key) {
    const row = document.querySelector(`.ta-row[data-akey="${key}"]`);
    const a = st.axes.find((x) => x.key === key);
    if (!row || !a) return;
    const nm = row.querySelector(".ta-nm");
    if (!nm) return;
    nm.outerHTML = `<input class="ta-edit" data-aedit="${esc(key)}" value="${esc(a.name)}">`;
    const inp = row.querySelector(".ta-edit");
    inp.focus();
    inp.select();
    let done = false;
    inp.onkeydown = (e) => {
      if (e.key === "Enter") { e.preventDefault(); done = true; commitAxisRename(key, inp.value, a); }
      else if (e.key === "Escape") { e.preventDefault(); done = true; render(); }
    };
    inp.onblur = () => {
      if (done) return;
      done = true;
      setTimeout(() => { if (document.contains(inp)) render(); }, 100);
    };
  }

  async function commitAxisRename(key, raw, old) {
    const v = String(raw || "").trim();
    if (!v || v === old.name) { render(); return; }
    if (st.axes.some((x) => x.name === v && x.key !== key)) {
      toastMsg(`已经有「${v}」这个维度了`);
      render();
      return;
    }
    const r = await fetch(`/api/library/axes/${encodeURIComponent(key)}`, {
      method: "PATCH", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: v }),
    });
    if (!r.ok) {
      let msg = "改名失败";
      try { msg = (await r.json()).detail || msg; } catch (_) { /* 忽略 */ }
      toastMsg(msg); render(); return;
    }
    await refetch();
    render();
  }

  async function doDeleteAxis(key) {
    const a = st.axes.find((x) => x.key === key);
    if (!a) return;
    const r = await fetch(`/api/library/axes/${encodeURIComponent(key)}?confirm=1`,
      { method: "DELETE" });
    if (!r.ok) {
      let msg = "删除失败";
      try { msg = (await r.json()).detail || msg; } catch (_) { /* 忽略 */ }
      toastMsg(msg); render(); return;
    }
    let res = {};
    try { res = (await r.json()).removed || {}; } catch (_) { /* 忽略 */ }
    // 删的正好是当前停在的那个维度 → 退回第一个
    if (st.axis === key) st.axis = "subject";
    await refetch();
    if (!st.axes.some((x) => x.key === st.axis)) st.axis = (st.axes[0] || {}).key || "";
    render();
    const n = res.unlinked || 0;
    toastMsg(n ? `已删除「${a.name}」，${n} 条素材的标注已解除`
      : `已删除「${a.name}」`);
  }

  async function addTag() {
    const inp = document.getElementById("taNew");
    const name = (inp.value || "").trim();
    if (!name) { inp.focus(); return; }
    if (st.tags.some((t) => t.axis === st.axis && t.name === name)) {
      toastMsg(`「${name}」在这个维度下已经有了`);
      return;
    }
    // 别把维度名本身当标签：描述是拿标签拼的，会出现「工艺 · 磨浆」这种重复
    const ax = st.axes.find((a) => a.key === st.axis);
    if (ax && name === ax.name) {
      toastMsg(`「${ax.name}」是这个维度的名字，标签写具体点，比如「磨浆」`);
      return;
    }
    const r = await fetch("/api/library/tags", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ axis: st.axis, name, lib: st.lib }),
    });
    if (!r.ok) {
      let msg = "添加失败";
      try { msg = (await r.json()).detail || msg; } catch (_) { /* 忽略 */ }
      toastMsg(msg);
      return;
    }
    inp.value = "";
    await refetch();
    render();
    inp.focus();
  }

  // 改名直接在这一行里改，不弹 prompt（原生对话框又丑又容易被浏览器拦）
  function startRename(tid) {
    const row = document.querySelector(`.ta-row[data-tid="${tid}"]`);
    const t = st.tags.find((x) => x.id === tid);
    if (!row || !t) return;
    const nm = row.querySelector(".ta-nm");
    if (!nm) return;
    nm.outerHTML = `<input class="ta-edit" data-edit="${esc(tid)}" value="${esc(t.name)}">`;
    const inp = row.querySelector(".ta-edit");
    inp.focus();
    inp.select();
    let done = false;
    inp.onkeydown = (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        done = true;
        commitRename(tid, inp.value, t);
      } else if (e.key === "Escape") {
        e.preventDefault();
        done = true;
        render();
      }
    };
    inp.onblur = () => {
      if (done) return;
      done = true;
      setTimeout(() => { if (document.contains(inp)) render(); }, 100);
    };
  }

  async function commitRename(tid, raw, old) {
    const v = String(raw || "").trim();
    if (!v || v === old.name) { render(); return; }
    if (st.tags.some((x) => x.axis === old.axis && x.name === v)) {
      toastMsg(`「${v}」已经有了`);
      render();
      return;
    }
    const r = await fetch(`/api/library/tags/${tid}`, {
      method: "PATCH", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: v }),
    });
    if (!r.ok) { toastMsg("改名失败"); render(); return; }
    await refetch();
    render();
  }

  // 删除分两步：先亮出「有多少素材在用」的提示条，点「仍然删除」才真删
  function armDelete(tid) {
    armedDel = tid;
    render();
    const warn = document.querySelector(`.ta-warn[data-warn="${tid}"]`);
    if (warn) warn.scrollIntoView({ block: "nearest" });
  }

  async function doDelete(tid) {
    const t = st.tags.find((x) => x.id === tid);
    if (!t) return;
    const r = await fetch(`/api/library/tags/${tid}`, { method: "DELETE" });
    if (!r.ok) { toastMsg("删除失败"); render(); return; }
    let n = 0;
    try { n = (await r.json()).unlinked || 0; } catch (_) { /* 老接口没这个字段 */ }
    await refetch();
    render();
    toastMsg(n ? `已删除「${t.name}」，${n} 条素材的标注已解除` : `已删除「${t.name}」`);
  }

  // 轻提示：不用 alert（会打断操作）
  function toastMsg(msg) {
    let el = document.getElementById("taToast");
    if (!el) {
      el = document.createElement("div");
      el.id = "taToast";
      el.style.cssText = "position:fixed;left:50%;bottom:64px;transform:translateX(-50%);" +
        "z-index:200;background:#2a2a24;color:#fff;padding:8px 16px;border-radius:8px;" +
        "font-size:13px;opacity:0;transition:opacity .18s;pointer-events:none";
      document.body.appendChild(el);
    }
    el.textContent = msg;
    el.style.opacity = "1";
    clearTimeout(el._t);
    el._t = setTimeout(() => { el.style.opacity = "0"; }, 1800);
  }

  window.TagAdmin = {
    open(opts) {
      inject();
      st.tags = (opts && opts.tags) || st.tags;
      st.axes = (opts && opts.axes) || st.axes;
      st.axis = (opts && opts.axis) || "subject";
      st.mode = (opts && opts.mode) || "tags";
      st.lib = (opts && opts.lib) === "ai" ? "ai" : "mat";
      if (!st.axes.some((a) => a.key === st.axis)) {
        st.axis = (st.axes[0] || {}).key || "";
      }
      armedDel = "";
      armedAxis = "";
      st.onChanged = (opts && opts.onChanged) || null;
      const m = document.getElementById("taMask");
      m.hidden = false;
      render();
      const inp = document.getElementById("taNew");
      inp.value = "";
      setTimeout(() => inp.focus(), 30);
    },
    close,
  };
})();
