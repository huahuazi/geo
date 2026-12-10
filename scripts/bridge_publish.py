"""外挂渠道桥接：把成稿导出成分发包，并调用本机第三方工具投递草稿。

与 publish.py 的边界（改动前务必读完，别把两条线搅在一起）：
- publish.py 只接「有官方发布 API」的平台，凭证放 .env，一次调用即平台侧生效；
- 本模块只处理「没有官方发布 API、只能依赖浏览器登录态」的平台。工具是外部的
  （Wechatsync 扩展 + CLI、social-auto-upload CLI），geolook 不代管任何 Cookie、
  不读取、不复制、不持久化登录态——只调用你本机已登录好的工具；
- 永远由人点击或显式命令触发，**不注册定时任务、不做无人值守批量外发**。
  第三方工具自己支持 --schedule，那是它的能力，这里刻意不暴露；
- 产物默认草稿态。「已发布」只能由人工回填（mark），程序绝不自认发布成功——
  否则验收环节会把「导出」当「上线」，数据直接失真。

为什么单独一个文件、单独一张注册表：
publish.py 顶部写明「Cookie 模拟发布违反各家 ToS 且极易失效，不进本产品」。
桥接渠道正是这一类，所以它们不写进 PUBLISHERS：不参与原生渠道的「就绪」计数，
UI 单列一组并标注风险，未来某个平台开了官方 API 就迁到 publish.py。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import geolib as G
import publish as P

# 渠道注册表。form: article 图文长文 / note 图文笔记（需配图）/ video 视频。
# pid 是 Wechatsync 的平台 ID（见其 README 的平台表），不要自己编。
BRIDGE = {
    # ---------------- 图文（Wechatsync 覆盖） ----------------
    "toutiao": {"name": "头条号", "tool": "wechatsync", "pid": "toutiao",
                "form": "article", "market": "cn",
                "editor": "https://mp.toutiao.com/profile_v4/graphic/publish",
                "note": "同步为草稿，到头条后台确认发布"},
    "zhihu": {"name": "知乎", "tool": "wechatsync", "pid": "zhihu",
              "form": "article", "market": "cn",
              "editor": "https://zhuanlan.zhihu.com/write",
              "note": "同步为草稿，到知乎创作中心确认发布"},
    "weibo": {"name": "微博", "tool": "wechatsync", "pid": "weibo",
              "form": "article", "market": "cn",
              "editor": "https://card.weibo.com/article/v3/editor",
              "note": "微博头条文章，同步为草稿"},
    "xiaohongshu": {"name": "小红书（图文）", "tool": "wechatsync", "pid": "xiaohongshu",
                    "form": "note", "market": "cn", "needs_images": True,
                    "editor": "https://creator.xiaohongshu.com/publish/publish",
                    "note": "图文笔记，至少需要 1 张配图；同步为草稿"},
    "bilibili": {"name": "B站专栏", "tool": "wechatsync", "pid": "bilibili",
                 "form": "article", "market": "cn",
                 "editor": "https://member.bilibili.com/platform/upload/text/edit",
                 "note": "专栏文章，同步为草稿"},
    "douyin": {"name": "抖音（图文）", "tool": "wechatsync", "pid": "douyin",
               "form": "note", "market": "cn", "needs_images": True,
               "editor": "https://creator.douyin.com/creator-micro/content/upload",
               "note": "图文作品，需要配图；同步为草稿"},
    "baijiahao": {"name": "百家号", "tool": "wechatsync", "pid": "baijiahao",
                  "form": "article", "market": "cn",
                  "editor": "https://baijiahao.baidu.com/builder/rc/edit?type=news",
                  "note": "同步为草稿"},
    "sohu": {"name": "搜狐号", "tool": "wechatsync", "pid": "sohu",
             "form": "article", "market": "cn",
             "editor": "https://mp.sohu.com/mpfe/v3/main/news/addarticle",
             "note": "同步为草稿"},
    "xueqiu": {"name": "雪球", "tool": "wechatsync", "pid": "xueqiu",
               "form": "article", "market": "cn",
               "editor": "https://xueqiu.com/write",
               "note": "长文，同步为草稿"},
    "juejin": {"name": "掘金", "tool": "wechatsync", "pid": "juejin",
               "form": "article", "market": "cn",
               "editor": "https://juejin.cn/editor/drafts/new",
               "note": "同步为草稿"},
    "csdn": {"name": "CSDN", "tool": "wechatsync", "pid": "csdn",
             "form": "article", "market": "cn",
             "editor": "https://editor.csdn.net/md/",
             "note": "同步为草稿"},
    "jianshu": {"name": "简书", "tool": "wechatsync", "pid": "jianshu",
                "form": "article", "market": "cn",
                "editor": "https://www.jianshu.com/writer",
                "note": "同步为草稿"},
    # ---------------- 视频（本期未接） ----------------
    # geolook 产出的是 Markdown 成稿，没有视频素材，接上去只会得到一个空按钮。
    # 留占位是为了在 UI 上说清「这个渠道存在、为什么没接」，而不是假装覆盖了。
    "douyin_video": {"name": "抖音（视频）", "tool": "sau", "pid": "douyin",
                     "form": "video", "market": "cn", "phase": "本期未接",
                     "note": "需 mp4 成片；内容工作台目前只产文稿。接 sau 的 upload-video 需先解决视频生产"},
    "tencent_video": {"name": "视频号", "tool": "sau", "pid": "tencent",
                      "form": "video", "market": "cn", "phase": "本期未接",
                      "note": "需 mp4 成片；同上"},
    "bilibili_video": {"name": "B站（视频）", "tool": "sau", "pid": "bilibili",
                       "form": "video", "market": "cn", "phase": "本期未接",
                       "note": "需 mp4 成片；同上"},
}

# 视频类占位见下：本期只做图文，视频渠道留注册表但不启用（原因写在 note 里）


# ---------------------------------------------------------------- 工具就绪检测

def _which(name: str, env_override: str = "") -> str:
    """找 CLI：显式环境变量优先，其次 PATH。返回空串表示没装。"""
    cand = (os.environ.get(env_override) or "").strip()
    if cand:
        return cand if Path(cand).expanduser().exists() else ""
    return shutil.which(name) or ""


def tool_status() -> dict:
    """本机外挂工具就绪情况。只做检测，不安装、不登录。"""
    wc = _which("wechatsync", "WECHATSYNC_CLI")
    token = bool((os.environ.get("WECHATSYNC_TOKEN") or "").strip())
    sau = _which("sau", "SAU_CLI")
    return {
        "wechatsync": {
            "installed": bool(wc), "path": wc, "token": token,
            "ready": bool(wc and token),
            "hint": "npm install -g @wechatsync/cli；装好扩展后在扩展设置里开启「MCP 连接」拿 Token，"
                    "填到 .env 的 WECHATSYNC_TOKEN",
        },
        "sau": {
            "installed": bool(sau), "path": sau, "token": True,
            "ready": False,  # 本期不启用：先有视频生产链路才有意义
            "hint": "social-auto-upload 的 CLI；本期只做图文渠道，视频渠道留占位未启用",
        },
    }


def channels() -> list[dict]:
    """给界面用的渠道清单（含工具是否就绪）。"""
    st = tool_status()
    out = []
    for code, spec in BRIDGE.items():
        tool = spec["tool"]
        ready = st.get(tool, {}).get("ready", False) and spec.get("phase") is None
        out.append({
            "code": code, "name": spec["name"], "market": spec["market"],
            "form": spec["form"], "tool": tool, "pid": spec["pid"],
            "note": spec["note"], "editor": spec.get("editor", ""),
            "needs_images": bool(spec.get("needs_images")),
            "phase": spec.get("phase", ""),
            "ready": bool(ready),
            "blocked_by": "" if ready else (
                spec.get("phase") or (
                    "未安装 CLI" if not st.get(tool, {}).get("installed")
                    else "缺 WECHATSYNC_TOKEN")),
        })
    return out


def groups() -> dict:
    """按内容形态分组，界面直接渲染。"""
    ch = channels()
    return {
        "article": [c for c in ch if c["form"] == "article"],
        "note": [c for c in ch if c["form"] == "note"],
        "video": [c for c in ch if c["form"] == "video"],
        "tools": tool_status(),
    }


# ---------------------------------------------------------------- 分发包导出

IMG_MD = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
IMG_HTML = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"']", re.I)
ASSET_DIRS = ("content", "assets")


def _local_images(text: str) -> list[str]:
    """成稿里引用的本地图片（相对项目目录）。外链图片不算。"""
    refs = [m.group(2) for m in IMG_MD.finditer(text)] + IMG_HTML.findall(text)
    out = []
    for r in refs:
        if re.match(r"^(https?:)?//|^data:", r, re.I):
            continue
        out.append(r.lstrip("./"))
    return list(dict.fromkeys(out))


def _safe_target(slug: str, rel: str) -> Path:
    """把相对路径解析到项目 content/ 或 assets/ 内，越界直接拒绝。"""
    pdir = G.project_dir(slug).resolve()
    target = (pdir / rel).resolve()
    if not any(target.is_relative_to(pdir / d) for d in ASSET_DIRS):
        raise ValueError(f"只允许 content/ 或 assets/ 下的文件：{rel}")
    return target


def _resolve_image(slug: str, rel: str, base_dir: Path) -> Path:
    """图片路径按「成稿所在目录」解析——markdown 里的 images/x.png 是相对成稿的，
    不是相对项目根目录的。解析后仍要求在 content/ 或 assets/ 内（防越界）。"""
    pdir = G.project_dir(slug).resolve()
    target = (base_dir / rel).resolve()
    if not any(target.is_relative_to(pdir / d) for d in ASSET_DIRS):
        raise ValueError("图片越界")
    return target


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _md_with_local_images(text: str, slug: str, base_dir: Path) -> tuple[str, list[str]]:
    """把 markdown 里的本地图片改写成同目录相对文件名，返回 (新正文, 待复制图片)。"""
    pdir = G.project_dir(slug).resolve()
    copied: list[str] = []

    def repl(m: re.Match) -> str:
        alt, src = m.group(1), m.group(2)
        if re.match(r"^(https?:)?//|^data:", src, re.I):
            return m.group(0)
        try:
            p = _resolve_image(slug, src.lstrip("./"), base_dir)
        except ValueError:
            return m.group(0)
        if not p.is_file():
            return m.group(0)
        relp = p.relative_to(pdir / "assets") if p.is_relative_to(pdir / "assets") \
            else p.relative_to(pdir / "content")
        name = "img-" + _digest(str(relp))[:8] + (p.suffix or ".png")
        copied.append(f"{p}\t{name}")
        return f"![{alt}]({name})"

    return IMG_MD.sub(repl, text), copied


def export(slug: str, paths: list[str] | None = None, channels_: list[str] | None = None) -> dict:
    """把成稿导出成分发包（markdown + html + manifest + 分发页）。

    这是「不碰任何账号」的路径：产物落在 work/<slug>/dist/<日期>/，人工拿去粘、
    或者交给 Wechatsync 同步。渠道参数只影响清单位与记录，不影响导出内容。
    """
    pdir = G.project_dir(slug)
    cdir = pdir / "content"
    if not cdir.exists():
        return {"ok": False, "error": "content/ 目录不存在：先到内容工作台写成稿"}
    files = []
    for name in (paths or sorted(f.name for f in cdir.glob("*.md"))):
        if name in P.NON_ARTICLE:
            continue  # 品牌事实库 / 推导材料不是成稿
        if not name.endswith(".md"):
            name += ".md"
        try:
            src = _safe_target(slug, f"content/{name}")
        except ValueError:
            continue
        if src.is_file():
            files.append(src)
    if not files:
        return {"ok": False, "error": "没有可导出的成稿（content/*.md，事实库与素材除外）"}

    date = G.today()
    dist = pdir / "dist" / date
    dist.mkdir(parents=True, exist_ok=True)

    picked = [c for c in (channels_ or [c for c, s in BRIDGE.items() if not s.get("phase")])
              if c in BRIDGE and not BRIDGE[c].get("phase")]
    entries, missing_img = [], []
    for src in files:
        raw = src.read_text("utf-8")
        md, copied = _md_with_local_images(raw, slug, src.parent)
        (dist / src.name).write_text(md, "utf-8")
        (dist / (src.stem + ".html")).write_text(P.md2html(md), "utf-8")
        for pair in copied:
            p, name = pair.split("\t", 1)
            if not (dist / name).exists():
                shutil.copy2(p, dist / name)
        imgs = _local_images(raw)
        if not imgs:
            missing_img.append(src.name)
        entries.append({
            "file": src.name, "title": P._title_of(raw, src.name),
            "digest": _digest(md), "images": len(imgs),
            "html": src.stem + ".html",
        })

    manifest = {
        "slug": slug, "date": date, "generated_at": G.now_iso(),
        "brand": G.load_config(slug).get("brand", {}).get("name", ""),
        "channels": picked, "files": entries,
        "warnings": ([f"{n}：没有本地配图，小红书/抖音图文会发不出去"
                      for n in missing_img] if missing_img else []),
    }
    G.write_json(dist / "manifest.json", manifest)
    (dist / "index.html").write_text(_dispatch_page(slug, manifest), "utf-8")

    # 记录「已导出」：每篇 × 每个渠道一条，状态是 exported 不是 published。
    for e in entries:
        for code in picked:
            P.set_status(slug, f"content/{e['file']}", code, "exported",
                         note=f"已导出到 dist/{date}/（未发布）",
                         platform_name=BRIDGE[code]["name"], title=e["title"], upsert=True)
    G.info(f"已导出 {len(entries)} 篇 × {len(picked)} 渠道 → {dist}")
    return {"ok": True, "dir": str(dist), "manifest": manifest,
            "warnings": manifest["warnings"]}


def _dispatch_page(slug: str, manifest: dict) -> str:
    """离线分发页：双击打开就能逐篇复制/跳编辑器，不依赖本地服务。"""
    brand = manifest.get("brand") or slug
    rows = []
    for e in manifest["files"]:
        rows.append(
            f'<tr><td><b>{_esc(e["title"])}</b><div class="m">{_esc(e["file"])} · '
            f'{e["images"]} 张配图 · 校验 {e["digest"]}</div></td>'
            f'<td><button data-f="{_esc(e["file"])}">复制正文</button></td></tr>')
    chans = []
    for code in manifest["channels"]:
        spec = BRIDGE[code]
        chans.append(
            f'<a class="ch" href="{spec.get("editor", "#")}" target="_blank" rel="noreferrer">'
            f'<b>{_esc(spec["name"])}</b><span>{_esc(spec["note"])}</span></a>')
    warn = "".join(f"<li>{_esc(w)}</li>" for w in manifest.get("warnings") or [])
    files_js = json.dumps({e["file"]: "" for e in manifest["files"]})
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>{_esc(brand)} · 分发页 {manifest["date"]}</title>
<style>
:root{{--bg:#faf8f4;--card:#fff;--line:#e6e0d6;--t1:#221f1a;--t2:#5c554a;--ac:#c2410c}}
*{{box-sizing:border-box}}body{{margin:0;padding:32px;background:var(--bg);color:var(--t1);
font:14px/1.65 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}}
h1{{font-size:20px;margin:0 0 4px}}h2{{font-size:14px;margin:28px 0 10px;color:var(--t2);
letter-spacing:.04em}}.m{{color:var(--t2);font-size:12px;margin-top:2px}}
table{{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line)}}
td{{padding:10px 12px;border-top:1px solid var(--line);vertical-align:middle}}
tr:first-child td{{border-top:0}}button{{font:inherit;padding:5px 12px;border:1px solid var(--line);
background:var(--card);border-radius:6px;cursor:pointer}}button:hover{{border-color:var(--ac);color:var(--ac)}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:10px}}
.ch{{display:block;padding:10px 12px;background:var(--card);border:1px solid var(--line);
border-radius:8px;text-decoration:none;color:inherit}}.ch span{{display:block;color:var(--t2);font-size:12px;margin-top:2px}}
.note{{background:#fff7ed;border:1px solid #fed7aa;border-radius:8px;padding:12px 14px;color:#7c2d12}}
ol{{margin:6px 0 0;padding-left:20px}}code{{background:#f3efe8;padding:1px 5px;border-radius:4px}}
</style>
<h1>{_esc(brand)} · 分发页</h1>
<div class="m">生成于 {manifest["generated_at"]} · {len(manifest["files"])} 篇 · {len(manifest["channels"])} 个渠道</div>
<div class="note" style="margin-top:18px">
<b>Wechatsync 一条命令推多个平台（产物是草稿，不会自动发布）</b>
<ol>
<li>Chrome 装好扩展并登录各平台，扩展设置里开启「MCP 连接」拿 Token</li>
<li>.env 里配 <code>WECHATSYNC_TOKEN</code>，或在本机执行
<code>wechatsync sync &lt;文件.md&gt; -p zhihu,toutiao</code></li>
<li>回到本页点渠道名进后台，逐篇确认后自己发布</li>
</ol>
</div>
<h2>成稿（复制正文即可粘贴）</h2>
<table>{"".join(rows)}</table>
<h2>目标渠道</h2><div class="grid">{"".join(chans)}</div>
{f'<h2>注意</h2><ul>{warn}</ul>' if warn else ''}
<script>
const files={files_js};
document.querySelectorAll('button[data-f]').forEach(b=>b.onclick=async()=>{{
  const f=b.dataset.f;
  try{{
    const r=await fetch(f);const t=await r.text();
    await navigator.clipboard.writeText(t);b.textContent='已复制';
  }}catch(e){{
    b.textContent='复制失败，请手动打开 '+f;
  }}
  setTimeout(()=>b.textContent='复制正文',1500);
}});
</script></html>"""


def _esc(s: str) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


# ---------------------------------------------------------------- 推送到第三方工具

def push(slug: str, rel: str, codes: list[str], timeout: int = 240) -> dict:
    """调用 Wechatsync CLI 把成稿同步成草稿。只支持图文渠道。

    不做「选一个平台发一次」的循环：Wechatsync 的 sync 支持 -p 多平台，
    一次调用就能全部投递，失败也只失败一次，不会留下半成功状态。
    """
    chans = [c for c in codes if c in BRIDGE]
    unknown = [c for c in codes if c not in BRIDGE]
    if unknown:
        return {"ok": False, "error": f"未知渠道：{'、'.join(unknown)}"}
    if not chans:
        return {"ok": False, "error": "没有指定渠道"}
    video = [BRIDGE[c]["name"] for c in chans if BRIDGE[c]["form"] == "video"]
    if video:
        return {"ok": False,
                "error": f"本期未接视频渠道（{'、'.join(video)}）：内容工作台只产文稿，"
                         f"没有 mp4 成片，接上去也是空按钮"}
    if any(BRIDGE[c]["tool"] != "wechatsync" for c in chans):
        return {"ok": False, "error": "这批渠道不是 Wechatsync 覆盖的"}

    st = tool_status()["wechatsync"]
    if not st["installed"]:
        return {"ok": False, "error": "未安装 Wechatsync CLI。npm install -g @wechatsync/cli"}
    if not st["token"]:
        return {"ok": False, "error": "缺 WECHATSYNC_TOKEN：在扩展设置里开启「MCP 连接」拿到后填进 .env"}

    try:
        src = _safe_target(slug, rel if rel.startswith("content/") else f"content/{rel}")
    except ValueError:
        return {"ok": False, "error": f"文件不可用：{rel}"}
    if not src.is_file():
        return {"ok": False, "error": f"文件不存在：{rel}"}

    # 本地配图先落到独立工作目录，保证 CLI 吃到的是可直接上传的相对路径；
    # 不往 content/ 里塞中间文件，成稿目录保持干净。
    raw = src.read_text("utf-8")
    md, copied = _md_with_local_images(raw, slug, src.parent)
    work_dir = G.project_dir(slug) / "dist" / "_sync"
    work_dir.mkdir(parents=True, exist_ok=True)
    work = work_dir / src.name
    work.write_text(md, "utf-8")
    for pair in copied:
        p, name = pair.split("\t", 1)
        dst = work_dir / name
        if not dst.exists():
            shutil.copy2(p, dst)

    cmd = [st["path"], "sync", str(work), "-p", ",".join(dict.fromkeys(BRIDGE[c]["pid"] for c in chans))]
    env = dict(os.environ)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        out = ((r.stdout or "") + (r.stderr or "")).strip()
        ok = r.returncode == 0
    except subprocess.TimeoutExpired:
        ok, out = False, f"超时（{timeout}s）：CLI 没返回。检查扩展是否在运行、浏览器是否已登录"
    except Exception as e:  # noqa: BLE001
        ok, out = False, f"{type(e).__name__}: {e}"

    tail = out[-600:] if out else ""
    for code in chans:
        P.set_status(slug, f"content/{src.name}", code,
                     "draft" if ok else "failed",
                     note=("已同步为草稿，去后台确认发布" if ok else tail[:200]),
                     platform_name=BRIDGE[code]["name"],
                     title=P._title_of(raw, src.name), upsert=True)
    return {"ok": ok, "channels": chans, "output": tail,
            "error": "" if ok else (tail or "CLI 返回非 0")}
