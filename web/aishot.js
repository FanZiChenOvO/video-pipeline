/* AI 生成镜头（分镜页专用）
 *
 * 一次生成要回答三个问题：用哪个工作流、喂什么素材、提示词怎么写。
 * 所以弹窗不是"一个按钮 + 一段提示词"，而是照工作流的参数表长出来的表单：
 * 选工作流 → 后端读出它要哪些输入 → 该给图的给图、该给音频的给音频。
 *
 * 提示词按 MiniMax H3 的三套写法分版本（文生 / 图生 / 多参考 / 数字人），
 * 选谁用谁的版本；用户手改过就不再覆盖。
 */
(function () {
  if (window.AiShot) return;

  const CSS = `
  .ai-modal{position:relative;width:980px;max-height:88vh;display:flex;flex-direction:column;overflow:hidden}
  .ai-modal h2{padding-right:34px}
  /* 右上角 ×：不点它就不关，点背景不再关窗（拖素材时手滑出去太容易误关） */
  .ai-x{position:absolute;top:10px;right:10px;width:26px;height:26px;z-index:3;
    border:1px solid transparent;border-radius:6px;background:transparent;
    color:var(--faint);font-size:17px;line-height:1;font-family:inherit;cursor:pointer}
  .ai-x:hover{background:#f1f1ec;border-color:var(--line);color:var(--text)}
  .ai-scroll{flex:1;min-height:0;overflow:auto;padding-right:4px}
  .ai-foot{flex:0 0 auto;display:flex;justify-content:flex-end;gap:8px;
    margin-top:12px;padding-top:12px;border-top:1px solid var(--line)}
  .aif{margin:13px 0}
  .aif-t{font-size:12.5px;font-weight:600;margin-bottom:6px;color:var(--text)}
  .aif-s{font-size:11.5px;color:var(--faint);line-height:1.65;font-weight:400}
  .aif-in{width:100%;padding:7px 9px;border:1px solid var(--line);border-radius:6px;
    font:inherit;font-size:13px;background:#fff;box-sizing:border-box}
  /* 工作流：下拉太长了，收藏的钉在最上面，右侧一颗星就地收藏 */
  .aif-wf{display:flex;gap:6px;align-items:center}
  .aif-wf select{flex:1;min-width:0}
  .aif-fav{flex:0 0 auto;width:34px;height:32px;border:1px solid var(--line);background:#fff;
    border-radius:6px;cursor:pointer;font-size:15px;line-height:1;color:#B9B4A6;
    font-family:inherit;padding:0}
  .aif-fav:hover{border-color:#E8D4AE;color:#C08A22}
  .aif-fav.on{color:#C08A22;border-color:#E8D4AE;background:#FDF8EE}
  /* 多路素材（3 段音频 / 3 段视频）：一行一路，带自己的开关 */
  .aif-mrow{display:flex;align-items:center;gap:8px;padding:6px 8px;border:1px solid var(--line);
    border-radius:6px;background:#fff;margin-bottom:6px;flex-wrap:wrap}
  .aif-mrow .lb{flex:0 0 52px;font-size:12px;color:var(--muted);white-space:nowrap}
  .aif-mrow select{flex:1;min-width:0}
  .aif-mrow .n{flex:1;min-width:0;font-size:12px;color:var(--faint);
    overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .aif-mrow.off{background:#fbfaf7}
  .aif-en{display:flex;align-items:center;gap:4px;font-size:11.5px;color:var(--faint);white-space:nowrap}
  .aif-prompt{width:100%;padding:9px 10px;border:1px solid var(--line);border-radius:6px;
    font:12.5px/1.75 inherit;background:#fff;resize:vertical;box-sizing:border-box;
    color:var(--text)}
  .aif-rows{display:grid;grid-template-columns:1fr 1fr;gap:8px 12px;margin-top:8px}
  .aif-row{display:flex;align-items:center;gap:8px;font-size:12px}
  .aif-row span{flex:0 0 74px;color:var(--muted)}
  .aif-more summary{cursor:pointer;font-size:12px;color:var(--muted);padding:6px 0}
  .aif-row span{flex:0 0 84px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .aif-row select,.aif-row input{flex:1;min-width:0}
  .aif-note{font-size:11.5px;color:var(--faint);line-height:1.7;margin:2px 0 8px}
  .aif-vsel{display:flex;gap:9px;align-items:center;border:1px solid var(--line);border-radius:7px;
    padding:6px;background:#fff}
  .aif-vsel .th{flex:0 0 64px;height:48px;border-radius:5px;background:#f0efea center/cover no-repeat}
  .aif-vsel video.th{object-fit:cover;background:#000;display:block}
  .aif-vsel .meta{flex:1;min-width:0}
  .aif-vsel .n{font-size:12.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .aif-vsel .s{font-size:11px;color:var(--faint)}
  /* 参考视频预览：选好/上传后就在下面放着，能直接播、能拖进度 */
  .aif-vprev{display:block;width:100%;max-height:200px;margin-top:8px;border-radius:7px;
    background:#000;object-fit:contain}
  /* 参考音频预览：传完就在下面，点一下就能听 */
  .aif-aplay{display:block;width:100%;height:32px;margin-top:7px}
  .aif-vpick{border:1px solid var(--line);border-radius:7px;padding:8px;margin-top:8px;background:#fbfaf7}
  .aif-vpick .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(112px,1fr));gap:8px;margin-top:8px;
    max-height:230px;overflow:auto}
  .aif-vpick .it{border:1px solid var(--line);border-radius:6px;overflow:hidden;cursor:pointer;
    background:#fff}
  .aif-vpick .it:hover{border-color:var(--accent,#185FA5)}
  .aif-vpick .it .th{height:52px;background:#f0efea center/cover no-repeat}
  .aif-vpick .it .n{font-size:10.5px;padding:3px 5px;color:var(--muted);white-space:nowrap;
    overflow:hidden;text-overflow:ellipsis}
  .aif-vpick .it .d{font-size:10px;padding:0 5px 3px;color:var(--faint)}
  .aif-msg{font-size:12.5px;padding:9px 11px;border-radius:6px;background:#f5f5f2;
    color:var(--muted);margin-top:12px;line-height:1.6}
  .aif-msg.err{background:var(--danger-bg,#FCEBEB);color:var(--danger,#A32D2D)}
  .aif-msg.ok{background:#eaf3e6;color:#2e6b34}
  .aif-pbar{margin-top:12px}
  .aif-pbar .bar{height:6px;background:#eceae4;border-radius:3px;overflow:hidden}
  .aif-pbar .bar i{display:block;height:100%;width:2%;background:var(--accent,#185FA5);
    transition:width .4s}
  .aif-pbar .tx{font-size:11.5px;color:var(--faint);margin-top:5px}
  /* 台词块：生成时唯一「一个字都不能改」的输入，必须整段看清、整段复制。
     这里绝不截断也不加省略号——少一个字，口型和声音就都跟着错。 */
  .aif-say{display:flex;align-items:flex-start;gap:8px;margin-top:7px;
    background:#F2F8F3;border-left:2px solid #4F9A6A;border-radius:4px;padding:5px 8px}
  .aif-say .lb{flex:0 0 auto;font-size:11.5px;color:#0B6B3A;opacity:.75;font-weight:600;
    line-height:1.75}
  .aif-say .tx{flex:1;min-width:0;white-space:pre-wrap;word-break:break-word;
    font-size:12.5px;line-height:1.75;color:#0B6B3A;font-weight:500}
  .aif-say .aif-mini{flex:0 0 auto;color:#0B6B3A;border-color:#cfe3d5}
  .aif-say .aif-mini:hover{background:#e6f2ea;border-color:#9cc6ad;color:#0B6B3A}
  .aif-say .aif-mini.ok{background:#0B6B3A;border-color:#0B6B3A;color:#fff}
  .aif-tag{font-size:11px;color:var(--faint);font-weight:400}
  .aif-mini{font-size:11.5px;border:1px solid var(--line);background:#fff;border-radius:5px;
    padding:2px 7px;cursor:pointer;color:var(--muted);font-family:inherit}
  .aif-mini:hover{border-color:var(--line2);color:var(--text)}
  .aif-mini:disabled{opacity:.55;cursor:default}
  .aif-mini.opt{border-color:var(--accent,#185FA5);color:var(--accent,#185FA5)}
  .aif-mini.back{color:#8A5A12;border-color:#E8D4AE;background:#FDF8EE}
  .aif-mini.back:hover{background:#FBEFD9;border-color:#D9BE8A;color:#7A4E10}
  .aif-empty{font-size:12px;color:var(--faint);padding:8px 0}
  .aif-warn{font-size:12px;line-height:1.65;padding:8px 10px;border-radius:6px;
    background:#FDF3E2;color:#8A5A12;border:1px solid #F0DCB8;margin:8px 0}
  .aif-notes{font-size:11.5px;color:var(--faint);line-height:1.7;margin-top:6px}
  .aif-notes b{color:var(--muted);font-weight:600}
  .aif-acts{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:6px}
  /* AI 优化前你写的那版：优化后不覆盖，摆在框子下面，抽卡不满意时有得对照 */
  .aif-orig{margin-top:8px;border:1px solid var(--line);border-radius:7px;background:#fbfaf7}
  .aif-orig-h{display:flex;align-items:center;gap:8px;padding:5px 9px;border-bottom:1px solid var(--line)}
  .aif-orig-h .lb{font-size:11.5px;font-weight:600;color:var(--muted)}
  .aif-orig-h .n{font-size:11px;color:var(--faint);font-variant-numeric:tabular-nums}
  .aif-orig-h .sp{flex:1}
  .aif-orig-tx{padding:7px 10px;font:12px/1.75 inherit;color:var(--muted);
    white-space:pre-wrap;word-break:break-word;max-height:150px;overflow:auto}
  .aif-optmsg{font-size:11.5px;color:var(--faint);margin-top:5px;line-height:1.6}
  .aif-optmsg.err{color:var(--danger,#A32D2D)}
  .aif-optmsg.ok{color:#2e6b34}
  .aif-wrap{position:relative}
  .aif-res{display:flex;flex-wrap:wrap;gap:6px;margin-top:7px}
  .aif-chip{font-size:11.5px;border:1px dashed #d8d5cc;background:#faf9f5;border-radius:14px;
    padding:2px 9px;cursor:pointer;color:var(--muted);font-family:inherit;
    max-width:240px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .aif-chip:hover{border-color:var(--accent,#185FA5);color:var(--accent,#185FA5);background:#fff}
  .aif-ment{position:absolute;left:0;right:0;top:calc(100% + 4px);z-index:30;background:#fff;
    border:1px solid var(--line);border-radius:7px;box-shadow:0 10px 26px rgba(0,0,0,.13);
    padding:4px;max-height:200px;overflow:auto}
  .aif-ment .it{display:flex;gap:8px;align-items:center;padding:6px 8px;border-radius:5px;
    cursor:pointer;font-size:12.5px;color:var(--text)}
  .aif-ment .it.on{background:#eef3f8}
  .aif-ment .it .k{margin-left:auto;font-size:10.5px;color:var(--faint);flex:0 0 auto}
  .aif-ment .it .tk{font-family:ui-monospace,Menlo,monospace;font-size:12px;
    color:var(--accent,#185FA5);flex:0 0 auto}
  .aif-ment .it .nm{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--muted)}
  .aif-ment .none{font-size:12px;color:var(--faint);padding:8px 9px}
  /* 参考图改成固定槽位：工作流要几张就摆几个格子，空着的是入口 */
  .aif-slots{display:flex;flex-wrap:wrap;gap:8px}
  .aif-slot{position:relative;width:88px;aspect-ratio:3/4;border:1px solid var(--line);
    border-radius:8px;overflow:hidden;background:#fff;cursor:pointer}
  .aif-slot .im{position:absolute;inset:0;background:#f0efea center/cover no-repeat}
  .aif-slot.empty{border-style:dashed;background:#fcfbf8;display:flex;flex-direction:column;
    align-items:center;justify-content:center;gap:2px;color:var(--faint);font-size:10.5px;
    text-align:center;line-height:1.35}
  .aif-slot.empty .plus{font-size:17px;line-height:1}
  .aif-slot.empty:hover{border-color:var(--accent,#185FA5);color:var(--accent,#185FA5);
    background:#f7fbff}
  .aif-slot.later{opacity:.42;cursor:default}
  .aif-slot.later:hover{border-color:var(--line);color:var(--faint);background:#fcfbf8}
  .aif-slot .no{position:absolute;left:4px;top:4px;min-width:16px;height:16px;border-radius:8px;
    background:rgba(0,0,0,.55);color:#fff;font-size:10px;display:flex;align-items:center;
    justify-content:center;padding:0 3px}
  .aif-slot .x{position:absolute;right:3px;top:3px;width:16px;height:16px;border:0;border-radius:8px;
    background:rgba(0,0,0,.55);color:#fff;font-size:11px;line-height:1;cursor:pointer;padding:0}
  .aif-slot .x:hover{background:rgba(163,45,45,.9)}
  .aif-slot .nm{position:absolute;left:0;right:0;bottom:0;font-size:10px;padding:3px 4px 2px;
    color:#fff;background:linear-gradient(transparent,rgba(0,0,0,.72));
    white-space:nowrap;overflow:hidden;text-overflow:ellipsis;padding-right:34px}
  .aif-slot .rl{position:absolute;right:3px;bottom:3px;font-size:9.5px;padding:0 4px;border:0;
    border-radius:4px;background:rgba(0,0,0,.55);color:#fff;cursor:pointer;line-height:15px}
  /* 选图弹层：左边角色，右边这个角色的图 */
  .aif-pickbg{position:fixed;inset:0;background:rgba(30,30,28,.42);z-index:70;display:flex;
    align-items:center;justify-content:center;padding:20px}
  .aif-pick{background:var(--panel);border-radius:10px;width:900px;max-width:100%;height:560px;
    max-height:86vh;display:flex;flex-direction:column;overflow:hidden;
    box-shadow:0 14px 44px rgba(0,0,0,.2)}
  .aif-pick .hd{display:flex;align-items:center;gap:8px;padding:11px 14px;
    border-bottom:1px solid var(--line);font-size:13px;font-weight:600}
  .aif-pick .hd .aif-mini{margin-left:auto;font-weight:400}
  .aif-pick .bd{flex:1;min-height:0;display:flex}
  .aif-pick .chars{flex:0 0 172px;border-right:1px solid var(--line);overflow:auto;padding:7px}
  .aif-pick .ch{display:flex;gap:7px;align-items:center;padding:5px;border-radius:7px;
    cursor:pointer;font-size:12px;color:var(--text)}
  .aif-pick .ch:hover{background:#f5f4f0}
  .aif-pick .ch.on{background:var(--accent-bg,#EAF1F8);color:var(--accent,#185FA5)}
  .aif-pick .ch .av{flex:0 0 32px;height:32px;border-radius:6px;background:#ecebe6 center/cover no-repeat}
  .aif-pick .ch .tx{min-width:0}
  .aif-pick .ch .n{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .aif-pick .ch .c{font-size:10.5px;color:var(--faint)}
  .aif-pick .grid{flex:1;min-width:0;overflow:auto;padding:10px;display:grid;
    grid-template-columns:repeat(auto-fill,minmax(96px,1fr));grid-auto-rows:minmax(140px,auto);
    gap:8px;align-content:start}
  .aif-pick .it{position:relative;border:1px solid var(--line);border-radius:7px;overflow:hidden;
    cursor:pointer;height:100%;min-height:140px;background:#fff}
  .aif-pick .it:hover{border-color:var(--accent,#185FA5);box-shadow:0 0 0 2px rgba(24,95,165,.12)}
  /* 高度必须由行高给死：aspect-ratio 写在 grid item 上时 Chromium 的行高算法会算成 0，
     图一多整格就塌成 6px、全部叠在一起（图少时看不出来）。 */
  .aif-pick .it .im{position:absolute;inset:0;background:#f0efea center/cover no-repeat}
  .aif-pick .it .nm{position:absolute;left:0;right:0;bottom:0;font-size:10px;padding:3px 4px;
    color:#fff;background:linear-gradient(transparent,rgba(0,0,0,.72));white-space:nowrap;
    overflow:hidden;text-overflow:ellipsis}
  .aif-pick .it .zz{position:absolute;right:3px;top:3px;width:18px;height:18px;border:0;
    border-radius:9px;background:rgba(0,0,0,.5);color:#fff;font-size:10.5px;cursor:pointer;
    padding:0;line-height:1;display:flex;align-items:center;justify-content:center}
  .aif-pick .it .zz:hover{background:rgba(0,0,0,.75)}
  .aif-pick .ft{display:flex;align-items:center;gap:8px;padding:9px 14px;
    border-top:1px solid var(--line);font-size:11.5px;color:var(--faint)}
  .aif-pick .ft .sp{flex:1}
  .aif-pick .none{grid-column:1/-1;font-size:12px;color:var(--faint);padding:14px 4px;line-height:1.7}
  .aif-view{position:fixed;inset:0;background:rgba(18,18,16,.84);z-index:80;display:flex;
    align-items:center;justify-content:center;padding:24px;cursor:zoom-out}
  .aif-view img{max-width:92vw;max-height:86vh;border-radius:8px;box-shadow:0 12px 44px rgba(0,0,0,.45)}
  .aif-view .cap{position:absolute;left:0;right:0;bottom:14px;text-align:center;color:#f2f1ec;
    font-size:12px;text-shadow:0 1px 4px rgba(0,0,0,.6)}`;

  function injectCSS() {
    if (document.getElementById("aiShotCSS")) return;
    const s = document.createElement("style");
    s.id = "aiShotCSS";
    s.textContent = CSS;
    document.head.appendChild(s);
  }

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  // 磁盘相对路径 → 浏览器能取的地址（后端 _media_url 的同一套规则）
  function mediaUrl(p) {
    let s = String(p || "").replace(/\\/g, "/").replace(/^\/+/, "");
    if (!s) return "";
    if (s.startsWith("data/")) return "/media/" + s.slice(5);
    if (s.startsWith("素材库/")) return "/library-files/" + s.slice(4);
    return "/media/" + s;
  }

  // 缩略图：原图一张 3MB 上下，参考图槽位和选图网格一屏十几二十张，
  // 全走原图滚动就掉帧。这里要服务端裁好的 webp（20KB 左右），看大图才回原图。
  function thumbUrl(p, w) {
    const s = String(p || "").replace(/\\/g, "/").replace(/^\.\//, "")
      .replace(/^data\//, "").replace(/^\/+/, "");
    if (!s) return "";
    return `/api/img/thumb?p=${encodeURIComponent(s)}&w=${w || 240}`;
  }

  // 槽位/网格里的图：优先用 path 走缩略图，只有拿到 URL 没有 path 时才退回原图
  function picUrl(r, w) {
    if (!r) return "";
    if (r.path) return thumbUrl(r.path, w);
    return r.url || "";
  }

  const PHASE_CN = {
    submitted: "已提交", queued: "排队中", preparing: "准备素材",
    running: "生成中", downloading: "下载中", saving: "入库中",
    succeeded: "完成",
  };
  const ROLE_CN = { person: "人物", product: "产品", scene: "场景" };

  let st = null;

  function host() {
    return document.getElementById("modalHost");
  }

  function close() {
    if (st && st.timer) clearInterval(st.timer);
    if (st && st.poll) clearTimeout(st.poll);
    st = null;
    // 选图弹层和大图预览挂在 body 上，关弹窗时要一起收掉
    for (const id of ["aifPick", "aifView"]) {
      const el = document.getElementById(id);
      if (el) el.remove();
    }
    const h = host();
    if (h) h.innerHTML = "";
  }

  async function open(sid, shotId, fromTask, opts) {
    injectCSS();
    st = {
      sid, shotId, setup: null, wf: null,
      values: {}, files: {}, picked: [], dirty: false, notes: {},
      maxImages: 0, audioSeg: 0, timer: null, poll: null, busy: false,
      // 自定义任务（GX01…）：不挂口播段，音频默认不传，时长自己定
      custom: false,
      draft: "", draftBefore: null, draftTouched: false,
      mentIdx: 0, video: null, moreOpen: false,
      audioManual: null, lastChar: "",
      // 多路素材（文武双全这类工作流：3 段音频 + 3 段视频），单路时不用这两个数组
      audios: [], videos: [], enables: {}, vidPickIdx: 0,
      // 从一条旧任务打开：工作流、参数、素材、提示词都要摆回去，人不用重选一遍
      fromTask: fromTask || null,
      // 从「看提示词」里点「用原稿再改一版」：框子里先放原稿，而不是上次提交的那版
      preferOrig: !!(opts && opts.preferOrig),
    };
    showSkeleton();
    try {
      const s = await api(`/api/storyboards/${sid}/shots/${encodeURIComponent(shotId)}/ai-setup`);
      st.setup = s;
      st.custom = !!s.custom;
      st.audioSeg = (s.shot || {}).segment || 0;
      const last = localStorage.getItem("ai_wf") || "";
      const list = s.workflows || [];
      // 回填时优先用任务里那一条；找不到（下架/改名）才退到记忆里的和默认的
      const wantWf = ((st.fromTask || {}).payload || {}).workflow_id || "";
      const pick = (wantWf && list.find((w) => w.id === wantWf))
        || list.find((w) => w.id === last)
        // 收藏过就先用收藏的：它比「官方默认」更贴近这个人平时的选择。
        // 优先用原本就在候选里的（类型能认出来），实在没有再退到收藏补进来的
        || list.find((w) => w.fav && !w.extra)
        || list.find((w) => w.fav)
        // 默认落在官方命名的数字人口播上（最短的那个），而不是名字很长的第三方改版
        || list.find((w) => w.mode === "lipsync" && /^MiniMaxH3[·・\-]/.test(w.title))
        || list.find((w) => w.mode === "lipsync")
        || list[0];
      if (pick) await pickWorkflow(pick.id);
      else render();
    } catch (e) {
      // 409 = 顺序没走到（还没出分镜）。这时候不该让用户对着错误发呆，
      // 直接把他送到「出分镜」，出完分镜再回来点这一镜。
      if (e && e.status === 409) {
        host().innerHTML = `<div class="modal-bg"><div class="modal" style="width:520px">
          <h2>还没出分镜</h2>
          <div class="hint">AI 出画面得挂在镜头上——画面描述、景别、时长都是出分镜时才定的。

现在的顺序是：<b>配音 → 出分镜 → 配素材 / AI 出画面</b>。</div>
          <div class="hint" style="margin-top:8px">${esc(e.message || '')}</div>
          <div class="row" style="justify-content:flex-end">
            <button class="btn" id="aiX">先不看</button>
            <button class="btn primary" id="aiPlan">去出分镜</button></div>
        </div></div>`;
        host().querySelector("#aiX").onclick = close;
        host().querySelector("#aiPlan").onclick = () => {
          close();
          if (window.openShotPlan) window.openShotPlan();
          else toastMsg("刷新页面后再点「出分镜」", true);
        };
        return;
      }
      host().innerHTML = `<div class="modal-bg"><div class="modal" style="width:520px">
        <h2>这个镜头打不开</h2>
        <div class="hint">${esc(e.message || e)}</div>
        <div class="hint" style="margin-top:8px">如果这个工程刚重新出过分镜，编号会变，刷新页面再点一次。</div>
        <div class="row" style="justify-content:flex-end"><button class="btn primary" id="aiX">关闭</button></div>
      </div></div>`;
      host().querySelector("#aiX").onclick = close;
    }
  }

  function showSkeleton() {
    host().innerHTML = `<div class="modal-bg"><div class="modal" style="width:720px">
      <h2>AI 出画面</h2>
      <div class="hint">正在读工作流列表…</div>
    </div></div>`;
  }

  async function pickWorkflow(wid) {
    if (!wid) return;
    localStorage.setItem("ai_wf", wid);
    try {
      const s = await api(`/api/storyboards/${st.sid}/shots/${encodeURIComponent(st.shotId)}/ai-setup?workflow_id=${encodeURIComponent(wid)}`);
      st.setup = s;
      st.custom = !!s.custom;
      st.wf = s.workflow;
      st.values = { ...(s.values || {}) };
      st.dirty = false;
      st.files = {};
      // 提示词不再自动预填：用户写的那段要保住，换工作流只换参数不换他的话
      const pf0 = (st.wf.fields || []).find((f) => f.role === "prompt");
      if (pf0) st.values[pf0.name] = st.draft || "";
      // 图片槽位数决定能选几张
      st.maxImages = (st.wf.fields || []).filter((f) => /^image\d+$/.test(f.role || "")).length;
      // 换工作流时保留已经选好的图，只按新上限截断 —— 用户挑图比挑工作流费劲
      st.picked = (st.picked || []).slice(0, Math.max(0, st.maxImages));
      await syncImages();
      // 多路音频/视频：按新的参数表重建槽位状态（换工作流时旧的素材不硬塞）
      initSlots();
      // 换工作流后把参考视频重新挂到新工作流的视频参数上；新工作流没有视频槽就丢掉
      const vs0 = videoSlots();
      if (vs0.length === 1 && st.video && st.video.path) {
        st.files[vs0[0].name] = st.video.path;
        st.videos[0] = { ...st.videos[0], ...st.video };
      }
      if (!vs0.length) st.video = null;
      st.audioSeg = s.shot ? (s.shot.segment || 0) : 0;
      // 本段没配音就退到最近的一段有配音的：默认值必须是个能用的文件，
      // 不然用户点生成才被后端拦下来（以前就栽在这）。
      // 自定义任务不跟着退：它默认就不传音频，退过去反而会误导成"已经挂了配音"。
      if (!st.custom && wfNeedsAudio()) {
        const ok = firstAudioSeg();
        if (ok !== st.audioSeg) st.audioSeg = ok;
      }
      if (st.custom) {
        // 自定义任务默认不传音频：段的配音一律不预挂，只留手动选/传的那份
        if (audioSlots().length > 1) {
          syncAudios();
        } else {
          for (const f of audioSlots()) {
            if (st.audioManual && st.audioManual.path) st.files[f.name] = st.audioManual.path;
            else delete st.files[f.name];
          }
        }
      } else if (audioSlots().length > 1) {
        // 多路参考音频默认全部「不用」：这个工作流本来就允许纯文生
        syncAudios();
      } else {
        const seg0 = (s.segments || []).find((x) => x.index === st.audioSeg);
        for (const f of audioSlots()) {
          // 手动上传的音频优先：换工作流不该把它丢掉
          if (st.audioManual && st.audioManual.path) st.files[f.name] = st.audioManual.path;
          else if (seg0 && seg0.path) st.files[f.name] = seg0.path;
          else delete st.files[f.name];
        }
      }
      // 多参生视频（H3 多参考图）给一版能直接用的口播模板：固定镜头 + 第一张图开口
      // 只在用户没自己写过时填；台词取这一段的口播文案，没配音就不提音频
      if (st.wf.mode === "ref" && !st.draftTouched && !String(st.draft || "").trim()) {
        st.draft = defaultRefPrompt();
        if (pf0) st.values[pf0.name] = st.draft;
      }
      await applyPrefill();
      render();
    } catch (e) {
      toastMsg("读工作流参数失败：" + (e.message || e), true);
    }
  }

  // 收藏当前工作流：只发一条收藏记录，不重读参数表（重读会把已经填好的槽位冲掉）
  async function toggleFavWf() {
    const w = st.wf;
    if (!w || !w.id) return;
    const on = isFavWf(w.id);
    const meta = (st.setup.workflows || []).find((x) => x.id === w.id) || {};
    try {
      if (on) {
        await api("/api/favorites/" + encodeURIComponent(w.id), { method: "DELETE" });
      } else {
        await api("/api/favorites", {
          method: "POST",
          body: JSON.stringify({
            workflow_id: w.id,
            title: w.title || meta.title || w.id,
            owner_name: meta.owner || "",
          }),
        });
      }
      const ids = new Set(st.setup.fav_ids || []);
      if (on) ids.delete(w.id); else ids.add(w.id);
      st.setup.fav_ids = [...ids];
      for (const x of st.setup.workflows || []) x.fav = ids.has(x.id);
      // 取消收藏的这条如果本来不在候选里（是收藏补进来的），它就没组可待了，
      // 留在下拉里会变成一个选不中的幽灵项；直接摘掉，换到下一个能用的
      if (on && meta.extra) {
        st.setup.workflows = (st.setup.workflows || []).filter((x) => x.id !== w.id);
        const next = st.setup.workflows.find((x) => x.fav) || st.setup.workflows[0];
        toastMsg("已取消收藏");
        if (next) await pickWorkflow(next.id);
        else render();
        return;
      }
      const sel = host().querySelector("#aiWf");
      const btn = host().querySelector("#aiFav");
      if (sel) { sel.innerHTML = wfOptions(); sel.value = w.id; }
      if (btn) {
        btn.className = "aif-fav" + (ids.has(w.id) ? " on" : "");
        btn.textContent = ids.has(w.id) ? "★" : "☆";
        btn.title = ids.has(w.id) ? "取消收藏这个工作流" : "收藏这个工作流，下次直接在最上面选";
      }
      toastMsg(ids.has(w.id) ? "已收藏，下次排在最上面" : "已取消收藏");
    } catch (e) {
      toastMsg("收藏失败：" + (e.message || e), true);
    }
  }

  // ---------------------------------------------------------------- 回填旧任务
  // 回填一律原文照搬，不做「<Subject 1> → @图像1」这种反解。
  // 两种写法在 H3 里不是一回事：<Subject N> 是主体定义（这段画面里要复用的人物/产品/
  // 场景），<Picture N> 是第 N 张图本身（首帧），Image N 只在定义句里指图。
  // 一股脑换成 @图像N 会：① 把 subject_definitions 的定义句改成读不通的话；
  // ② 同一段里 <Subject 1> 和 <Picture 1> 被换成同一个 @图像1，再也分不开；
  // ③ 用户不改字直接重新提交时，i2v/口播模式会把 @图像1 落成 <Picture 1>，定义就丢了。

  /**
   * 把一条旧任务的参数摆回弹窗：工作流、时长/画质这些值、参考图、音频、提示词。
   * 只在「重新生成 → 改参数」时走这里；正常打开弹窗 st.fromTask 是 null，什么都不做。
   *
   * 图片的「人物/产品」标签当初没存进任务（只影响提示词文本，而那版文本已经存下来了），
   * 所以回填后标签是默认的「参考」；要改就点标签，不改也不影响这次提交。
   */
  async function applyPrefill() {
    const task = st.fromTask;
    st.fromTask = null;          // 只回填一次：后面用户手动换工作流别再盖回来
    if (!task) return;
    const p = task.payload || {};
    const inputs = p.inputs || {};
    const ups = p.uploads || {};
    const fields = st.wf.fields || [];

    // 1) 非文件参数（时长、画质、种子…）原样搬回来
    for (const f of fields) {
      if (f.kind === "file") continue;
      if (inputs[f.name] !== undefined) st.values[f.name] = inputs[f.name];
    }

    // 2) 提示词：默认摆上次提交的那版；从「用原稿再改一版」进来则摆原稿。
    //    payload 里两版都存了，原稿摆出来才有得对照（老任务只有一版）
    const pf = fields.find((f) => f.role === "prompt");
    const orig = String(p.prompt_orig || "").trim();
    if (pf) {
      const wantOrig = st.preferOrig && orig;
      const src = wantOrig ? orig : String(inputs[pf.name] || "");
      if (src) {
        st.draft = src;              // 原文照搬：这就是上次真提交给模型的那版
        st.values[pf.name] = st.draft;
        st.draftTouched = true;    // 别让 ref 的默认模板把这版盖掉
      }
      // 这次框里放的是原稿时，"原稿"和"当前"是同一份，就别再重复摆一块
      st.draftBefore = (!wantOrig && orig) ? orig : null;
    }

    // 3) 素材：图按槽位顺序重排，音频认回原来那一段，视频挂回视频槽
    st.picked = [];
    st.video = null;
    st.audioManual = null;
    const segs = st.setup.segments || [];
    for (const f of fields) {
      if (f.kind !== "file") continue;
      const up = ups[f.name];
      if (!up || !up.path) continue;
      const name = String(up.path).split("/").pop();
      const mt = up.media_type || "file";
      if (mt === "image") {
        st.picked.push({ path: up.path, name, url: mediaUrl(up.path) });
      } else if (mt === "video") {
        st.video = { path: up.path, name, url: mediaUrl(up.path) };
        st.files[f.name] = up.path;
        const vi = videoSlots().findIndex((x) => x.name === f.name);
        if (vi >= 0) st.videos[vi] = { field: f.name, path: up.path, name, url: mediaUrl(up.path), duration: 0 };
      } else if (mt === "audio") {
        st.files[f.name] = up.path;
        const seg = segs.find((x) => x.path && x.path === up.path);
        if (seg) st.audioSeg = seg.index;
        else st.audioManual = { path: up.path, name, url: mediaUrl(up.path) };
        const ai = audioSlots().findIndex((x) => x.name === f.name);
        if (ai >= 0) {
          st.audios[ai] = seg
            ? { field: f.name, src: "seg", seg: seg.index, path: up.path, name: `seg${seg.index + 1}`, url: mediaUrl(up.path) }
            : { field: f.name, src: "manual", seg: -1, path: up.path, name, url: mediaUrl(up.path) };
        }
      } else {
        st.files[f.name] = up.path;
      }
    }
    await syncImages();
    toastMsg("已按上次的参数填好，改完再点生成");
  }

  // ---------------------------------------------------------------- 音频可用性
  function wfNeedsAudio() {
    return !!st.wf && audioSlots().some((f) => f.required);
  }

  function firstAudioSeg() {
    const segs = st.setup.segments || [];
    const cur = segs.find((s) => s.index === st.audioSeg);
    if (cur && cur.has_audio) return st.audioSeg;
    const ok = segs.find((s) => s.has_audio);
    return ok ? ok.index : -1;
  }

  function audioProblem() {
    if (!wfNeedsAudio()) return "";
    if (st.audioManual && st.audioManual.path) return "";
    const segs = st.setup.segments || [];
    if (st.custom) {
      return "这个工作流必须给音频：自定义任务默认不挂配音，在上面选一段，或在下面直接传一个文件";
    }
    if (!segs.length) return "这个工作流要一段口播音频：本工程还没有配音段，可以在下面直接传一个音频文件";
    const seg = segs.find((s) => s.index === st.audioSeg);
    if (!seg) return "这个工作流必须给一段口播音频：在上面选一段，或在下面传一个";
    if (!seg.has_audio) {
      return `seg${seg.index + 1} 还没合成配音，用不了：先在工程里配音，或换成别的段（有配音的段不会带「未合成」），也可以直接传一个音频`;
    }
    return "";
  }

  // 当前这一路音频到底传谁：手动上传的优先，其次本工程的配音段
  function audioPathNow() {
    if (st.audioManual && st.audioManual.path) return st.audioManual.path;
    const seg = (st.setup.segments || []).find((x) => x.index === st.audioSeg);
    return seg && seg.path ? seg.path : "";
  }

  function applyAudioToFields() {
    // 多路音频各自管各自的文件，别拿"当前这一段"覆盖三路
    if (audioSlots().length !== 1) { syncAudios(); return; }
    const p = audioPathNow();
    for (const f of audioSlots()) {
      if (p) st.files[f.name] = p;
      else delete st.files[f.name];
    }
  }

  // ---------------------------------------------------------------- 渲染
  // 收藏的工作流单独一组钉在最上面：候选有 70 多个，按类型分组也要翻半天
  function isFavWf(wid) {
    return !!(wid && st.setup && (st.setup.fav_ids || []).includes(wid));
  }

  function wfOptions() {
    const list = st.setup.workflows || [];
    const favs = list.filter((w) => w.fav || isFavWf(w.id))
      // 候选里本来就有的排前面；收藏补进来的（没归类）放后面，别占第一位
      .slice().sort((a, b) => (a.extra ? 1 : 0) - (b.extra ? 1 : 0));
    const rest = list.filter((w) => !(w.fav || isFavWf(w.id)));
    const groups = {};
    for (const w of rest) {
      (groups[w.mode_cn] = groups[w.mode_cn] || []).push(w);
    }
    const opt = (w) =>
      `<option value="${esc(w.id)}" ${st.wf && st.wf.id === w.id ? "selected" : ""}>${esc(w.title)}</option>`;
    let html = "";
    if (favs.length) {
      html += `<optgroup label="★ 我的收藏（${favs.length}）">` + favs.map(opt).join("") + "</optgroup>";
    }
    html += Object.entries(groups).map(([name, arr]) =>
      `<optgroup label="${esc(name)}">` + arr.map(opt).join("") + "</optgroup>").join("");
    return html;
  }

  // 参考图：工作流要几张就摆几个槽位。空槽点开角色库选图，也支持手动上传。
  // 以前是把角色库所有图铺成一大片让用户点，图一多就找不到，也看不出哪张进了 Image 几。
  function imageField() {
    const cap = st.maxImages;
    if (!cap) return "";
    const next = st.picked.length;      // 下一个能填的空槽
    // 哪个槽是平台标了 required 的：它不是"建议填"，是缺了平台就不收单
    const imgFields = (st.wf.fields || []).filter(f => f.media_type === "image");
    const reqIdx = imgFields.findIndex(f => f.required);
    const reqEmpty = reqIdx >= 0 && !st.picked[reqIdx];
    // 9 个槽位全铺出来像在催人填满：只摆「已填 + 下一个空槽」（至少 3 个），
    // 填到一个就再长一个，最多到平台给的上限
    const slots = [];
    const showN = Math.min(cap, Math.max(3, st.picked.length + 1, reqIdx + 1));
    for (let i = 0; i < showN; i++) {
      const p = st.picked[i];
      if (!p) {
        const clickable = i === next;
        const must = i === reqIdx;
        slots.push(`<div class="aif-slot empty ${clickable ? "" : "later"}" data-slot="${clickable ? i : ""}"
          title="${clickable ? "从角色库选一张，或手动上传" : "先填前面的槽位"}${must ? "（这张是必填项，不填提交不了）" : ""}">
          <span class="plus">${clickable ? "＋" : "·"}</span>
          <span>${clickable ? "选图" : "待填"}</span>
          <span style="font-size:9.5px">Image ${i + 1}${must ? " · 必填" : ""}</span>
        </div>`);
      } else {
        slots.push(`<div class="aif-slot" data-slot="${i}" title="${esc(p.name || "")}">
          ${p.url ? `<div class="im" style="background-image:url('${esc(picUrl(p, 200))}')"></div>` : `<div class="im"></div>`}
          <span class="no">${i + 1}</span>
          <button class="x" data-del="${i}" title="移除这张">×</button>
          <span class="nm">${esc(p.name || "")}</span>
          <button class="rl" data-role="${i}" title="切换这张图的角色">${ROLE_CN[p.role] || "参考"}</button>
        </div>`);
      }
    }
    return `<div class="aif">
      <div class="aif-t">参考图 <span class="aif-s">${reqIdx >= 0 ? `第 ${reqIdx + 1} 张必填，其余选填` : `全部选填，最多 ${cap} 张`}，按顺序对应 Image 1…${cap}</span></div>
      <div class="aif-slots">${slots.join("")}</div>
      <div class="aif-s">点空槽打开角色库选角色、再挑这个角色的一张图；角色库没有合适的也可以直接上传。
        点右下角小标签切换「人物 / 产品 / 场景」，多参考时模型靠这个分工。
        ${st.picked.length
          ? `已填 ${st.picked.length}/${cap} 张，空着的槽位不会传给模型。`
            + (reqEmpty ? ` 但第 ${reqIdx + 1} 张（主图）是必填项，还空着提交会被拦下。` : "")
          : (reqIdx >= 0
              ? `第 ${reqIdx + 1} 张（主图）是这个工作流的必填项，空着提交不了。`
              : `一张都不传也能生成（纯按提示词文生）；传几张就用几张，槽位不填不会传给模型。`)}</div>
      <div class="aif-notes" id="aiNotes"></div>
    </div>`;
  }

  // ---------------------------------------------------------------- 选图弹层
  // 角色库的图按角色分组：先点角色，再挑这个角色的一张。图多的时候比一片平铺好找。
  function refGroups() {
    const map = new Map();
    for (const r of st.setup.refs || []) {
      let key = "手动上传";
      if (r.from === "character") key = r.character || "未命名角色";
      else if (r.from === "clip") key = "当前镜头素材";
      if (!map.has(key)) map.set(key, []);
      map.get(key).push(r);
    }
    const order = (k) => (k === "当前镜头素材" ? 1 : k === "手动上传" ? 2 : 0);
    return [...map.entries()]
      .map(([name, items]) => ({ name, items }))
      .sort((a, b) => order(a.name) - order(b.name));
  }

  function closePicPicker() {
    const el = document.getElementById("aifPick");
    if (el) el.remove();
  }

  function openPicPicker(slot) {
    closePicPicker();
    const groups = refGroups();
    const box = document.createElement("div");
    box.id = "aifPick";
    box.className = "aif-pickbg";
    const cur = groups.find((g) => g.name === st.lastChar) || groups[0] || null;
    st.lastChar = cur ? cur.name : "";
    box.innerHTML = `<div class="aif-pick">
      <div class="hd">选参考图 · 填进 Image ${slot + 1}
        <span class="aif-s" style="font-weight:400">先用左栏选角色，再点右栏的图</span>
        <button class="aif-mini" data-pk="close">关闭</button>
      </div>
      <div class="bd">
        <div class="chars">${groups.map((g) => `
          <div class="ch ${cur && g.name === cur.name ? "on" : ""}" data-ch="${esc(g.name)}">
            <div class="av" style="background-image:url('${esc(picUrl(g.items[0], 120))}')"></div>
            <div class="tx"><div class="n">${esc(g.name)}</div>
              <div class="c">${g.items.length} 张</div></div>
          </div>`).join("") || `<div class="none">角色库里还没有图</div>`}
        </div>
        <div class="grid" id="aifPickGrid"></div>
      </div>
      <div class="ft">
        <button class="aif-mini" data-pk="up">手动上传图片</button>
        <span>没有合适的角色图就直接传；传完会填进这个槽位</span>
        <div class="sp"></div>
        <a href="/characters" target="_blank" style="color:var(--accent,#185FA5)">去角色库管理</a>
      </div>
      <input type="file" id="aifPickFile" accept="image/*" hidden>
    </div>`;
    document.body.appendChild(box);

    const paintGrid = () => {
      const g = groups.find((x) => x.name === st.lastChar) || null;
      const grid = box.querySelector("#aifPickGrid");
      const items = g ? g.items : [];
      grid.innerHTML = items.length ? items.map((r, i) => `
        <div class="it" data-ref="${i}" title="${esc(r.name)}">
          <div class="im" style="background-image:url('${esc(picUrl(r, 240))}')"></div>
          <button class="zz" data-zz="${i}" title="看大图">
            <svg viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="#fff"
              stroke-width="2.2" stroke-linecap="round"><circle cx="10.5" cy="10.5" r="6.5"></circle>
              <path d="M15.6 15.6 L21 21"></path></svg>
          </button>
          <span class="nm">${esc(r.name)}</span>
        </div>`).join("")
        : `<div class="none">${g ? "这个角色还没有图" : "角色库里还没有图"}：点下面的「手动上传图片」直接传一张，或去角色库把三视图/剧照补上。</div>`;

      grid.querySelectorAll("[data-zz]").forEach((b) => {
        b.onclick = (e) => {
          e.stopPropagation();
          openImageView(items[+b.dataset.zz]);
        };
      });
      grid.querySelectorAll("[data-ref]").forEach((el) => {
        el.onclick = () => fillSlot(slot, items[+el.dataset.ref]);
      });
    };
    box.querySelectorAll("[data-ch]").forEach((el) => {
      el.onclick = () => {
        st.lastChar = el.dataset.ch;
        box.querySelectorAll("[data-ch]").forEach((x) => x.classList.toggle("on", x === el));
        paintGrid();
      };
    });
    box.querySelector('[data-pk="close"]').onclick = closePicPicker;
    box.onclick = (e) => { if (e.target === box) closePicPicker(); };
    box.querySelector('[data-pk="up"]').onclick = () => box.querySelector("#aifPickFile").click();
    box.querySelector("#aifPickFile").onchange = (e) => {
      const f = e.target.files && e.target.files[0];
      if (f) uploadSlotImage(slot, f);
    };
    paintGrid();
  }

  function openImageView(r) {
    if (!r || (!r.url && !r.path)) return;
    const old = document.getElementById("aifView");
    if (old) old.remove();
    const big = r.url || mediaUrl(r.path);
    // 先摆缩略图占住位置，原图在后台下完再换：3MB 的图直接从空白跳出来会顿一下
    const small = r.path ? thumbUrl(r.path, 600) : big;
    const v = document.createElement("div");
    v.id = "aifView";
    v.className = "aif-view";
    v.innerHTML = `<img src="${esc(small)}" alt="" decoding="async"><div class="cap">${esc(r.name || "")}</div>`;
    v.onclick = () => v.remove();
    document.body.appendChild(v);
    if (small !== big) {
      const probe = new Image();
      probe.onload = () => {
        const im = v.querySelector("img");
        if (im && im.isConnected) im.src = big;
      };
      probe.src = big;
    }
  }

  // 把一张图放进槽位。槽位只能往前推进，中间不留空洞（@图像N 的编号才不会错位）
  async function fillSlot(slot, r) {
    if (!r || !r.path) return;
    const dup = st.picked.findIndex((p) => p.path === r.path);
    if (dup >= 0 && dup !== slot) {
      toastMsg(`这张图已经在 Image ${dup + 1} 了`, true);
      return;
    }
    const before = st.picked.map((p) => p.path);
    const item = { ...r };
    if (slot < st.picked.length) st.picked[slot] = item;
    else st.picked.push(item);
    renumberMentions(before);
    await syncImages();
    closePicPicker();
    render();
  }

  async function uploadSlotImage(slot, file) {
    const fd = new FormData();
    fd.append("file", file);
    try {
      const res = await fetch("/api/stage", { method: "POST", body: fd });
      const d = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(d.detail || `上传失败 ${res.status}`);
      const path = d.path || "";
      const rel = path.replace(/^data\//, "");
      const url = "/media/" + rel.split("/").map(encodeURIComponent).join("/");
      const ref = { path, url, name: d.name || file.name, role: "person",
                    from: "manual", character: "" };
      if (!Array.isArray(st.setup.refs)) st.setup.refs = [];
      st.setup.refs.push(ref);
      st.lastChar = "手动上传";
      await fillSlot(slot, ref);
      toastMsg("图已上传并填进槽位");
    } catch (e) {
      toastMsg("上传失败：" + (e.message || e), true);
    }
  }

  // 台词块：全文显示 + 一键复制。attr 是复制按钮的身份（data-copy-narr / data-copy-seg="12"）。
  // 一律不全段不截断：这里是交给 TTS / 数字人的原话，少一个字都不行。
  function sayBlock(txt, label, attr) {
    const t = String(txt || "").trim();
    if (!t) {
      return `<div class="aif-say"><span class="lb">${esc(label)}</span>
        <span class="tx" style="opacity:.6">（这一段没有配音词）</span></div>`;
    }
    return `<div class="aif-say"><span class="lb">${esc(label)}</span>
      <span class="tx">${esc(t)}</span>
      <button class="aif-mini" ${attr} title="复制全文（${t.length} 字，不带段号）">复制</button></div>`;
  }

  async function copyLine(text, btn) {
    const t = String(text || "").trim();
    if (!t) return toastMsg("这一段没有台词", true);
    if (typeof window.copyText === "function") return window.copyText(t, btn);
    try {
      await navigator.clipboard.writeText(t);
      if (btn) {
        btn.classList.add("ok");
        setTimeout(() => btn.classList.remove("ok"), 1100);
      }
      toastMsg(`已复制 ${t.length} 字`);
    } catch {
      toastMsg("复制失败，请手动选中文字复制", true);
    }
  }

  // ---------------------------------------------------------------- 多路素材
  // 一个工作流可能有多路音频/视频（文武双全是 3 段音频 + 3 段视频）。
  // 后端 describe() 已经把它们编成 audio1..N / video1..N，这里按编号摆成一行一路。
  function audioSlots() {
    return (st.wf && st.wf.fields || []).filter((f) => /^audio\d+$/.test(f.role || ""));
  }

  function videoSlots() {
    return (st.wf && st.wf.fields || []).filter((f) => /^video\d+$/.test(f.role || ""));
  }

  function initSlots() {
    st.audios = audioSlots().map((f) => ({
      field: f.name, src: "none", seg: -1, path: "", name: "", url: "",
    }));
    st.videos = videoSlots().map((f) => ({
      field: f.name, path: "", name: "", url: "", duration: 0,
    }));
    st.enables = {};
    // 参考视频默认不带原声（平台没有"禁用视频音轨"的参数，只能上传前剥掉），
    // 这里记的是用户明确勾了「保留原声」的那几路
    st.keepAudio = {};
  }

  // 每路素材选完就写回 st.files：空的不传，传了的自动开 enable（后端按 uploads 判断）
  function syncAudios() {
    audioSlots().forEach((f, i) => {
      const a = st.audios[i];
      if (a && a.path) st.files[f.name] = a.path;
      else delete st.files[f.name];
    });
  }

  function syncVideos() {
    videoSlots().forEach((f, i) => {
      const v = st.videos[i];
      if (v && v.path) st.files[f.name] = v.path;
      else delete st.files[f.name];
    });
  }

  // 多路音频：每路可以选本工程一段配音、传一个文件、或者不用
  function audioFieldMulti(fields) {
    const segs = st.setup.segments || [];
    const rows = fields.map((f, i) => {
      const a = st.audios[i] || { src: "none" };
      const seg = a.src === "seg" ? segs.find((s) => s.index === a.seg) : null;
      const url = a.src === "manual" ? (a.url || mediaUrl(a.path))
        : (seg && (seg.url || mediaUrl(seg.path))) || "";
      const has = a.src !== "none" && !!a.path;
      // 默认跟着素材走：这一路有文件才勾上；没文件就是空的，别让三行全勾着像都要传
      const on = has && st.enables[f.name] !== false;
      return `<div class="aif-mrow${has ? "" : " off"}">
        <span class="lb">音频 ${i + 1}</span>
        <select class="aif-in" data-asel="${i}">
          <option value="none" ${a.src === "none" ? "selected" : ""}>不用</option>
          ${segs.map((s) => `<option value="seg:${s.index}" ${a.src === "seg" && a.seg === s.index ? "selected" : ""} ${s.has_audio ? "" : "disabled"}>seg${s.index + 1} · ${s.has_audio ? (s.duration || 0).toFixed(1) + "s" : "未合成"}</option>`).join("")}
          ${a.src === "manual" ? `<option value="man" selected>手动 · ${esc(a.name || "已上传")}</option>` : ""}
        </select>
        <button class="aif-mini" data-aup="${i}">上传</button>
        <label class="aif-en" title="${has ? "关掉后这一路不传给模型，文件还留着" : "这一路还没选素材，选好后会自动启用"}">
          <input type="checkbox" data-aen="${i}" ${on ? "checked" : ""} ${has ? "" : "disabled"}> 启用</label>
      </div>
      ${url ? `<audio class="aif-aplay" src="${esc(url)}" controls preload="metadata"></audio>` : ""}`;
    }).join("");
    return `<div class="aif">
      <div class="aif-t">参考音频 <span class="aif-s">最多 ${fields.length} 段，都是选填；选了几段就传几段，没选的不传给模型</span></div>
      ${rows}
      <div class="aif-s" style="margin-top:6px">「启用」跟着素材走：这一路填了音频才默认勾上，也可以单独关掉（关掉的那路不上传）。音频当这一镜的声音参考；成片时长仍由「视频时长」参数决定，差太多口型会错位。</div>
    </div>`;
  }

  // 多路视频：每路单独挑/传/清，单独开关
  function videoFieldMulti(fields) {
    const rows = fields.map((f, i) => {
      const v = st.videos[i] || {};
      const has = !!v.path;
      // 同理：没选片子的一行不勾「启用」，勾了也没文件可传
      const on = has && st.enables[f.name] !== false;
      return `<div class="aif-mrow${has ? "" : " off"}">
        <span class="lb">视频 ${i + 1}</span>
        <div class="n">${has ? esc(v.name || "") + (v.duration ? ` · ${Number(v.duration).toFixed(1)}s` : "") : "未选"}</div>
        <button class="aif-mini" data-vpick="${i}">${has ? "换一条" : "选一段"}</button>
        <button class="aif-mini" data-vup="${i}">上传</button>
        ${has ? `<button class="aif-mini" data-vclear="${i}">不用</button>` : ""}
        <label class="aif-en" title="默认保留原声；勾掉就在上传前把音轨剥掉，只给模型画面">
          <input type="checkbox" data-vkeep="${i}" ${has && st.keepAudio[f.name] !== false ? "checked" : ""} ${has ? "" : "disabled"}> 原声</label>
        <label class="aif-en" title="${has ? "关掉后这一路不传给模型，文件还留着" : "这一路还没选素材，选好后会自动启用"}">
          <input type="checkbox" data-ven="${i}" ${on ? "checked" : ""} ${has ? "" : "disabled"}> 启用</label>
      </div>`;
    }).join("");
    return `<div class="aif">
      <div class="aif-t">参考视频 <span class="aif-s">最多 ${fields.length} 段，都是选填；只借动作和运镜，不搬原片里的人和景</span></div>
      ${rows}
      <div id="aiVidList" class="aif-vpick" hidden></div>
      <div class="aif-s" id="aiVidHint"></div>
      <div class="aif-s">「启用」跟着素材走：这一路选了片子才默认勾上，也可以单独关掉（关掉的那路不上传）。
        参考视频默认带原声；不想让原声进成片，就把那一路的「原声」勾掉（上传前会剥掉音轨）。</div>
    </div>`;
  }

  function audioField() {
    const fields = audioSlots();
    if (!fields.length) return "";
    if (fields.length > 1) return audioFieldMulti(fields);
    const segs = st.setup.segments || [];
    const bad = audioProblem();
    const lip = st.wf && st.wf.mode === "lipsync";
    const man = st.audioManual;
    // 只有口播类工作流是拿音频驱动口型、按音频定长。其它类（多参/图生/文生）把音频当参考：
    // 画面会跟这段声音对，但成片时长由参数（画质/帧数）决定，和音频不等长时口型就会错位。
    // 挑官方那个「数字人口播」：列表里第一条 lipsync 常是「视频对口型」，
    // 那个要喂一段现成视频，从零生成用不了。
    const lips = (st.setup.workflows || []).filter((w) => w.mode === "lipsync");
    const lipWf = lips.find((w) => /^MiniMaxH3[·・\-]/.test(w.title))
      || lips.find((w) => /数字人|口播/.test(w.title))
      || lips[0];
    const voiceShot = !!(st.setup.shot || {}).narration;
    // 下拉里只留「第几段 + 时长」，完整台词另起一块显示：option 是单行的，
    // 台词塞进去必被截，而台词恰恰是要一字不差看清的
    const cur = man ? null : segs.find((s) => s.index === st.audioSeg);
    // 试听：手动上传的听上传的那个文件，否则听这一段配好的音
    const curUrl = man ? (man.url || mediaUrl(man.path))
                       : ((cur && (cur.url || mediaUrl(cur.path))) || "");
    return `<div class="aif">
      <div class="aif-t">${lip ? "口播音频" : "参考音频"}
        <span class="aif-s">${lip ? "口型严格跟着这段走，可选本工程任意一段，也可以传自己的"
                              : "当这一镜的声音参考。成片时长由参数决定，和音频差得多时口型会错位"}</span></div>
      ${segs.length || man ? `<select class="aif-in" id="aiAudio">
        ${segs.map((s) => `<option value="${s.index}" ${!man && s.index === st.audioSeg ? "selected" : ""}>
          seg${s.index + 1} · ${s.has_audio ? (s.duration || 0).toFixed(1) + "s" : "无音频"}${s.has_audio ? "" : " · 未合成"}
        </option>`).join("")}
        ${man ? `<option value="-2" selected>手动上传 · ${esc(man.name)}${man.size ? ` · ${(man.size / 1048576).toFixed(1)}MB` : ""}</option>` : ""}
        <option value="-1" ${!(man) && st.audioSeg === -1 ? "selected" : ""}>不传音频${lip ? "（口型对不上）" : ""}</option>
      </select>` : `<div class="aif-empty">还没有配音段</div>`}
      ${cur ? sayBlock(cur.text, lip ? "口播台词" : "参考台词", `data-copy-seg="${cur.index}"`) : ""}
      <div class="aif-acts">
        <button class="aif-mini" id="aiAudioUp">上传音频文件</button>
        ${man ? `<button class="aif-mini" id="aiAudioClear">不用这个</button>
                 <span class="aif-s">${esc(man.name)}</span>`
              : `<span class="aif-s">${segs.length ? "本工程没有合适的段，或想用别的声音，就传一个" : "还没有配音段，可以先传一段音频"}</span>`}
      </div>
      ${curUrl ? `<audio class="aif-aplay" src="${esc(curUrl)}" controls preload="metadata"></audio>
        <div class="aif-s">${man ? "试听：刚上传的音频" : `试听：seg${st.audioSeg + 1} 的配音`}</div>` : ""}
      ${bad ? `<div class="aif-warn">${esc(bad)}</div>` : ""}
      ${(!lip && lipWf && voiceShot) ? `<div class="aif-acts"><button class="aif-mini" data-tolip="${esc(lipWf.id)}"
          title="口播类工作流只吃一张主图（出镜的人或产品），已经选的多余参考图会自动收掉">改用「${esc(lipWf.title)}」</button>
          <span class="aif-s">口播类工作流：音频驱动口型，输出时长也跟着这段配音</span></div>` : ""}
      <div class="aif-s" id="aiAudioHint"></div>
    </div>`;
  }

  // 参数名大多是平台节点号，标签又常常只写「值」「切换」，所以按角色给它一个人话名字
  const FIELD_LABEL = {
    duration: "时长（秒）", frames: "帧数（24fps）", seed: "随机种子",
    ratio: "宽高比", quality: "百万像素", switch: "切换（未注明）",
  };
  const FIELD_HINT = {
    duration: "生成几秒；口播类会自动跟音频长度对齐",
    frames: "平台按帧数算时长，改时长会一起换",
    seed: "同一个种子里画面才可复现，换一次就变",
    switch: "作者没写说明的布尔开关，不确定就别动",
  };

  function simpleField(f) {
    const v = st.values[f.name] ?? "";
    // 开关类参数作者通常写了人话（「启用武戏」「真人去油增强」），别被通用名盖掉
    const label = (f.role === "switch" && f.label) ? f.label
      : (FIELD_LABEL[f.role] || f.label || f.name);
    if (f.kind === "bool" && !(f.options && f.options.length)) {
      const on = String(v) === "true" || v === true;
      return `<label class="aif-row" title="${esc(FIELD_HINT[f.role] || "")}"><span>${esc(label)}</span>
        <select class="aif-in" data-fd="${esc(f.name)}">
          <option value="false" ${on ? "" : "selected"}>否</option>
          <option value="true" ${on ? "selected" : ""}>是</option>
        </select></label>`;
    }
    if (f.options && f.options.length) {
      return `<label class="aif-row"><span>${esc(label)}</span>
        <select class="aif-in" data-fd="${esc(f.name)}">
          ${f.options.map((o) => `<option value="${esc(o.value)}" ${String(o.value) === String(v) ? "selected" : ""}>${esc(o.label)}</option>`).join("")}
        </select></label>`;
    }
    const t = f.kind === "int" || f.kind === "float" ? "number" : "text";
    const step = f.kind === "int" ? 'step="1"' : (f.kind === "float" ? 'step="0.1"' : "");
    return `<label class="aif-row" title="${esc(FIELD_HINT[f.role] || "")}"><span>${esc(label)}</span>
      <input class="aif-in" type="${t}" data-fd="${esc(f.name)}" value="${esc(v)}" ${step}></label>`;
  }

  // 参考视频：多参考类工作流有一路 video 输入。可以从素材库挑（按时间码切片落盘），
  // 也可以直接上传一段自己的片子（走 /api/stage，和音频上传同一条路）。
  // 选好/传完都在下面挂一个播放器，先看清画面再点生成。
  function videoField() {
    const slots = videoSlots();
    if (!slots.length) return "";
    if (slots.length > 1) return videoFieldMulti(slots);
    const f = slots[0];
    const v = st.video;
    const has = !!(v && v.path);
    const src = has ? (v.url || mediaUrl(v.path)) : "";
    const from = v && v.uploaded ? "本地上传" : "来自素材库";
    return `<div class="aif">
      <div class="aif-t">参考视频 <span class="aif-s">可选。让模型照着这条片的动作 / 运镜来，最多十几秒</span></div>
      ${has ? `<div class="aif-vsel">
        <video class="th" src="${esc(src)}" preload="metadata" muted playsinline></video>
        <div class="meta">
          <div class="n">${esc(v.name || "")}</div>
          <div class="s">${Number(v.duration || 0).toFixed(1)}s · ${from}${v.size ? ` · ${(v.size / 1048576).toFixed(1)}MB` : ""}</div>
        </div>
        <button class="aif-mini" id="aiVidPick">换一条</button>
        <button class="aif-mini" id="aiVidUp">上传</button>
        <button class="aif-mini" id="aiVidClear">不用</button>
        <label class="aif-en" title="默认保留原声；勾掉就在上传前把音轨剥掉，只给模型画面">
          <input type="checkbox" id="aiVidKeep" ${st.keepAudio[f.name] !== false ? "checked" : ""}> 原声</label>
      </div>
      <video class="aif-vprev" src="${esc(src)}" controls preload="metadata" playsinline></video>`
      : `<div class="aif-acts">
           <button class="aif-mini" id="aiVidPick">从素材库选一段</button>
           <button class="aif-mini" id="aiVidUp">上传视频</button>
           <span class="aif-s">不选就不传视频，只靠图和提示词也能跑</span>
         </div>`}
      <div id="aiVidList" class="aif-vpick" hidden></div>
      <div class="aif-s" id="aiVidHint">${has ? "提示词里用 <b>@视频1</b> 指它：只借它的运镜和动作节奏，原片里的人物、服装和场景不会被搬过来。AI 优化读不到视频画面，只按这条规则引用。默认带原声，不想要就勾掉上面的「原声」。" : ""}</div>
    </div>`;
  }

  // 素材库挑片：只在弹窗里铺一层，不跳页面
  async function openVidPicker(idx = 0) {
    const box = document.getElementById("aiVidList");
    if (!box) return;
    st.vidPickIdx = Number(idx) || 0;
    box.hidden = false;
    box.innerHTML = `<div class="row" style="gap:6px;align-items:center;">
        <input class="aif-in" id="aiVidQ" placeholder="搜素材名 / 标签…" style="flex:1">
        <button class="aif-mini" id="aiVidX">收起</button></div>
      <div class="grid" id="aiVidGrid"><div class="aif-empty">读取素材库…</div></div>`;
    box.querySelector("#aiVidX").onclick = () => { box.hidden = true; box.innerHTML = ""; };
    const grid = box.querySelector("#aiVidGrid");
    let timer = null;
    const load = async (q) => {
      grid.innerHTML = `<div class="aif-empty">读取素材库…</div>`;
      try {
        const r = await api(`/api/clips?limit=24${q ? "&q=" + encodeURIComponent(q) : ""}`);
        const items = (r.clips || []).filter((c) => c.status !== "failed");
        grid.innerHTML = items.length ? items.map((c) => `<div class="it" data-cid="${esc(c.id)}"
            title="${esc(c.name || "")} · ${Number(c.duration || 0).toFixed(1)}s">
            <div class="th" style="background-image:url('${esc(c.cover_url || c.strip_url || "")}')"></div>
            <div class="n">${esc(c.name || c.id)}</div>
            <div class="d">${Number(c.duration || 0).toFixed(1)}s${c.source_name ? " · " + esc(c.source_name.slice(0, 12)) : ""}</div>
          </div>`).join("")
          : `<div class="aif-empty">素材库没有匹配的片段</div>`;
        grid.querySelectorAll("[data-cid]").forEach((el) => {
          el.onclick = () => useClipAsVideo(el.dataset.cid);
        });
      } catch (e) {
        grid.innerHTML = `<div class="aif-empty">读素材库失败：${esc(e.message || e)}</div>`;
      }
    };
    box.querySelector("#aiVidQ").oninput = (e) => {
      clearTimeout(timer);
      timer = setTimeout(() => load(e.target.value.trim()), 280);
    };
    load("");
  }

  // 把一条片子放进第 i 个视频槽：单路仍走 st.video，多路写 st.videos[i]
  function putVideo(i, obj) {
    const slots = videoSlots();
    if (!slots.length) return;
    if (slots.length > 1) {
      st.videos[i] = { field: slots[i].name, ...obj };
      // 换/清一条就回到"有素材才启用"，否则上一份视频的开关状态会跟着新文件走
      delete st.enables[slots[i].name];
      syncVideos();
    } else {
      st.video = { ...obj };
      st.files[slots[0].name] = obj.path;
    }
  }

  // 本地上传视频：单路/多路共用，i 是第几个视频槽
  function uploadVideoFile(i, btn) {
    if (!videoSlots().length) return;
    const inp = document.createElement("input");
    inp.type = "file";
    inp.accept = "video/*";
    inp.onchange = async () => {
      const file = inp.files && inp.files[0];
      if (!file) return;
      const fd = new FormData();
      fd.append("file", file);
      const hint = document.getElementById("aiVidHint");
      if (btn) btn.disabled = true;
      if (hint) hint.textContent = `正在上传「${file.name}」…（大文件慢一点）`;
      try {
        const res = await fetch("/api/stage", { method: "POST", body: fd });
        const d = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(d.detail || `上传失败 ${res.status}`);
        if (Number(d.duration || 0) > 15) {
          toastMsg(`这条 ${Number(d.duration).toFixed(1)} 秒，超过 15 秒可能被平台截断或拒收`, true);
        }
        putVideo(i, {
          path: d.path || "", name: d.name || file.name, size: d.size || file.size,
          duration: d.duration || 0, url: d.url || mediaUrl(d.path), uploaded: true,
        });
        if (hint) hint.textContent = "";
      } catch (err) {
        if (hint) hint.textContent = "上传失败：" + (err.message || err);
        toastMsg("上传失败：" + (err.message || err), true);
      } finally {
        if (btn) btn.disabled = false;
        render();
      }
    };
    inp.click();
  }

  // 本地上传音频：i 是第几路参考音频
  function uploadAudioFile(i, btn) {
    const inp = document.createElement("input");
    inp.type = "file";
    inp.accept = "audio/*";
    inp.onchange = async () => {
      const file = inp.files && inp.files[0];
      if (!file) return;
      const fd = new FormData();
      fd.append("file", file);
      if (btn) btn.disabled = true;
      try {
        const res = await fetch("/api/stage", { method: "POST", body: fd });
        const d = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(d.detail || `上传失败 ${res.status}`);
        const a = st.audios[i] || (st.audios[i] = { field: "" });
        Object.assign(a, {
          src: "manual", seg: -1, path: d.path || "", name: d.name || file.name,
          size: d.size || file.size, url: d.url || mediaUrl(d.path),
        });
        const f = audioSlots()[i];
        if (f) delete st.enables[f.name];   // 新传的素材默认启用，并重绘成勾选状态
        syncAudios();
        toastMsg(`音频 ${i + 1} 已上传`);
      } catch (err) {
        toastMsg("上传失败：" + (err.message || err), true);
      } finally {
        if (btn) btn.disabled = false;
        render();
      }
    };
    inp.click();
  }

  async function useClipAsVideo(cid) {
    const box = document.getElementById("aiVidList");
    const hint = document.getElementById("aiVidHint");
    if (hint) hint.textContent = "正在把这条片段切出来…（几秒）";
    try {
      const r = await api(`/api/clips/${encodeURIComponent(cid)}/ref-file`, { method: "POST" });
      if (Number(r.duration || 0) > 15) {
        toastMsg(`这条 ${Number(r.duration).toFixed(1)} 秒，超过 15 秒可能被平台截断或拒收`, true);
      }
      putVideo(st.vidPickIdx || 0, { ...r, uploaded: false });
      if (box) { box.hidden = true; box.innerHTML = ""; }
      render();
    } catch (e) {
      if (hint) hint.textContent = "切片段失败：" + (e.message || e);
      toastMsg("切片段失败：" + (e.message || e), true);
    }
  }

  function render() {
    const s = st.setup;
    const wf = st.wf;
    if (!s) return;
    const shot = s.shot || {};
    // 自定义任务（GX01…）：没有台词、没有段，标题和副标题都得换个说法
    const isCustom = !!st.custom || !!shot.custom;
    // enabled 开关不摆给人看：它跟着素材槽自动开（后端提交时按文件有没有值决定）
    const otherFields = wf ? (wf.fields || []).filter((f) =>
      f.role !== "prompt" && f.kind !== "file" && f.role !== "enable") : [];

    host().innerHTML = `<div class="modal-bg"><div class="modal ai-modal">
      <button class="ai-x" id="aiClose" title="关闭">×</button>
      <h2>${isCustom ? "自定义 AI 视频" : "AI 生成"} ${esc(shot.id || st.shotId)}
        <span class="aif-tag">${esc(shot.role === "hook" ? "开头" : shot.role === "cta" ? "结尾" : "")}</span>
      </h2>
      ${isCustom ? "" : sayBlock(shot.narration, "这句口播", 'data-copy-narr="1"')}
      <div class="aif-s" style="margin:4px 0 0">${isCustom
        ? `不绑定口播段 · 默认 ${shot.duration || 0}s，下面能改`
        : `镜头 ${shot.duration || 0}s`}</div>

      <div class="ai-scroll">
      <div class="aif">
        <div class="aif-t">工作流 <span class="aif-s">点右侧 ☆ 收藏，收藏的会钉在最上面</span></div>
        <div class="aif-wf">
          <select class="aif-in" id="aiWf">${wfOptions()}</select>
          <button class="aif-fav ${isFavWf(wf && wf.id) ? "on" : ""}" id="aiFav"
            title="${isFavWf(wf && wf.id) ? "取消收藏这个工作流" : "收藏这个工作流，下次直接在最上面选"}">${isFavWf(wf && wf.id) ? "★" : "☆"}</button>
        </div>
        ${wf ? `<div class="aif-s">${esc(wf.mode_cn || wf.mode)} · ${wf.may_cost ? "这个工作流可能产生外部模型费用" : "平台内消耗"}</div>` : ""}
      </div>

      ${(st.wf && st.wf.mode === "lipsync") ? audioField() + imageField() : imageField() + audioField()}
      ${videoField()}

      ${promptBlock()}

      ${otherFields.length ? `<details class="aif-more" ${st.moreOpen ? "open" : ""}>
        <summary>其他参数（${otherFields.length} 个：${otherFields.slice(0, 4).map((f) => f.label || FIELD_LABEL[f.role] || f.name).join(" / ")}${otherFields.length > 4 ? " …" : ""}）</summary>
        <div class="aif-note">素材槽的开关默认跟着文件走：传了哪一路就自动开哪一路；想让某一镜少用一路，在上面把它的「启用」关掉即可（文件还留着）。</div>
        <div class="aif-rows">${otherFields.map(simpleField).join("")}</div>
      </details>` : ""}
      </div>
      <div class="aif-msg" id="aiMsg" hidden></div>
      <div class="ai-foot">
        <button class="btn" id="aiCancel">取消</button>
        <button class="btn primary" id="aiGo" ${wf ? "" : "disabled"}>生成</button>
      </div>
    </div></div>`;

    bind();
    bindPrompt();
    updateAudioHint();
    updatePromptNote();
    syncOrigBlock();
    paintNotes();
  }

  // 提示词：用户先写，AI 再补。@ 用来指素材（@图像1 / @口播1 / @视频1）
  function promptBlock() {
    const f = (st.wf && (st.wf.fields || []).find((x) => x.role === "prompt")) || null;
    if (!f) return "";
    return `<div class="aif">
      <div class="aif-t">提示词 <span class="aif-s">先写你要的画面，用 @ 直接指素材（@图像1、@口播1、@视频1）</span></div>
      <div class="aif-wrap">
        <textarea class="aif-prompt" id="aiPrompt" rows="6"
          placeholder="例：阿婆 @图像1 在厨房里举起这罐藕粉 @图像2，镜头慢慢推近，热气升起来，最后停在包装上的「刀削纯藕粉」几个字">${esc(st.draft || "")}</textarea>
        <div class="aif-ment" id="aiMent" hidden></div>
      </div>
      <div class="aif-orig" id="aiOrig" hidden></div>
      <div class="aif-res" id="aiRes">${resChips()}</div>
      <div class="aif-acts">
        <button class="aif-mini opt" id="aiOpt">✦ AI 优化（按 H3 规范重写）</button>
        <button class="aif-mini" id="aiReset" title="按分镜描述和台词拼一版本地草稿（不调模型）。AI 优化不读分镜，只按你写的和图来">按分镜起稿</button>
        <span class="aif-s" id="aiPromptNote"></span>
      </div>
      <div class="aif-optmsg" id="aiOptMsg">${optHint()}</div>
    </div>`;
  }

  // AI 优化前你写的那版：不覆盖、不折叠，直接摆在提示词框下面。
  // 原来只有一个「回退原文案」小按钮，看不见原文就不知道该回退什么；
  // 现在两版同时看得见，抽卡出歪了能当场判断是哪一步歪的。
  function syncOrigBlock() {
    const box = document.getElementById("aiOrig");
    if (!box) return;
    const txt = String(st.draftBefore || "");
    if (!txt.trim()) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    box.hidden = false;
    box.innerHTML = `<div class="aif-orig-h">
        <span class="lb">AI 优化前你写的</span>
        <span class="n">${txt.length} 字</span>
        <span class="sp"></span>
        <button class="aif-mini" id="aiOrigCopy" title="复制这版原稿">复制</button>
        <button class="aif-mini back" id="aiOrigBack" title="把这一版放回上面的框里，改完可以重新优化">↩ 用回这版</button>
      </div>
      <div class="aif-orig-tx" id="aiOrigTx"></div>`;
    const tx = box.querySelector("#aiOrigTx");
    if (tx) tx.textContent = txt;       // 提示词里常有 <Subject 1>，必须按文本塞
    const cp = box.querySelector("#aiOrigCopy");
    if (cp) cp.onclick = () => copyPlain(txt, cp);
    const bk = box.querySelector("#aiOrigBack");
    if (bk) bk.onclick = backToDraft;
  }

  // 复制到剪贴板：本地 http 下 navigator.clipboard 也可能不可用，留个兜底
  function copyPlain(text, btn) {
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
    } else fallback();
  }

  function audioSegObj() {
    return (st.setup.segments || []).find((x) => x.index === st.audioSeg) || null;
  }

  // 多参生视频的默认提示词：固定镜头，第一张图里的人对着镜头说这一段的口播。
  // 台词直接取这一段的口播文案；工作流带音频槽、这段也配了音，才提 @口播1
  // （没槽/没音还写上去，提交时会被拦下来，反而吓人）。
  function defaultRefPrompt() {
    // 自定义任务没有台词，套口播模板会写出「说口播“口播文案”」这种废话
    if (st.custom) return "固定镜头，@图像1 里的主体自然出现，光影柔和，画面干净";
    const seg = audioSegObj();
    const line = String((seg && seg.text) || "").replace(/\s+/g, " ").trim();
    let s = `固定镜头，@图像1 自然的说口播“${line || "口播文案"}”`;
    const hasAudioSlot = audioSlots().length > 0;
    if (hasAudioSlot && seg && seg.has_audio) s += "，口播音频完全参考@口播1";
    return s;
  }

  // 这次实际会传给模型的音频/视频（多路按槽位编号，只算有文件的）
  function audioPicks() {
    if (audioSlots().length > 1) {
      return st.audios.map((a, i) => (a && a.path
        ? { i: i + 1, path: a.path, name: a.name || `音频${i + 1}` } : null)).filter(Boolean);
    }
    const p = audioPathNow();
    if (!p) return [];
    return [{ i: 1, path: p, name: (st.audioManual && st.audioManual.name) || `seg${st.audioSeg + 1}` }];
  }

  function videoPicks() {
    if (videoSlots().length > 1) {
      return st.videos.map((v, i) => (v && v.path ? { i: i + 1, ...v } : null)).filter(Boolean);
    }
    return st.video && st.video.path ? [{ i: 1, ...st.video }] : [];
  }

  // 起稿 / 优化都要知道有没有参考视频：提示词里得按 Video N 把它写进去
  function videoArg() {
    const v = videoPicks()[0];
    return v ? { path: v.path, name: v.name || "", duration: Number(v.duration || 0) } : null;
  }

  function resChips() {
    const cut = (s) => ((s || "").length > 16 ? s.slice(0, 16) + "…" : (s || ""));
    const items = st.picked.map((p, i) =>
      `<button class="aif-chip" data-ment="图像${i + 1}" title="${esc(p.name)}">@图像${i + 1} · ${esc(cut(p.name) || "参考图")}</button>`);
    const multiA = audioSlots().length > 1;
    audioPicks().forEach((a) => {
      const tok = multiA ? `音频${a.i}` : `口播${a.i}`;
      items.push(`<button class="aif-chip" data-ment="${tok}" title="${esc(a.name)}">@${tok} · ${esc(cut(a.name) || "音频")}</button>`);
    });
    // 参考视频按类型单独编号：@视频N 只借运镜和动作节奏，不搬原片的人
    videoPicks().forEach((v) => {
      const d = Number(v.duration || 0).toFixed(1);
      items.push(`<button class="aif-chip" data-ment="视频${v.i}" title="${esc(v.name || "参考视频")}">@视频${v.i} · ${esc(cut(v.name) || "参考视频")}${d !== "0.0" ? ` ${d}s` : ""}</button>`);
    });
    return items.length ? items.join("")
      : `<span class="aif-s">选好图 / 音频 / 视频后，这里会出现可以 @ 的素材</span>`;
  }

  // 提示词里 @ 了哪些素材（和 aishot.MENTION_RE 保持同一套写法）
  function scanMentions(text) {
    const re = /[@＠]\s*(图像|图片|图|image|img|音频|口播|audio|视频|影片|video|vid)\s*([1-9])/gi;
    const out = [];
    let m;
    while ((m = re.exec(text || ""))) {
      const w = m[1].toLowerCase();
      const kind = /^(音频|口播|audio)$/.test(w) ? "audio"
        : (/^(视频|影片|video|vid)$/.test(w) ? "video" : "image");
      out.push({ kind, index: +m[2], raw: m[0] });
    }
    return out;
  }

  function badMentions() {
    const nAudio = audioPicks().length;
    const nVideo = videoPicks().length;
    return scanMentions(st.draft).filter((m) =>
      (m.kind === "image" && m.index > st.picked.length) ||
      (m.kind === "audio" && m.index > nAudio) ||
      (m.kind === "video" && m.index > nVideo)
    ).map((m) => m.raw);
  }

  function mentItems() {
    const out = st.picked.map((p, i) => ({
      tok: `图像${i + 1}`, name: p.name || "参考图", kind: ROLE_CN[p.role] || "参考",
    }));
    const multiA = audioSlots().length > 1;
    audioPicks().forEach((a) => {
      out.push({ tok: `${multiA ? "音频" : "口播"}${a.i}`, name: a.name, kind: "音频" });
    });
    videoPicks().forEach((v) => {
      out.push({ tok: `视频${v.i}`, name: v.name || "参考视频", kind: "视频" });
    });
    return out;
  }

  function optHint() {
    const a = (st.setup && st.setup.ai) || {};
    if (!a.text_ready) return "还没配分镜模型：先去设置页填一个文本模型，AI 优化才能用。";
    if (!a.vision_ready) {
      return "当前模型收不了图，AI 只能按名字和分镜文字改，看不到图里画的是什么。去设置页换成能看图的模型（deepseek-chat 就行）。";
    }
    return `先写你的想法（@ 能指素材），点这里会用 ${esc(a.vision_model || "视觉模型")} 逐张读参考图，再按 H3 官方格式重写（正文中文，<Subject 1> 这类术语保留英文）。`;
  }

  // 已经看过的图（缓存命中）先把描述摆出来，别让用户重复花钱再看一遍
  function paintNotes() {
    const box = document.getElementById("aiNotes");
    if (!box) return;
    const rows = st.picked.map((p, i) => {
      const n = st.notes[p.path] || {};
      if (!n.note) return "";
      return `<div><b>Image ${i + 1}</b> ${esc(n.note)}</div>`;
    }).filter(Boolean);
    box.innerHTML = rows.length ? rows.join("") : "";
  }

  async function loadNotes(paths) {
    if (!paths.length) return;
    try {
      const r = await api(`/api/image-notes?paths=${encodeURIComponent(paths.join("|"))}`);
      Object.assign(st.notes, r.notes || {});
    } catch (e) { /* 只是显示，失败不影响流程 */ }
  }

  function updatePromptNote() {
    const el = document.getElementById("aiPromptNote");
    if (!el) return;
    const text = (st.draft || "").trim();
    if (!text) {
      el.textContent = "一句话就够，AI 会补成官方格式";
      return;
    }
    const bad = badMentions();
    if (bad.length) {
      el.innerHTML = `<span style="color:var(--danger,#A32D2D)">${esc(bad.join("、"))} 没有对应素材</span>`;
      return;
    }
    const n = scanMentions(text).length;
    // 从旧任务带进来的那版已经是 H3 写法（<Subject 1> / <Picture 1>），
    // 没有 @ 可数。原样提交就行，别让人以为"引用丢了"。
    const h3 = /<\s*(Subject|Picture|Audio)\s*\d+\s*>|\bVideo\s*\d+\b/i.test(text);
    if (h3 && !n) {
      el.textContent = `${text.length} 字 · H3 原文，原样提交`;
      return;
    }
    el.textContent = `${text.length} 字` + (n ? ` · 引用 ${n} 处素材` : "");
  }

  function updateAudioHint() {
    const el = document.getElementById("aiAudioHint");
    if (!el) return;
    if (st.audioManual && st.audioManual.path) {
      const mb = st.audioManual.size ? ` · ${(st.audioManual.size / 1048576).toFixed(1)}MB` : "";
      el.textContent = `用的是手动上传的音频「${st.audioManual.name}」${mb}。切回上面的段就会改回工程里的配音。`;
      return;
    }
    const seg = (st.setup.segments || []).find((x) => x.index === st.audioSeg);
    if (!seg) {
      el.textContent = st.custom
        ? "自定义任务默认不传音频：要对口型就在上面选一段，或者在下面传一个文件。"
        : "不传音频：口型只能靠提示词描述，通常对不上。";
      return;
    }
    if (!seg.has_audio) {
      el.textContent = "这一段只有文字、还没有音频文件，生成时会缺必填项。";
      return;
    }
    el.textContent = st.custom
      ? `用的是第 ${seg.index + 1} 段配音（${(seg.duration || 0).toFixed(1)} 秒）。自定义任务时长不会跟着它变，自己定。`
      : `这一段 ${(seg.duration || 0).toFixed(1)} 秒，生成时长会自动按它算（口播段可能跨多个镜头）。`;
  }

  // ---------------------------------------------------------------- 交互
  function bind() {
    const h = host();
    // 点背景不再关窗：选参考图、拖时间轴时手一滑点到外面，写的内容就全没了
    const xBtn = h.querySelector("#aiClose");
    if (xBtn) xBtn.onclick = close;
    h.querySelector("#aiCancel").onclick = close;
    h.querySelector("#aiWf").onchange = async (e) => {
      if (st.busy) return;
      await pickWorkflow(e.target.value);
    };
    const favBtn = h.querySelector("#aiFav");
    if (favBtn) favBtn.onclick = () => toggleFavWf();

    const ta = h.querySelector("#aiPrompt");

    h.querySelector("#aiReset").onclick = async () => {
      const f = (st.wf.fields || []).find((x) => x.role === "prompt");
      if (!f) return;
      const had = !!String(st.draft || "").trim();
      const r = await api(`/api/storyboards/${st.sid}/shots/${encodeURIComponent(st.shotId)}/ai-prompt-build`, {
        method: "POST",
        body: JSON.stringify({
          mode: st.wf.mode, segment_index: st.audioSeg,
          duration: st.setup.effective_duration || st.setup.shot.duration,
          refs: st.picked.map((p) => ({ role: p.role, name: p.name })),
          hint: st.draft || "",
          video: videoArg(),
        }),
      });
      st.values[f.name] = r.prompt;
      // 起稿也是改写：原来手写的那版留着，能退回去
      if (!String(st.draftBefore || "").trim() && String(st.draft || "").trim()) {
        st.draftBefore = st.draft;
      }
      st.draft = r.prompt;
      if (ta) ta.value = r.prompt;
      updatePromptNote();
      syncBackBtn();
      const out = document.getElementById("aiOptMsg");
      if (out) {
        out.className = "aif-optmsg";
        out.textContent = had
          ? "已按你的意思拼了一版本地草稿（中文、按规则，没调模型）。想让模型看图后重写，再点 AI 优化。"
          : "已按分镜信息拼了一版本地草稿（中文、按规则，没调模型）。";
      }
    };

    // AI 优化：先看清每张图，再结合手写提示词重写成官方格式
    h.querySelector("#aiOpt").onclick = async () => {
      if (st.busy) return;
      const f = (st.wf.fields || []).find((x) => x.role === "prompt");
      if (!f) return;
      const btn = h.querySelector("#aiOpt");
      const out = document.getElementById("aiOptMsg");
      const ta2 = document.getElementById("aiPrompt");
      const old = btn.textContent;
      btn.disabled = true;
      btn.textContent = "看图重写中…";
      if (out) {
        out.className = "aif-optmsg";
        const mine = (st.draft || "").trim();
        const vtxt = videoArg() ? "（视频只按运镜和节奏引用）" : "";
        out.textContent = st.picked.length
          ? `正在读这 ${st.picked.length} 张图` + (mine ? "，按你写的重写" : "") + `…（十几秒）${vtxt}`
          : `没选参考图，正在按你的描述和分镜参数重写…${vtxt}`;
      }
      try {
        const r = await api(`/api/storyboards/${st.sid}/shots/${encodeURIComponent(st.shotId)}/ai-prompt-optimize`, {
          method: "POST",
          body: JSON.stringify({
            mode: st.wf.mode, segment_index: st.audioSeg,
            duration: st.setup.effective_duration || st.setup.shot.duration,
            refs: st.picked.map((p) => ({ path: p.path, role: p.role, name: p.name })),
            prompt: st.draft || "",
            video: videoArg(),
          }),
        });
        (r.notes || []).forEach((n) => { if (n.path) st.notes[n.path] = n; });
        // 图里是什么以 AI 看到的为准：用户常把产品图也挂在"人物"上，
        // 顺手把角色标签改对，下次重算/换工作流就不会说错分工
        const roleOf = { "人物": "person", "产品": "product", "场景": "scene", "道具": "scene" };
        let fixed = 0;
        (r.notes || []).forEach((n) => {
          const role = roleOf[(n.kind || "").trim()];
          const it = st.picked.find((p) => p.path === n.path);
          if (role && it && it.role !== role) { it.role = role; fixed++; }
        });
        if (r.prompt) {
          // 手写那版留着（连续优化也留住最早的一版），AI 写歪了能一键退回去重写
          if (!String(st.draftBefore || "").trim() && String(st.draft || "").trim()) {
            st.draftBefore = st.draft;
          }
          st.values[f.name] = r.prompt;
          st.draft = r.prompt;
          if (ta2) {
            ta2.value = r.prompt;
            // 官方格式比原来长得多，自动撑开省得来回滚
            ta2.style.height = Math.min(420, Math.max(140, ta2.scrollHeight + 10)) + "px";
          }
          st.dirty = true;
          updatePromptNote();
          syncBackBtn();
          if (out) {
            const bits = [`已重写 ${r.prompt.length} 字`, r.vision ? "看图成功" : "没看图"];
            if (fixed) bits.push(`顺手改了 ${fixed} 张图的角色标签`);
            if (r.error) bits.push(r.error);
            out.className = "aif-optmsg ok";
            out.textContent = bits.join(" · ");
          }
          if (fixed) {
            // 只改小标签的文字，不整块重绘，避免弹窗跳回顶部
            host().querySelectorAll("[data-role]").forEach((el) => {
              const it = st.picked[+el.dataset.role];
              if (it) el.textContent = ROLE_CN[it.role] || "参考";
            });
          }
        } else if (out) {
          out.className = "aif-optmsg err";
          out.textContent = r.error || "没改成，保留原来的提示词";
        }
        paintNotes();
      } catch (e) {
        if (out) { out.className = "aif-optmsg err"; out.textContent = e.message || "优化失败"; }
      } finally {
        btn.disabled = false;
        btn.textContent = old;
      }
    };

    // 槽位：点空槽打开选图弹层；点已填的格子换成另一张
    h.querySelectorAll("[data-slot]").forEach((el) => {
      const raw = el.dataset.slot;
      if (raw === "" || raw == null) return;      // 还没轮到的空槽不接点击
      const slot = +raw;
      el.onclick = (e) => {
        if (e.target.closest("[data-role]") || e.target.closest("[data-del]")) return;
        openPicPicker(slot);
      };
    });
    h.querySelectorAll("[data-del]").forEach((el) => {
      el.onclick = async (e) => {
        e.stopPropagation();
        const before = st.picked.map((p) => p.path);
        st.picked.splice(+el.dataset.del, 1);
        renumberMentions(before);
        await syncImages();
        render();
      };
    });
    h.querySelectorAll("[data-role]").forEach((el) => {
      el.onclick = async (e) => {
        e.stopPropagation();
        const it = st.picked[+el.dataset.role];
        if (!it) return;
        const order = ["person", "product", "scene"];
        it.role = order[(order.indexOf(it.role) + 1) % order.length];
        await syncImages();
        render();
      };
    });

    // 台词一键复制：顶部「这句口播」和参考音频下面的整段台词
    h.querySelectorAll("[data-copy-narr],[data-copy-seg]").forEach((el) => {
      el.onclick = () => {
        let txt = "";
        if (el.dataset.copyNarr) {
          txt = ((st.setup.shot || {}).narration || "").trim();
        } else {
          const s = (st.setup.segments || []).find((x) => x.index === +el.dataset.copySeg);
          txt = (s && s.text) || "";
        }
        copyLine(txt, el);
      };
    });

    // 非口播类工作流用这段配音只会得到"对不上嘴"的成片：给一键换到口播类
    h.querySelectorAll("[data-tolip]").forEach((el) => {
      el.onclick = async () => {
        if (st.busy) return;
        el.disabled = true;
        await pickWorkflow(el.dataset.tolip);
      };
    });

    const sel = h.querySelector("#aiAudio");
    if (sel) {
      sel.onchange = async (e) => {
        const v = +e.target.value;
        if (v === -2) {
          // 选了「手动上传」但文件被清掉了：别让下拉停在一个空值上
          if (!st.audioManual) { render(); return; }
        } else {
          st.audioManual = null;
          st.audioSeg = v;
        }
        // 音频换段就同步时长/帧数：口型片必须跟音频一样长
        const seg = (st.setup.segments || []).find((x) => x.index === st.audioSeg);
        for (const f of st.wf.fields || []) {
          if (/^audio\d+$/.test(f.role || "")) {
            const p = audioPathNow();
            if (p) st.files[f.name] = p;
            else delete st.files[f.name];
          }
          if (!st.audioManual && seg && (f.role === "duration" || f.role === "frames")) {
            const sec = Math.max(4, Math.min(15, Math.round(seg.duration)));
            st.values[f.name] = f.role === "frames" ? Math.round(sec * 24) : sec;
          }
        }
        await syncImages();
        render();
      };
    }

    // 手动传音频：本工程没有合适的段、或者想用别的声音时用
    const aup = h.querySelector("#aiAudioUp");
    if (aup) aup.onclick = () => {
      const inp = document.createElement("input");
      inp.type = "file";
      inp.accept = "audio/*";
      inp.onchange = async () => {
        const f = inp.files && inp.files[0];
        if (!f) return;
        const fd = new FormData();
        fd.append("file", f);
        aup.disabled = true;
        try {
          const res = await fetch("/api/stage", { method: "POST", body: fd });
          const d = await res.json().catch(() => ({}));
          if (!res.ok) throw new Error(d.detail || `上传失败 ${res.status}`);
          st.audioManual = { path: d.path || "", name: d.name || f.name, size: d.size || f.size,
                             duration: d.duration || 0, url: d.url || mediaUrl(d.path) };
          applyAudioToFields();
          toastMsg("音频已上传，生成时用这一段");
        } catch (err) {
          toastMsg("上传失败：" + (err.message || err), true);
        } finally {
          aup.disabled = false;
          render();
        }
      };
      inp.click();
    };
    const acl = h.querySelector("#aiAudioClear");
    if (acl) acl.onclick = () => {
      st.audioManual = null;
      if (st.audioSeg < 0) st.audioSeg = firstAudioSeg();
      applyAudioToFields();
      render();
    };

    // 参考视频：从素材库挑 / 本地上传 / 清掉
    const vp = h.querySelector("#aiVidPick");
    if (vp) vp.onclick = () => openVidPicker(0);
    const vu = h.querySelector("#aiVidUp");
    if (vu) vu.onclick = () => uploadVideoFile(0, vu);
    const vc = h.querySelector("#aiVidClear");
    if (vc) vc.onclick = () => {
      putVideo(0, { path: "", name: "", url: "", duration: 0 });
      st.video = null;
      render();
    };

    // ---- 多路音频：每路一个下拉 + 上传 + 启用开关
    h.querySelectorAll("[data-asel]").forEach((el) => {
      el.onchange = () => {
        const i = +el.dataset.asel;
        const a = st.audios[i] || (st.audios[i] = { field: "", src: "none" });
        const v = el.value;
        if (v === "none") {
          a.src = "none"; a.seg = -1; a.path = ""; a.name = ""; a.url = "";
        } else if (v === "man") {
          /* 保留已上传的文件 */
        } else {
          const idx = +v.split(":")[1];
          const seg = (st.setup.segments || []).find((s) => s.index === idx) || {};
          a.src = "seg"; a.seg = idx; a.path = seg.path || "";
          a.name = `seg${idx + 1}`; a.url = seg.url || mediaUrl(a.path);
        }
        // 换了一路的素材就按"有素材默认启用"重来，别把上一份素材的开关状态带过来
        const f = audioSlots()[i];
        if (f) delete st.enables[f.name];
        syncAudios();
        render();
      };
    });
    h.querySelectorAll("[data-aup]").forEach((el) => {
      el.onclick = () => uploadAudioFile(+el.dataset.aup, el);
    });
    h.querySelectorAll("[data-aen]").forEach((el) => {
      el.onchange = () => {
        const i = +el.dataset.aen;
        const f = audioSlots()[i];
        if (!f) return;
        st.enables[f.name] = el.checked;
        const row = el.closest(".aif-mrow");
        if (row) row.classList.toggle("off", !el.checked);
      };
    });

    // ---- 多路视频：每路挑 / 传 / 清 + 启用开关
    h.querySelectorAll("[data-vpick]").forEach((el) => {
      el.onclick = () => openVidPicker(+el.dataset.vpick);
    });
    h.querySelectorAll("[data-vup]").forEach((el) => {
      el.onclick = () => uploadVideoFile(+el.dataset.vup, el);
    });
    h.querySelectorAll("[data-vclear]").forEach((el) => {
      el.onclick = () => {
        const i = +el.dataset.vclear;
        putVideo(i, { path: "", name: "", url: "", duration: 0 });
        render();
      };
    });
    h.querySelectorAll("[data-ven]").forEach((el) => {
      el.onchange = () => {
        const i = +el.dataset.ven;
        const f = videoSlots()[i];
        if (!f) return;
        st.enables[f.name] = el.checked;
        const row = el.closest(".aif-mrow");
        if (row) row.classList.toggle("off", !el.checked);
      };
    });
    h.querySelectorAll("[data-vkeep]").forEach((el) => {
      el.onchange = () => {
        const f = videoSlots()[+el.dataset.vkeep];
        if (f) st.keepAudio[f.name] = el.checked;
      };
    });
    const vk = h.querySelector("#aiVidKeep");
    if (vk) {
      const f0 = videoSlots()[0];
      vk.onchange = () => { if (f0) st.keepAudio[f0.name] = vk.checked; };
    }

    // 更多参数展开过就别每次重绘都收起来（选图会触发重绘）
    const det = h.querySelector("details.aif-more");
    if (det) det.ontoggle = () => { st.moreOpen = det.open; };

    h.querySelectorAll("[data-fd]").forEach((el) => {
      el.onchange = () => {
        const n = el.dataset.fd;
        const f = (st.wf.fields || []).find((x) => x.name === n);
        st.values[n] = f && (f.kind === "int" || f.kind === "float") ? Number(el.value) : el.value;
        // 时长和帧数是一回事：改了时长顺手把帧数按 24fps 换掉，
        // 不然两个参数各说各话，生成出来跟设的秒数对不上
        if (f && f.role === "duration") {
          const ff = (st.wf.fields || []).find((x) => x.role === "frames");
          if (ff) {
            st.values[ff.name] = Math.round(Number(st.values[n]) * 24);
            const inp = h.querySelector(`[data-fd="${ff.name}"]`);
            if (inp) inp.value = st.values[ff.name];
          }
        }
      };
    });

    h.querySelector("#aiGo").onclick = submit;
    updateAudioHint();
  }

  // ---------------------------------------------------------------- 提示词输入 + @ 引用
  function openMent() {
    const box = document.getElementById("aiMent");
    if (!box) return;
    const items = mentItems();
    st.mentIdx = 0;
    box.innerHTML = items.length
      ? items.map((it, i) => `<div class="it ${i === 0 ? "on" : ""}" data-i="${i}">
           <span class="tk">@${esc(it.tok)}</span>
           <span class="nm">${esc(it.name)}</span>
           <span class="k">${esc(it.kind)}</span>
         </div>`).join("")
      : `<div class="none">还没有可选的素材：先在上面选图 / 选口播段</div>`;
    box.hidden = false;
    box.querySelectorAll(".it").forEach((el) => {
      el.onmousedown = (e) => { e.preventDefault(); insertMent(items[+el.dataset.i].tok); };
    });
  }

  function closeMent() {
    const box = document.getElementById("aiMent");
    if (box) { box.hidden = true; box.innerHTML = ""; }
  }

  function paintMentSel() {
    document.querySelectorAll("#aiMent .it").forEach((el, i) => {
      el.classList.toggle("on", i === st.mentIdx);
    });
  }

  function insertMent(tok) {
    const ta = document.getElementById("aiPrompt");
    if (!ta) return;
    // 点下方素材条时焦点不在输入框，插到末尾；在框里就插在光标处
    const focused = document.activeElement === ta;
    const pos = focused ? (ta.selectionStart ?? ta.value.length) : ta.value.length;
    const before = ta.value.slice(0, pos);
    // 把已经敲出来的那个 @ 吃掉，避免出现 @@图像1
    const m = /[@＠][^\s@]*$/.exec(before);
    const start = m ? pos - m[0].length : pos;
    const token = "@" + tok + " ";
    ta.value = before.slice(0, start) + token + ta.value.slice(pos);
    const caret = start + token.length;
    ta.setSelectionRange(caret, caret);
    st.draft = ta.value;
    const f = (st.wf.fields || []).find((x) => x.role === "prompt");
    if (f) st.values[f.name] = ta.value;
    closeMent();
    updatePromptNote();
    ta.focus();
  }

  function bindPrompt() {
    const ta = document.getElementById("aiPrompt");
    if (!ta) return;
    ta.oninput = () => {
      st.draft = ta.value;
      // 他动过笔就别再塞默认模板；清空了算重新开始，下次换工作流还能给
      st.draftTouched = !!ta.value.trim();
      const f = (st.wf.fields || []).find((x) => x.role === "prompt");
      if (f) st.values[f.name] = ta.value;
      updatePromptNote();
      const at = ta.value.slice(0, ta.selectionStart ?? ta.value.length);
      if (/[@＠][^\s@]*$/.test(at)) openMent(); else closeMent();
    };
    ta.onblur = () => setTimeout(closeMent, 140);
    ta.onclick = () => {
      const at = ta.value.slice(0, ta.selectionStart ?? 0);
      if (/[@＠][^\s@]*$/.test(at)) openMent();
    };
    ta.onkeydown = (e) => {
      const box = document.getElementById("aiMent");
      if (!box || box.hidden) return;
      const items = [...box.querySelectorAll(".it")];
      if (!items.length) return;
      if (e.key === "Escape") { e.preventDefault(); closeMent(); return; }
      if (e.key === "Enter" || e.key === "Tab") {
        e.preventDefault();
        const list = mentItems();
        insertMent(list[Math.min(st.mentIdx, list.length - 1)].tok);
        return;
      }
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        const d = e.key === "ArrowDown" ? 1 : -1;
        st.mentIdx = (st.mentIdx + d + items.length) % items.length;
        paintMentSel();
      }
    };
    document.querySelectorAll("[data-ment]").forEach((el) => {
      el.onclick = (e) => { e.preventDefault(); ta.focus(); insertMent(el.dataset.ment); };
    });
  }

  // 回退到你手写的那版：AI 那版整段扔掉，框子交还给你重新改
  function backToDraft() {
    const ta = document.getElementById("aiPrompt");
    const f = (st.wf.fields || []).find((x) => x.role === "prompt");
    st.draft = st.draftBefore || "";
    st.draftBefore = null;
    if (f) st.values[f.name] = st.draft;
    if (ta) {
      ta.value = st.draft;
      ta.style.height = "";      // 官方格式把框撑高过，回退时放开交给 rows 管
      ta.focus();
    }
    updatePromptNote();
    syncBackBtn();
    const out = document.getElementById("aiOptMsg");
    if (out) {
      out.className = "aif-optmsg";
      out.textContent = "已回到你原来写的那版，改完可以重新点 AI 优化。";
    }
  }

  // 优化/起稿是就地改 textarea（不重绘整块），原稿块得跟着单独刷新。
  // 名字沿用 syncBackBtn：它原来就是「上次优化留下的痕迹要不要显示」这件事。
  function syncBackBtn() {
    syncOrigBlock();
  }

  // 增删图会让编号整体前移/后移：按"原来那张图"去找新位置，别让 @图像2 悄悄指到别的图
  function renumberMentions(before) {
    if (!st.draft) return;
    st.draft = st.draft.replace(/[@＠]\s*(图像|图片|图|image|img)\s*([1-9])/gi, (all, w, n) => {
      const path = before[+n - 1];
      const k = path ? st.picked.findIndex((p) => p.path === path) : -1;
      return k >= 0 ? `@图像${k + 1}` : all;
    });
    const f = (st.wf.fields || []).find((x) => x.role === "prompt");
    if (f) st.values[f.name] = st.draft;
  }

  // 把选中的图按顺序写进 image1..N
  async function syncImages() {
    const fields = (st.wf.fields || []).filter((f) => /^image\d+$/.test(f.role || ""));
    fields.forEach((f, i) => {
      if (i < st.picked.length) st.files[f.name] = st.picked[i].path;
      else delete st.files[f.name];
    });
    if (st.picked.length) await loadNotes(st.picked.map((p) => p.path));
  }

  function msg(text, kind) {
    const el = document.getElementById("aiMsg");
    if (!el) return;
    el.hidden = !text;
    el.className = "aif-msg" + (kind ? " " + kind : "");
    el.innerHTML = text || "";
  }

  // 平台没有"禁用参考视频音轨"这种参数（这个工作流 39 个参数、市场上 155 个都没有），
  // 只能上传前把音轨剥掉：勾了「原声」的那一路原样上传，其余先转一份无声副本。
  async function stripVideoAudio(sendFiles) {
    for (const f of st.wf.fields || []) {
      if (f.media_type !== "video") continue;
      const p = sendFiles[f.name];
      if (!p || st.keepAudio[f.name] !== false) continue;   // 默认保留原声，只有明确勾掉才剥
      const r = await api("/api/video-strip-audio", {
        method: "POST", body: JSON.stringify({ path: p }),
      });
      if (r && r.path) sendFiles[f.name] = r.path;
    }
  }

  async function submit() {
    if (st.busy) return;
    const wf = st.wf;
    if (!wf) return;
    // 先查音频：这一段没配音是最常见的"点了没反应"，得当面说清楚
    const aprob = audioProblem();
    if (aprob) { msg(esc(aprob), "err"); return; }
    // @ 了不存在的素材就别发：生成出来的画面跟预期不一样，钱白花
    const bad = badMentions();
    if (bad.length) {
      msg(`提示词里的 ${esc(bad.join("、"))} 没有对应素材：先把图/音频选上，或改掉这处引用`, "err");
      return;
    }
    // 提示词是空的：不替用户做主，但也不把他卡死在这儿 —— 先本地起一版给他看
    const pf = (wf.fields || []).find((f) => f.role === "prompt");
    if (pf && !String(st.draft || "").trim()) {
      try {
        const r = await api(`/api/storyboards/${st.sid}/shots/${encodeURIComponent(st.shotId)}/ai-prompt-build`, {
          method: "POST",
          body: JSON.stringify({
            mode: wf.mode, segment_index: st.audioSeg,
            duration: st.setup.effective_duration || st.setup.shot.duration,
            refs: st.picked.map((p) => ({ role: p.role, name: p.name })),
            hint: "",
            video: videoArg(),
          }),
        });
        st.draft = r.prompt;
        st.values[pf.name] = r.prompt;
        const ta0 = document.getElementById("aiPrompt");
        if (ta0) ta0.value = r.prompt;
        updatePromptNote();
      } catch (e) { /* 起稿失败就让下面的必填校验兜底 */ }
      msg("提示词还是空的：我先按分镜信息起了一版放在上面，看一眼（可以直接改），确认没问题再点生成。");
      return;
    }
    // 必填的文件槽位没给就别提交，省得白扣一次钱
    for (const f of wf.fields || []) {
      if (!f.required) continue;
      if (f.kind === "file" && !st.files[f.name]) {
        msg(`「${esc(f.label)}」还没选${f.media_type === "image" ? "图" : "文件"}`, "err");
        return;
      }
      if (f.role === "prompt" && !String(st.values[f.name] || "").trim()) {
        msg("提示词是空的", "err");
        return;
      }
    }

    // 素材槽的开关：传了文件默认开（后端按 uploads 判断），
    // 界面上把某一路手动关掉了就在这里明确写 false，别让"传了但这一镜不用"落空
    for (const f of wf.fields || []) {
      if (f.role !== "enable" || !f.enable_for) continue;
      if (!st.files[f.enable_for]) continue;
      // st.enables 是按"素材字段"记的（node_700_audio），这里拿的是开关字段的名字
      st.values[f.name] = st.enables[f.enable_for] !== false;
    }

    // 关掉的那一路就别上传了：平台只认启用中的素材，传上去也是白占带宽
    const sendFiles = { ...st.files };
    for (const f of wf.fields || []) {
      if (f.role === "enable" && f.enable_for && st.enables[f.enable_for] === false) {
        delete sendFiles[f.enable_for];
      }
    }

    st.busy = true;
    const go = document.getElementById("aiGo");
    if (go) { go.disabled = true; go.textContent = "提交中…"; }
    const willMute = (wf.fields || []).some(
      (f) => f.media_type === "video" && sendFiles[f.name] && st.keepAudio[f.name] === false
    );
    msg(willMute ? "正在去掉参考视频的音轨…" : "正在提交…");

    try {
      await stripVideoAudio(sendFiles);
      const r = await api(`/api/storyboards/${st.sid}/shots/${encodeURIComponent(st.shotId)}/ai-run`, {
        method: "POST",
        body: JSON.stringify({
          workflow_id: wf.id,
          values: st.values,
          files: sendFiles,
          // 原稿一起存进任务：出片不满意时要在任务里对着两版改，不能只有提交上去那版
          prompt_before: String(st.draftBefore || ""),
        }),
      });
      msg("已提交，排队中…（关掉这个窗口也会继续跑，进度看页面上的「AI 出画面任务」）");
      // 通知外面那层页面开始轮询，不然关掉弹窗就再也看不到进度了
      try { document.dispatchEvent(new CustomEvent("aishot:submitted", { detail: { task_id: r.task_id } })); } catch (e) {}
      // 后台是 5 条并行：这一条在跑的时候还能接着抽，别把按钮焊死
      st.busy = false;
      poll(r.task_id);
    } catch (e) {
      st.busy = false;
      if (go) { go.disabled = false; go.textContent = "生成"; }
      msg(esc(e.message || "提交失败"), "err");
    }
  }

  function poll(tid) {
    const host0 = host();
    // 同一镜头重新提交时旧定时器还在跑，不停掉两个 tick 会互相覆盖进度
    if (st.poll) { clearTimeout(st.poll); st.poll = null; }
    if (!host0.querySelector("#aiPbar")) {
      const box = document.createElement("div");
      box.id = "aiPbar";
      box.className = "aif-pbar";
      box.innerHTML = '<div class="bar"><i style="width:2%"></i></div><div class="tx"></div>';
      const m = host0.querySelector(".ai-foot");
      if (m) m.parentNode.insertBefore(box, m);
    }
    const bar = host0.querySelector("#aiPbar .bar i");
    const tx = host0.querySelector("#aiPbar .tx");
    const go = document.getElementById("aiGo");
    // 一条在跑就把按钮锁住：同参数连点等于重复扣费，用户明确不要这个入口
    if (go) {
      go.disabled = true;
      go.textContent = "生成中…";
      go.title = "";
    }

    const tick = async () => {
      if (!st) return;
      try {
        const t = await api(`/api/tasks/${tid}`);
        const pct = Math.max(2, Math.min(100, Number(t.progress) || 0));
        if (bar) bar.style.width = pct + "%";
        const ph = PHASE_CN[t.phase] || t.phase || t.status_cn || "";
        if (tx) tx.textContent = ph + (t.result && t.result.eta_sec ? ` · 约 ${Math.round(t.result.eta_sec)} 秒` : "");
        if (t.status === "succeeded") {
          const r = t.result || {};
          st.poll = null;
          st.busy = false;
          msg(`已生成 ${r.duration ? r.duration + " 秒" : ""}，已配到 ${esc(st.shotId)}。关掉这个窗口，画面就在镜头上。`, "ok");
          if (bar) bar.style.width = "100%";
          if (go) { go.disabled = false; go.textContent = "生成"; go.title = ""; }
          // 只通知外面那层刷一次工程，不重载页面：
          // 整页刷新会把别的镜头正在跑的进度条、没提交的参数一起冲掉
          try {
            document.dispatchEvent(new CustomEvent("aishot:done",
              { detail: { task_id: tid, shot_id: st.shotId } }));
          } catch (e) {}
          return;
        }
        if (t.status === "failed" || t.status === "cancelled") {
          st.busy = false;
          st.poll = null;
          if (go) { go.disabled = false; go.textContent = "重新提交"; go.title = ""; }
          msg(`生成失败：${esc(t.error || t.status)}`, "err");
          return;
        }
        st.poll = setTimeout(tick, 2500);
      } catch (e) {
        st.poll = setTimeout(tick, 4000);
      }
    };
    tick();
  }

  window.AiShot = { open, close };
})();
