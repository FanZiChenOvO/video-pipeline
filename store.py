"""本地存储层：任务队列、分镜、已上传资源的缓存。

用短连接 + WAL，网页线程和后台 worker 同时读写不会互相锁死。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from paths import ROOT            # exe 同级，见 paths.py
DB_PATH = ROOT / "data" / "library.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id            TEXT PRIMARY KEY,
  kind          TEXT NOT NULL,
  status        TEXT NOT NULL,
  storyboard_id TEXT,
  segment_index INTEGER,
  label         TEXT,
  payload       TEXT,
  run_order_id  TEXT,
  result        TEXT,
  error         TEXT,
  cost          TEXT,
  progress      INTEGER DEFAULT 0,
  phase         TEXT,
  created_at    TEXT,
  updated_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_status  ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_sb      ON tasks(storyboard_id, segment_index);

CREATE TABLE IF NOT EXISTS storyboards (
  id         TEXT PRIMARY KEY,
  title      TEXT,
  doc        TEXT,
  status     TEXT,
  category_id TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS asset_cache (
  path       TEXT PRIMARY KEY,
  media_type TEXT,
  asset_uri  TEXT,
  created_at TEXT,
  -- 平台给的有效期（epoch 秒）。temp_input 资源只活 48 小时，
  -- 到期后 asset:// 会被判「资源已过期」，必须重传，不能拿老地址复用。
  expires_at REAL,
  -- 上传时的文件指纹（大小-mtime）。同路径文件被覆盖后必须重传，
  -- 否则会把旧内容顶上去（比如重录的配音还唱着上一版）。
  file_sig   TEXT
);

CREATE TABLE IF NOT EXISTS favorites (
  workflow_id  TEXT PRIMARY KEY,
  title        TEXT,
  description  TEXT,
  owner_name   TEXT,
  quote_amount TEXT,
  note         TEXT,
  created_at   TEXT
);

CREATE TABLE IF NOT EXISTS project_versions (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  sid        TEXT NOT NULL,
  label      TEXT,
  doc        TEXT,
  created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_pv_sid ON project_versions(sid);

CREATE TABLE IF NOT EXISTS char_categories (
  id         TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  sort       INTEGER DEFAULT 0,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS characters (
  id             TEXT PRIMARY KEY,
  name           TEXT NOT NULL,
  category_id    TEXT,
  note           TEXT,
  voice_ref      TEXT,
  emotion_audios TEXT,
  ref_images     TEXT,
  stills         TEXT,
  created_at     TEXT,
  updated_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_chars_cat ON characters(category_id);

-- ================================================================ 素材库
-- 原片：上传进来的长视频。不切，只记路径和元信息
CREATE TABLE IF NOT EXISTS sources (
  id          TEXT PRIMARY KEY,
  category_id TEXT,
  name        TEXT,
  rel_path    TEXT,
  duration    REAL DEFAULT 0,
  width       INTEGER DEFAULT 0,
  height      INTEGER DEFAULT 0,
  fps         REAL DEFAULT 0,
  vcodec      TEXT,
  acodec      TEXT,
  size        INTEGER DEFAULT 0,
  note        TEXT,
  created_at  TEXT,
  lib         TEXT NOT NULL DEFAULT 'mat',
  sub         TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_src_cat ON sources(category_id);

-- 片段：时间码引用。frames 存三帧图/场景帧的 json 数组，strip 是胶片条
CREATE TABLE IF NOT EXISTS clips (
  id          TEXT PRIMARY KEY,
  source_id   TEXT NOT NULL,
  category_id TEXT,
  name        TEXT,
  t_in        REAL NOT NULL DEFAULT 0,
  t_out       REAL NOT NULL DEFAULT 0,
  cover       TEXT,
  frames      TEXT,
  strip       TEXT,
  summary     TEXT,
  note        TEXT,
  status      TEXT DEFAULT 'extracting',
  err         TEXT,
  origin      TEXT NOT NULL DEFAULT '',   -- 'ai' = AI 抽卡产物，默认不进素材库
  created_at  TEXT,
  updated_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_clips_src ON clips(source_id);
CREATE INDEX IF NOT EXISTS idx_clips_cat ON clips(category_id);

-- 标签维度（大类型）：主体内容 / 景别 / 运镜 ……
-- 以前是写死的常量，现在落库，用户自己加维度、改名、拖顺序、删掉用不上的
CREATE TABLE IF NOT EXISTS tag_axes (
  key     TEXT PRIMARY KEY,
  name    TEXT NOT NULL,
  sort    INTEGER DEFAULT 0,
  builtin INTEGER DEFAULT 0,
  lib     TEXT DEFAULT 'mat'          -- mat=素材库 / ai=ai库
);

-- 标签词表：受控，按维度分轴；两个库各有一套，互不串
CREATE TABLE IF NOT EXISTS tags (
  id         TEXT PRIMARY KEY,
  axis       TEXT NOT NULL,
  name       TEXT NOT NULL,
  sort       INTEGER DEFAULT 0,
  created_at TEXT,
  lib        TEXT DEFAULT 'mat',      -- mat=素材库 / ai=ai库
  UNIQUE(lib, axis, name)
);

-- 用户主动删掉的默认项（品类 / 维度 / 标签）记一笔。
-- 启动时补默认值的逻辑要先查这张表，否则「删了 → 重启 → 又回来」，删不掉。
CREATE TABLE IF NOT EXISTS seed_tombstones (
  kind       TEXT NOT NULL,          -- category / axis / tag
  key        TEXT NOT NULL,          -- 品类id / 维度key / "axis/标签名"
  deleted_at TEXT,
  PRIMARY KEY (kind, key)
);

CREATE TABLE IF NOT EXISTS clip_tags (
  clip_id TEXT NOT NULL,
  tag_id  TEXT NOT NULL,
  PRIMARY KEY (clip_id, tag_id)
);
CREATE INDEX IF NOT EXISTS idx_ct_tag ON clip_tags(tag_id);

-- 素材匹配建议：配音完成后算出来的候选清单，用户确认后才写进 shots[].asset
-- 单独存一张表，不混进 storyboards.doc，避免污染导出的工程 JSON
CREATE TABLE IF NOT EXISTS match_plans (
  sid        TEXT PRIMARY KEY,
  doc        TEXT NOT NULL,
  created_at TEXT
);

-- 分镜草稿：把配音段拆成镜头的方案，用户确认后才写进 shots
CREATE TABLE IF NOT EXISTS shot_plans (
  sid        TEXT PRIMARY KEY,
  doc        TEXT NOT NULL,
  created_at TEXT
);

-- 看图结果缓存：同一张角色图会在几十个镜头里反复用，按内容哈希认一次就够
CREATE TABLE IF NOT EXISTS image_notes (
  path       TEXT PRIMARY KEY,
  sha        TEXT,
  note       TEXT,
  kind       TEXT,
  frame      TEXT,
  model      TEXT,
  updated_at TEXT
);

-- 主体分类档案：怎么从文案认出这一类的画面。
-- 挂在 tags.id 上，分类改名/改排序都不影响；删标签时一起删。
-- 以前这套词表写死在 matcher.py 里，靠分类名相等来对齐，用户一改名就断了。
CREATE TABLE IF NOT EXISTS subject_profiles (
  tag_id     TEXT PRIMARY KEY,
  cues       TEXT DEFAULT '[]',
  weight     REAL DEFAULT 1.0,
  note       TEXT DEFAULT '',
  updated_at TEXT
);
"""


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class _Conn(sqlite3.Connection):
    """`with _conn() as c` 是「一次事务」，退出时提交/回滚并关闭连接。

    两件事一起做：

    1. **退出即关连接**。sqlite3 的 `with conn` 只管事务，**不关连接**；以前 80 多个
       调用点每调一次 store 就漏一个句柄，WAL 一直 checkpoint 不掉（曾涨到比主库还大）。
    2. **事务一律 BEGIN IMMEDIATE**，不再让 Python 用默认的 DEFERRED 懒开事务。
       WAL 下 DEFERRED 事务先取读快照，等到第一条写语句才升级成写事务；这时如果
       别的线程已经往 WAL 里写过，升级拿不到一致快照，SQLite 报的是
       `attempt to write a readonly database`（SQLITE_READONLY，不是 busy），
       busy_timeout 根本不会重试 —— 启动补切片几十个线程和后端任务一起写的时候
       就偶发任务直接失败。开事务时就把写锁拿到手，抢不到会按 busy_timeout 排队。
    """

    def __init__(self, *args, **kwargs):
        kwargs["isolation_level"] = None      # 事务由下面的 __enter__ 显式开
        super().__init__(*args, **kwargs)
        self._in_tx = False

    def __enter__(self):
        if not self._in_tx:
            # READONLY 有时是「另一份程序刚关掉最后一个连接、把 -wal/-shm 顺手删了」
            # 这类瞬时状态：SQLite 下次打开会重建，重试一两次就正常。真拿到
            # database is locked 说明有人在长事务里，不重试，直接抛给调用方。
            for attempt in range(3):
                try:
                    super().execute("BEGIN IMMEDIATE")
                    self._in_tx = True
                    return self
                except sqlite3.OperationalError as e:
                    if "readonly" not in str(e) or attempt == 2:
                        self.close()
                        raise
                    time.sleep(0.05 * (attempt + 1))
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            super().execute("ROLLBACK" if exc_type else "COMMIT")
        except sqlite3.OperationalError:
            pass                              # executescript 会先提交，可能已经没有事务
        finally:
            self._in_tx = False
            self.close()
        return False

    def executescript(self, sql_script):
        # executescript 内部先 COMMIT 再跑脚本，跑完我们的事务就没了；
        # 补一个回去，让 init_db 里脚本之后的 ALTER 仍然在同一笔事务里。
        out = super().executescript(sql_script)
        if self._in_tx:
            super().execute("BEGIN IMMEDIATE")
        return out


_KEEPER: sqlite3.Connection | None = None


def keep_warm() -> None:
    """留一条常驻连接占着库，别让「最后一个连接关闭」把 -wal/-shm 删掉。

    库里全是短连接（一次 store 调用一个），只要某瞬间全关完，SQLite 就会删掉
    -wal/-shm；另一个进程正持着连接做写的时候，下一次 BEGIN IMMEDIATE 会撞上
    ``attempt to write a readonly database``。进程里常驻一条，就不会走到那一步。
    """
    global _KEEPER
    if _KEEPER is not None:
        return
    try:
        k = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
        k.row_factory = sqlite3.Row
        k.execute("PRAGMA busy_timeout=8000")
        k.execute("SELECT 1").fetchall()          # 真打开一次，别等懒加载
        _KEEPER = k
    except sqlite3.Error:
        _KEEPER = None


def _conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=15, factory=_Conn)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=8000")
    # journal_mode 是持久设置，写在库文件头里，不需要每建一个连接就设一次。
    # 每次连接都执行 PRAGMA journal_mode=WAL 要抢排他锁：并发一高就拿不到，
    # 连接随后被 SQLite 当成只读，报 "attempt to write a readonly database"。
    # 先读一次（纯读，不拿写锁），不是 WAL 才改。
    if str(c.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
        c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    return c


def _mark_legacy_ai_drafts(c) -> None:
    """把老库里「生成完就自动入库」的 AI 成片转成草稿（origin='ai'）。

    以前每次出片都直接 add_clip，跑十条能用的只有一条，素材库被挤满。
    加 origin 列时顺手清一遍：已经被工程应用过的（ai_videos / asset.ref）算采用，
    留着可见；剩下的全标草稿，素材库不再列出来（文件不删，任务记录里照样能预览/应用）。
    """
    used: set[str] = set()
    for r in c.execute("SELECT doc FROM storyboards"):
        try:
            doc = json.loads(r["doc"] or "{}")
        except (TypeError, ValueError):
            continue
        for seg in ((doc.get("audio") or {}).get("segments") or []):
            if not isinstance(seg, dict):
                continue
            for v in (seg.get("ai_videos") or []):
                cid = (v or {}).get("clip_id")
                if cid:
                    used.add(str(cid))
            a = seg.get("asset") or {}
            if a.get("source") == "ai" and a.get("ref"):
                used.add(str(a["ref"]))
    rows = c.execute(
        "SELECT id FROM clips WHERE COALESCE(summary,'')='AI 生成'"
        "   OR EXISTS(SELECT 1 FROM sources s WHERE s.id=clips.source_id"
        "              AND s.rel_path LIKE '%AI生成%')").fetchall()
    for r in rows:
        if r["id"] not in used:
            c.execute("UPDATE clips SET origin='ai' WHERE id=?", (r["id"],))


def init_db() -> None:
    with _conn() as c:
        c.executescript(SCHEMA)
        # 旧库补列：收藏表后加的 description
        cols = {r["name"] for r in c.execute("PRAGMA table_info(favorites)")}
        if "description" not in cols:
            c.execute("ALTER TABLE favorites ADD COLUMN description TEXT")
        # 工程化后加的：类目、进度
        sb_cols = {r["name"] for r in c.execute("PRAGMA table_info(storyboards)")}
        if "category_id" not in sb_cols:
            c.execute("ALTER TABLE storyboards ADD COLUMN category_id TEXT")
        # 手工拖拽的排序位。NULL / 0 = 没挪过，按创建时间倒序排在最前面，
        # 一旦有人在列表里拖过一次，整批重编号成 10、20、30…
        if "sort" not in sb_cols:
            c.execute("ALTER TABLE storyboards ADD COLUMN sort REAL")
        t_cols = {r["name"] for r in c.execute("PRAGMA table_info(tasks)")}
        if "progress" not in t_cols:
            c.execute("ALTER TABLE tasks ADD COLUMN progress INTEGER DEFAULT 0")
        if "phase" not in t_cols:
            c.execute("ALTER TABLE tasks ADD COLUMN phase TEXT")
        # 片段落盘的实体文件（相对 素材库/ 的路径）。空 = 还没切好。
        # 整片入库的直接指向原片，不复制；真切片的是 <品类>/片段/<名字>.mp4。
        c_cols = {r["name"] for r in c.execute("PRAGMA table_info(clips)")}
        if "file" not in c_cols:
            c.execute("ALTER TABLE clips ADD COLUMN file TEXT DEFAULT ''")
        # 片段来源。'ai' = 平台抽卡出来的，默认不算素材（人应用了才算）。
        # 以前 AI 成片是直接入库的，加列顺手把老数据标一遍：被工程用着的保留，其余转草稿。
        if "origin" not in c_cols:
            c.execute("ALTER TABLE clips ADD COLUMN origin TEXT NOT NULL DEFAULT ''")
            _mark_legacy_ai_drafts(c)
        # 素材归属哪个库：'mat' = 素材库（实拍/上传），'ai' = ai库（AI 出的片子）。
        # rel_path 是相对各自库根的路径，所以换库不改文件名，只改前缀根。
        src_cols = {r["name"] for r in c.execute("PRAGMA table_info(sources)")}
        if "lib" not in src_cols:
            c.execute("ALTER TABLE sources ADD COLUMN lib TEXT NOT NULL DEFAULT 'mat'")
        # ai库 下再分小类：'seg' = AI口播视频，'custom' = 自定义AI视频
        if "sub" not in src_cols:
            c.execute("ALTER TABLE sources ADD COLUMN sub TEXT NOT NULL DEFAULT ''")
        # 素材有效期。老库没这一列，补上后所有 cached 行 expires_at 为 NULL，
        # 会被当成「不知道什么时候过期」→ 一律重传一次，正好把已经死掉的地址清掉。
        a_cols = {r["name"] for r in c.execute("PRAGMA table_info(asset_cache)")}
        if "expires_at" not in a_cols:
            c.execute("ALTER TABLE asset_cache ADD COLUMN expires_at REAL")
        if "file_sig" not in a_cols:
            c.execute("ALTER TABLE asset_cache ADD COLUMN file_sig TEXT")
        # 标签也按库分开：素材库一套、ai库 一套，同名标签各建各的，互相看不见。
        # 老库是 UNIQUE(axis,name)，两库同名就撞了，所以要把 tags 重建一次。
        t_cols = {r["name"] for r in c.execute("PRAGMA table_info(tags)")}
        if "lib" not in t_cols:
            c.execute("ALTER TABLE tags ADD COLUMN lib TEXT DEFAULT 'mat'")
        t_sql = (c.execute("SELECT sql FROM sqlite_master WHERE name='tags'").fetchone() or [""])[0]
        if "unique(lib" not in (t_sql or "").replace(" ", "").lower():
            c.execute("CREATE TABLE tags_new (id TEXT PRIMARY KEY, axis TEXT NOT NULL,"
                      " name TEXT NOT NULL, sort INTEGER DEFAULT 0, created_at TEXT,"
                      " lib TEXT DEFAULT 'mat', UNIQUE(lib, axis, name))")
            c.execute("INSERT OR IGNORE INTO tags_new(id,axis,name,sort,created_at,lib)"
                      " SELECT id,axis,name,sort,created_at,COALESCE(lib,'mat') FROM tags")
            c.execute("DROP TABLE tags")
            c.execute("ALTER TABLE tags_new RENAME TO tags")
        ax_cols = {r["name"] for r in c.execute("PRAGMA table_info(tag_axes)")}
        if "lib" not in ax_cols:
            c.execute("ALTER TABLE tag_axes ADD COLUMN lib TEXT DEFAULT 'mat'")
        # 小类型只属于 ai库：素材库的分类管理里不该冒出这一栏
        c.execute("UPDATE tags SET lib='ai' WHERE axis=?", (AI_KIND_AXIS,))
        c.execute("UPDATE tag_axes SET lib='ai' WHERE key=?", (AI_KIND_AXIS,))
        # 已经死掉的地址留着没用（复用前一律要查有效期），启动时顺手清一遍
        c.execute("DELETE FROM asset_cache WHERE expires_at IS NOT NULL AND expires_at < ?",
                  (time.time(),))
    seed_categories()
    seed_tags()


# ---------------------------------------------------------------- 看图缓存
def get_image_note(path: str, sha: str) -> dict | None:
    """同一路径且内容没变才算命中；图换过了（sha 不同）要重新看。"""
    if not path:
        return None
    with _conn() as c:
        r = c.execute("SELECT * FROM image_notes WHERE path=?", (path,)).fetchone()
    if not r:
        return None
    d = dict(r)
    if sha and d.get("sha") and d["sha"] != sha:
        return None
    return d


def put_image_note(path: str, sha: str, note: str, kind: str = "",
                   frame: str = "", model: str = "") -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO image_notes(path,sha,note,kind,frame,model,updated_at) "
            "VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET sha=excluded.sha,note=excluded.note,"
            "kind=excluded.kind,frame=excluded.frame,model=excluded.model,"
            "updated_at=excluded.updated_at",
            (path, sha, note, kind, frame, model, now()))


# ---------------------------------------------------------------- 任务
def create_task(kind: str, *, storyboard_id: str | None = None,                segment_index: int | None = None, label: str = "",
                payload: dict | None = None) -> str:
    tid = uuid.uuid4().hex[:12]
    ts = now()
    with _conn() as c:
        c.execute(
            "INSERT INTO tasks(id,kind,status,storyboard_id,segment_index,label,"
            "payload,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (tid, kind, "pending", storyboard_id, segment_index, label,
             json.dumps(payload or {}, ensure_ascii=False), ts, ts),
        )
    return tid


def update_task(tid: str, **fields: Any) -> None:
    if not fields:
        return
    for key in ("payload", "result"):
        if key in fields and not isinstance(fields[key], str):
            fields[key] = json.dumps(fields[key], ensure_ascii=False)
    fields["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in fields)
    with _conn() as c:
        c.execute(f"UPDATE tasks SET {cols} WHERE id=?",
                  (*fields.values(), tid))


def delete_task(tid: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM tasks WHERE id=?", (tid,))


def get_task(tid: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    return _task_dict(row) if row else None


def _task_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    for key in ("payload", "result"):
        if d.get(key):
            try:
                d[key] = json.loads(d[key])
            except (ValueError, TypeError):
                pass
    return d


def _day_bounds(start: str = "", end: str = "") -> tuple[str, str]:
    """把 YYYY-MM-DD 变成闭区间的字符串边界（created_at 存的是本地时间文本）。"""
    lo = f"{start} 00:00:00" if start else ""
    hi = f"{end} 23:59:59" if end else ""
    return lo, hi


def list_tasks(storyboard_id: str | None = None, limit: int = 200,
               start: str = "", end: str = "", kind: str = "") -> list[dict]:
    """按工程 / 日期区间 / 类型取任务。

    start、end 是 YYYY-MM-DD（含当天），空表示不限。
    """
    lo, hi = _day_bounds(start, end)
    where, args = [], []
    if storyboard_id:
        where.append("storyboard_id=?")
        args.append(storyboard_id)
    if lo:
        where.append("created_at>=?")
        args.append(lo)
    if hi:
        where.append("created_at<=?")
        args.append(hi)
    if kind:
        where.append("kind=?")
        args.append(kind)
    cond = (" WHERE " + " AND ".join(where)) if where else ""
    with _conn() as c:
        if storyboard_id:
            rows = c.execute(
                f"SELECT * FROM tasks{cond} ORDER BY segment_index, created_at",
                args).fetchall()
        else:
            rows = c.execute(
                f"SELECT * FROM tasks{cond} ORDER BY created_at DESC LIMIT ?",
                (*args, limit)).fetchall()
    return [_task_dict(r) for r in rows]


def task_days(start: str = "", end: str = "") -> list[dict]:
    """按天汇总任务数 / 成功数 / 消耗金额。

    金额按 created_at 归日（提交那天），与页面「今日 N」口径一致；
    跨零点跑完的任务算在前一天，误差可以忽略。
    """
    lo, hi = _day_bounds(start, end)
    where, args = [], []
    if lo:
        where.append("created_at>=?")
        args.append(lo)
    if hi:
        where.append("created_at<=?")
        args.append(hi)
    cond = (" WHERE " + " AND ".join(where)) if where else ""
    with _conn() as c:
        rows = c.execute(
            "SELECT substr(created_at,1,10) AS day,"
            "       COUNT(*) AS n,"
            "       SUM(CASE WHEN status='succeeded' THEN 1 ELSE 0 END) AS ok,"
            "       SUM(CASE WHEN status='failed'   THEN 1 ELSE 0 END) AS failed,"
            "       SUM(CASE WHEN cost IS NULL OR cost='' THEN 0"
            "                ELSE CAST(cost AS REAL) END) AS cost"
            f"  FROM tasks{cond} GROUP BY day ORDER BY day DESC", args).fetchall()
    return [{"date": r["day"], "n": r["n"], "ok": r["ok"] or 0,
             "failed": r["failed"] or 0, "cost": round(float(r["cost"] or 0), 4)}
            for r in rows]


def take_next_pending() -> dict | None:
    """原子取一条待办任务并标成 running，避免两个 worker 抢同一条。

    只认「这次真的把 pending 改成了 running」的那一次：并行消费线同时进来时，
    后到的 UPDATE 会命中 0 行，直接返回 None 让它去等下一轮，绝不能带着
    同一条任务去提交（那样同一次生成会被扣两次钱）。
    """
    with _conn() as c:
        row = c.execute(
            "SELECT * FROM tasks WHERE status='pending' ORDER BY created_at LIMIT 1"
        ).fetchone()
        if not row:
            return None
        cur = c.execute(
            "UPDATE tasks SET status='running', updated_at=? WHERE id=? AND status='pending'",
            (now(), row["id"]))
        if cur.rowcount != 1:
            return None
    return _task_dict(row)


def count_by_status() -> dict[str, int]:
    with _conn() as c:
        rows = c.execute("SELECT status, COUNT(*) n FROM tasks GROUP BY status").fetchall()
    return {r["status"]: r["n"] for r in rows}


def storyboard_titles(ids: list[str] | None) -> dict[str, str]:
    """批量取工程名：任务列表（尤其跨工程的总列表）要显示「属于哪个工程」。"""
    uniq = [i for i in dict.fromkeys(ids or []) if i]
    if not uniq:
        return {}
    marks = ",".join("?" * len(uniq))
    with _conn() as c:
        rows = c.execute(f"SELECT id, title FROM storyboards WHERE id IN ({marks})",
                         uniq).fetchall()
    return {r["id"]: (r["title"] or "") for r in rows}


# ---------------------------------------------------------------- 分镜
def save_storyboard(doc: dict, status: str | None = None) -> str:
    meta = doc.get("meta") or {}
    sid = meta.get("id") or uuid.uuid4().hex[:12]
    title = meta.get("title") or (doc.get("script") or {}).get("title") or sid
    cat = (meta.get("category_id") or "").strip()
    ts = now()
    with _conn() as c:
        exists = c.execute("SELECT status, created_at, category_id FROM storyboards WHERE id=?",
                           (sid,)).fetchone()
        if exists:
            c.execute("UPDATE storyboards SET title=?, doc=?, status=?, category_id=?,"
                      " updated_at=? WHERE id=?",
                      (title, json.dumps(doc, ensure_ascii=False),
                       status or exists["status"], cat or exists["category_id"], ts, sid))
        else:
            c.execute("INSERT INTO storyboards(id,title,doc,status,category_id,created_at,updated_at)"
                      " VALUES(?,?,?,?,?,?,?)",
                      (sid, title, json.dumps(doc, ensure_ascii=False),
                       status or "draft", cat, ts, ts))
    return sid


def get_storyboard(sid: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM storyboards WHERE id=?", (sid,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["doc"] = json.loads(d["doc"])
    return d


def list_storyboards() -> list[dict]:
    """列表用。顺手把段数、镜数、时长算出来，前端直接显示。

    排序：手工拖过的（sort 有值）按 sort 升序；没拖过的 sort 为 0，
    会排在拖过的前面，彼此之间按创建时间倒序——也就是"新工程总在最上面"。
    """
    with _conn() as c:
        rows = c.execute(
            "SELECT id,title,status,category_id,doc,created_at,updated_at,sort FROM storyboards "
            "ORDER BY COALESCE(sort, 0) ASC, created_at DESC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            doc = json.loads(d.pop("doc") or "{}")
        except ValueError:
            doc = {}
        audio = doc.get("audio") or {}
        segs = audio.get("segments") or []
        # 画面对白、空镜不配音，不参与「配了几段」的进度
        vo_segs = [s for s in segs if str(s.get("kind") or "vo") == "vo"]
        voiced = sum(1 for s in vo_segs if (s.get("duration") or 0) > 0)
        d["segments"] = len(vo_segs)
        d["segments_all"] = len(segs)
        d["voiced"] = voiced
        d["shots"] = len(doc.get("shots") or [])
        d["duration_sec"] = round(float(audio.get("duration_sec") or 0), 2)
        d["chars"] = sum(len(s.get("text") or "") for s in segs)
        out.append(d)
    return out


def set_project_category(sid: str, category_id: str) -> bool:
    """改工程分类，空字符串 = 未分类。

    不能走 save_storyboard：那里是 `cat or 原值`，空值会被当成"这次没改"，
    于是用户永远没法把工程改回未分类。这里直接写列 + doc.meta。
    """
    category_id = (category_id or "").strip()
    with _conn() as c:
        row = c.execute("SELECT doc FROM storyboards WHERE id=?", (sid,)).fetchone()
        if not row:
            return False
        try:
            doc = json.loads(row["doc"] or "{}")
        except ValueError:
            doc = {}
        meta = doc.get("meta")
        if not isinstance(meta, dict):
            meta = doc["meta"] = {}
        meta["category_id"] = category_id
        c.execute("UPDATE storyboards SET category_id=?, doc=?, updated_at=? WHERE id=?",
                  (category_id, json.dumps(doc, ensure_ascii=False), now(), sid))
    return True


def set_project_order(ids: list[str]) -> int:
    """按给定顺序整批重编号（10、20、30…），返回真正写进去的条数。

    只认库里存在的 id；前端多传、少传都不会把别的工程挤掉——
    没在 ids 里的那些保持原样，按创建时间排在最前面。
    """
    ids = [str(x) for x in (ids or []) if str(x or "").strip()]
    if not ids:
        return 0
    n = 0
    with _conn() as c:
        have = {r["id"] for r in c.execute("SELECT id FROM storyboards")}
        for i, sid in enumerate(ids):
            if sid not in have:
                continue
            c.execute("UPDATE storyboards SET sort=? WHERE id=?", (float((i + 1) * 10), sid))
            n += 1
    return n


def delete_storyboard(sid: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM storyboards WHERE id=?", (sid,))
        c.execute("DELETE FROM tasks WHERE storyboard_id=?", (sid,))
        c.execute("DELETE FROM project_versions WHERE sid=?", (sid,))
        c.execute("DELETE FROM match_plans WHERE sid=?", (sid,))


# ---------------------------------------------------------------- 素材匹配建议
def save_match_plan(sid: str, plan: dict) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO match_plans(sid,doc,created_at) VALUES(?,?,?)"
            " ON CONFLICT(sid) DO UPDATE SET doc=excluded.doc, created_at=excluded.created_at",
            (sid, json.dumps(plan, ensure_ascii=False), now()))


def get_match_plan(sid: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT doc,created_at FROM match_plans WHERE sid=?", (sid,)).fetchone()
    if not row:
        return None
    plan = json.loads(row["doc"])
    plan["created_at"] = row["created_at"]
    return plan


def drop_match_plan(sid: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM match_plans WHERE sid=?", (sid,))


# ---------------------------------------------------------------- 分镜草稿
def save_shot_plan(sid: str, plan: dict) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO shot_plans(sid,doc,created_at) VALUES(?,?,?)"
            " ON CONFLICT(sid) DO UPDATE SET doc=excluded.doc, created_at=excluded.created_at",
            (sid, json.dumps(plan, ensure_ascii=False), now()))


def get_shot_plan(sid: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT doc,created_at FROM shot_plans WHERE sid=?", (sid,)).fetchone()
    if not row:
        return None
    plan = json.loads(row["doc"])
    plan["created_at"] = row["created_at"]
    return plan


def drop_shot_plan(sid: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM shot_plans WHERE sid=?", (sid,))


# ---------------------------------------------------------------- 工程版本
def save_version(sid: str, label: str, doc: dict) -> int:
    """把当前 doc 存一版快照。配音回写时长前会自动存一次「配音前」。"""
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO project_versions(sid,label,doc,created_at) VALUES(?,?,?,?)",
            (sid, label, json.dumps(doc, ensure_ascii=False), now()))
        return int(cur.lastrowid)


def list_versions(sid: str) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT id,label,created_at,length(doc) AS size FROM project_versions"
            " WHERE sid=? ORDER BY id DESC", (sid,)).fetchall()
    return [dict(r) for r in rows]


def get_version(vid: int) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM project_versions WHERE id=?", (vid,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["doc"] = json.loads(d["doc"] or "{}")
    return d


# ---------------------------------------------------------------- 收藏
def add_favorite(workflow_id: str, *, title: str = "", description: str = "",
                 owner_name: str = "", quote_amount: str = "", note: str = "") -> None:
    """收藏工作流。已存在则更新快照，不动创建时间和备注。"""
    with _conn() as c:
        old = c.execute("SELECT note FROM favorites WHERE workflow_id=?",
                        (workflow_id,)).fetchone()
        keep_note = note if note != "" else (old["note"] if old else "")
        c.execute(
            "INSERT INTO favorites(workflow_id,title,description,owner_name,quote_amount,note,created_at)"
            " VALUES(?,?,?,?,?,?,?)"
            " ON CONFLICT(workflow_id) DO UPDATE SET title=excluded.title,"
            " description=excluded.description, owner_name=excluded.owner_name,"
            " quote_amount=excluded.quote_amount, note=excluded.note",
            (workflow_id, title, description, owner_name, quote_amount, keep_note, now()))


def remove_favorite(workflow_id: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM favorites WHERE workflow_id=?", (workflow_id,))


def list_favorites() -> list[dict]:
    with _conn() as c:
        rows = c.execute("SELECT * FROM favorites ORDER BY created_at DESC").fetchall()
    return [dict(r) for r in rows]


def favorite_ids() -> set[str]:
    with _conn() as c:
        rows = c.execute("SELECT workflow_id FROM favorites").fetchall()
    return {r["workflow_id"] for r in rows}


# ---------------------------------------------------------------- 资源缓存
# 留够余量：任务提交后要在队列里排一会儿、跑几分钟，卡着到期点复用等于必失败。
ASSET_MARGIN_SEC = 6 * 3600


def file_sig(path: str) -> str:
    """文件指纹：大小 + mtime。同路径重新导出/重录后指纹会变。"""
    try:
        st = os.stat(path)
        return f"{st.st_size}-{int(st.st_mtime)}"
    except OSError:
        return ""


def get_asset_uri(path: str, margin: int = ASSET_MARGIN_SEC) -> str | None:
    """只在还有足够有效期、且文件没被改过时才复用，否则返回 None 让调用方重传。

    老库里 expires_at / file_sig 是 NULL（加列之前写的），一律当失效处理——
    那些地址现在大概率已经死了，重传一次正好把这两列补上。
    """
    with _conn() as c:
        row = c.execute("SELECT asset_uri, expires_at, file_sig FROM asset_cache"
                        " WHERE path=?", (path,)).fetchone()
    if not row or not row["asset_uri"]:
        return None
    exp = row["expires_at"]
    if not exp or float(exp) - time.time() <= margin:
        return None
    if (row["file_sig"] or "") != file_sig(path):
        return None
    return row["asset_uri"]


def set_asset_uri(path: str, media_type: str, uri: str,
                  expires_at: float | None = None, sig: str | None = None) -> None:
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO asset_cache"
                  "(path,media_type,asset_uri,created_at,expires_at,file_sig)"
                  " VALUES(?,?,?,?,?,?)",
                  (path, media_type, uri, now(), expires_at,
                   sig if sig is not None else file_sig(path)))


def drop_asset_uri(path: str) -> None:
    """把某个文件的缓存作废（提交报过期时用，下次重传）。"""
    with _conn() as c:
        c.execute("DELETE FROM asset_cache WHERE path=?", (path,))


# ---------------------------------------------------------------- 角色库
DEFAULT_CATEGORIES = [
    ("cat_oufen", "藕粉", 10),
    ("cat_tianma", "天麻", 20),
    ("cat_other", "其他品", 90),
]


def _json_list(raw) -> list[str]:
    if not raw:
        return []
    try:
        v = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return [str(x) for x in v] if isinstance(v, list) else []


def _json_dict(raw) -> dict:
    if not raw:
        return {}
    try:
        v = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return v if isinstance(v, dict) else {}


def _buried(c, kind: str, key: str) -> bool:
    return bool(c.execute("SELECT 1 FROM seed_tombstones WHERE kind=? AND key=?",
                          (kind, key)).fetchone())


def _bury(c, kind: str, key: str) -> None:
    """记一笔「这个默认项是用户主动删的」，启动时别再补回来。"""
    c.execute("INSERT OR REPLACE INTO seed_tombstones(kind,key,deleted_at) VALUES(?,?,?)",
              (kind, key, now()))


def seed_categories() -> None:
    """首次启动灌入默认分类，之后用户自己增删。"""
    with _conn() as c:
        if c.execute("SELECT COUNT(*) n FROM char_categories").fetchone()["n"]:
            return
        ts = now()
        for cid, name, sort in DEFAULT_CATEGORIES:
            if _buried(c, "category", cid):
                continue
            c.execute("INSERT OR IGNORE INTO char_categories(id,name,sort,created_at)"
                      " VALUES(?,?,?,?)", (cid, name, sort, ts))


def list_categories() -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT g.*, (SELECT COUNT(*) FROM characters ch WHERE ch.category_id=g.id) n"
            " FROM char_categories g ORDER BY g.sort, g.created_at").fetchall()
    return [dict(r) for r in rows]


def add_category(name: str) -> dict:
    cid = "cat_" + uuid.uuid4().hex[:8]
    name = name.strip()
    with _conn() as c:
        max_sort = c.execute("SELECT COALESCE(MAX(sort),0) m FROM char_categories").fetchone()["m"]
        c.execute("INSERT INTO char_categories(id,name,sort,created_at) VALUES(?,?,?,?)",
                  (cid, name, int(max_sort) + 10, now()))
    return {"id": cid, "name": name}


def rename_category(cid: str, name: str) -> None:
    with _conn() as c:
        c.execute("UPDATE char_categories SET name=? WHERE id=?", (name.strip(), cid))


def reorder_categories(ids: list[str]) -> None:
    """按传进来的顺序重刷 sort（10,20,30…），拖一次全量提交。"""
    with _conn() as c:
        for i, cid in enumerate(ids):
            c.execute("UPDATE char_categories SET sort=? WHERE id=?", ((i + 1) * 10, cid))


def _doc_refs(doc_json: str) -> set[str]:
    """从工程/匹配计划的 JSON 里扒出所有被引用的 clip id。

    递归找 ref / clip_id 两个键：asset.ref、items[].best.clip_id、alts、fill、
    extra 都在这两个键里，不用按结构逐层写死。
    """
    out: set[str] = set()
    try:
        doc = json.loads(doc_json or "{}")
    except (TypeError, ValueError):
        return out

    def walk(node) -> None:
        if isinstance(node, dict):
            for k in ("ref", "clip_id"):
                v = node.get(k)
                if isinstance(v, str) and v:
                    out.add(v)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(doc)
    return out


def category_impact(cid: str) -> dict:
    """删品类前先算影响面，前端拿这个弹二次确认。

    品类和角色库共用一张表，所以删品类不只是删素材：
    角色会被移到「未分类」，工程也会变成未分类。
    """
    with _conn() as c:
        cat = c.execute("SELECT id,name FROM char_categories WHERE id=?", (cid,)).fetchone()
        if not cat:
            return {}
        clip_ids = {r["id"] for r in c.execute(
            "SELECT id FROM clips WHERE category_id=?", (cid,))}

        def cnt(sql: str) -> int:
            return int(c.execute(sql, (cid,)).fetchone()["n"] or 0)

        sources = cnt("SELECT COUNT(*) n FROM sources WHERE category_id=?")
        characters = cnt("SELECT COUNT(*) n FROM characters WHERE category_id=?")
        projects = cnt("SELECT COUNT(*) n FROM storyboards WHERE category_id=?")
        plans = [dict(r) for r in c.execute("SELECT sid, doc FROM match_plans")]
        sbs = [dict(r) for r in c.execute("SELECT id,title,doc FROM storyboards")]

    return {
        "id": cat["id"], "name": cat["name"],
        "clips": len(clip_ids), "sources": sources,
        "characters": characters, "projects": projects,
        # 已经配好素材、一删就失效的工程
        "affected_plans": [p["sid"] for p in plans if _doc_refs(p["doc"]) & clip_ids],
        "affected_projects": [{"id": r["id"], "title": r["title"] or r["id"]}
                              for r in sbs if _doc_refs(r["doc"]) & clip_ids],
    }


def category_files(cid: str) -> list[tuple[str, str]]:
    """这个品类素材在磁盘上的 (库, 相对路径)：原片 + 封面/胶片条/帧图。

    用真实记录反推，不按品类名拼目录：品类改过名的话，目录名和库里的名字对不上。
    库是 'mat'（素材库）或 'ai'（ai库），拼绝对路径时各自加自己的根。
    """
    with _conn() as c:
        srcs = c.execute("SELECT rel_path, lib FROM sources WHERE category_id=?",
                         (cid,)).fetchall()
        clips = c.execute("SELECT cover,strip,frames FROM clips WHERE category_id=?",
                          (cid,)).fetchall()
    out = [(r["lib"] or "mat", r["rel_path"]) for r in srcs if r["rel_path"]]
    # 帧图/封面一律在素材库里（缓存，不跟着 AI 成片搬）
    for cl in clips:
        for p in (cl["cover"], cl["strip"], *_json_list(cl["frames"])):
            if p:
                out.append(("mat", p))
    return out


def _strip_refs(doc: dict, clip_ids: set[str]) -> bool:
    """把分镜里指向已删片段的 asset 摘掉，返回有没有改动。

    只动 shots/segments 上的 asset，别的地方的 ref 一律不碰。
    片段没了，in/out 留着没意义，整块删掉前端就回到「未配素材」。
    """
    changed = False
    for key in ("shots", "segments"):
        for item in (doc.get(key) or []):
            if not isinstance(item, dict):
                continue
            a = item.get("asset")
            if not isinstance(a, dict):
                continue
            if a.get("ref") in clip_ids:
                item.pop("asset", None)
                changed = True
                continue
            extra = a.get("extra")
            if isinstance(extra, list):
                keep = [e for e in extra
                        if not (isinstance(e, dict) and e.get("ref") in clip_ids)]
                if len(keep) != len(extra):
                    a["extra"] = keep
                    changed = True
    return changed


def delete_category_cascade(cid: str) -> dict:
    """删品类 = 删掉这个品类下所有素材。

    素材（原片记录 + 切片记录 + 切片上的标签）一起删；
    角色不删，落到「未分类」；工程不删，category_id 清空。
    引用了这些片段的匹配计划整份作废，分镜里已确认的 asset 也摘掉，
    否则导出成片包时会静默用灰块占位，看着像素材丢了。
    """
    with _conn() as c:
        cat = c.execute("SELECT name FROM char_categories WHERE id=?", (cid,)).fetchone()
        if not cat:
            return {}
        clip_ids = {r["id"] for r in c.execute("SELECT id FROM clips WHERE category_id=?", (cid,))}
        for one in clip_ids:
            c.execute("DELETE FROM clip_tags WHERE clip_id=?", (one,))
        n_clips = c.execute("DELETE FROM clips WHERE category_id=?", (cid,)).rowcount
        n_src = c.execute("DELETE FROM sources WHERE category_id=?", (cid,)).rowcount
        n_ch = c.execute("UPDATE characters SET category_id='' WHERE category_id=?",
                         (cid,)).rowcount
        n_pj = c.execute("UPDATE storyboards SET category_id='' WHERE category_id=?",
                         (cid,)).rowcount

        plans = [dict(r) for r in c.execute("SELECT sid,doc FROM match_plans")]
        dropped = [p["sid"] for p in plans if _doc_refs(p["doc"]) & clip_ids]
        for sid in dropped:
            c.execute("DELETE FROM match_plans WHERE sid=?", (sid,))

        stripped = 0
        for sb in [dict(r) for r in c.execute("SELECT id,doc FROM storyboards")]:
            try:
                doc = json.loads(sb["doc"] or "{}")
            except (TypeError, ValueError):
                continue
            if not _strip_refs(doc, clip_ids):
                continue
            c.execute("UPDATE storyboards SET doc=?, updated_at=? WHERE id=?",
                      (json.dumps(doc, ensure_ascii=False), now(), sb["id"]))
            stripped += 1

        c.execute("DELETE FROM char_categories WHERE id=?", (cid,))
        _bury(c, "category", cid)      # 记住是用户删的，别在启动时又补回来
    return {"name": cat["name"], "clips": n_clips, "sources": n_src,
            "characters": n_ch, "projects": n_pj, "plans": len(dropped),
            "stripped_projects": stripped}


def _char_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["emotion_audios"] = _json_dict(d.get("emotion_audios"))
    d["ref_images"] = _json_list(d.get("ref_images"))
    d["stills"] = _json_list(d.get("stills"))
    d["voice_ref"] = d.get("voice_ref") or ""
    return d


def list_characters(category_id: str = "") -> list[dict]:
    with _conn() as c:
        if category_id:
            rows = c.execute("SELECT * FROM characters WHERE category_id=?"
                             " ORDER BY created_at", (category_id,)).fetchall()
        else:
            rows = c.execute("SELECT * FROM characters ORDER BY created_at").fetchall()
    return [_char_dict(r) for r in rows]


def get_character(cid: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM characters WHERE id=?", (cid,)).fetchone()
    return _char_dict(row) if row else None


def upsert_character(cid: str, *, name: str | None = None,
                     category_id: str | None = None, note: str | None = None,
                     voice_ref: str | None = None,
                     emotion_audios: dict | None = None,
                     ref_images: list | None = None,
                     stills: list | None = None) -> dict:
    """只更新传进来的字段，其余保留。返回最新记录。"""
    old = get_character(cid)
    ts = now()
    with _conn() as c:
        if not old:
            c.execute(
                "INSERT INTO characters(id,name,category_id,note,voice_ref,emotion_audios,"
                "ref_images,stills,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (cid, name or cid, category_id or "", note or "", voice_ref or "",
                 json.dumps(emotion_audios or {}, ensure_ascii=False),
                 json.dumps(ref_images or [], ensure_ascii=False),
                 json.dumps(stills or [], ensure_ascii=False), ts, ts))
        else:
            fields, vals = [], []
            for k, v in (("name", name), ("category_id", category_id), ("note", note),
                         ("voice_ref", voice_ref)):
                if v is not None:
                    fields.append(f"{k}=?"); vals.append(v)
            for k, v in (("emotion_audios", emotion_audios), ("ref_images", ref_images),
                         ("stills", stills)):
                if v is not None:
                    fields.append(f"{k}=?"); vals.append(json.dumps(v, ensure_ascii=False))
            fields.append("updated_at=?"); vals.append(ts)
            sql = "UPDATE characters SET " + ", ".join(fields) + " WHERE id=?"
            c.execute(sql, (*vals, cid))
    return get_character(cid) or {}


def delete_character(cid: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM characters WHERE id=?", (cid,))


# ================================================================ 数据目录（可配置）
# 物理目录默认放在项目根下，用中文名：后期在资源管理器里能直接看懂。
# 想放到别的盘（素材大、要共享）就在 config/app.json 的 paths 里填绝对路径，
# 设置页「数据目录」能改，改完重启生效。
DEFAULT_LIBRARY_DIR = ROOT / "素材库"
DEFAULT_AI_LIBRARY_DIR = ROOT / "ai库"
DEFAULT_PROJECTS_DIR = ROOT / "工程"
DEFAULT_CHARS_DIR = ROOT / "data" / "characters"

_PATH_CACHE: dict = {"mtime": -1.0, "paths": {}}
_PATH_KEYS = ("library", "ai_library", "projects", "characters")


def _paths_cfg() -> dict:
    """config/app.json 的 paths 段。带 mtime 缓存：文件没动就不重读。"""
    fp = ROOT / "config" / "app.json"
    try:
        m = fp.stat().st_mtime
    except OSError:
        return {}
    if m != _PATH_CACHE["mtime"]:
        try:
            cfg = json.loads(fp.read_text(encoding="utf-8"))
            _PATH_CACHE["paths"] = cfg.get("paths") or {}
        except (OSError, ValueError):
            pass
        _PATH_CACHE["mtime"] = m
    return _PATH_CACHE["paths"]


def _dir_of(key: str, default: Path) -> Path:
    """取 paths.<key>：空 → 默认目录；相对路径按项目根解析（换机器不用改）。"""
    raw = str((_paths_cfg() or {}).get(key) or "").strip().strip('"')
    if not raw:
        return default
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (ROOT / p)


def library_dir() -> Path:
    """素材库根：实拍/上传的原片和片段。"""
    return _dir_of("library", DEFAULT_LIBRARY_DIR)


def ai_library_dir() -> Path:
    """ai库根：AI 出的片子单独一个库，别再混在素材库/<品类>/AI生成 里。"""
    return _dir_of("ai_library", DEFAULT_AI_LIBRARY_DIR)


def projects_dir() -> Path:
    """工程根：默认 <项目>/工程，paths.projects 优先。"""
    return _dir_of("projects", DEFAULT_PROJECTS_DIR)


def chars_dir() -> Path:
    """角色库根：角色目录（静帧、声纹、情绪音频都在这下面）。"""
    return _dir_of("characters", DEFAULT_CHARS_DIR)


def path_settings() -> dict:
    """给设置页看：每个目录的「填的值」和「实际生效的绝对路径」。"""
    pairs = (("library", "素材库", library_dir(), DEFAULT_LIBRARY_DIR),
             ("ai_library", "ai库", ai_library_dir(), DEFAULT_AI_LIBRARY_DIR),
             ("projects", "工程", projects_dir(), DEFAULT_PROJECTS_DIR),
             ("characters", "角色库", chars_dir(), DEFAULT_CHARS_DIR))
    raw = _paths_cfg() or {}
    return {k: {"label": label, "value": str(raw.get(k) or "").strip(),
                "actual": str(actual), "default": str(dflt),
                "custom": bool(str(raw.get(k) or "").strip())}
            for k, label, actual, dflt in pairs}


def __getattr__(name: str):
    """兼容老代码里 `store.LIBRARY_DIR` 这种常量读法 —— 现在路径是算出来的。"""
    if name == "LIBRARY_DIR":
        return library_dir()
    if name == "AI_LIBRARY_DIR":
        return ai_library_dir()
    if name == "PROJECTS_DIR":
        return projects_dir()
    raise AttributeError(name)


AI_SUB_SEG = "AI口播视频"
AI_SUB_CUSTOM = "自定义AI视频"
AI_SUBS = {"seg": AI_SUB_SEG, "custom": AI_SUB_CUSTOM}
# 「AI口播视频 / 自定义AI视频」本来只是侧栏的小分类，现在当成一组小标签挂在
# aikind 维度下：片子能像素材库那样打标签、改标签，这一组也就能被改。
# 目录（AI_SUBS）仍然是物理事实——出片落在哪就是哪，改标签不搬文件。
AI_KIND_AXIS = "aikind"
AI_KIND_TAGS = {"seg": AI_SUB_SEG, "custom": AI_SUB_CUSTOM}
# 老目录名，迁移时认它
LEGACY_AI_FOLDER = "AI生成"


def lib_root(lib: str = "") -> Path:
    """这个库的物理根目录。空/未知一律当素材库，老数据没 lib 列也能跑。"""
    return ai_library_dir() if (lib or "").strip() == "ai" else library_dir()


def media_abs(rel: str, lib: str = "") -> Path | None:
    """相对路径 → 绝对路径。rel 是相对各自库根的，不能一律拼素材库。"""
    rel = (rel or "").strip()
    return lib_root(lib) / rel if rel else None


def source_abs(src: dict | None) -> Path | None:
    """一条 source 记录的实体文件。

    clip 记录也认：get_clip() 把原片的 rel_path 放在 source_path 里，
    直接丢进来也能解析出绝对路径。
    """
    d = src or {}
    rel = (d.get("rel_path") or d.get("source_path") or "").strip()
    lib = (d.get("lib") or d.get("source_lib") or "mat")
    return media_abs(rel, lib)

# 标签按维度分轴。数量收敛比数量多重要：同一维度里出现「特写/大特写/近特写」
# 这种同义词，人打的时候靠感觉，机器匹配就漂
TAG_AXES = [
    (AI_KIND_AXIS, "小类型"),
    ("subject", "主体内容"),
    ("size", "景别"),
    ("move", "运镜"),
    ("use", "可用位置"),
    ("risk", "风险限制"),
    ("mood", "氛围"),
]
AXIS_NAME = dict(TAG_AXES)          # 内置维度的兜底名字，库里没记录时还能显示中文
AXIS_ORDER = {a: i for i, (a, _) in enumerate(TAG_AXES)}
AX_BUILTIN = {k for k, _ in TAG_AXES}

# 配素材时 matcher 靠这几个轴判断镜头，删了对应维度匹配会变糙
AX_HINT = {
    "subject": "配素材时靠它判断镜头的画面内容，删掉后只能按景别/运镜硬碰",
    "size": "配素材时用来避开景别不对的镜头，删掉后可能给你配到全景",
    "move": "配素材时用来避开运镜冲突，删掉后不看运镜",
    "use": "钩子/中段/结尾的匹配权重靠它，删掉后位置判断变弱",
    "risk": "风险标记（水印/人脸/过曝）靠它，删掉后不会再自动避让",
    "mood": "只影响挑片时的手感，删了不会出错",
}

DEFAULT_TAGS = {
    "subject": ["藕粉干粉", "藕粉冲调", "藕粉成品羹", "原料藕", "藕田", "包装罐",
                "快递打包", "工厂车间", "人物出镜", "手部操作", "桌面空镜",
                "天麻原料", "天麻切片", "天麻炖煮", "产地风景", "质检对比"],
    "size": ["大特写", "特写", "近景", "中景", "全景"],
    "move": ["固定机位", "推近", "拉远", "横移", "手持", "俯拍", "旋转"],
    "use": ["钩子开头", "中段证明", "结尾引导", "通用过渡", "不适合"],
    "risk": ["有人脸", "无人物", "有竞品logo", "有平台水印", "有字幕残留",
             "画面杂乱", "偏暗", "过曝", "抖动"],
    "mood": ["温暖", "清爽", "朴实", "精致", "忙碌", "治愈"],
}


def _ensure_ai_kind_tags(c) -> dict[str, str]:
    """「AI口播视频 / 自定义AI视频」这两个小标签，缺哪个补哪个。

    返回 {sub: tag_id}。标签是给人改的，但这一组必须始终存在：
    它们是 ai库 的分类锚点，删掉后页面和目录就对不上号了。
    """
    out: dict[str, str] = {}
    ts = now()
    for i, (sub, name) in enumerate(AI_KIND_TAGS.items()):
        row = c.execute("SELECT id FROM tags WHERE axis=? AND name=?"
                        " AND COALESCE(lib,'mat')='ai'", (AI_KIND_AXIS, name)).fetchone()
        if not row:
            c.execute("INSERT OR IGNORE INTO tags(id,axis,name,sort,created_at,lib)"
                      " VALUES(?,?,?,?,?,'ai')",
                      (f"tag_{uuid.uuid4().hex[:10]}", AI_KIND_AXIS, name, i * 10, ts))
            row = c.execute("SELECT id FROM tags WHERE axis=? AND name=?"
                            " AND COALESCE(lib,'mat')='ai'", (AI_KIND_AXIS, name)).fetchone()
        if row:
            out[sub] = row["id"]
    return out


def ai_kind_tag_ids() -> dict[str, str]:
    """{sub: tag_id}，需要时现建，调用方拿到就能直接用。"""
    with _conn() as c:
        return _ensure_ai_kind_tags(c)


def seed_tags() -> None:
    with _conn() as c:
        # 「小类型」只补这一个：它是 ai库 的目录锚点（物理目录按它分），
        # 删了页面和磁盘就对不上号，所以必须始终在。
        c.execute("INSERT OR IGNORE INTO tag_axes(key,name,sort,builtin,lib)"
                  " VALUES(?,?,?,1,'ai')", (AI_KIND_AXIS, AXIS_NAME[AI_KIND_AXIS], 0))
        c.execute("UPDATE tag_axes SET sort=0, lib='ai' WHERE key=?", (AI_KIND_AXIS,))
        _ensure_ai_kind_tags(c)
        # 其余内置维度：只在「本来没有」且「用户没主动删过」时补。
        # 以前这里是每次启动 INSERT OR IGNORE 全量补齐，结果删掉的运镜/可用位置/
        # 风险限制/氛围一重启就复活，看着像删不掉。
        ts = now()
        for i, (key, name) in enumerate(TAG_AXES):
            if key == AI_KIND_AXIS:
                continue
            if _buried(c, "axis", key):
                # 用户删过。旧版本启动时又给补了回来 → 顺手收干净（连同标签、标注）
                c.execute("DELETE FROM clip_tags WHERE tag_id IN"
                          " (SELECT id FROM tags WHERE axis=?)", (key,))
                c.execute("DELETE FROM tags WHERE axis=?", (key,))
                c.execute("DELETE FROM tag_axes WHERE key=?", (key,))
                continue
            c.execute("INSERT INTO tag_axes(key,name,sort,builtin,lib) VALUES(?,?,?,1,'mat')"
                      " ON CONFLICT(key) DO NOTHING", (key, name, (i + 1) * 10))
        # 历史遗留：导入时为了「把维度建出来」造过一批 name='_' 的占位标签
        # （一个维度一个，从不下挂，界面上看着莫名其妙）。没被引用的直接收掉。
        c.execute("DELETE FROM tags WHERE name='_' AND NOT EXISTS"
                  " (SELECT 1 FROM clip_tags ct WHERE ct.tag_id=tags.id)")
        n = c.execute("SELECT COUNT(*) n FROM tags WHERE COALESCE(lib,'mat')='mat'"
                      ).fetchone()["n"]
        if n:
            return
        for axis, names in DEFAULT_TAGS.items():
            for i, name in enumerate(names):
                if _buried(c, "tag", f"{axis}/{name}"):
                    continue
                c.execute("INSERT OR IGNORE INTO tags(id,axis,name,sort,created_at,lib)"
                          " VALUES(?,?,?,?,?,'mat')",
                          (f"tag_{uuid.uuid4().hex[:10]}", axis, name, i * 10, ts))


def list_tombstones(kinds=("axis", "tag")) -> list[dict]:
    """「用户主动删过」的清单，导出时要跟着库一起走。

    不带的话：A 机删掉「氛围」→ 导出 → B 机是新装空库，启动那一步已经把默认维度
    全量 seed 回来了，包里又没有「氛围被删」这条信息 → 一导入就复活。
    """
    want = {k for k in kinds}
    with _conn() as c:
        rows = c.execute("SELECT kind, key, deleted_at FROM seed_tombstones").fetchall()
    return [dict(r) for r in rows if r["kind"] in want]


def import_tombstones(items: list[dict]) -> int:
    """把包里的墓碑搬进来。只收 axis / tag —— category 是角色库那边的口径，别串。"""
    n = 0
    ts = now()
    with _conn() as c:
        for it in items or []:
            kind = (it.get("kind") or "").strip()
            key = (it.get("key") or "").strip()
            if kind not in ("axis", "tag") or not key:
                continue
            c.execute("INSERT OR REPLACE INTO seed_tombstones(kind,key,deleted_at)"
                      " VALUES(?,?,?)", (kind, key, it.get("deleted_at") or ts))
            n += 1
    return n


def purge_buried() -> dict:
    """照着墓碑表把「该删的」清干净。

    为什么不能只靠 seed_tags：那边的墓碑检查只在**空库首次补默认值**时走，
    而且标签那段有 `if n: return` 的短路。导入别人的库时本机早就 seed 过一轮，
    墓碑是后到的 —— 只写进表不清一次，界面上的多余维度和标签会一直挂着。

    · axis 墓碑：整个维度连标签、标注一起删（等同用户当初那一删）；
    · tag 墓碑：只删**没被任何素材用到**的那个标签。用户删了又手动建回来、
      并且已经用上了的，说明他现在需要，保留并把墓碑撤掉。
    """
    n_tag = n_ax = 0
    with _conn() as c:
        for r in c.execute("SELECT kind, key FROM seed_tombstones").fetchall():
            kind, key = r["kind"], (r["key"] or "")
            if kind == "axis":
                if not c.execute("SELECT 1 FROM tag_axes WHERE key=?", (key,)).fetchone():
                    continue
                c.execute("DELETE FROM clip_tags WHERE tag_id IN"
                          " (SELECT id FROM tags WHERE axis=?)", (key,))
                c.execute("DELETE FROM subject_profiles WHERE tag_id IN"
                          " (SELECT id FROM tags WHERE axis=?)", (key,))
                c.execute("DELETE FROM tags WHERE axis=?", (key,))
                c.execute("DELETE FROM tag_axes WHERE key=?", (key,))
                n_ax += 1
            elif kind == "tag":
                ax, sep, name = key.partition("/")
                if not sep or not name:
                    continue
                used = c.execute(
                    "SELECT COUNT(*) n FROM clip_tags ct JOIN tags t ON t.id=ct.tag_id"
                    " WHERE t.axis=? AND t.name=?", (ax, name)).fetchone()["n"]
                if used:
                    c.execute("DELETE FROM seed_tombstones WHERE kind='tag' AND key=?", (key,))
                    continue
                if c.execute("DELETE FROM tags WHERE axis=? AND name=?", (ax, name)).rowcount:
                    n_tag += 1
        # 顺手再扫一遍 `_` 占位标签（无引用的才删）
        c.execute("DELETE FROM tags WHERE name='_' AND NOT EXISTS"
                  " (SELECT 1 FROM clip_tags ct WHERE ct.tag_id=tags.id)")
    if n_ax:
        _ax_clear()
    return {"tags": n_tag, "axes": n_ax}


# ---------------------------------------------------------------- 维度（大类型）
_AX_CACHE: dict = {"names": None, "order": None}


def _ax_clear() -> None:
    _AX_CACHE["names"] = None
    _AX_CACHE["order"] = None


def axis_map() -> dict:
    """{key: 中文名}。内置维度永远在，避免删库记录后界面变英文 key。"""
    if _AX_CACHE["names"] is None:
        with _conn() as c:
            m = dict(TAG_AXES)
            for r in c.execute("SELECT key,name FROM tag_axes"):
                m[r["key"]] = r["name"]
        _AX_CACHE["names"] = m
    return _AX_CACHE["names"]


def axis_order() -> dict:
    if _AX_CACHE["order"] is None:
        with _conn() as c:
            rows = c.execute("SELECT key FROM tag_axes ORDER BY sort, rowid").fetchall()
        o = {r["key"]: i for i, r in enumerate(rows)}
        if not o:
            o = dict(AXIS_ORDER)
        _AX_CACHE["order"] = o
    return _AX_CACHE["order"]


def list_axes(lib: str = "mat") -> list[dict]:
    """维度列表，带统计：这个维度下有多少个分类、多少个标注在用。

    lib 分开算：素材库和 ai库 各看各的维度，素材库不会冒出「小类型」，
    ai库 也不会看到素材库那堆「工艺 / 痛点」。
    """
    lib = "ai" if lib == "ai" else "mat"
    with _conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT key,name,sort,builtin FROM tag_axes"
            " WHERE COALESCE(lib,'mat')=? ORDER BY sort, rowid", (lib,))]
        if not rows and lib == "mat":
            rows = [{"key": k, "name": v, "sort": (i + 1) * 10, "builtin": 1}
                    for i, (k, v) in enumerate(TAG_AXES)]
        for d in rows:
            d["n_tags"] = c.execute(
                "SELECT COUNT(*) n FROM tags WHERE axis=? AND COALESCE(lib,'mat')=?",
                (d["key"], lib)).fetchone()["n"]
            d["n_used"] = c.execute(
                "SELECT COUNT(*) n FROM clip_tags ct JOIN tags t ON t.id=ct.tag_id"
                " WHERE t.axis=? AND COALESCE(t.lib,'mat')=?", (d["key"], lib)).fetchone()["n"]
            d["is_builtin"] = bool(d.get("builtin"))
            d["lib"] = lib
            d["hint"] = AX_HINT.get(d["key"], "")
    return rows


def add_axis(name: str, lib: str = "mat") -> dict:
    name = (name or "").strip()
    lib = "ai" if lib == "ai" else "mat"
    if not name:
        raise ValueError("维度名不能为空")
    if len(name) > 12:
        raise ValueError("维度名太长了，控制在 12 个字以内")
    with _conn() as c:
        if c.execute("SELECT 1 FROM tag_axes WHERE name=? AND COALESCE(lib,'mat')=?",
                     (name, lib)).fetchone():
            raise ValueError(f"已经有「{name}」这个维度了")
        # key 全局唯一（tag_axes 的主键），ai库 自建的加 ai_ 前缀免得撞上素材库的
        key = ("ai_" if lib == "ai" else "") + "ax_" + uuid.uuid4().hex[:8]
        cur = c.execute("SELECT COALESCE(MAX(sort),0) m FROM tag_axes"
                        " WHERE COALESCE(lib,'mat')=?", (lib,)).fetchone()
        c.execute("INSERT INTO tag_axes(key,name,sort,builtin,lib) VALUES(?,?,?,0,?)",
                  (key, name, int(cur["m"]) + 10, lib))
    _ax_clear()
    return {"key": key, "name": name, "n_tags": 0, "n_used": 0,
            "is_builtin": False, "hint": "", "lib": lib}


def rename_axis(key: str, name: str) -> None:
    name = (name or "").strip()
    if not name:
        raise ValueError("维度名不能为空")
    with _conn() as c:
        if not c.execute("SELECT 1 FROM tag_axes WHERE key=?", (key,)).fetchone():
            raise ValueError("维度不存在")
        dup = c.execute("SELECT 1 FROM tag_axes WHERE name=? AND key<>?",
                        (name, key)).fetchone()
        if dup:
            raise ValueError(f"已经有「{name}」这个维度了")
        c.execute("UPDATE tag_axes SET name=? WHERE key=?", (name, key))
    _ax_clear()


def reorder_axes(keys: list[str]) -> None:
    with _conn() as c:
        for i, k in enumerate(keys):
            c.execute("UPDATE tag_axes SET sort=? WHERE key=?", ((i + 1) * 10, k))
    _ax_clear()


def delete_axis(key: str) -> dict:
    """删维度 = 连这个维度下所有分类一起删，并把素材上的这些标注解绑。

    素材本身不删；配素材的匹配逻辑不读 axis，所以不会把工程搞坏，
    只是少了一类判断依据。
    """
    with _conn() as c:
        row = c.execute("SELECT name FROM tag_axes WHERE key=?", (key,)).fetchone()
        if not row:
            raise ValueError("维度不存在")
        name = row["name"]
        n_tags = c.execute("SELECT COUNT(*) n FROM tags WHERE axis=?", (key,)).fetchone()["n"]
        n_used = c.execute(
            "SELECT COUNT(*) n FROM clip_tags ct JOIN tags t ON t.id=ct.tag_id"
            " WHERE t.axis=?", (key,)).fetchone()["n"]
        # 描述里只写了这个维度下某个分类名的，一并清空，免得删了还留着鬼
        names = [r["name"] for r in c.execute("SELECT name FROM tags WHERE axis=?", (key,))]
        for nm in names:
            c.execute("UPDATE clips SET summary='' WHERE summary=?", (nm,))
        c.execute("DELETE FROM clip_tags WHERE tag_id IN (SELECT id FROM tags WHERE axis=?)",
                  (key,))
        c.execute("DELETE FROM subject_profiles WHERE tag_id IN"
                  " (SELECT id FROM tags WHERE axis=?)", (key,))
        c.execute("DELETE FROM tags WHERE axis=?", (key,))
        c.execute("DELETE FROM tag_axes WHERE key=?", (key,))
        _bury(c, "axis", key)          # 记住是用户删的，别在启动时又补回来
    _ax_clear()
    return {"name": name, "tags": int(n_tags), "unlinked": int(n_used)}


def list_tags(axis: str = "", lib: str = "mat") -> list[dict]:
    """带使用次数。顺序按 sort（用户可以拖），同 sort 时常用的靠前。

    lib 必分：素材库和 ai库 各一套标签，同名各建各的，屏幕上互不串。
    """
    lib = "ai" if lib == "ai" else "mat"
    with _conn() as c:
        if axis:
            rows = c.execute(
                "SELECT t.*, (SELECT COUNT(*) FROM clip_tags ct WHERE ct.tag_id=t.id) n"
                " FROM tags t WHERE t.axis=? AND COALESCE(t.lib,'mat')=?"
                " ORDER BY t.sort, t.name", (axis, lib)).fetchall()
        else:
            rows = c.execute(
                "SELECT t.*, (SELECT COUNT(*) FROM clip_tags ct WHERE ct.tag_id=t.id) n"
                " FROM tags t WHERE COALESCE(t.lib,'mat')=?"
                " ORDER BY t.axis, t.sort, t.name", (lib,)).fetchall()
    out = [dict(r) for r in rows]
    am, ao = axis_map(), axis_order()
    for d in out:
        d["axis_name"] = am.get(d["axis"], d["axis"])
    out.sort(key=lambda d: (ao.get(d["axis"], 999), int(d.get("sort") or 0),
                            -int(d.get("n") or 0)))
    return out


def reorder_tags(axis: str, ids: list[str]) -> None:
    """按拖完的顺序重刷 sort；只动这个维度的标签。"""
    with _conn() as c:
        for i, tid in enumerate(ids):
            c.execute("UPDATE tags SET sort=? WHERE id=? AND axis=?",
                      ((i + 1) * 10, tid, axis))


def add_tag(axis: str, name: str, lib: str = "mat") -> dict:
    axis, name = (axis or "").strip(), (name or "").strip()
    lib = "ai" if lib == "ai" else "mat"
    if axis not in {a["key"] for a in list_axes(lib)}:
        raise ValueError(f"未知标签维度：{axis}")
    if not name:
        raise ValueError("标签名不能为空")
    with _conn() as c:
        old = c.execute("SELECT * FROM tags WHERE axis=? AND name=?"
                        " AND COALESCE(lib,'mat')=?", (axis, name, lib)).fetchone()
        if old:
            return dict(old)
        tid = "tag_" + uuid.uuid4().hex[:10]
        cur = c.execute("SELECT COALESCE(MAX(sort),0) m FROM tags WHERE axis=?"
                        " AND COALESCE(lib,'mat')=?", (axis, lib)).fetchone()
        c.execute("INSERT INTO tags(id,axis,name,sort,created_at,lib)"
                  " VALUES(?,?,?,?,?,?)", (tid, axis, name, int(cur["m"]) + 10, now(), lib))
        # 删了又手动建回来 → 墓碑作废，否则导入收尾或下次 seed 会把它当"该删的"再清掉
        c.execute("DELETE FROM seed_tombstones WHERE kind='tag' AND key=?",
                  (f"{axis}/{name}",))
    return {"id": tid, "axis": axis, "name": name, "lib": lib}


def get_tag(tid: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM tags WHERE id=?", (tid,)).fetchone()
    return dict(row) if row else None


def rename_tag(tid: str, name: str) -> None:
    """改名。同一个库里重名要拦下来，别把唯一索引撞成 500。"""
    name = (name or "").strip()
    if not name:
        raise ValueError("标签名不能为空")
    with _conn() as c:
        row = c.execute("SELECT axis, COALESCE(lib,'mat') lib FROM tags WHERE id=?",
                        (tid,)).fetchone()
        if not row:
            raise ValueError("标签不存在")
        dup = c.execute("SELECT 1 FROM tags WHERE axis=? AND name=?"
                        " AND COALESCE(lib,'mat')=? AND id<>?",
                        (row["axis"], name, row["lib"], tid)).fetchone()
        if dup:
            raise ValueError(f"这个维度下已经有「{name}」了")
        c.execute("UPDATE tags SET name=? WHERE id=?", (name, tid))


def subject_profiles() -> dict[str, dict]:
    """主体分类档案，按 tag_id 索引。没建过档案的分类不会出现在这里。"""
    with _conn() as c:
        rows = c.execute("SELECT * FROM subject_profiles").fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        try:
            cues = json.loads(r["cues"] or "[]")
        except (TypeError, ValueError):
            cues = []
        out[r["tag_id"]] = {
            "cues": [str(x) for x in cues if str(x).strip()],
            "weight": float(r["weight"] or 1.0),
            "note": r["note"] or "",
            "updated_at": r["updated_at"] or "",
        }
    return out


def save_subject_profile(tid: str, *, cues: list[str] | None = None,
                         weight: float | None = None, note: str | None = None) -> None:
    """写档案。只传要改的字段，其余保持原样。"""
    with _conn() as c:
        old = c.execute("SELECT * FROM subject_profiles WHERE tag_id=?", (tid,)).fetchone()
        if old:
            cur_cues = old["cues"] if cues is None else json.dumps(cues, ensure_ascii=False)
            cur_w = old["weight"] if weight is None else float(weight)
            cur_n = old["note"] if note is None else note
            c.execute("UPDATE subject_profiles SET cues=?,weight=?,note=?,updated_at=?"
                      " WHERE tag_id=?",
                      (cur_cues, cur_w, cur_n, now(), tid))
        else:
            c.execute("INSERT INTO subject_profiles(tag_id,cues,weight,note,updated_at)"
                      " VALUES(?,?,?,?,?)",
                      (tid, json.dumps(cues or [], ensure_ascii=False),
                       float(weight if weight is not None else 1.0),
                       note or "", now()))


def delete_subject_profile(tid: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM subject_profiles WHERE tag_id=?", (tid,))


def delete_tag(tid: str) -> int:
    """删分类，并把所有素材上这个标注一起解除。返回解除了多少条。

    素材本身不动（秒数、画面、原片都保留），只是失去这个标注。
    顺手把「描述」里只剩这个分类名的情况清空，免得删了分类、描述还写着它。
    """
    with _conn() as c:
        row = c.execute("SELECT name, axis FROM tags WHERE id=?", (tid,)).fetchone()
        if not row:
            return 0
        name = row["name"]
        n = c.execute("SELECT COUNT(*) n FROM clip_tags WHERE tag_id=?", (tid,)).fetchone()["n"]
        c.execute("DELETE FROM clip_tags WHERE tag_id=?", (tid,))
        c.execute("UPDATE clips SET summary='' WHERE summary=?", (name,))
        c.execute("DELETE FROM subject_profiles WHERE tag_id=?", (tid,))
        c.execute("DELETE FROM tags WHERE id=?", (tid,))
        _bury(c, "tag", f"{row['axis']}/{name}")
    return int(n or 0)


def tag_ai_clips() -> int:
    """给 ai库 里的片子补上「小类型」标签，按 sources.sub 认。

    幂等：一条片子只要已经挂过任何小类型标签就跳过——用户手动改过的
    不能再被迁回去，否则每重启一次就丢一次人的修改。
    """
    ids = ai_kind_tag_ids()
    fixed = 0
    with _conn() as c:
        rows = c.execute(
            "SELECT c.id cid, COALESCE(s.sub,'seg') sub FROM clips c"
            " JOIN sources s ON s.id=c.source_id"
            " WHERE COALESCE(s.lib,'')='ai'").fetchall()
        for r in rows:
            has = c.execute(
                "SELECT 1 FROM clip_tags ct JOIN tags t ON t.id=ct.tag_id"
                " WHERE ct.clip_id=? AND t.axis=? LIMIT 1",
                (r["cid"], AI_KIND_AXIS)).fetchone()
            if has:
                continue
            tid = ids.get(ai_sub_of("", r["sub"] or "")) or ids.get("seg")
            if not tid:
                continue
            c.execute("INSERT OR IGNORE INTO clip_tags(clip_id,tag_id) VALUES(?,?)",
                      (r["cid"], tid))
            fixed += 1
    return fixed


_SG_NUM = re.compile(r"^SG0*(\d+)$", re.I)


def _vo_from_doc(doc: dict, seg_uid: str = "", seg_index: int | None = None,
                 shot_id: str = "") -> str:
    """从工程里取这一段的原文：先按 uid 认，再按序号，最后按 SG 镜号推。"""
    segs = ((doc or {}).get("audio") or {}).get("segments") or []
    if seg_uid:
        for s in segs:
            if isinstance(s, dict) and (s.get("uid") or "").strip() == seg_uid:
                return (s.get("text") or "").strip()
    if isinstance(seg_index, int) and 0 <= seg_index < len(segs):
        s = segs[seg_index]
        if isinstance(s, dict):
            return (s.get("text") or "").strip()
    m = _SG_NUM.match((shot_id or "").strip())
    if m:
        i = int(m.group(1)) - 1
        if 0 <= i < len(segs) and isinstance(segs[i], dict):
            return (segs[i].get("text") or "").strip()
    return ""


def shot_vo_text(sid: str, seg_uid: str = "", seg_index: int | None = None,
                 shot_id: str = "") -> str:
    """这条片子对应的口播原文；找不到就返回空串。"""
    if not sid:
        return ""
    sb = get_storyboard(sid) or {}
    return _vo_from_doc(sb.get("doc") or {}, seg_uid, seg_index, shot_id)


def ai_clip_sources() -> dict[str, dict]:
    """{clip_id: {sid, uid, idx, shot, wf}}：从「镜头出片」任务反查每条 ai 片出自哪一段。"""
    with _conn() as c:
        rows = c.execute(
            "SELECT result, storyboard_id, segment_index, payload FROM tasks"
            " WHERE kind='shot_ai' AND COALESCE(result,'')<>''").fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        try:
            res = json.loads(r["result"] or "{}")
        except (TypeError, ValueError):
            continue
        cid = str((res or {}).get("clip_id") or "").strip()
        if not cid:
            continue
        p: dict = {}
        try:
            p = json.loads(r["payload"] or "{}") or {}
        except (TypeError, ValueError):
            pass
        out[cid] = {"sid": r["storyboard_id"] or "", "uid": (p.get("seg_uid") or "").strip(),
                    "idx": r["segment_index"], "shot": (p.get("shot_id") or "").strip(),
                    "wf": (p.get("workflow_title") or "").strip()}
    return out


def backfill_ai_notes(force: bool = False) -> dict:
    """把 ai库 片子的「这一段口播原文」写进备注。

    只覆盖「备注为空」或「备注就是生成时填的工作流名」的那些；用户在备注里
    自己写过字的（比如"第一条备用"）一律不动，除非 force=True。
    口播原文从工程 audio.segments 里取，按 seg_uid → 段序 → SG 镜号 逐级兜底。
    """
    srcs = ai_clip_sources()
    docs: dict[str, dict] = {}
    filled = skipped = missing = 0
    with _conn() as c:
        rows = c.execute(
            "SELECT c.id cid, COALESCE(c.note,'') note, COALESCE(c.name,'') name,"
            "       COALESCE(s.sub,'seg') sub FROM clips c"
            " JOIN sources s ON s.id=c.source_id"
            " WHERE COALESCE(s.lib,'')='ai'").fetchall()
        for r in rows:
            if (r["sub"] or "") == "custom":
                missing += 1
                continue
            m = srcs.get(r["cid"])
            if not m:
                missing += 1
                continue
            sid = m["sid"]
            if sid not in docs:
                docs[sid] = (get_storyboard(sid) or {}).get("doc") or {}
            text = _vo_from_doc(docs[sid], m.get("uid") or "", m.get("idx"), m.get("shot") or "")
            if not text:
                missing += 1
                continue
            note = (r["note"] or "").strip()
            machine = (not note) or note == (m.get("wf") or "") or note in (r["name"] or "")
            if note and not machine and not force:
                skipped += 1
                continue
            if note == text:
                continue
            c.execute("UPDATE clips SET note=?, updated_at=? WHERE id=?",
                      (text, now(), r["cid"]))
            filled += 1
    return {"filled": filled, "kept": skipped, "missing": missing}


def tag_counts_ai() -> dict[str, int]:
    """{tag_id: 条数}，只看 ai库 的片子。侧栏和卡片 chips 用这一份数字。"""
    with _conn() as c:
        rows = c.execute(
            "SELECT ct.tag_id tid, COUNT(*) n FROM clip_tags ct"
            " JOIN clips c ON c.id=ct.clip_id"
            " JOIN sources s ON s.id=c.source_id"
            " WHERE COALESCE(s.lib,'')='ai' GROUP BY ct.tag_id").fetchall()
    return {r["tid"]: int(r["n"] or 0) for r in rows}


def ai_kind_counts() -> dict[str, int]:
    """{tag_id: 条数}，ai库 范围内每个小类型标签用了多少条。"""
    with _conn() as c:
        rows = c.execute(
            "SELECT ct.tag_id tid, COUNT(*) n FROM clip_tags ct"
            " JOIN tags t ON t.id=ct.tag_id"
            " JOIN clips c ON c.id=ct.clip_id"
            " JOIN sources s ON s.id=c.source_id"
            " WHERE t.axis=? AND COALESCE(s.lib,'')='ai' GROUP BY ct.tag_id",
            (AI_KIND_AXIS,)).fetchall()
    return {r["tid"]: int(r["n"] or 0) for r in rows}


def tags_of(clip_ids: list[str]) -> dict[str, list[dict]]:
    """一次查出多条片段的标签，避免前端 N+1。"""
    if not clip_ids:
        return {}
    marks = ",".join("?" * len(clip_ids))
    with _conn() as c:
        rows = c.execute(
            f"SELECT ct.clip_id, t.id, t.axis, t.name FROM clip_tags ct"
            f" JOIN tags t ON t.id=ct.tag_id WHERE ct.clip_id IN ({marks})", clip_ids).fetchall()
    out: dict[str, list[dict]] = {cid: [] for cid in clip_ids}
    am, ao = axis_map(), axis_order()
    for r in rows:
        out.setdefault(r["clip_id"], []).append(
            {"id": r["id"], "axis": r["axis"], "name": r["name"],
             "axis_name": am.get(r["axis"], r["axis"])})
    for lst in out.values():
        lst.sort(key=lambda d: (ao.get(d["axis"], 999), d["name"]))
    return out


def set_clip_tags(cid: str, tag_ids: list[str]) -> None:
    with _conn() as c:
        c.execute("DELETE FROM clip_tags WHERE clip_id=?", (cid,))
        for tid in dict.fromkeys(tag_ids or []):
            c.execute("INSERT OR IGNORE INTO clip_tags(clip_id,tag_id) VALUES(?,?)", (cid, tid))


# ---------------------------------------------------------------- 原片
def add_source(*, category_id: str, name: str, rel_path: str, duration: float = 0,
               width: int = 0, height: int = 0, fps: float = 0, vcodec: str = "",
               acodec: str = "", size: int = 0, note: str = "", lib: str = "mat",
               sub: str = "") -> dict:
    sid = "src_" + uuid.uuid4().hex[:10]
    with _conn() as c:
        c.execute("INSERT INTO sources(id,category_id,name,rel_path,duration,width,height,"
                  "fps,vcodec,acodec,size,note,created_at,lib,sub) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (sid, category_id, name, rel_path, duration, width, height, fps,
                   vcodec, acodec, size, note, now(), lib or "mat", sub or ""))
    return get_source(sid) or {}


def get_source(sid: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
    return dict(row) if row else None


def legacy_ai_sources() -> list[dict]:
    """还躺在 素材库/<品类>/AI生成 里的 AI 成片（搬家没搬完的）。"""
    with _conn() as c:
        rows = c.execute("SELECT * FROM sources WHERE COALESCE(lib,'mat')<>'ai'"
                         " AND rel_path LIKE ?", (f"%/{LEGACY_AI_FOLDER}/%",)).fetchall()
    return [dict(r) for r in rows]


def set_source_lib(sid: str, *, lib: str, sub: str = "",
                   rel_path: str | None = None) -> None:
    with _conn() as c:
        if rel_path is None:
            c.execute("UPDATE sources SET lib=?, sub=? WHERE id=?", (lib, sub, sid))
        else:
            c.execute("UPDATE sources SET lib=?, sub=?, rel_path=? WHERE id=?",
                      (lib, sub, rel_path, sid))


def remap_clip_files(source_id: str, old_rel: str, new_rel: str) -> int:
    """换库后把片段上指向老路径的实体文件路径改到新根。

    只改 file 等于老路径的；切好的 片段/ 副本不动（那是素材库里的切片）。
    """
    with _conn() as c:
        cur = c.execute("UPDATE clips SET file=? WHERE source_id=? AND file=?",
                        (new_rel, source_id, old_rel))
        n = int(cur.rowcount or 0)
    return n


def list_sources(category_id: str = "") -> list[dict]:
    """原片列表。只剩 AI 草稿的「原片」（AI 成片本身就是一条 source）不列出来。"""
    live = ("EXISTS(SELECT 1 FROM clips cl WHERE cl.source_id=s.id"
            " AND COALESCE(cl.origin,'')<>'ai')")
    with _conn() as c:
        sql = ("SELECT s.*, (SELECT COUNT(*) FROM clips cl WHERE cl.source_id=s.id"
               " AND COALESCE(cl.origin,'')<>'ai') n FROM sources s"
               " WHERE " + live + " AND COALESCE(s.lib,'mat')<>'ai'")
        if category_id:
            rows = c.execute(sql + " AND s.category_id=? ORDER BY s.created_at DESC",
                             (category_id,)).fetchall()
        else:
            rows = c.execute(sql + " ORDER BY s.created_at DESC").fetchall()
    return [dict(r) for r in rows]


def ai_sub_of(name: str, sub: str = "") -> str:
    """这条 AI 片子属于哪个小类：优先用记录里的 sub，老数据按文件名 GX 前缀认。"""
    if sub in AI_SUBS:
        return sub
    return "custom" if re.match(r"^GX\d+", (name or "").strip()) else "seg"


def list_ai_clips(category_id: str = "", sub: str = "", q: str = "",
                  tag_ids: list[str] | None = None,
                  limit: int = 200, offset: int = 0) -> dict:
    """ai库 列表：一条 AI 片子就是一条 clip（整片入库，不切）。

    和素材库不同，这里不看 origin：草稿、已应用的都在，人才知道自己抽过什么。
    筛选以标签为准（小类型也是一组标签），sub 只留给「打开文件夹」这类按目录的操作。
    """
    where, vals = ["COALESCE(s.lib,'')='ai'"], []
    if category_id:
        where.append("c.category_id=?")
        vals.append(category_id)
    if sub:
        where.append("COALESCE(s.sub,'')=?")
        vals.append(sub)
    if (q or "").strip():
        like = f"%{q.strip()}%"
        where.append("(c.name LIKE ? OR s.name LIKE ? OR c.note LIKE ?"
                     " OR EXISTS(SELECT 1 FROM clip_tags ct JOIN tags t ON t.id=ct.tag_id"
                     " WHERE ct.clip_id=c.id AND t.name LIKE ?))")
        vals += [like] * 4
    for tid in (tag_ids or []):
        where.append("EXISTS(SELECT 1 FROM clip_tags ct WHERE ct.clip_id=c.id AND ct.tag_id=?)")
        vals.append(tid)
    sql = ("SELECT c.*, s.name AS source_name, s.rel_path AS source_path,"
           " s.lib AS source_lib, s.sub AS source_sub, s.size AS source_size"
           " FROM clips c JOIN sources s ON s.id=c.source_id WHERE " + " AND ".join(where) +
           " ORDER BY c.created_at DESC")
    with _conn() as c:
        total = c.execute("SELECT COUNT(*) n FROM clips c JOIN sources s ON s.id=c.source_id"
                          " WHERE " + " AND ".join(where), vals).fetchone()["n"]
        rows = c.execute(sql + " LIMIT ? OFFSET ?", (*vals, limit, offset)).fetchall()
    out = [_clip_dict(r) for r in rows]
    tmap = tags_of([d["id"] for d in out])
    for d in out:
        d["tags"] = tmap.get(d["id"], [])
    return {"clips": out, "total": int(total or 0)}


def ai_stats(category_id: str = "") -> dict:
    """ai库 各品类 / 各小类的条数和总时长。"""
    where, vals = "COALESCE(s.lib,'')='ai'", []
    if category_id:
        where += " AND c.category_id=?"
        vals.append(category_id)
    with _conn() as c:
        rows = c.execute(
            "SELECT c.category_id cid, COALESCE(s.sub,'') sub, COUNT(*) n,"
            " COALESCE(SUM(c.t_out-c.t_in),0) s"
            " FROM clips c JOIN sources s ON s.id=c.source_id"
            f" WHERE {where} GROUP BY c.category_id, COALESCE(s.sub,'')", vals).fetchall()
    by_cat: dict[str, int] = {}
    by_sub: dict[str, int] = {"seg": 0, "custom": 0}
    per: dict[str, dict] = {}
    total = 0
    secs = 0.0
    for r in rows:
        cid = r["cid"] or ""
        sub = ai_sub_of("", r["sub"] or "")
        n = int(r["n"] or 0)
        total += n
        secs += float(r["s"] or 0)
        by_cat[cid] = by_cat.get(cid, 0) + n
        by_sub[sub] = by_sub.get(sub, 0) + n
        d = per.setdefault(cid, {"seg": 0, "custom": 0})
        d[sub] += n
    # 小类型按**标签**统计（人能改标签，物理 sub 只是出片时的原始落点），
    # 这样侧栏数字和卡片上的 chip 永远是同一口径
    kind_cnt = ai_kind_counts()
    return {"total": total, "seconds": round(secs, 1), "by_category": by_cat,
            "by_sub": by_sub, "per_category": per, "by_kind": kind_cnt}


def clips_for_match(category_id: str = "") -> list[dict]:
    """自动匹配专用：一次取全 clips + 主体标签 + 原片名，避免逐条 N+1 查询。"""
    sql = """SELECT c.*, s.name AS source_name, s.duration AS source_duration,
                    (SELECT group_concat(t.name, '|') FROM clip_tags ct
                       JOIN tags t ON t.id = ct.tag_id
                      WHERE ct.clip_id = c.id AND t.axis = 'subject') AS subjects,
                    (SELECT group_concat(t.id, '|') FROM clip_tags ct
                       JOIN tags t ON t.id = ct.tag_id
                      WHERE ct.clip_id = c.id AND t.axis = 'subject') AS subject_ids
               FROM clips c LEFT JOIN sources s ON s.id = c.source_id
              WHERE c.status = 'ready' AND COALESCE(c.origin,'')<>'ai'"""
    args: list[Any] = []
    if category_id:
        sql += " AND c.category_id = ?"
        args.append(category_id)
    with _conn() as c:
        rows = c.execute(sql, args).fetchall()
    out = []
    for r in rows:
        d = _clip_dict(r)
        d["subjects"] = [x for x in (d.pop("subjects") or "").split("|") if x]
        d["subject_ids"] = [x for x in (d.pop("subject_ids") or "").split("|") if x]
        out.append(d)
    return out


def delete_source(sid: str) -> None:
    with _conn() as c:
        ids = [r["id"] for r in c.execute("SELECT id FROM clips WHERE source_id=?", (sid,))]
        for cid in ids:
            c.execute("DELETE FROM clip_tags WHERE clip_id=?", (cid,))
        c.execute("DELETE FROM clips WHERE source_id=?", (sid,))
        c.execute("DELETE FROM sources WHERE id=?", (sid,))


# ---------------------------------------------------------------- 片段
def _clip_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["frames"] = _json_list(d.get("frames"))
    d["duration"] = round(max(0.0, float(d.get("t_out") or 0) - float(d.get("t_in") or 0)), 2)
    return d


def add_clip(*, source_id: str, category_id: str, name: str, t_in: float, t_out: float,
             summary: str = "", note: str = "", tag_ids: list[str] | None = None,
             status: str = "extracting", origin: str = "") -> str:
    cid = "clip_" + uuid.uuid4().hex[:10]
    ts = now()
    with _conn() as c:
        c.execute("INSERT INTO clips(id,source_id,category_id,name,t_in,t_out,summary,note,"
                  "status,origin,frames,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,'[]',?,?)",
                  (cid, source_id, category_id, name, round(float(t_in), 3),
                   round(float(t_out), 3), summary, note, status, origin, ts, ts))
    if tag_ids:
        set_clip_tags(cid, tag_ids)
    return cid


def get_clip(cid: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM clips WHERE id=?", (cid,)).fetchone()
    if not row:
        return None
    d = _clip_dict(row)
    d["tags"] = tags_of([cid]).get(cid, [])
    src = get_source(d["source_id"])
    d["source_name"] = (src or {}).get("name") or ""
    d["source_path"] = (src or {}).get("rel_path") or ""
    # 这条片段属于哪个库：'mat' / 'ai'。文件路径要按它拼根目录，别一律素材库
    d["lib"] = (src or {}).get("lib") or "mat"
    d["sub"] = (src or {}).get("sub") or ""
    return d


def clip_by_file(rel: str) -> str:
    """这条文件已经被哪个片段占着（切出来的 mp4 重名时用来让位）。"""
    with _conn() as c:
        r = c.execute("SELECT id FROM clips WHERE file=? LIMIT 1", (rel,)).fetchone()
    return (r["id"] if r else "")


def clips_without_file(limit: int = 1000) -> list[str]:
    """还没落成实体文件的片段（老库升级后靠它补切）。"""
    with _conn() as c:
        rows = c.execute("SELECT id FROM clips WHERE COALESCE(file,'')='' "
                         "ORDER BY created_at, t_in LIMIT ?", (int(limit),)).fetchall()
    return [r["id"] for r in rows]


def clips_sharing_file(limit: int = 1000) -> list[str]:
    """好几条片段记到同一个文件上（并发切片抢名字留下的）。启动对齐时用。"""
    with _conn() as c:
        rows = c.execute(
            "SELECT id FROM clips WHERE COALESCE(file,'')<>'' AND file IN ("
            "  SELECT file FROM clips WHERE COALESCE(file,'')<>''"
            "  AND file LIKE '%/片段/%' GROUP BY file HAVING COUNT(*) > 1"
            ") ORDER BY created_at LIMIT ?", (int(limit),)).fetchall()
    return [r["id"] for r in rows]


def update_clip(cid: str, **fields: Any) -> None:
    if not fields:
        return
    if "frames" in fields and not isinstance(fields["frames"], str):
        fields["frames"] = json.dumps(fields["frames"], ensure_ascii=False)
    fields["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in fields)
    with _conn() as c:
        c.execute(f"UPDATE clips SET {cols} WHERE id=?", (*fields.values(), cid))


def _clip_where(category_id: str = "", q: str = "", tag_ids: list[str] | None = None,
                source_id: str = "", only_tagged: bool = False,
                lib: str = "all") -> tuple[str, list]:
    """检索条件只写一遍，列表和计数共用，免得两边口径不一致。"""
    where, vals = [], []
    # AI 抽卡产物不算素材：只有被应用/手动存进库时 origin 才会清空
    where.append("COALESCE(c.origin,'')<>'ai'")
    # lib='mat' 给素材库页面用：ai库 的东西一律不出现；
    # lib='all' 给工程里挑素材用，两边都能挑到（AI 出片照样能当 b-roll）。
    if lib == "mat":
        where.append("COALESCE(s.lib,'mat')<>'ai'")
    elif lib == "ai":
        where.append("COALESCE(s.lib,'')='ai'")
    if category_id:
        where.append("c.category_id=?")
        vals.append(category_id)
    if source_id:
        where.append("c.source_id=?")
        vals.append(source_id)
    if only_tagged:
        where.append("EXISTS(SELECT 1 FROM clip_tags x WHERE x.clip_id=c.id)")
    if (q or "").strip():
        like = f"%{q.strip()}%"
        where.append("(c.name LIKE ? OR c.summary LIKE ? OR c.note LIKE ? OR s.name LIKE ?"
                     " OR EXISTS(SELECT 1 FROM clip_tags ct JOIN tags t ON t.id=ct.tag_id"
                     " WHERE ct.clip_id=c.id AND t.name LIKE ?))")
        vals += [like] * 5
    for tid in (tag_ids or []):
        where.append("EXISTS(SELECT 1 FROM clip_tags ct WHERE ct.clip_id=c.id AND ct.tag_id=?)")
        vals.append(tid)
    return (" WHERE " + " AND ".join(where)) if where else "", vals


def count_clips(category_id: str = "", q: str = "", tag_ids: list[str] | None = None,
                source_id: str = "", only_tagged: bool = False, lib: str = "all") -> int:
    w, vals = _clip_where(category_id, q, tag_ids, source_id, only_tagged, lib)
    with _conn() as c:
        row = c.execute("SELECT COUNT(*) n FROM clips c LEFT JOIN sources s ON s.id=c.source_id"
                        + w, vals).fetchone()
    return int(row["n"] or 0)


def list_clips(category_id: str = "", q: str = "", tag_ids: list[str] | None = None,
               source_id: str = "", only_tagged: bool = False,
               limit: int = 200, offset: int = 0, lib: str = "all") -> list[dict]:
    """q 同时模糊匹配：片段名、描述、备注、原片名、标签名。多选标签是「且」。"""
    w, vals = _clip_where(category_id, q, tag_ids, source_id, only_tagged, lib)
    sql = ("SELECT c.*, s.name AS source_name, s.rel_path AS source_path,"
           " s.lib AS source_lib, s.sub AS source_sub"
           " FROM clips c LEFT JOIN sources s ON s.id=c.source_id")
    sql += w
    # 同一批导入的时间戳几乎相同，再按原片名 + 入点排，翻页才不会乱跳
    sql += " ORDER BY c.created_at DESC, s.name ASC, c.t_in ASC LIMIT ? OFFSET ?"
    with _conn() as c:
        rows = c.execute(sql, (*vals, limit, offset)).fetchall()
    out = [_clip_dict(r) for r in rows]
    tmap = tags_of([d["id"] for d in out])
    for d in out:
        d["tags"] = tmap.get(d["id"], [])
    return out


def delete_clip(cid: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM clip_tags WHERE clip_id=?", (cid,))
        c.execute("DELETE FROM clips WHERE id=?", (cid,))


def reset_stuck_extracting() -> int:
    """启动时调用：上次抽帧跑到一半被关掉的片段会卡在 extracting。

    不重置的话卡片永久显示「抽帧中…」，看着像卡死。退成 ready 后，
    有封面的照常用，没封面的会出现在「补封面 (N)」里等重抽。
    """
    with _conn() as c:
        cur = c.execute("UPDATE clips SET status='ready' WHERE status='extracting'")
        return int(cur.rowcount or 0)


def clips_missing_cover(lib: str = "mat", category_id: str = "") -> list[str]:
    """还没有帧图的片段 id（cover 为空）。

    三种情况会留在这里：包本来就不带帧图（导出只装视频）、
    抽帧跑到一半程序被关、抽帧失败。页面上「补封面」按钮拿这个列表重跑。
    """
    if lib == "ai":
        where = ["COALESCE(s.lib,'')='ai'"]
    else:
        # 和素材库列表同口径：AI 抽卡草稿不算素材
        where = ["COALESCE(c.origin,'')<>'ai'", "COALESCE(s.lib,'mat')<>'ai'"]
    vals: list = []
    if category_id:
        where.append("c.category_id=?")
        vals.append(category_id)
    where.append("COALESCE(c.cover,'')=''")
    sql = ("SELECT c.id FROM clips c LEFT JOIN sources s ON s.id=c.source_id"
           " WHERE " + " AND ".join(where) + " ORDER BY c.created_at DESC")
    with _conn() as c:
        return [r["id"] for r in c.execute(sql, vals)]


def clips_usage(ids: list[str]) -> dict:
    """这些素材被哪些工程用着——批量删除前先告诉用户一声。"""
    ids = [i for i in (ids or []) if i]
    if not ids:
        return {"clips": 0, "projects": [], "plans": 0}
    marks = ",".join("?" * len(ids))
    with _conn() as c:
        n = c.execute(f"SELECT COUNT(*) n FROM clips WHERE id IN ({marks})",
                      ids).fetchone()["n"]
        plans = [dict(r) for r in c.execute("SELECT sid,doc FROM match_plans")]
        sbs = [dict(r) for r in c.execute("SELECT id,title,doc FROM storyboards")]
    want = set(ids)
    hit_plans = [p["sid"] for p in plans if _doc_refs(p["doc"]) & want]
    hit_sbs = [{"id": r["id"], "title": r["title"] or r["id"]}
               for r in sbs if _doc_refs(r["doc"]) & want]
    return {"clips": int(n or 0), "projects": hit_sbs, "plans": len(hit_plans)}


def delete_clips(ids: list[str]) -> dict:
    """批量删素材：切片记录、标签、工程里对它的引用一起清掉。

    不删原片（素材是从原片切出来的引用，原片还在）。
    """
    ids = [i for i in (ids or []) if i]
    if not ids:
        return {"deleted": 0, "plans": 0, "stripped_projects": 0}
    want = set(ids)
    marks = ",".join("?" * len(ids))
    with _conn() as c:
        real = {r["id"] for r in c.execute(
            f"SELECT id FROM clips WHERE id IN ({marks})", ids)}
        if not real:
            return {"deleted": 0, "plans": 0, "stripped_projects": 0}
        for one in real:
            c.execute("DELETE FROM clip_tags WHERE clip_id=?", (one,))
        deleted = c.execute(
            f"DELETE FROM clips WHERE id IN ({','.join('?' * len(real))})",
            list(real)).rowcount
        plans = [dict(r) for r in c.execute("SELECT sid,doc FROM match_plans")]
        dropped = [p["sid"] for p in plans if _doc_refs(p["doc"]) & real]
        for sid in dropped:
            c.execute("DELETE FROM match_plans WHERE sid=?", (sid,))
        stripped = 0
        for sb in [dict(r) for r in c.execute("SELECT id,doc FROM storyboards")]:
            try:
                doc = json.loads(sb["doc"] or "{}")
            except (TypeError, ValueError):
                continue
            if not _strip_refs(doc, real):
                continue
            c.execute("UPDATE storyboards SET doc=?, updated_at=? WHERE id=?",
                      (json.dumps(doc, ensure_ascii=False), now(), sb["id"]))
            stripped += 1
    return {"deleted": deleted, "plans": len(dropped), "stripped_projects": stripped}


def purge_ai_sources(source_ids: list[str]) -> dict:
    """ai库 的源文件清理：片子记录删干净后，把这些只被它用过的 mp4 一起删掉。

    素材库那套只删 片段/ 下的切片，原片永远留着；ai库 正好相反——一条 AI 片子
    就是一个 mp4 文件，没人引用了留着就是垃圾。所以真删，但两条底线：

    - 只删 `lib='ai'` 的，素材库原片一概不碰（宁可少删，不能删错）；
    - 还有别的 clip 指着它就不删（正常是 1:1，仍然照实判一次）。
    """
    out = {"sources": 0, "files": 0, "mb": 0.0, "kept": 0}
    ids = [i for i in (source_ids or []) if i]
    if not ids:
        return out
    gone: list[str] = []
    freed = 0
    with _conn() as c:
        for sid in set(ids):
            row = c.execute("SELECT id,rel_path,size,lib FROM sources WHERE id=?",
                            (sid,)).fetchone()
            if not row:
                continue
            if (row["lib"] or "mat") != "ai":
                out["kept"] += 1
                continue
            left = c.execute("SELECT COUNT(*) n FROM clips WHERE source_id=?",
                             (sid,)).fetchone()["n"]
            if left:
                out["kept"] += 1
                continue
            c.execute("DELETE FROM sources WHERE id=?", (sid,))
            gone.append(row["rel_path"] or "")
            freed += int(row["size"] or 0)
            out["sources"] += 1
    root = ai_library_dir().resolve()
    for rel in gone:
        p = media_abs(rel, "ai")
        try:
            p = p.resolve()
            p.relative_to(root)             # 只允许在 ai库 里动手
        except (OSError, ValueError):
            continue
        if p.is_file():
            try:
                p.unlink()
                out["files"] += 1
            except OSError:
                pass                        # 删不掉就留着，下次还能清
    out["mb"] = round(freed / 1048576, 1)
    return out


def clip_stats() -> dict:
    # 素材库口径：ai库 的片子不算进来（它们有自己的统计）
    live = ("COALESCE(origin,'')<>'ai'"
            " AND EXISTS(SELECT 1 FROM sources s2 WHERE s2.id=clips.source_id"
            "             AND COALESCE(s2.lib,'mat')<>'ai')")
    with _conn() as c:
        total = c.execute(f"SELECT COUNT(*) n FROM clips WHERE {live}").fetchone()["n"]
        secs = c.execute(f"SELECT COALESCE(SUM(t_out-t_in),0) s FROM clips WHERE {live}").fetchone()["s"]
        per = c.execute(f"SELECT category_id cid, COUNT(*) n FROM clips WHERE {live}"
                        " GROUP BY category_id").fetchall()
        srcs = c.execute("SELECT COUNT(*) n FROM sources s WHERE EXISTS(SELECT 1 FROM clips cl"
                         " WHERE cl.source_id=s.id AND COALESCE(cl.origin,'')<>'ai')"
                         " AND COALESCE(s.lib,'mat')<>'ai'").fetchone()["n"]
    return {"clips": total, "seconds": round(float(secs), 1), "sources": srcs,
            "by_category": {r["cid"] or "": r["n"] for r in per}}


# ---------------------------------------------------------------- 工程文件夹
def projects_root() -> Path:
    """工程文件夹的根目录。

    优先 config/app.json 的 paths.projects（设置页「工程」那一栏）；
    老配置里单独存的 projects_root 也认，都没填就用项目下的 工程/。
    直接读 config 而不 import app，避免循环依赖。
    """
    raw = str((_paths_cfg() or {}).get("projects") or "").strip().strip('"')
    if raw:
        p = Path(raw).expanduser()
        return p if p.is_absolute() else (ROOT / p)
    try:
        cfg = json.loads((ROOT / "config" / "app.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_PROJECTS_DIR
    raw = str(cfg.get("projects_root") or "").strip()
    if not raw:
        return DEFAULT_PROJECTS_DIR
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (ROOT / p)


_DATE_DIR = re.compile(r"^20\d{6}$")


def _project_folder_name(sid: str, title: str = "") -> str:
    safe = "".join(ch for ch in (title or sid) if ch not in '\\/:*?"<>|').strip()[:40] or sid
    return f"{safe}_{sid}"


def sid_date(sid: str) -> str:
    """工程创建日期（YYYYMMDD）。工程号里带日期就直接取，老的 uuid 号查库。

    目录分层、批量编号都靠它，所以宁可回退到今天也不能抛错。
    """
    m = re.search(r"(20\d{6})", str(sid or ""))
    if m:
        return m.group(1)
    try:
        with _conn() as c:
            row = c.execute("SELECT created_at FROM storyboards WHERE id=?", (sid,)).fetchone()
        d = ((row["created_at"] if row else "") or "")[:10].replace("-", "")
        if re.fullmatch(r"20\d{6}", d):
            return d
    except sqlite3.Error:
        pass
    return time.strftime("%Y%m%d")


def find_project_dir(base: Path, sid: str, name: str = "") -> Path | None:
    """在 base 下按 sid 找工程文件夹，兼容两种布局：

        工程/20261205-01_PJ-20261205-140548/      老：平铺
        工程/20261205/20261205-01_PJ-.../          新：按创建日期分一层

    只往下看一层日期目录，不 rglob，工程多了也不会把整个盘扫一遍。
    """
    try:
        if not base.is_dir():
            return None
        for p in base.iterdir():
            if not p.is_dir():
                continue
            if p.name == name or p.name.endswith(f"_{sid}"):
                return p
            if _DATE_DIR.match(p.name):
                for q in p.iterdir():
                    if q.is_dir() and (q.name == name or q.name.endswith(f"_{sid}")):
                        return q
    except OSError:
        pass
    return None


def project_dir(sid: str, title: str = "") -> Path:
    """一个工程 = 一个文件夹：`工程/<创建日期>/<标题>_<id>/`。

    名字里带 id，重名也不会撞；日期那层是为了让工程多了以后一年能有 300 个
    文件夹也不糊在一起。老工程继续用原地那个文件夹（不搬用户的东西），
    只有新建的才进日期目录。
    """
    name = _project_folder_name(sid, title)
    root = projects_root()
    seen: set[Path] = set()
    for base in (root, DEFAULT_PROJECTS_DIR):
        try:
            key = base.resolve()
        except OSError:
            key = base
        if key in seen:            # 没设自定义根目录时两者是同一个，别扫两遍
            continue
        seen.add(key)
        old = find_project_dir(base, sid, name)
        if old:
            return old
    d = root / sid_date(sid) / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def migrate_project_dirs() -> dict:
    """把老布局的 `工程/<名字>_<id>/` 收进 `工程/<日期>/`。

    只在启动时跑，幂等：已经在日期目录里的不动，目标已存在或目录被占用就跳过
    （Windows 上资源管理器/剪映开着就会 rename 失败），下次启动再试。
    """
    roots: list[Path] = []
    for base in (projects_root(), DEFAULT_PROJECTS_DIR):
        if not base.is_dir():
            continue
        if any(base.resolve() == r.resolve() for r in roots):
            continue
        roots.append(base)

    moved: list[str] = []
    skipped: list[str] = []
    for base in roots:
        for s in list_storyboards():
            sid = str(s.get("id") or "")
            if not sid:
                continue
            d = find_project_dir(base, sid)
            if not d or d.parent.resolve() != base.resolve():
                continue                  # 没目录，或者已经在日期层里
            m = re.match(r"^(20\d{6})", d.name)
            date = m.group(1) if m else sid_date(sid)
            try:
                (base / date).mkdir(exist_ok=True)
                target = base / date / d.name
                if target.exists():
                    skipped.append(d.name)
                    continue
                d.rename(target)
                moved.append(f"{date}/{d.name}")
            except OSError:
                skipped.append(d.name)
        # 再兜一遍孤儿目录：工程删过、目录没清干净，或者老测试留下的。
        # 只认名字里带 _PJ-/_OF- 的工程目录，用户自己放在这儿的文件夹不碰。
        for p in list(base.iterdir()):
            if not p.is_dir() or _DATE_DIR.match(p.name):
                continue
            if not re.search(r"_(PJ|OF|SB)-", p.name):
                continue
            m = re.match(r"^(20\d{6})", p.name)
            try:
                date = m.group(1) if m else time.strftime(
                    "%Y%m%d", time.localtime(p.stat().st_mtime))
                (base / date).mkdir(exist_ok=True)
                target = base / date / p.name
                if target.exists():
                    skipped.append(p.name)
                    continue
                p.rename(target)
                moved.append(f"{date}/{p.name}")
            except OSError:
                skipped.append(p.name)
    return {"moved": moved, "skipped": skipped}



def failed_clip_ids() -> list[str]:
    """抽帧失败、需要重试的片段。"""
    with _conn() as c:
        rows = c.execute("SELECT id FROM clips WHERE status='failed' ORDER BY created_at").fetchall()
    return [r["id"] for r in rows]
