#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""爱迷茫 · 在线源配置页（内置 Web UI）

由 mitm.py 挂在 /v/__mitm__/ 下，浏览器打开：

    http://<NAS 的 IP>:5666/v/__mitm__/config

它做四件事：
  1. 读写 conf/sources.json（增删改源、主用 / 兜底分组、单线路 / 多线路标记）
  2. 导入一个 TVBox 配置地址：自动挑出其中「能直接用」的明文采集接口，
     并把网盘类、加密 JAR、JS 蜘蛛一类用不了的全部跳过（并说明原因）
  3. 保存后立刻逐个测响应时间 / 命中数 / 可放线路数
  4. 按测速结果给出推荐方案（谁能当主用、谁只配当兜底），可一键应用

只依赖标准库；探测逻辑复用 source_check.py，保证「配置页测出来的」与
「真正播放时走的」完全一致。
"""
import concurrent.futures
import base64
import gzip
import json
import re
import ssl
import time
import urllib.request
import zlib

import source_check

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# 很多 TVBox 配置站按 User-Agent 发牌：用浏览器 UA 往往只能拿到一句「你好！」，
# 只有客户端 UA 才给真配置。按顺序试，谁先拿到配置就用谁。
CFG_UAS = (
    "okhttp/3.12.0",
    "okHttp/Mod-1.5u.0.0",
    "Dalvik/2.1.0 (Linux; U; Android 11; M2007J3SC Build/RKQ1.200826.002)",
    UA,
)
_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE

LINES_LABEL = {"single": "单线路", "multi": "多线路", "auto": "自动"}


# --------------------------------------------------------------- TVBox 导入 ---
# 网盘类站点特征：名字里带这些字，或 ext 里有 Cloud-drive，或 key 就是下面这些
NETDISK_WORDS = ("网盘", "云盘", "盘搜", "盘她", "盘他", "夸克", "夸父", "四盘",
                 "优汐", "阿里", "115", "天翼", "迅雷", "磁力", "阿里云盘")
NETDISK_KEYS = {"UC", "ZPan", "JPan", "YpanSo", "BpanSo", "MDrive", "抠搜",
                "push_agent", "点我切源"}

# 这些 api 一看就不是「能直接调用的采集接口」
_CMS_HINT = re.compile(r"(api\.php|/provide/vod|/api\.php|vod/|/at/|xml)", re.I)


def _netdisk_hint(name, key, ext, api="", site_url=None):
    """这个站点像不像网盘类：像就返回一句「凭什么」的理由，否则返回 ""。

    只给理由，不给结论 —— 调用方自己决定怎么措辞（有的站点既是网盘、
    api 又是加密 JAR，两个事实都得说，不然用户会以为是网盘才跑不了）。
    """
    for w in NETDISK_WORDS:
        if w in (name or "") or w in (key or ""):
            return "名字/key 里有「%s」" % w
    if key in NETDISK_KEYS:
        return "key=%s" % key
    if isinstance(ext, dict):
        if "Cloud-drive" in ext:
            return "ext 是 Cloud-drive 网盘驱动"
        su = str(site_url if site_url is not None
                 else ext.get("siteUrl", ""))
        if "pan" in su.lower():
            return "ext.siteUrl 指向 %s" % su[:40]
    low = (api or "").lower()
    if "pan." in low or "quark" in low or "aliyundrive" in low:
        return "接口域名看着是网盘"
    return ""


def _js_source(s):
    """TVBox type:3（drpy JS 蜘蛛）→ 我们自带引擎能跑的站点规则。

    TVBox 约定：type=3 时 api 指向运行时（drpy2.min.js），ext 指向**站点规则**。
    我们自带 drpy2 运行时，所以只取 ext。
    返回 (js, why)：js 非空表示可用（网址 / **base64 / 内联规则文本）。"""
    api = str(s.get("api") or "").strip()
    ext = s.get("ext")
    name = str(s.get("name") or "")
    key = str(s.get("key") or "")
    typ = str(s.get("type") or "")

    # ---- 先排掉「根本不是蜘蛛」和「我们一定跑不了的」----
    if typ == "3" or api.lower().split("?")[0].endswith((".js", ".mjs")):
        nd = _netdisk_hint(name, key, ext, api)
        if api.startswith(("csp_", "js_", "py_", "php_")):
            w = "加密 JAR 蜘蛛（需要原厂 Java 运行时，已剔除）"
            return "", (w + "；而且它确实是网盘类（%s）" % nd) if nd else w
        if nd:
            return "", "网盘类（%s）" % nd
    else:
        return "", "不是 JS 蜘蛛"

    if isinstance(ext, str) and ext.strip():
        e = ext.strip()
        if e.lower().startswith(("http://", "https://")):
            return e, ""
        if e.startswith("**"):                       # drpy 的 base64 规则
            return e, ""
        if "{" in e and ("rule" in e or "url" in e):
            return e, ""
        return "", "ext 不是可用的规则地址"
    if isinstance(ext, dict) and ext:
        # 规则直接内联成对象：转成 var rule={...} 交给 drpy
        return "var rule=" + json.dumps(ext, ensure_ascii=False) + ";", ""
    # type:3 但 api 本身就是站点规则（没有 ext）——只认那种明显不是运行时的
    low = api.lower().split("?")[0]
    if low.endswith((".js", ".mjs")) and not re.search(r"drpy|spider|catvod|runtime|\.min\.js",
                                                       low):
        return api, ""
    return "", "JS 蜘蛛没有给出 ext 规则（api 只是运行时）"


def _why_unusable(s):
    """判断一个 TVBox 站点为什么用不了；能用则返回 ""。

    说清楚「凭什么」——配置页会把这句话原样显示在「被跳过的站点明细」里，
    用户要能自己核对判定对不对（不对就点「仍要加入」去实测）。
    """
    api = str(s.get("api") or "").strip()
    key = str(s.get("key") or "").strip()
    name = str(s.get("name") or "").strip()
    ext = s.get("ext")
    if not api:
        return "没有 api 字段"
    nd = _netdisk_hint(name, key, ext, api)
    if api.startswith(("csp_", "js_", "py_", "php_")):
        w = "加密 JAR / 蜘蛛（需要 Java 引擎，纯 Python 跑不了）"
        return (w + "；而且它确实是网盘类（%s）" % nd) if nd else w
    if nd:
        return "网盘类（%s）" % nd
    if api.lower().endswith((".js", ".mjs", ".json")) or "/raw/" in api.lower():
        return "JS 蜘蛛（没有标注 type:3 / 没给 ext 规则，已跳过）"
    if not api.startswith(("http://", "https://")):
        return "不是 http(s) 接口"
    if not _CMS_HINT.search(api):
        return "不像苹果CMS 采集接口（拿不准，已跳过）"
    return ""


def _skip_cat(why):
    """把跳过原因归类，给界面上的按钮用。

    「网盘」优先：只要理由里带网盘字样，就归 netdisk —— 界面上的
    「网盘类的也全部加入」要能把它们一个不漏地列给用户去核
    （其中有的同时是加密 JAR，加进去也是 ❌，按钮旁边会说明）。
    """
    w = why or ""
    if "网盘" in w:
        return "netdisk"
    if "JAR" in w or "蜘蛛" in w:
        return "spider"
    if w == "同名重复":
        return "dup"
    return "other"


def _loads_config(body):
    """把配置文本解成 dict。容忍 // 注释、BOM、前后夹的说明文字、尾部垃圾。"""
    if body.startswith("\ufeff"):
        body = body[1:]
    lines = [l for l in body.splitlines() if not l.strip().startswith("//")]
    body = "\n".join(lines)
    dec = json.JSONDecoder()
    tried = 0
    for m in re.finditer(r"\{", body):
        if tried >= 8:
            break
        tried += 1
        try:
            conf, _ = dec.raw_decode(body, m.start())
        except Exception:
            continue
        if isinstance(conf, dict):
            return conf
    raise ValueError("不是合法 JSON（收到的开头是 %r）" % body.lstrip()[:60])


def parse_tvbox(text):
    """解析一份 TVBox 配置文本 → (CMS 源, 跳过的源, JS 源, 元信息)。"""
    conf = _loads_config(text)
    if not isinstance(conf, dict):
        raise ValueError("配置顶层不是对象")
    sites = conf.get("sites")
    if not isinstance(sites, list):
        raise ValueError("配置里没有 sites 数组")

    kept, skipped, jskept = [], [], []
    seen = set()

    def _skip(item, why):
        """记一条被跳过的站点：原因 + 分类（界面按分类给「仍要加入」按钮）。"""
        item["why"] = why
        item["cat"] = _skip_cat(why)
        skipped.append(item)

    for s in sites:
        if not isinstance(s, dict):
            continue
        name0 = str(s.get("key") or s.get("name") or "").strip()[:24]

        # ---- 先认 JS 蜘蛛（type:3）：这是本版本新救回来的那批 ----
        js, jwhy = _js_source(s)
        if js:
            label = str(s.get("name") or "").strip()[:40]
            name = name0 or label or "JS源"
            item = {"name": name, "label": label, "js": js,
                    "referer": "", "lines": "auto", "kind": "js"}
            if name in seen:
                _skip(item, "同名重复")
                continue
            seen.add(name)
            ext = js
            if ext.lower().startswith(("http://", "https://")):
                item["referer"] = "https://" + ext.split("//", 1)[-1].split("/", 1)[0] + "/"
            jskept.append(item)
            continue

        why = jwhy if jwhy and jwhy != "不是 JS 蜘蛛" else _why_unusable(s)
        api = str(s.get("api") or "").strip()
        item = {
            "name": name0,
            "label": str(s.get("name") or "").strip()[:40],
            "api": api,
            "referer": "",
        }
        if why:
            _skip(item, why)
            continue
        host = api.split("//", 1)[-1].split("/", 1)[0]
        if not item["name"]:
            item["name"] = host.split(".")[0]
        if item["name"] in seen:
            _skip(item, "同名重复")
            continue
        seen.add(item["name"])
        item["referer"] = "https://" + host + "/"
        kept.append(item)

    why_count = {}
    for s in skipped:
        k = str(s.get("why") or "其它")[:24]
        why_count[k] = why_count.get(k, 0) + 1
    meta = {
        "spider": str(conf.get("spider") or "")[:80],
        "sites": len(sites),
        "kept": len(kept),
        "skipped": len(skipped),
        "js": len(jskept),
        # 跳过原因分布：让「这份配置为什么一个都用不了」一眼看明白
        "why": sorted(why_count.items(), key=lambda kv: -kv[1]),
    }
    return kept, skipped, jskept, meta


def _http_get(url, ua, timeout=40, limit=6 * 1024 * 1024):
    req = urllib.request.Request(url, headers={
        "User-Agent": ua, "Accept": "*/*", "Accept-Language": "zh-CN,zh;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
        return r.read(limit)


def _maybe_unzip(b):
    """有的站点先把配置 gzip / deflate，再套一层 base64。"""
    if not b:
        return None
    if b[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(b)
        except Exception:
            return None
    if b[:1] == b"\x78":
        try:
            return zlib.decompress(b)
        except Exception:
            return None
    return None


def _text_like_json(b):
    """字节流看起来像配置（以 { 或 [ 开头）就返回文本，否则 None。"""
    if not b:
        return None
    for enc in ("utf-8", "gbk", "utf-16"):
        try:
            t = b.decode(enc)
        except Exception:
            continue
        if t.lstrip("\ufeff \t\r\n")[:1] in "{[":
            return t
    return None


def _payload_from(raw):
    """响应字节 → 配置文本；挖不到返回 None。

    TVBox 配置常见的两种伪装：
      · 直接就是一坨 JSON（可能带 BOM / // 注释 / 前后夹着说明文字）
      · **一张真图片**，后面贴「随便几位 + ** + base64(配置)」——
        所以不能按文本 decode，得按字节找最后一个 ** 再解 base64。
        （不少订阅站就是这么发的：JPEG 在前，配置 base64 在后。）
    """
    if not raw:
        return None

    # ① 有 ** 就按 ** 后面的 base64 解
    i = raw.rfind(b"**")
    if i >= 0:
        blob = b"".join(raw[i + 2:].split())
        try:
            dec = base64.b64decode(blob, validate=False)
        except Exception:
            dec = b""
        for cand in (dec, _maybe_unzip(dec)):
            t = _text_like_json(cand)
            if t:
                return t

    # ② 本来就是文本（或 gzip 过的文本）
    for cand in (raw, _maybe_unzip(raw)):
        t = _text_like_json(cand)
        if t:
            return t
    return None


def _why_friendly(e):
    """把底层异常翻译成一句人话。"""
    s = repr(e)
    if "gaierror" in s or "Name or service not known" in s or "nodename" in s:
        return "域名解析不了（地址可能写错了）"
    if "Connection refused" in s:
        return "对方拒绝连接"
    if "timed out" in s or "timeout" in s or "TimeoutError" in s:
        return "超时"
    if "CERTIFICATE" in s or "SSL" in s:
        return "证书 / SSL 有问题"
    if "HTTPError" in s:
        return "服务器返回错误"
    if "Too many redirects" in s:
        return "重定向次数过多"
    return s[:50]


def fetch_config(url, timeout=40):
    """下载一份 TVBox 配置（.json / 伪装成 .jpg / 伪装成图片+base64 都认）。

    踩过的三个坑，都是真站点上的：
      1) urllib 只会用 latin-1 编码 Host —— 中文域名要先转 punycode（否则
         UnicodeEncodeError: 'latin-1', 'www.某订阅站.cc' ...）；
      2) 站点按 UA 发牌 —— 浏览器 UA 常常只回一句「你好！」；
      3) 配置可能整段是「图片 + base64」。
    """
    url = source_check.idna_url(url)      # 坑 1
    reasons = []
    for ua in CFG_UAS:                    # 坑 2：轮着试
        try:
            raw = _http_get(url, ua, timeout)
        except Exception as e:
            reasons.append(_why_friendly(e))
            continue
        text = _payload_from(raw)         # 坑 3：按字节挖
        if text is not None:
            return text
        hint = raw[:40].decode("utf-8", "replace").replace("\n", " ").strip()
        reasons.append("拿到的不是配置（%d 字节，开头是「%s」）" % (len(raw), hint))
    uniq = list(dict.fromkeys(reasons))   # 四个 UA 同一个原因就只说一次
    raise ValueError("抓不到配置（试了 %d 个 UA）：%s"
                     % (len(CFG_UAS), "；".join(uniq)[:220]))


# --------------------------------------------------------------- 测速 / 推荐 ---
def _web(base):
    """从 api 地址猜一个能当 referer 的首页。"""
    m = re.match(r"(https?://[^/]+)", base or "")
    return (m.group(1) + "/") if m else ""


def test_sites(sites, keyword="凡人", timeout=25.0, workers=6):
    """并发探测每个源，返回逐条结果（含响应时间 / 命中 / 线路数）。"""
    out = []

    def one(s):
        api = str(s.get("api") or "").strip()
        ref = str(s.get("referer") or "").strip() or _web(api)
        r = source_check.probe(api, ref, keyword, timeout)
        lines = str(s.get("lines") or "auto").lower()
        if lines not in ("single", "multi"):
            lines = "auto"
        return {
            "name": str(s.get("name") or api)[:24],
            "api": api,
            "referer": ref,
            "ms": r.get("ms"),
            "hits": r.get("hits"),
            "playable": r.get("playable"),
            "routes": r.get("routes"),
            "title": r.get("title") or "",
            "fmt": r.get("fmt") or "",
            "err": r.get("err") or "",
            "lines": lines,
            "level": str(s.get("level") or "primary"),
        }

    if not sites:
        return out
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for res in ex.map(one, sites):
            out.append(res)
    return out


def recommend(results, cms_limit=0, js_limit=4, mode="priority"):
    """按「可放线路数优先、响应时间其次」挑出建议启用的源。
    cms_limit=0 时推荐 4 个采集源（旧默认）；>0 时按用户设置的数量推荐。
    js_limit=0 表示 JS 源不限。"""
    ok = [r for r in results if (r.get("playable") or 0) > 0]
    dead = [r for r in results if not (r.get("playable") or 0)]
    is_js = lambda r: bool(r.get("js") or r.get("kind") == "js")   # noqa: E731

    def rank(r):
        # 能放 → 先看线路多少（多线路更抗失效），再看快慢
        return (-(r.get("playable") or 0), r.get("ms") or 9e9)

    ok.sort(key=rank)
    cms_ok = [r for r in ok if not is_js(r)]
    js_ok = [r for r in ok if is_js(r)]
    n = cms_limit if cms_limit > 0 else 4
    chosen = cms_ok[:n]
    half = (len(chosen) + 1) // 2
    primary = chosen[:half]
    fallback = chosen[half:]
    js_chosen = js_ok if js_limit <= 0 else js_ok[:js_limit]
    for r in cms_ok + js_ok:
        r["suggest"] = ""
    for r in primary:
        r["suggest"] = "primary"
    for r in fallback:
        r["suggest"] = "fallback"
    for r in js_chosen:
        r["suggest"] = "js"
    for r in dead:
        r["suggest"] = ""

    def tag(r):
        ln = LINES_LABEL.get(detect_lines(r), "自动")
        return "%s（%.0fms·%s）" % (r["name"], r["ms"] or 0, ln)

    if not ok:
        text = ("没有测出可用源：\n"
                "  · 确认 NAS 能直连这些接口（不需要梯子）\n"
                "  · 换个搜索关键词再测一次（有些源只是没有这部片子）\n"
                "  · 换一批源，或导入一份 TVBox 配置地址\n")
    else:
        if primary:
            text = "主用：" + "、".join(tag(r) for r in primary)
        elif js_ok:
            text = "主用：（没有可用的采集源）"
        else:
            text = "主用：（无）"
        if fallback:
            text += "\n兜底：" + "、".join(tag(r) for r in fallback)
        if js_chosen:
            text += "\nJS 源：" + "、".join(tag(r) for r in js_chosen)
        if mode == "parallel":
            text += ("\n\n说明：当前是「全部同时」——主用和兜底会一起查询，结果合并，"
                     "不再等主用落空才查兜底。源越多越慢，建议按实际需要设置数量。")
        else:
            text += ("\n\n说明：主用按顺序查，命中即用；只有主用全部落空才轮到底源。"
                     "多线路的源更抗单条线路失效，所以同等速度下优先当主用。")
        text += "JS 源与采集源并行查询，慢一些但收录面完全不同。"
    return {"primary": [r["name"] for r in primary],
            "fallback": [r["name"] for r in fallback],
            "js": [r["name"] for r in js_chosen],
            "text": text,
            "usable": len(ok),
            "dead": len(dead),
            "source_mode": mode,
            "source_limit": cms_limit,
            "js_source_limit": js_limit}


def detect_lines(r):
    """由探测结果推断单线路 / 多线路。"""
    if r.get("lines") in ("single", "multi"):
        return r["lines"]
    routes = r.get("routes") or 0
    return "multi" if routes > 1 else "single"


# ------------------------------------------------------------------ 前端页面 ---
PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<title>爱迷茫 · 在线源设置</title>
<style>
:root{
  color-scheme:light dark;
  --bg:#F2F2F7; --surface:#FFFFFF; --surface-2:#F2F2F7; --surface-3:#E5E5EA;
  --text:#1C1C1E; --text-2:#6C6C70;
  --sep:rgba(60,60,67,.12); --sep-strong:rgba(60,60,67,.22);
  --accent:#007AFF; --accent-soft:rgba(0,122,255,.14);
  --ok:#248A3D; --warn:#B25000; --bad:#D70015;
  --ok-bg:rgba(52,199,89,.14); --warn-bg:rgba(255,159,10,.16); --bad-bg:rgba(255,59,48,.12);
  --radius:16px; --radius-sm:11px;
  --shadow:0 1px 2px rgba(0,0,0,.04), 0 8px 24px rgba(0,0,0,.04);
  --blur:saturate(180%) blur(20px);
  /* original JS inline styles refer to these aliases */
  --fg:var(--text); --dim:var(--text-2); --line:var(--sep); --acc:var(--accent);
  --card:var(--surface);
}
@media (prefers-color-scheme: dark){
  :root:not([data-theme="light"]){
    --bg:#0A0A0C; --surface:#16161A; --surface-2:#1F1F24; --surface-3:#2C2C31;
    --text:#F5F5F7; --text-2:#A1A1A6;
    --sep:rgba(255,255,255,.10); --sep-strong:rgba(255,255,255,.18);
    --accent:#0A84FF; --accent-soft:rgba(10,132,255,.20);
    --ok:#30D158; --warn:#FFD60A; --bad:#FF453A;
    --ok-bg:rgba(48,209,88,.16); --warn-bg:rgba(255,214,10,.14); --bad-bg:rgba(255,69,58,.14);
    --shadow:0 1px 2px rgba(0,0,0,.3), 0 10px 30px rgba(0,0,0,.25);
  }
}
:root[data-theme="dark"]{
  --bg:#0A0A0C; --surface:#16161A; --surface-2:#1F1F24; --surface-3:#2C2C31;
  --text:#F5F5F7; --text-2:#A1A1A6;
  --sep:rgba(255,255,255,.10); --sep-strong:rgba(255,255,255,.18);
  --accent:#0A84FF; --accent-soft:rgba(10,132,255,.20);
  --ok:#30D158; --warn:#FFD60A; --bad:#FF453A;
  --ok-bg:rgba(48,209,88,.16); --warn-bg:rgba(255,214,10,.14); --bad-bg:rgba(255,69,58,.14);
  --shadow:0 1px 2px rgba(0,0,0,.3), 0 10px 30px rgba(0,0,0,.25);
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{
  margin:0;background:var(--bg);color:var(--text);
  font:15px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC","Microsoft YaHei",system-ui,sans-serif;
  -webkit-font-smoothing:antialiased;
  font-variant-numeric:tabular-nums;
}
.wrap{max-width:960px;margin:0 auto;padding:18px 16px calc(108px + env(safe-area-inset-bottom));}
.topbar{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:2px 0 16px;}
.brand{display:flex;align-items:center;gap:12px;min-width:0;}
.logo{width:44px;height:44px;border-radius:13px;flex:none;display:grid;place-items:center;color:#fff;
  font-weight:700;font-size:20px;background:linear-gradient(145deg,#FF5C8A,#C2185B);
  box-shadow:0 6px 18px rgba(194,24,91,.28);}
h1{font-size:24px;line-height:1.15;letter-spacing:-.02em;margin:0;font-weight:700;}
.sub,.hint{color:var(--text-2);font-size:12.5px;line-height:1.5;}
.sub{margin:0 0 10px;}
h2{font-size:16px;line-height:1.3;letter-spacing:-.01em;margin:0 0 12px;font-weight:650;}
p{margin:0 0 10px;}
.theme-btn{flex:none;background:transparent;border:1px solid var(--sep-strong);color:var(--text);
  min-height:36px;padding:6px 13px;border-radius:999px;font-size:12.5px;font-weight:600;}
.card{background:var(--surface);border:1px solid var(--sep);border-radius:var(--radius);
  padding:18px;margin-bottom:14px;box-shadow:var(--shadow);}
.card-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:12px;flex-wrap:wrap;}
.card-head h2{margin:0;}
.card>h2{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;}
.pill{display:inline-flex;align-items:center;padding:1px 8px;border-radius:999px;font-size:11.5px;
  font-weight:650;background:var(--accent-soft);color:var(--accent);}
input,select{width:100%;min-height:42px;padding:9px 12px;border-radius:var(--radius-sm);
  border:1px solid var(--sep-strong);background:var(--surface);color:var(--text);
  font:inherit;font-size:16px;outline:none;
  transition:border-color .15s,box-shadow .15s,background .15s;}
@media (min-width:600px){input,select{font-size:14px;min-height:38px;padding:7px 11px;}}
input:focus,select:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft);}
input::placeholder{color:var(--text-2);opacity:.65}
input[type=checkbox]{width:20px;height:20px;min-height:0;padding:0;margin:0;flex:none;
  accent-color:var(--accent);border-radius:6px;box-shadow:none;}
input[type=checkbox]:focus-visible{box-shadow:0 0 0 3px var(--accent-soft);}
button{appearance:none;border:0;border-radius:var(--radius-sm);min-height:42px;padding:9px 16px;
  font:inherit;font-weight:600;font-size:14px;cursor:pointer;background:var(--accent);color:#fff;
  transition:transform .12s ease,opacity .15s,background .15s;touch-action:manipulation;}
button:active{transform:scale(.97)}
button:disabled{opacity:.45;cursor:default;transform:none;}
button.ghost{background:transparent;color:var(--text);border:1px solid var(--sep-strong);}
button.ghost:active{background:var(--surface-2);}
button.sm{min-height:32px;padding:4px 10px;font-size:12.5px;border-radius:8px;}
button:focus-visible,input:focus-visible,select:focus-visible,summary:focus-visible{outline:2px solid var(--accent);outline-offset:2px;}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;}
.grid-2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-bottom:10px;}
@media (max-width:560px){.grid-2{grid-template-columns:1fr;}}
.field{display:flex;flex-direction:column;gap:6px;font-size:12.5px;color:var(--text-2);min-width:0;}
.field>span{font-weight:600;}
.seg{display:inline-flex;background:var(--surface-2);border-radius:10px;padding:3px;gap:2px;}
.seg button{background:transparent;color:var(--text-2);border:0;border-radius:8px;min-height:32px;padding:4px 14px;font-size:13px;font-weight:600;}
.seg button.on{background:var(--surface);color:var(--text);box-shadow:0 1px 3px rgba(0,0,0,.14);}
.row-card{border:1px solid var(--sep);border-radius:12px;padding:12px;margin-bottom:10px;background:var(--surface);display:flex;flex-direction:column;gap:8px;}
.row-main{display:flex;gap:8px;align-items:center;}
.row-side{display:flex;gap:6px;align-items:center;flex:none;}
.row-sub{display:grid;grid-template-columns:1fr 126px;gap:8px;}
@media (max-width:480px){.row-main{flex-wrap:wrap;}.row-side{margin-left:auto;}.row-sub{grid-template-columns:1fr;}}
.empty{color:var(--text-2);font-size:13px;padding:10px 2px;}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;word-break:break-all;color:var(--text-2);}
input.mono,select.mono{color:var(--text);}
.tag{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:999px;font-size:12px;
  font-weight:600;border:1px solid transparent;white-space:nowrap;line-height:1.45;}
.tag.ok{color:var(--ok);background:var(--ok-bg);}
.tag.warn{color:var(--warn);background:var(--warn-bg);}
.tag.bad{color:var(--bad);background:var(--bad-bg);}
.tag.dim{color:var(--text-2);background:var(--surface-2);border-color:var(--sep);}
.note{border:1px solid var(--sep);border-left:4px solid var(--warn);background:var(--warn-bg);
  color:var(--text);border-radius:12px;padding:12px 14px;font-size:13px;margin-bottom:14px;line-height:1.6;}
table{width:100%;border-collapse:collapse;font-size:12.5px;}
th,td{text-align:left;padding:8px 8px;border-bottom:1px solid var(--sep);vertical-align:top;}
th{color:var(--text-2);font-weight:600;font-size:12px;}
tr:last-child td{border-bottom:none;}
#importOut,#testOut{overflow-x:auto;-webkit-overflow-scrolling:touch;}
#importOut table,#testOut table{min-width:560px;}
#importOut .row,#testOut .row{min-width:0;}
pre,.code{background:var(--surface-2);border:1px solid var(--sep);border-radius:10px;padding:12px;
  font-size:12px;line-height:1.55;white-space:pre-wrap;word-break:break-all;overflow:auto;margin:8px 0 0;
  font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;}
.sep{display:flex;align-items:center;gap:10px;color:var(--text-2);font-size:12px;margin:14px 0;}
.sep::before,.sep::after{content:"";flex:1;height:1px;background:var(--sep);}
.log{min-height:18px;color:var(--text-2);font-size:12.5px;margin-top:10px;white-space:pre-wrap;}
.out{margin-top:10px;}
details.more{margin-top:10px;}
details.more summary,details.more-card summary{cursor:pointer;color:var(--text-2);font-size:12.5px;font-weight:600;list-style:none;}
details.more-card summary{color:var(--text);font-size:15px;}
details summary::-webkit-details-marker{display:none;}
details.more summary::before,details.more-card summary::before{content:"›";display:inline-block;margin-right:7px;transition:transform .15s;}
details[open]>summary::before{transform:rotate(90deg);}
details.more-card .code{margin-top:12px;}
.disc{color:var(--text-2);font-size:12.5px;line-height:1.7;margin-top:12px;}
.check-grid{display:flex;gap:10px 18px;flex-wrap:wrap;}
.check-grid label{display:flex;align-items:center;gap:7px;font-size:14px;color:var(--text);min-height:34px;}
.vip-unlock{flex-wrap:nowrap;}
.vip-unlock input{flex:1 1 200px;min-width:0;}
@media (max-width:480px){.vip-unlock{flex-wrap:wrap;}.vip-unlock input{flex:1 1 100%;}}
.vip-login-list .row{border-top:1px solid var(--sep);margin-top:8px;padding-top:10px;}
.mask{position:fixed;inset:0;background:rgba(0,0,0,.48);z-index:50;align-items:center;justify-content:center;padding:16px;
  -webkit-backdrop-filter:var(--blur);backdrop-filter:var(--blur);}
.modal{width:min(560px,100%);max-height:88vh;overflow:auto;margin:0;box-shadow:0 20px 60px rgba(0,0,0,.35);}
.savebar{position:fixed;left:0;right:0;bottom:0;z-index:40;display:flex;align-items:center;
  padding:12px 16px calc(12px + env(safe-area-inset-bottom));
  background:var(--surface);border-top:1px solid var(--sep);box-shadow:0 -8px 30px rgba(0,0,0,.10);
  transform:translateY(115%);transition:transform .28s cubic-bezier(.2,.8,.2,1);}
@supports (backdrop-filter: blur(1px)){
  .savebar{background:color-mix(in srgb,var(--surface) 82%,transparent);-webkit-backdrop-filter:var(--blur);backdrop-filter:var(--blur);}
}
.savebar.show{transform:translateY(0);}
.savebar-inner{max-width:960px;margin:0 auto;display:flex;align-items:center;gap:10px;width:100%;}
.dirty-dot{width:8px;height:8px;border-radius:50%;background:var(--warn);flex:none;}
.dirty-text{flex:1;font-size:13px;font-weight:600;}
.toasts{position:fixed;left:0;right:0;bottom:calc(86px + env(safe-area-inset-bottom));display:flex;flex-direction:column;align-items:center;gap:8px;pointer-events:none;z-index:60;}
.toast{background:var(--text);color:var(--bg);border-radius:999px;padding:8px 16px;font-size:13px;font-weight:600;
  box-shadow:0 8px 24px rgba(0,0,0,.25);opacity:0;transform:translateY(8px);animation:toastIn .25s cubic-bezier(.2,.8,.2,1) forwards;}
.toast.out{opacity:0;transform:translateY(8px);transition:opacity .2s ease,transform .2s ease;}
@keyframes toastIn{to{opacity:1;transform:translateY(0)}}
.foot{text-align:center;color:var(--text-2);font-size:12px;margin-top:18px;}
@media (prefers-reduced-motion: reduce){
  *,*::before,*::after{animation-duration:.01ms !important;transition-duration:.01ms !important;}
  .savebar{transition:none;}
}
</style></head>
<body>
<div class="wrap">

<header class="topbar">
  <div class="brand">
    <div class="logo" aria-hidden="true">迷</div>
    <div>
      <h1>爱迷茫</h1>
      <div class="sub">飞牛影视在线源插件 · <span class="pill">2.0.6</span> · <span class="mono" id="file">conf/sources.json</span></div>
    </div>
  </div>
  <button class="theme-btn" id="themeBtn" type="button" aria-label="切换主题">跟随系统</button>
</header>

<div id="warn" class="note" style="display:none"></div>

<section class="card" id="vipCard">
  <div class="card-head">
    <h2>VIP 源（2.0）· 暗号开启</h2>
    <span class="tag dim" id="vipLockTag">未开启</span>
  </div>
  <p class="hint">VIP 在线源接进来：搜索、点开、选集、播放与普通源一致。<b>需要你自己的会员账号登录态</b>（未登录 / 非会员只能看免费内容或提示无权限）。本功能默认关闭，输入暗号后才能开启。</p>
  <div id="vipLockBox">
    <div class="row vip-unlock">
      <input id="vipCode" type="password" placeholder="输入暗号后开启 VIP 源" autocomplete="off">
      <button id="btnVipUnlock" type="button">开启</button>
      <button class="ghost" id="btnVipLock" type="button" style="display:none">关闭 VIP</button>
    </div>
    <p class="hint" style="margin:8px 0 0">暗号只在 NAS 本地校验，不会上传；打开后不会自动下载任何内容。</p>
  </div>
  <div id="vipPanel" style="display:none">
    <div class="check-grid">
      <label><input type="checkbox" id="vipIqiyi"> 开启 AI</label>
      <label><input type="checkbox" id="vipMigu"> 开启 MI</label>
      <label><input type="checkbox" id="vipMiguLive"> 看直播电视</label>
      <label><input type="checkbox" id="vipMgtv"> 开启 MANG</label>
    </div>
    <div class="row" style="margin-top:10px">
      <button class="ghost" id="btnVipSave" type="button">保存 VIP 开关</button>
      <span class="tag dim" id="vipState">未开启</span>
    </div>
    <p class="hint" style="margin-top:8px">「看直播电视」仅在「开启 MI」时生效，提供 MI 电视直播频道。</p>
    <div class="sep">会员登录（扫码 / 手机验证码）</div>
    <p class="hint">点「扫码登录」用对应平台 App 扫码，或点「短信登录」输入手机号和平台发来的验证码。插件不保存账号密码；登录态只保存在本机 <span class="mono">conf/*_state.json</span>，不会上传、也不会打进安装包。登录后由定时器每 6 小时自动保活。</p>
    <div id="vipLoginBox"></div>
    <div id="vipMsg" class="hint" style="margin-top:8px"></div>
  </div>
</section>

<section class="card">
  <h2>Chromium 浏览器（MI / MANG）</h2>
  <p class="hint">MI / MANG 的扫码、短信登录和取 m3u8 需要 Chromium。优先使用 NAS 自带的 <span class="mono">/usr/bin/chromium</span>；没有时可以点下面的按钮安装。AI 源和 MI 直播不依赖 Chromium。</p>
  <div id="chromiumBox" class="hint">检测中…</div>
</section>

<section class="card">
  <div class="card-head">
    <h2>导入 TVBox 配置地址</h2>
    <span class="hint">.json / .txt / 伪装成图片的文本都认</span>
  </div>
  <div class="row">
    <input id="cfgurl" placeholder="粘贴一份 TVBox 订阅地址" autocomplete="off" style="flex:1 1 240px">
    <button class="ghost" id="btnImport" type="button">导入并筛选</button>
  </div>
  <div id="importOut" class="out"></div>
</section>

<section class="card">
  <div class="card-head">
    <h2>在线源</h2>
    <div class="seg" id="tabs" role="tablist">
      <button type="button" data-tab="primary" class="on">主用</button>
      <button type="button" data-tab="fallback">兜底</button>
      <button type="button" data-tab="js">JS</button>
    </div>
  </div>
  <div id="panelPrimary" class="panel">
    <p class="hint">按顺序查，命中即用</p>
    <div id="tblPrimary"></div>
    <div class="row" style="margin-top:4px"><button class="ghost" id="btnAddP" type="button">+ 加主用源</button></div>
  </div>
  <div id="panelFallback" class="panel" hidden>
    <p class="hint">主用全部落空才查，可以慢</p>
    <div id="tblFallback"></div>
    <div class="row" style="margin-top:4px"><button class="ghost" id="btnAddF" type="button">+ 加兜底源</button></div>
  </div>
  <div id="panelJs" class="panel" hidden>
    <p class="hint">TVBox 配置里 <b>type: 3</b> 的 drpy 规则；填规则地址（ext）即可，引擎已内置。</p>
    <div id="tblJs"></div>
    <div class="row" style="margin-top:4px">
      <button class="ghost" id="btnAddJ" type="button">+ 加 JS 源</button>
      <span class="tag dim" id="jsEngine">引擎检测中…</span>
    </div>
  </div>
</section>

<section class="card">
  <h2>查询方式与启用数量</h2>
  <div class="grid-2">
    <label class="field"><span>查询方式</span>
      <select id="srcMode">
        <option value="priority">主用优先（旧行为）</option>
        <option value="parallel">全部同时（推荐，所有启用的源一起查）</option>
      </select>
    </label>
    <label class="field"><span>采集源最多启用（0=不限）</span>
      <input id="srcLimit" type="number" inputmode="numeric" min="0" max="100" value="0">
    </label>
    <label class="field"><span>JS 源最多（0=不限，默认全部）</span>
      <input id="jsLimit" type="number" inputmode="numeric" min="0" max="50" value="0">
    </label>
  </div>
  <div id="srcPolicyMsg" class="hint"></div>
  <p class="hint" style="margin-top:6px">「全部同时」会把主用 + 兜底一起查，所有启用的源都参与搜索和换源；源越多覆盖越广，搜索也会更慢。2.0 起搜索结果不再截断；VIP 源不占采集源名额。</p>
</section>

<section class="card">
  <div class="card-head">
    <h2>在线源可见范围</h2>
    <span class="tag dim" id="visTag">读取中…</span>
  </div>
  <p class="hint">只影响<b>在线源</b>：搜索结果、豆瓣伪库、在线影片的「继续播放」。本地媒体库、本地播放记录、本地继续播放<b>不受影响</b>。默认<b>仅管理员</b>可见。</p>
  <label class="field"><span>谁可以看到在线源</span>
    <select id="visMode">
      <option value="admin">仅管理员（默认）</option>
      <option value="all">所有用户</option>
      <option value="users">模式一 · 指定开放用户（全部源）</option>
      <option value="per_source">模式二 · 按源指定用户</option>
    </select>
  </label>
  <div id="userBox" style="display:none;margin-top:14px;border-top:1px solid var(--sep);padding-top:12px">
    <div style="font-weight:600;font-size:14px;margin-bottom:6px">模式一：指定开放用户（全部在线源）</div>
    <p class="hint">勾选的用户能看到<b>全部在线源</b>；此模式下每个源单独指定的设置全部忽略。</p>
    <div id="userList"></div>
    <div class="row" style="margin-top:12px">
      <button id="btnVisSave" type="button">保存模式一（立即生效）</button>
      <span id="visSaved" class="hint"></span>
    </div>
  </div>
  <div id="perSourceBox" style="display:none;margin-top:14px;border-top:1px solid var(--sep);padding-top:12px">
    <div style="font-weight:600;font-size:14px;margin-bottom:6px">模式二：按源指定用户（每个源独立）</div>
    <p class="hint">每个源单独勾选可见用户：<b>普通用户只看勾了自己的源，没勾的源看不到</b>；<b>管理员始终看全部源</b>。此模式下上面的「指定开放用户」名单忽略。直接用飞牛账号勾选，不用手打用户名。</p>
    <div id="perSourceList"></div>
    <div class="row" style="margin-top:12px">
      <button id="btnPerUserSave2" type="button">保存模式二（立即生效）</button>
      <span id="perUserSaved2" class="hint"></span>
    </div>
  </div>
  <div id="visMsg" class="hint" style="margin-top:8px"></div>
</section>

<section class="card">
  <h2>测速与推荐</h2>
  <div class="grid-2">
    <label class="field"><span>搜索关键词</span><input id="kw" value="凡人" autocomplete="off"></label>
    <label class="field"><span>单个超时（秒）</span><input id="to" value="25" inputmode="decimal"></label>
  </div>
  <div class="row">
    <button id="btnSaveCard" type="button">保存并测速</button>
    <button class="ghost" id="btnTest" type="button">只测速（不保存）</button>
  </div>
  <div id="log" class="log" role="status" aria-live="polite"></div>
  <div id="testOut" class="out"></div>
</section>

<section class="card">
  <div class="card-head">
    <h2>写操作来源</h2>
    <span class="hint">决定你保存得下去没有</span>
  </div>
  <p class="hint">为避免把 5666 映射到公网后被人乱改源，<b>保存 / 导入</b>这类写操作默认只放行<b>内网</b>、<b>IPv6 内网段</b>、<b>叠加网</b>（Tailscale、ZeroTier 之类）、<b>飞牛远程访问（*.fnos.net）</b>、<b>飞牛 App 内打开（应用网关）</b>和白名单地址。另外<b>本机第一次改配置会自动信任一次，并给这台浏览器发一张写凭证</b> —— 之后换 IP、换网络（宽带重播号、切 4G、走飞牛远程访问）都还能改，凭证存在 <span class="mono">conf/config.json</span> 的 <span class="mono">write_token</span> 里，别外传。</p>
  <div id="wgtInfo" style="margin-bottom:10px"></div>
  <div class="row">
    <button class="ghost" id="btnAllowIp" type="button">把当前来源 IP 加进白名单</button>
    <button class="ghost" id="btnAllowAny" type="button">不限制来源：开 / 关</button>
  </div>
  <details class="more">
    <summary>被 403 挡住时（NAS 本机解锁命令）</summary>
    <pre id="wcl" class="code"></pre>
  </details>
</section>

<details class="card more-card">
  <summary>命令行等价操作</summary>
  <pre id="cli" class="code"></pre>
</details>

<details class="card more-card">
  <summary>免责声明与 VIP 说明</summary>
  <div class="disc"><b>声明</b>：本插件只是一个「播放器侧」的中转工具，不含任何影视内容，也不内置任何片源。你在上面填写的源地址、以及由此播放的内容，均由你自己提供并自负其责；请仅接入你有权访问的内容，并遵守当地法律法规与源站的服务条款。作者不对任何第三方源的合法性、可用性和内容负责。<br><br><b>关于 VIP 源</b>：不提供账号、不共享会员、不破解 DRM；能看什么完全取决于你自己账号的会员权限，请先确认你已开通对应会员。会员内容请仅限个人观看，不要录制、传播或用于商业用途。如不同意，请不要使用本插件。</div>
</details>

<footer class="foot">爱迷茫 · 在线源设置</footer>
</div>

<div id="vipLoginMask" class="mask" style="display:none">
  <div class="card modal" role="dialog" aria-modal="true">
    <div class="card-head">
      <h2 id="vipLoginTitle" style="margin:0">登录</h2>
      <button class="ghost sm" type="button" onclick="closeVipLogin()">关闭</button>
    </div>
    <div id="vipLoginBody"></div>
    <div id="vipLoginMsg" class="hint" style="margin-top:10px"></div>
  </div>
</div>

<div id="saveBar" class="savebar" role="region" aria-label="未保存更改">
  <div class="savebar-inner">
    <span class="dirty-dot" aria-hidden="true"></span>
    <span class="dirty-text">有未保存更改</span>
    <button id="btnSave" type="button">保存并测速</button>
  </div>
</div>
<div id="toasts" class="toasts" aria-live="polite"></div>

<script>

var S = {primary:[], fallback:[], js:[], VIS:"admin", ALLOW:[], USERS:[],
         MODE:"priority", LIMIT:0, JLIMIT:0,
         VIP:{unlocked:false, iqiyi:true, migu:true, migu_live:false,
              mgtv:true}, VIPSTATES:{}, VIPHEALTH:{}, KEEPALIVE:{}};
var LAST = null;
var UNLOCK_CMD = "curl -s --unix-socket /var/run/trim_media.sock -X POST " +
  "-H 'Content-Type: application/json' " +
  "-d '{\"write_allow_any\":true}' http://x/v/__mitm__/api/config";

function esc(s){return (s==null?"":String(s)).replace(/[&<>"]/g,function(c){
  return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c];});}

function linesTag(v, r){
  var t = (v==="single") ? "单线路" : (v==="multi" ? "多线路" : "自动");
  var cls = (v==="single") ? "dim" : (v==="multi" ? "ok" : "warn");
  var extra = "";
  if (r && r.routes){ extra = " · 实测 " + r.routes + " 线"; }
  return '<span class="tag '+cls+'">'+t+extra+'</span>';
}

function renderTable(level, mount){
  var rows = S[level] || [];
  var h = '';
  if (!rows.length){
    h = '<div class="empty">' + (level === 'primary' ? '还没有主用源' : '还没有兜底源') + '</div>';
  }
  rows.forEach(function(s, i){
    var rr = (LAST||[]).filter(function(x){return x.api===s.api;})[0];
    h += '<div class="row-card">' +
      '<div class="row-main">' +
        '<input class="f-name" value="'+esc(s.name)+'" placeholder="名称" aria-label="源名称" oninput="S.'+level+'['+i+'].name=this.value;markDirty()">' +
        '<div class="row-side">' + linesTag(s.lines, rr) +
          '<button class="ghost sm" type="button" onclick="del(\''+level+'\','+i+')">删除</button>' +
        '</div>' +
      '</div>' +
      '<input class="mono f-api" value="'+esc(s.api)+'" placeholder="采集接口 https://…" aria-label="采集接口" oninput="S.'+level+'['+i+'].api=this.value;markDirty()">' +
      '<div class="row-sub">' +
        '<input value="'+esc(s.referer||"")+'" placeholder="Referer（留空自动）" aria-label="Referer" oninput="S.'+level+'['+i+'].referer=this.value;markDirty()">' +
        '<select aria-label="线路" onchange="S.'+level+'['+i+'].lines=this.value;markDirty()">' +
          ["auto","single","multi"].map(function(v){
            return '<option value="'+v+'"'+(s.lines===v?" selected":"")+'>' +
                   (v==="auto"?"自动":(v==="single"?"单线路":"多线路"))+'</option>';
          }).join("") + '</select>' +
      '</div>' +
    '</div>';
  });
  document.getElementById(mount).innerHTML = h;
}

function del(level, i){ S[level].splice(i,1); draw(); markDirty(); }

// 从导入结果里单个加入（quiet=true 时不刷日志，给「全部加进去」用）
function addCms(s, quiet){
  if ((S.primary||[]).some(function(x){ return x.api === s.api; })){
    if (!quiet) log("已经在采集源里了：" + s.name); return false;
  }
  S.primary.push({name:s.name, api:s.api, referer:s.referer||"", lines:"auto"});
  markDirty();
  if (!quiet){ draw(); log("已加入采集源：" + s.name + " —— 点「保存并测速」生效。"); }
  return true;
}
function addJs(s, quiet){
  if ((S.js||[]).some(function(x){ return x.js === s.js; })){
    if (!quiet) log("已经在 JS 源里了：" + s.name); return false;
  }
  S.js.push({name:s.name, js:s.js, referer:s.referer||"", lines:"auto"});
  markDirty();
  if (!quiet){ draw(); log("已加入 JS 源：" + s.name + " —— 点「保存并测速」生效。"); }
  return true;
}
// 「仍要加入」：被判定跳过的站点也照加（网盘类、拿不准的都行），
// 加完让「保存并测速」去证伪 —— 判定错了就留用，判对了它会显示 ❌。
function addSkip(s){
  var ok;
  if (s.js){ ok = addJs({name:s.name, js:s.js, referer:s.referer||"", lines:"auto"}); }
  else if (s.api){ ok = addCms({name:s.name, api:s.api, referer:s.referer||"", lines:"auto"}); }
  else { log("这条既没有接口也没有规则，加不进去。"); return false; }
  if (ok){
    log("已照样加入：" + (s.name||"?") + "（原判定：" + (s.why||"") + "）" +
        " —— 点「保存并测速」看它到底能不能用。");
  }
  return ok;
}

function renderJsTable(){
  var rows = S.js || [];
  var h = '';
  if (!rows.length){
    h = '<div class="empty">还没有 JS 源</div>';
  }
  rows.forEach(function(s, i){
    var rr = (LAST||[]).filter(function(x){return x.js===s.js;})[0];
    var st = rr ? linesTag(s.lines, rr) : '<span class="tag dim">未测</span>';
    h += '<div class="row-card">' +
      '<div class="row-main">' +
        '<input class="f-name" value="'+esc(s.name)+'" placeholder="名称" aria-label="JS 源名称" oninput="S.js['+i+'].name=this.value;markDirty()">' +
        '<div class="row-side">' + st +
          '<button class="ghost sm" type="button" onclick="del(\'js\','+i+')">删除</button>' +
        '</div>' +
      '</div>' +
      '<input class="mono f-api" value="'+esc(s.js)+'" placeholder="https://…/站点.js" aria-label="规则地址" oninput="S.js['+i+'].js=this.value;markDirty()">' +
      '<div class="row-sub">' +
        '<input value="'+esc(s.referer||"")+'" placeholder="Referer（可空）" aria-label="Referer" oninput="S.js['+i+'].referer=this.value;markDirty()">' +
        '<select aria-label="线路" onchange="S.js['+i+'].lines=this.value;markDirty()">' +
          ["auto","single","multi"].map(function(v){
            return '<option value="'+v+'"'+(s.lines===v?" selected":"")+'>' +
                   (v==="auto"?"自动":(v==="single"?"单线路":"多线路"))+'</option>';
          }).join("") + '</select>' +
      '</div>' +
    '</div>';
  });
  document.getElementById("tblJs").innerHTML = h;
}

var VIP_NAMES = {iqiyi:"AI", migu:"MI", mgtv:"MANG"};
var VIP_LOGIN = {platform:null, timer:null, mode:"qr"};

function timeAgo(ts){
  var d = Math.max(0, Math.floor(Date.now()/1000 - (ts||0)));
  if (d < 60) return "刚刚";
  if (d < 3600) return Math.floor(d/60) + " 分钟前";
  if (d < 86400) return Math.floor(d/3600) + " 小时前";
  return Math.floor(d/86400) + " 天前";
}

function renderVipLogin(){
  var box = document.getElementById("vipLoginBox");
  if (!box) return;
  var states = S.VIPSTATES || {}, health = S.VIPHEALTH || {};
  var h = "";
  ["iqiyi","migu","mgtv"].forEach(function(p){
    var st = states[p] || {};
    var hh = health[p] || {};
    var name = VIP_NAMES[p] || p;
    var stateTag = st.configured
      ? '<span class="tag ok">登录态已导入 · ' + (st.cookies||0) + ' cookies</span>'
      : '<span class="tag dim">未导入登录态</span>';
    var runTag = hh.running
      ? '<span class="tag ' + (hh.logged ? "ok" : "warn") + '">采集桥运行中 · '
        + (hh.logged ? "已识别登录"
           : (p === "migu" ? "未登录（扫码需手机确认，建议短信）"
                           : "未识别登录")) + '</span>'
      : '<span class="tag bad">采集桥未运行</span>';
    var ka = (S.KEEPALIVE || {})[p] || {};
    var kaTag = ka.ts
      ? '<span class="tag ' + (ka.ok ? "ok" : "warn") + '">保活 '
        + (ka.ok ? "正常" : "待重新登录") + ' · ' + timeAgo(ka.ts) + '</span>'
      : '<span class="tag dim">未保活</span>';
    var smsHint = (p === "migu" && !st.configured)
      ? ' <span class="tag warn">建议短信登录</span>' : '';
    var smsLabel = (p === "migu" && !st.configured)
      ? '短信登录（推荐）' : '短信登录';
    var qrBtn = '<button onclick="startVipLogin(\'' + p + '\',\'qr\')">扫码登录</button>';
    var smsBtn = '<button class="ghost" onclick="startVipLogin(\'' + p + '\',\'sms\')">' + smsLabel + '</button>';
    if (p === "migu" && !st.configured){ var _b=qrBtn; qrBtn=smsBtn; smsBtn=_b; }
    h += '<div class="row" style="gap:8px;margin-top:8px;padding-top:8px;'
       + 'border-top:1px solid var(--line)">'
       + '<b style="min-width:58px">' + name + '</b>' + stateTag + runTag + smsHint
       + qrBtn + smsBtn
       + '<button class="ghost" onclick="keepaliveNow(\'' + p + '\')">立即保活</button>'
       + kaTag
       + '<button class="ghost" onclick="vipClear(\'' + p + '\')">清空</button>'
       + '</div>'
       + '<div class="mono" style="font-size:11px;margin:2px 0 0 66px">'
       + esc(st.path||"") + (ka.error ? (' · ' + esc(ka.error)) : '') + '</div>';
  });
  box.innerHTML = h;
}

function vipPick(platform, input){
  var f = input.files && input.files[0];
  if (!f) return;
  var r = new FileReader();
  r.onload = function(){
    var obj;
    try { obj = JSON.parse(String(r.result)); }
    catch(e){ log("登录态文件不是合法 JSON：" + e.message); return; }
    api("api/vip/state", {platform:platform, state:obj})
      .then(function(d){
        applyVip(d);
        log(d.msg || (d.ok ? "登录态已保存" : "保存失败"));
        return refreshVip();
      }).catch(function(e){ log("导入登录态失败：" + e.message); });
  };
  r.readAsText(f, "utf-8");
  input.value = "";
}

function vipClear(platform){
  if (!confirm("清空 " + (VIP_NAMES[platform]||platform) + " 的登录态？")) return;
  api("api/vip/state", {platform:platform, clear:true})
    .then(function(d){ applyVip(d); log(d.msg||"已清空"); return refreshVip(); })
    .catch(function(e){ log("清空失败：" + e.message); });
}

function refreshVip(){
  return api("api/vip").then(function(d){
    applyVip(d);
  }).catch(function(){});
}

function refreshChromium(){
  return api("api/chromium").then(function(d){
    var box = document.getElementById("chromiumBox");
    if (!box) return;
    if (d.available){
      box.innerHTML = '<span class="tag ok">已就绪</span> '
        + '<span class="mono">' + esc(d.path || "") + '</span>';
      return;
    }
    var h = '<div class="note"><b>未检测到 Chromium。</b> '
      + 'AI 源、MI 直播仍可使用；MI / MANG 的登录和取流需要 Chromium。</div>';
    h += '<div class="row"><button id="btnChromium">安装 Chromium（约 150MB）</button>'
      + '<span id="chromiumMsg" class="sub"></span></div>';
    if (d.log) h += '<pre style="max-height:180px;overflow:auto;margin-top:6px">' + esc(d.log) + '</pre>';
    box.innerHTML = h;
    var b = document.getElementById("btnChromium");
    if (b) b.onclick = installChromium;
    if (d.installing){
      var m = document.getElementById("chromiumMsg");
      if (m) m.textContent = "正在下载安装，请稍候…";
      setTimeout(refreshChromium, 4000);
    }
  }).catch(function(e){
    var box = document.getElementById("chromiumBox");
    if (box) box.textContent = "检测失败：" + e.message;
  });
}

function installChromium(){
  var b = document.getElementById("btnChromium");
  var m = document.getElementById("chromiumMsg");
  if (b) b.disabled = true;
  if (m) m.textContent = "正在启动下载…";
  api("api/chromium/install", {}).then(function(d){
    if (m) m.textContent = d.msg || "";
    setTimeout(refreshChromium, 2000);
  }).catch(function(e){
    if (m) m.textContent = "安装失败：" + e.message;
    if (b) b.disabled = false;
  });
}

function renderVip(){
  var v = S.VIP || {};
  var lockBox = document.getElementById("vipLockBox");
  var panel = document.getElementById("vipPanel");
  var tag = document.getElementById("vipLockTag");
  var st = document.getElementById("vipState");
  if (lockBox) lockBox.style.display = "";
  if (panel) panel.style.display = v.unlocked ? "" : "none";
  var lockBtn = document.getElementById("btnVipLock");
  if (lockBtn) lockBtn.style.display = v.unlocked ? "" : "none";
  var code = document.getElementById("vipCode");
  if (code) code.placeholder = v.unlocked
    ? "已开启；输入暗号可重新验证" : "输入暗号后开启 VIP 源";
  if (tag) {
    tag.className = "tag " + (v.unlocked ? "ok" : "dim");
    tag.textContent = v.unlocked ? "已开启" : "未开启";
  }
  if (st) {
    var names = [];
    if (v.iqiyi) names.push("AI");
    if (v.migu) names.push("MI");
    if (v.migu && v.migu_live) names.push("MI 直播");
    if (v.mgtv) names.push("MANG");
    st.className = "tag " + (v.unlocked && names.length ? "ok" : "dim");
    st.textContent = names.length ? ("当前：" + names.join(" / ")) : "当前：未启用任何 VIP 源";
  }
  var iq = document.getElementById("vipIqiyi");
  var mg = document.getElementById("vipMigu");
  var lv = document.getElementById("vipMiguLive");
  var tv = document.getElementById("vipMgtv");
  if (iq) iq.checked = !!v.iqiyi;
  if (mg) mg.checked = !!v.migu;
  if (lv) { lv.checked = !!v.migu_live; lv.disabled = !v.migu; }
  if (tv) tv.checked = !!v.mgtv;
}

function applyVip(d){
  if (!d) return;
  if (d.vip_states) S.VIPSTATES = d.vip_states;
  if (d.vip_health) S.VIPHEALTH = d.vip_health;
  if (d.keepalive) S.KEEPALIVE = d.keepalive;
  if (d.vip_unlocked !== undefined) {
    S.VIP = {unlocked: !!d.vip_unlocked,
             iqiyi: !!d.vip_iqiyi, migu: !!d.vip_migu,
             migu_live: !!d.vip_migu_live, mgtv: !!d.vip_mgtv};
  }
  renderVip();
  renderVipLogin();
}

function draw(){
  renderTable("primary", "tblPrimary");
  renderTable("fallback", "tblFallback");
  renderJsTable();
  renderSourcePolicy();
  renderVip();
  document.getElementById("cli").textContent =
    "# 看当前生效的源\n" +
    "curl -s --unix-socket /var/run/trim_media.sock http://x/v/__mitm__/sources\n\n" +
    "# 热加载（配置页保存时已自动做）\n" +
    "curl -s --unix-socket /var/run/trim_media.sock " +
    "'http://x/v/__mitm__/sources?reload=1'\n\n" +
    "# 命令行测速\n" +
    "python3 /usr/local/trim_media_mitm/source_check.py --keyword 凡人\n\n" +
    "# 配置页写不进去时（403）解锁：\n" +
    UNLOCK_CMD + "\n\n" +
    "# 看/改写操作来源策略（write_token 就是你这台浏览器的写凭证）\n" +
    "curl -s --unix-socket /var/run/trim_media.sock http://x/v/__mitm__/api/config\n" +
    "cat /usr/local/trim_media_mitm/conf/config.json";
  renderVis();
}

function renderSourcePolicy(){
  var m = document.getElementById("srcMode");
  if (!m) return;
  m.value = S.MODE || "priority";
  var sl = document.getElementById("srcLimit");
  var jl = document.getElementById("jsLimit");
  if (sl) sl.value = (S.LIMIT === 0 ? 0 : (S.LIMIT || 0));
  if (jl) jl.value = (S.JLIMIT === 0 ? 0 : (S.JLIMIT || 0));
  var msg = document.getElementById("srcPolicyMsg");
  if (msg){
    if ((S.MODE || "priority") === "parallel"){
      msg.textContent = "主用和兜底会一起查询；采集源上限 " +
        (S.LIMIT > 0 ? (S.LIMIT + " 个") : "不限") +
        "，JS 源上限 " + (S.JLIMIT > 0 ? (S.JLIMIT + " 个") : "不限") + "。";
    } else {
      msg.textContent = "先查主用，主用有结果就停；主用全部落空才查兜底。" +
        "采集源上限 " + (S.LIMIT > 0 ? (S.LIMIT + " 个") : "不限") +
        "，JS 源上限 " + (S.JLIMIT > 0 ? (S.JLIMIT + " 个") : "不限") + "。";
    }
  }
}

function renderVis(){
  var sel = document.getElementById("visMode");
  if (!sel) return;
  sel.value = S.VIS || "admin";
  var box = document.getElementById("userBox");
  var tag = document.getElementById("visTag");
  var msg = document.getElementById("visMsg");
  var names = (S.ALLOW || []).map(function(x){return String(x).toLowerCase();});
  var n = (S.USERS || []).filter(function(u){
    return u.is_admin || names.indexOf(String(u.username).toLowerCase()) >= 0 ||
           names.indexOf(String(u.guid).toLowerCase()) >= 0;
  }).length;
  if (tag){
    tag.className = "tag " + (S.VIS === "all" ? "warn" : (S.VIS === "users" || S.VIS === "per_source" ? "ok" : "dim"));
    tag.textContent = S.VIS === "all" ? "所有账号可见"
                    : (S.VIS === "users" ? ("模式一 · 已选 " + n + " 个账号")
                    : (S.VIS === "per_source" ? "模式二 · 按源指定" : "仅管理员"));
  }
  if (box) box.style.display = (S.VIS === "users") ? "" : "none";
  var box2 = document.getElementById("perSourceBox");
  if (box2) box2.style.display = (S.VIS === "per_source") ? "" : "none";
  if (msg){
    if (S.VIS === "all"){
      msg.textContent = "注意：所有飞牛影视账号（包括访客/儿童账号）都会看到在线搜索和在线继续播放。";
    } else if (S.VIS === "users"){
      msg.textContent = "模式一：勾选的用户可看全部在线源；源级单独指定被忽略。";
    } else if (S.VIS === "per_source"){
      msg.textContent = "模式二：普通用户只看勾了自己的源（没勾看不到）；管理员看全部源。";
    } else {
      msg.textContent = "只有管理员账号能看到在线源；其他账号只看到本地媒体库和本地播放记录。";
    }
  }
  if (S.VIS === "users") renderUsers();
  if (S.VIS === "per_source") renderPerSource();
}

function srcUsersOf(s){
  return (s.users||[]).map(function(x){return String(x).toLowerCase();});
}
function saveVis(){
  var el = document.getElementById("visSaved");
  if (el){ el.style.color="var(--dim)"; el.textContent="保存中…"; }
  api("api/config", {online_visibility:S.VIS, online_users:S.ALLOW || []})
    .then(function(d){
      if (d.online_visibility) S.VIS = d.online_visibility;
      if (d.online_users) S.ALLOW = d.online_users.slice();
      if (d.users) S.USERS = d.users.slice();
      renderVis();
      var e2 = document.getElementById("visSaved");
      if (e2){
        e2.style.color = d.ok ? "var(--ok)" : "var(--warn)";
        e2.textContent = d.ok ? ("✅ 已保存并生效") : ("❌ 失败："+(d.msg||""));
      }
      if (d.ok){ setDirty(false); toast("可见范围已保存", "ok"); }
    })
    .catch(function(e){
      var e3 = document.getElementById("visSaved");
      if (e3){ e3.style.color="var(--warn)"; e3.textContent="❌ "+(e&&e.message||e); }
    });
}

function savePerUser2(){
  var el = document.getElementById("perUserSaved2");
  if (el){ el.style.color="var(--dim)"; el.textContent="保存中…"; }
  api("api/sources", {primary:S.primary, fallback:S.fallback, js:S.js,
       online_visibility:S.VIS, online_users:S.ALLOW,
       source_mode:S.MODE, source_limit:S.LIMIT, js_source_limit:S.JLIMIT})
    .then(function(d){
      if (d.primary) S.primary = d.primary.slice();
      if (d.fallback) S.fallback = d.fallback.slice();
      if (d.js) S.js = d.js.slice();
      if (d.online_visibility) S.VIS = d.online_visibility;
      if (d.online_users) S.ALLOW = d.online_users.slice();
      if (d.users) S.USERS = d.users.slice();
      renderPerSource();
      var e2 = document.getElementById("perUserSaved2");
      if (e2){ e2.style.color = d.ok ? "var(--ok)" : "var(--warn)";
               e2.textContent = d.ok ? "✅ 已保存并生效" : "❌ 失败："+(d.msg||""); }
      if (d.ok){ setDirty(false); toast("可见范围已保存", "ok"); }
    })
    .catch(function(e){
      var e3 = document.getElementById("perUserSaved2");
      if (e3){ e3.style.color="var(--warn)"; e3.textContent="❌ "+(e&&e.message||e); }
    });
}

function renderPerSource(){
  var box = document.getElementById("perSourceList");
  if (!box) return;
  var users = S.USERS || [];
  if (!users.length){
    box.innerHTML = '<div style="color:var(--warn);font-size:12.5px">没读到飞牛账号，无法按用户指定。</div>';
    return;
  }
  var all = (S.primary||[]).map(function(s){return {s:s,lv:"primary"};})
            .concat((S.fallback||[]).map(function(s){return {s:s,lv:"fallback"};}));
  if (!all.length){ box.innerHTML = '<div class="sub">还没有配置在线源。</div>'; return; }
  var h = '<div style="display:grid;grid-template-columns:140px 1fr;gap:10px 12px;align-items:start">';
  all.forEach(function(o, idx){
    h += '<div style="font-size:13px;padding-top:2px">'+esc(o.s.name||o.s.api||'?')+'</div>' +
         '<div class="row" style="gap:10px;flex-wrap:wrap">';
    users.forEach(function(u){
      if (u.is_admin) return;   // 管理员始终可见，不必列
      var key = String(u.username||"").toLowerCase();
      var guidKey = String(u.guid||"").toLowerCase();
      var checked = srcUsersOf(o.s).indexOf(key)>=0 || srcUsersOf(o.s).indexOf(guidKey)>=0;
      h += '<label style="display:flex;align-items:center;gap:4px;font-size:12.5px">' +
           '<input type="checkbox" '+(checked?"checked":"")+
           ' onchange="toggleSrcUser('+idx+','+users.indexOf(u)+',this.checked)">' +
           esc(u.username)+'</label>';
    });
    h += '</div>';
  });
  h += '</div>';
  box.innerHTML = h;
}
function toggleSrcUser(srcIdx, userIdx, checked){
  var srcs = (S.primary||[]).map(function(s){return {s:s,lv:"primary"};})
             .concat((S.fallback||[]).map(function(s){return {s:s,lv:"fallback"};}));
  var o = srcs[srcIdx];
  var u = (S.USERS||[])[userIdx];
  if (!o || !u) return;
  var key = String(u.username||"");
  var arr = (o.s.users||[]).filter(function(x){
    var k=String(x).toLowerCase();
    return k!==key.toLowerCase() && k!==String(u.guid||"").toLowerCase();
  });
  if (checked) arr.push(key);
  o.s.users = arr;
}

function renderUsers(){
  var box = document.getElementById("userList");
  if (!box) return;
  var users = S.USERS || [];
  if (!users.length){
    box.innerHTML = '<div style="color:var(--warn);font-size:12.5px">' +
      '没读到飞牛影视用户库（可能官方影视还没启动过，或数据库路径不同）。' +
      '可以先选「仅管理员」，或在 config.json 里手填 online_users。</div>';
    return;
  }
  var names = (S.ALLOW || []).map(function(x){return String(x).toLowerCase();});
  var h = '<div class="row" style="gap:10px;flex-wrap:wrap">';
  users.forEach(function(u, i){
    var checked = !!u.is_admin ||
      names.indexOf(String(u.username).toLowerCase()) >= 0 ||
      names.indexOf(String(u.guid).toLowerCase()) >= 0;
    h += '<label style="display:flex;align-items:center;gap:6px;color:var(--fg)">' +
      '<input type="checkbox" ' + (checked ? "checked" : "") +
      (u.is_admin ? " disabled" : "") +
      ' onchange="toggleUser(' + i + ')">' +
      esc(u.username) + (u.is_admin ? ' <span class="tag dim">管理员</span>' : '') +
      '</label>';
  });
  h += '</div>';
  box.innerHTML = h;
}

function toggleUser(i){
  var u = (S.USERS || [])[i];
  if (!u || u.is_admin) return;
  var name = String(u.username || "");
  var key = name.toLowerCase();
  var guidKey = String(u.guid || "").toLowerCase();
  var before = (S.ALLOW || []).length;
  S.ALLOW = (S.ALLOW || []).filter(function(x){
    var k = String(x).toLowerCase();
    return k !== key && k !== guidKey;
  });
  if (S.ALLOW.length === before && name) S.ALLOW.push(name);
  renderVis();
}

function log(s){ document.getElementById("log").textContent = s; }

function api(path, body){
  return fetch(path, {
    method: body ? "POST" : "GET",
    headers: body ? {"Content-Type":"application/json"} : {},
    body: body ? JSON.stringify(body) : null
  }).then(function(r){
    return r.json().catch(function(){ return {}; }).then(function(d){
      if (!r.ok) throw new Error(d.msg || ("HTTP " + r.status));
      return d;
    });
  });
}

function drawWrite(w){
  S.WRITE = w || {};
  var ip = w.ip || "未知", why = w.why || "";
  var ok = !!w.allowed;
  var box = document.getElementById("wgtInfo");
  box.innerHTML =
    '<div class="row" style="gap:8px">' +
      '<span class="tag ' + (ok ? "ok" : "bad") + '">' +
        (ok ? "写操作已放行" : "写操作被拦截") + '</span>' +
      '<span style="color:var(--dim)">你的来源 IP：<b class="mono">' +
        esc(ip) + '</b>（' + esc(why) + '）</span>' +
      '<span class="tag ' + (w.allow_any ? "bad" : "dim") + '">' +
        (w.allow_any ? "已设为不限制来源" : "默认策略") + '</span>' +
      (w.browser_bound ? '<span class="tag ok">这台浏览器带写凭证</span>' : '') +
    '</div>';
  var warn = document.getElementById("warn");
  if (ok){
    warn.style.display = "none";
  } else if (w.auto_trust_first && !w.token_set){
    // 本机还没发过写凭证：第一次写操作会自动记住你
    warn.style.display = "";
    warn.className = "note";
    warn.innerHTML = "<b>你当前的来源 IP（<span class=\"mono\">" + esc(ip) + "</span>）不在内网，"
      + "但这是本机第一次改配置 —— 直接点「保存并测速」就会自动记住你（只发生一次）。</b><br>"
      + "想更省心：点下面「不限制来源：开 / 关」，以后换 IP、换网络都不用再管。";
  } else {
    warn.style.display = "";
    warn.className = "note";
    warn.innerHTML = "<b>⚠️ 你现在的来源 IP 没被放行，保存 / 导入会被拒。</b><br>" +
      "检测到来源 IP：<b class=\"mono\">" + esc(ip) + "</b>（" + esc(why) + "）。<br>" +
      "<b>三条路任选一条：</b><br>" +
      "① <b>用之前已经改过配置的那台浏览器</b>打开本页 —— 它带着写凭证，跟 IP 无关，" +
      "在那上面点下面「把当前来源 IP 加进白名单」就行（换网络、宽带重播号也不用再管）。<br>" +
      "② 在 NAS 上执行（走本机 unix socket，永远放行）：<br>" +
      "<span class=\"mono\">" + esc(UNLOCK_CMD) + "</span><br>" +
      "③ 编辑 <span class=\"mono\">" + esc(w.config_file || "") + "</span>，" +
      "把 <span class=\"mono\">" + esc(ip) + "</span> 加进 write_allow_ip。<br>" +
      "解锁后刷新本页，再回来点「保存并测速」就行。";
  }
  document.getElementById("wcl").textContent = UNLOCK_CMD;
}

function vipLoginMsg(s){ var e=document.getElementById("vipLoginMsg"); if(e) e.textContent=s||""; }
function vipLoginBody(h){ var e=document.getElementById("vipLoginBody"); if(e) e.innerHTML=h; }

function startVipLogin(platform, mode){
  VIP_LOGIN.platform = platform; VIP_LOGIN.mode = mode;
  document.getElementById("vipLoginTitle").textContent =
    (VIP_NAMES[platform]||platform) + (mode === "qr" ? " · 扫码登录" : " · 短信登录");
  document.getElementById("vipLoginMask").style.display = "flex";
  vipLoginMsg("");
  if (mode === "sms"){
    vipLoginBody('<div class="row"><input id="vipPhone" placeholder="手机号（仅用于接收平台验证码）" '
      + 'style="width:230px" inputmode="numeric">'
      + '<button onclick="sendVipSms(\'' + platform + '\')">发送验证码</button></div>'
      + '<div class="sub" style="font-size:12px;margin-top:8px">'
      + '验证码由平台直接发送到你的手机；插件只在本机填写，不保存手机号。</div>');
    return;
  }
  beginVipLogin(platform, "qr", "");
}

function beginVipLogin(platform, mode, phone){
  vipLoginMsg("正在打开登录窗口…");
  api("api/vip/login/start", {platform:platform, mode:mode, phone:phone})
    .then(function(d){
      if (!d.ok){ vipLoginMsg(d.msg || "启动失败"); return; }
      vipLoginMsg((d.session && d.session.message) || "请稍候…");
      pollVipLogin(platform);
    }).catch(function(e){ vipLoginMsg("启动失败：" + e.message); });
}

function sendVipSms(platform){
  var el = document.getElementById("vipPhone");
  var phone = (el && el.value || "").replace(/\s+/g, "");
  if (!/^1\d{10}$/.test(phone)){ vipLoginMsg("请输入 11 位手机号"); return; }
  beginVipLogin(platform, "sms", phone);
}

function renderVipCodeForm(platform){
  if (document.getElementById("vipCodeInput")) return;
  vipLoginBody('<div class="row"><input id="vipCodeInput" placeholder="短信验证码" '
    + 'style="width:180px" inputmode="numeric">'
    + '<button onclick="verifyVipSms(\'' + platform + '\')">登录</button></div>');
}

function verifyVipSms(platform){
  var el = document.getElementById("vipCodeInput");
  var code = (el && el.value || "").replace(/\s+/g, "");
  if (!/^\d{4,8}$/.test(code)){ vipLoginMsg("请输入短信里的验证码"); return; }
  api("api/vip/login/verify", {platform:platform, code:code})
    .then(function(d){ vipLoginMsg(d.msg || ""); })
    .catch(function(e){ vipLoginMsg("提交失败：" + e.message); });
}

function pollVipLogin(platform){
  if (VIP_LOGIN.timer) clearInterval(VIP_LOGIN.timer);
  VIP_LOGIN.timer = setInterval(function(){
    api("api/vip/login/status?platform=" + encodeURIComponent(platform))
      .then(function(d){
        var s = (d && d.session) || d.vip_login || {};
        if (s.message) vipLoginMsg(s.message);
        if (s.state === "qr" && s.qr){
          var img = document.getElementById("vipQr");
          if (!img || img.getAttribute("data-qr") !== s.qr.slice(-80)){
            vipLoginBody('<div style="text-align:center"><img id="vipQr" data-qr="'
              + esc(s.qr.slice(-80)) + '" src="' + s.qr + '" '
              + 'style="width:260px;height:260px;object-fit:contain;background:#fff;'
              + 'border-radius:10px;padding:6px"><div class="sub" '
              + 'style="font-size:12px;margin-top:6px">用对应平台 App 扫码</div></div>');
          }
        }
        if (s.state === "need_code") renderVipCodeForm(platform);
        if (s.state === "success"){
          clearInterval(VIP_LOGIN.timer); VIP_LOGIN.timer = null;
          vipLoginMsg(s.message || "登录成功");
          refreshVip();
          setTimeout(function(){ document.getElementById("vipLoginMask").style.display = "none"; }, 900);
        }
        if (s.state === "error" || s.state === "expired"){
          clearInterval(VIP_LOGIN.timer); VIP_LOGIN.timer = null;
          if (platform === "migu") vipLoginMsg((s.message || "扫码失败") + "，建议改用短信登录");
          refreshVip();
        }
      }).catch(function(){});
  }, 1500);
}

function closeVipLogin(){
  var p = VIP_LOGIN.platform;
  if (VIP_LOGIN.timer){ clearInterval(VIP_LOGIN.timer); VIP_LOGIN.timer = null; }
  document.getElementById("vipLoginMask").style.display = "none";
  if (p) api("api/vip/login/cancel", {platform:p}).catch(function(){});
  VIP_LOGIN.platform = null;
}

function keepaliveNow(platform){
  log("正在保活 " + (VIP_NAMES[platform]||platform) + " …");
  api("api/vip/keepalive", {platform:platform})
    .then(function(d){
      log(d.msg || "保活已开始");
      setTimeout(refreshVip, 4000);
      setTimeout(refreshVip, 12000);
      setTimeout(refreshVip, 25000);
    }).catch(function(e){ log("保活失败：" + e.message); });
}

function load(){
  api("api/sources").then(function(d){
    S.primary = (d.primary||[]).slice();
    S.fallback = (d.fallback||[]).slice();
    S.js = (d.js||[]).slice();
    S.VIS = d.online_visibility || "admin";
    S.ALLOW = (d.online_users||[]).slice();
    S.USERS = (d.users||[]).slice();
    S.MODE = d.source_mode || "priority";
    S.LIMIT = (d.source_limit === undefined ? 0 : d.source_limit);
    S.JLIMIT = (d.js_source_limit === undefined ? 0 : d.js_source_limit);
    S.VIP = {unlocked: !!d.vip_unlocked, iqiyi: !!d.vip_iqiyi,
             migu: !!d.vip_migu, migu_live: !!d.vip_migu_live,
             mgtv: !!d.vip_mgtv};
    S.VIPSTATES = d.vip_states || {};
    S.KEEPALIVE = d.keepalive || {};
    if (d.file) document.getElementById("file").textContent = d.file;
    if (d.write) drawWrite(d.write);
    if (d.msg) log(d.msg);
    var eg = document.getElementById("jsEngine");
    if (eg){
      var e = d.engine || {};
      eg.className = "tag " + (e.available ? "ok" : "bad");
      eg.textContent = e.available ? ("引擎就绪 · " + (e.engine||"drpy2")) 
                                  : ("引擎不可用：" + (e.why||"未知"));
    }
    draw();
    refreshVip();
    refreshChromium();
    setDirty(false);
  }).catch(function(e){ log("读取配置失败：" + e.message); toast("读取失败", "bad"); });
}

function blank(level){ return {name:"", api:"", referer:"", lines:"auto"}; }
function blankJs(){ return {name:"", js:"", referer:"", lines:"auto"}; }

document.getElementById("visMode").onchange = function(){
  S.VIS = this.value;
  renderVis();
  var m = document.getElementById("visMsg");
  if (m && (S.VIS === "users" || S.VIS === "per_source")){
    m.style.color = "var(--warn)";
    m.textContent = "已切换到「" + (S.VIS === "users" ? "模式一" : "模式二") +
                    "」，尚未保存 —— 请点下方「保存并测速」才生效。";
  }
};

document.getElementById("srcMode").onchange = function(){
  S.MODE = this.value;
  renderSourcePolicy();
};
document.getElementById("srcLimit").oninput = function(){
  S.LIMIT = Math.max(0, Math.min(100, parseInt(this.value, 10) || 0));
};
document.getElementById("jsLimit").oninput = function(){
  S.JLIMIT = Math.max(0, Math.min(50, parseInt(this.value, 10) || 0));
};

document.getElementById("btnVipUnlock").onclick = function(){
  var btn = this; btn.disabled = true;
  var code = (document.getElementById("vipCode").value || "").trim();
  if (!code){ log("先输入暗号。"); btn.disabled = false; return; }
  api("api/vip", {code: code}).then(function(d){
    applyVip(d);
    log(d.ok ? "VIP 源已开启：勾选要启用的源后点「保存 VIP 开关」。"
             : ("开启失败：" + (d.msg || "暗号不对")));
    if (d.ok) document.getElementById("vipCode").value = "";
  }).catch(function(e){ log("开启失败：" + e.message); })
    .then(function(){ btn.disabled = false; });
};

document.getElementById("btnVipLock").onclick = function(){
  if (!confirm("关闭 VIP 源？关闭后三路 VIP 源立即从搜索中移除，登录态文件保留。")) return;
  var btn = this; btn.disabled = true;
  api("api/vip", {lock: true}).then(function(d){
    applyVip(d);
    log(d.ok ? "VIP 源已关闭。" : ("关闭失败：" + (d.msg || "")));
  }).catch(function(e){ log("关闭失败：" + e.message); })
    .then(function(){ btn.disabled = false; });
};

document.getElementById("btnVipSave").onclick = function(){
  var btn = this; btn.disabled = true;
  api("api/vip", {
    iqiyi: document.getElementById("vipIqiyi").checked,
    migu: document.getElementById("vipMigu").checked,
    migu_live: document.getElementById("vipMiguLive").checked,
    mgtv: document.getElementById("vipMgtv").checked
  }).then(function(d){
    applyVip(d);
    log(d.ok ? "VIP 开关已保存，搜索立即生效。" : ("保存失败：" + (d.msg || "")));
  }).catch(function(e){ log("保存失败：" + e.message); })
    .then(function(){ btn.disabled = false; });
};

document.getElementById("vipMigu").onchange = function(){
  var lv = document.getElementById("vipMiguLive");
  if (lv) { lv.disabled = !this.checked; if (!this.checked) lv.checked = false; }
};

document.getElementById("btnAddP").onclick = function(){ S.primary.push(blank()); draw(); };
document.getElementById("btnAddF").onclick = function(){ S.fallback.push(blank()); draw(); };
document.getElementById("btnAddJ").onclick = function(){ S.js.push(blankJs()); draw(); };

document.getElementById("btnAllowIp").onclick = function(){
  var btn = this; btn.disabled = true;
  api("api/config", {add_ip:true}).then(function(d){
    drawWrite(d);
    log("已把当前来源 IP 加进白名单。");
  }).catch(function(e){ log("加白名单失败：" + e.message); })
    .then(function(){ btn.disabled = false; });
};

document.getElementById("btnAllowAny").onclick = function(){
  var btn = this; btn.disabled = true;
  var want = !((S.WRITE||{}).allow_any);
  api("api/config", {write_allow_any:want}).then(function(d){
    drawWrite(d);
    log(want ? "已设为不限制来源（任何地址都能改配置）。"
             : "已恢复默认策略（只放行内网 / 叠加网 / 白名单）。");
  }).catch(function(e){ log("切换失败：" + e.message); })
    .then(function(){ btn.disabled = false; });
};

document.getElementById("btnVisSave").onclick = function(){ saveVis(); };
document.getElementById("btnPerUserSave2").onclick = function(){ savePerUser2(); };

document.getElementById("btnSave").onclick = function(){
  var btn = this; btn.disabled = true; log("保存中…");
  api("api/sources", {primary:S.primary, fallback:S.fallback, js:S.js,
                                  online_visibility:S.VIS, online_users:S.ALLOW,
                                  source_mode:S.MODE, source_limit:S.LIMIT,
                                  js_source_limit:S.JLIMIT})
    .then(function(d){
      if (d.online_visibility) S.VIS = d.online_visibility;
      if (d.online_users) S.ALLOW = d.online_users.slice();
      if (d.users) S.USERS = d.users.slice();
      if (d.source_mode) S.MODE = d.source_mode;
      if (d.source_limit !== undefined) S.LIMIT = d.source_limit;
      if (d.js_source_limit !== undefined) S.JLIMIT = d.js_source_limit;
      draw();
      log("保存成功：" + (d.msg||""));
      setDirty(false);
      toast("已保存", "ok");
      return runTest();
    })
    .catch(function(e){ log("保存失败：" + e.message); toast("保存失败", "bad"); })
    .then(function(){ btn.disabled = false; });
};

document.getElementById("btnTest").onclick = function(){ runTest(); };

function runTest(){
  var sites = [];
  ["primary","fallback"].forEach(function(lv){
    (S[lv]||[]).forEach(function(s){
      if (s.api && s.api.indexOf("http")===0){
        sites.push({name:s.name, api:s.api, referer:s.referer, lines:s.lines, level:lv});
      }
    });
  });
  (S.js||[]).forEach(function(s){
    if (s.js){
      sites.push({name:s.name||s.js, js:s.js, referer:s.referer,
                  lines:s.lines, level:"js", kind:"js"});
    }
  });
  if (!sites.length){ log("还没有可测的源。"); return Promise.resolve(); }
  var kw = document.getElementById("kw").value || "凡人";
  var to = parseFloat(document.getElementById("to").value) || 25;
  log("正在测速（" + sites.length + " 个源，关键词「" + kw + "」）…" +
      "  JS 源首次要下载规则并启动引擎，会慢一些。");
  return api("api/test", {sites:sites, keyword:kw, timeout:to,
                                       source_mode:S.MODE, source_limit:S.LIMIT,
                                       js_source_limit:S.JLIMIT})
    .then(function(d){
      LAST = d.results || [];
      renderTest(d);
      draw();
      log("测速完成。");
    })
    .catch(function(e){ log("测速失败：" + e.message); });
}

function renderTest(d){
  var h = '<table><tr><th>源</th><th>线路</th><th>响应</th><th>命中</th>' +
          '<th>可放线路</th><th>结论 / 建议</th></tr>';
  var suggested = {};
  (d.recommend && d.recommend.primary || []).forEach(function(n){ suggested[n]="primary"; });
  (d.recommend && d.recommend.fallback || []).forEach(function(n){ suggested[n]="fallback"; });
  (d.results||[]).forEach(function(r){
    var ms = (r.ms==null) ? "-" : Math.round(r.ms)+"ms";
    var hit = (r.hits==null) ? "-" : r.hits;
    var pl = (r.playable==null) ? "-" : r.playable;
    if (r.kind === "js" || r.js){
      var vj, cj;
      if (r.playable){
        cj = "ok";
        vj = "✅ 规则可执行（分类 " + (r.cate||0) + " · 搜索 " + (r.search||0) + "）";
        if (!r.search) vj += " · 搜索没命中，可能只是关键词不对";
        if (suggested[r.name]==="primary") vj += " · 建议主用";
        if (suggested[r.name]==="fallback") vj += " · 建议兜底";
      } else {
        cj = "bad";
        vj = "❌ 跑不起来：" + esc(r.err || "无响应");
      }
      h += '<tr><td>'+esc(r.name)+'<br><span class="tag dim">JS</span></td>' +
           '<td>'+linesTag(r.lines, r)+'</td><td>'+ms+'</td><td>'+hit+'</td>' +
           '<td>'+pl+'</td><td><span class="tag '+cj+'">'+vj+'</span></td></tr>';
      return;
    }
    var verdict, cls;
    if (r.hits==null){ verdict = "❌ 不可用（" + esc(r.err||"无响应") + "）"; cls="bad"; }
    else if (r.hits===0){ verdict = "⚠️ 站点活着，该关键词没结果"; cls="warn"; }
    else if (!r.playable){ verdict = "❌ 搜到《" + esc((r.title||"").slice(0,12)) + "》但无可放线路"; cls="bad"; }
    else {
      cls = "ok";
      verdict = "✅ 可出片源";
      if (suggested[r.name]==="primary") verdict += " · 建议主用";
      if (suggested[r.name]==="fallback") verdict += " · 建议兜底";
    }
    h += '<tr><td>'+esc(r.name)+((r.fmt==="xml")?' <span class="tag dim">XML 接口</span>':'')+
         '</td><td>'+linesTag(r.lines, r)+'</td><td>'+ms+
         '</td><td>'+hit+'</td><td>'+pl+'</td>' +
         '<td><span class="tag '+cls+'">'+verdict+'</span></td></tr>';
  });
  h += '</table>';
  if (d.recommend && d.recommend.text){
    h += '<div class="sep">推荐方案</div><pre>' + esc(d.recommend.text) + '</pre>' +
         '<div class="row" style="margin-top:10px">' +
         '<button id="btnApply">按推荐应用（并保存）</button></div>';
  }
  document.getElementById("testOut").innerHTML = h;
  var b = document.getElementById("btnApply");
  if (b) b.onclick = applyRec;
}

function applyRec(){
  if (!LAST) return;
  var p = [], f = [], j = [];
  LAST.forEach(function(r){
    var lines = (r.lines==="single"||r.lines==="multi") ? r.lines
              : ((r.routes||0)>1 ? "multi" : "single");
    if (r.kind === "js" || r.js){
      if (r.suggest === "js" && (r.playable||0) > 0){
        j.push({name:r.name, js:r.js, referer:r.referer||"", lines:lines});
      }
      return;
    }
    if ((r.playable||0) > 0 &&
        (r.suggest === "primary" || r.suggest === "fallback")){
      var s = {name:r.name, api:r.api, referer:r.referer||"", lines:lines};
      (r.suggest === "primary" ? p : f).push(s);
    }
  });
  S.primary = p; S.fallback = f; S.js = j;
  draw();
  document.getElementById("btnSave").click();
}

document.getElementById("btnImport").onclick = function(){
  var url = document.getElementById("cfgurl").value.trim();
  if (!url){ log("先填一个配置地址。"); return; }
  var btn=this; btn.disabled=true;
  document.getElementById("importOut").innerHTML = '<span style="color:var(--dim)">抓取并筛选中…</span>';
  api("api/import", {url:url}).then(function(d){
    btn.disabled=false;
    if (!d.ok){
      document.getElementById("importOut").innerHTML =
        '<span class="tag bad">导入失败</span> ' + esc(d.msg||"");
      return;
    }
    var h = '<div class="row"><span class="tag ok">采集接口 '+d.meta.kept+' 个</span>' +
            '<span class="tag ok">JS 源 '+(d.meta.js||0)+' 个</span>' +
            '<span class="tag dim">跳过 '+d.meta.skipped+' 个（下面有明细，可「仍要加入」）</span>' +
            '<button class="ghost" id="btnAddAll">把可用的全部加进去</button></div>';
    window.IMP = d;
    if (d.note){
      h += '<div style="color:var(--dim);font-size:12.5px;margin-top:6px">'+esc(d.note)+'</div>';
    }
    if (d.kept.length){
      h += '<table style="margin-top:8px"><tr><th>名称</th><th>接口</th><th></th></tr>';
      d.kept.forEach(function(s, k){
        h += '<tr><td>'+esc(s.name)+'</td><td class="mono">'+esc(s.api)+'</td>' +
             '<td><button class="ghost" onclick="addCms(IMP.kept['+k+'])">加入</button></td></tr>';
      });
      h += '</table>';
    }
    if (d.js && d.js.length){
      h += '<div class="sep">JS 源（TVBox type:3 · 由插件自带的 drpy2 引擎直接执行）</div>' +
           '<table><tr><th>名称</th><th>规则地址（ext）</th><th></th></tr>';
      d.js.forEach(function(s, k){
        h += '<tr><td>'+esc(s.name)+'</td><td class="mono">'+esc(s.js)+'</td>' +
             '<td><button class="ghost" onclick="addJs(IMP.js['+k+'])">加入</button></td></tr>'; });
      h += '</table>';
    }
    if (!d.kept.length && !(d.js||[]).length){
      h += '<div style="color:var(--warn);margin-top:8px">这份配置里没筛出可用源' +
           '——加密 JAR 需要 Java 运行时（本插件不带，也跑不了），网盘类需要账号。' +
           '（下面是每个被跳过的站点、接口和判定理由，不认同就点「仍要加入」去实测）</div>';
    }
    if (d.skipped && d.skipped.length){
      var byWhy = {}, nd = 0, ndJar = 0;
      d.skipped.forEach(function(s){
        byWhy[s.why] = (byWhy[s.why]||0)+1;
        if (s.cat === "netdisk"){
          nd++;
          if (/JAR/.test(s.why||"")) ndJar++;      // 同时也是加密 JAR 的
        }
      });
      h += '<div class="sep">被跳过的原因</div><table><tr><th>原因</th><th>数量</th></tr>';
      Object.keys(byWhy).sort().forEach(function(k){
        h += '<tr><td>'+esc(k)+'</td><td>'+byWhy[k]+'</td></tr>'; });
      h += '</table>';

      h += '<div class="sep">被跳过的站点明细（判得对不对你自己核）';
      if (nd){
        h += '<button class="ghost" id="btnAddNd" style="margin-left:8px">' +
             '网盘类的也全部加入（'+nd+' 个）</button>';
      }
      h += '</div>' +
        '<div style="color:var(--dim);font-size:12.5px;margin-bottom:6px">' +
        '点「仍要加入」＝ 不管这个判定，直接塞进列表；然后点「保存并测速」，' +
        '它到底能不能用当场就有答案（不能用的会显示 ❌）。' +
        (ndJar ? '网盘类里有 '+ndJar+' 个同时是「加密 JAR 蜘蛛」，' +
                 '加进去也还是 ❌ —— 那种要 Java 运行时，本插件不带。' : '') +
        '</div>' +
        '<table><tr><th>名称</th><th>接口 / 规则</th><th>为什么跳过</th><th></th></tr>';
      d.skipped.forEach(function(s, k){
        h += '<tr><td>'+esc(s.name||s.label||"-")+'</td>' +
             '<td class="mono" style="word-break:break-all">'+esc(s.js||s.api||"—")+'</td>' +
             '<td>'+esc(s.why||"")+'</td>' +
             '<td><button class="ghost" onclick="addSkip(IMP.skipped['+k+'])">' +
             '仍要加入</button></td></tr>';
      });
      h += '</table>';

      if (d.skipped.some(function(s){ return /JAR/.test(s.why||""); })){
        h += '<div class="sub" style="font-size:12.5px;margin-top:6px">' +
          '<b>「加密 JAR 蜘蛛」是什么，为什么跑不了：</b>这类站点在 TVBox 里长这样 —— ' +
          '<span class="mono">type:3</span>、接口名像 <span class="mono">csp_xxxGuard</span>、' +
          '配置顶上的 <span class="mono">spider</span> 指向一个 <span class="mono">.jar</span>。' +
          '它们的取流逻辑全在厂家加密过的 Java 包里（还带 ARM 的原生库），' +
          '本插件用的是 JS 引擎（drpy2 + QuickJS），跑不了它不是因为你地址写错了 —— ' +
          '这类配置就得用带 Java 运行时的原版客户端；或者换一份' +
          '「明文采集接口 / JS 规则」为主的配置。</div>';
      }
    }
    document.getElementById("importOut").innerHTML = h;
    var b2 = document.getElementById("btnAddAll");
    if (b2) b2.onclick = function(){
      var a = 0, b = 0;
      d.kept.forEach(function(s){ if (addCms(s, true)) a++; });
      (d.js||[]).forEach(function(s){ if (addJs(s, true)) b++; });
      draw();
      log("已加入 " + a + " 个采集源 + " + b + " 个 JS 源，点「保存并测速」生效。");
      return;
    };
    var b3 = document.getElementById("btnAddNd");
    if (b3) b3.onclick = function(){
      var n = 0, jar = 0;
      d.skipped.forEach(function(s){
        if (s.cat !== "netdisk") return;
        if (/JAR/.test(s.why||"")) jar++;
        if (s.js){ if (addJs(s, true)) n++; }
        else if (s.api){ if (addCms(s, true)) n++; }
      });
      draw();
      log("已把 " + n + " 个带「网盘」标记的源照样加进列表" +
          (jar ? "（其中 " + jar + " 个是加密 JAR，预计 ❌）" : "") +
          " —— 点「保存并测速」，是真网盘还是判错了立刻见分晓。");
      return;
    };
  }).catch(function(e){
    btn.disabled=false;
    document.getElementById("importOut").innerHTML =
      '<span class="tag bad">导入失败</span> ' + esc(e.message);
  });
};


/* ---- Apple-design helpers: dirty state, toast, theme, tabs ---- */
var DIRTY = false;
function markDirty(){
  if (DIRTY) return;
  DIRTY = true;
  var b = document.getElementById("saveBar");
  if (b) b.classList.add("show");
}
function setDirty(v){
  DIRTY = !!v;
  var b = document.getElementById("saveBar");
  if (b) b.classList.toggle("show", DIRTY);
}
function toast(msg, kind){
  var box = document.getElementById("toasts");
  if (!box) return;
  var el = document.createElement("div");
  el.className = "toast " + (kind || "");
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(function(){
    el.classList.add("out");
    setTimeout(function(){ if (el.parentNode) el.parentNode.removeChild(el); }, 240);
  }, 2400);
}
(function(){
  var THEMES = ["auto","light","dark"];
  var cur = "auto";
  try { cur = localStorage.getItem("aimimang-theme") || "auto"; } catch(e){}
  function apply(t){
    if (t === "auto") document.documentElement.removeAttribute("data-theme");
    else document.documentElement.setAttribute("data-theme", t);
    var b = document.getElementById("themeBtn");
    if (b) b.textContent = t === "auto" ? "跟随系统" : (t === "light" ? "浅色" : "深色");
  }
  apply(cur);
  document.getElementById("themeBtn").onclick = function(){
    cur = THEMES[(THEMES.indexOf(cur) + 1) % 3];
    try { localStorage.setItem("aimimang-theme", cur); } catch(e){}
    apply(cur);
  };
})();
document.getElementById("tabs").addEventListener("click", function(e){
  var b = e.target.closest ? e.target.closest("button[data-tab]") : null;
  if (!b) return;
  [].forEach.call(this.querySelectorAll("button[data-tab]"), function(x){
    x.classList.toggle("on", x === b);
  });
  var map = {primary:"panelPrimary", fallback:"panelFallback", js:"panelJs"};
  Object.keys(map).forEach(function(k){
    document.getElementById(map[k]).hidden = (k !== b.getAttribute("data-tab"));
  });
});
document.getElementById("btnSaveCard").onclick = function(){
  var b = document.getElementById("btnSave");
  if (b) b.click();
};
/* Mark dirty on source/policy/visibility edits */
document.addEventListener("input", function(e){
  var t = e.target;
  if (!t || !t.matches) return;
  if (t.matches("#tblPrimary input,#tblFallback input,#tblJs input,#srcLimit,#jsLimit")) markDirty();
}, true);
document.addEventListener("change", function(e){
  var t = e.target;
  if (!t || !t.matches) return;
  if (t.matches("#tblPrimary select,#tblFallback select,#tblJs select,#srcMode,#visMode,#userBox input,#perSourceBox input")) markDirty();
}, true);
document.addEventListener("click", function(e){
  var t = e.target && e.target.closest ? e.target.closest("#btnAddP,#btnAddF,#btnAddJ") : null;
  if (t) markDirty();
}, true);
window.addEventListener("beforeunload", function(e){
  if (DIRTY){ e.preventDefault(); e.returnValue = ""; }
});

load();

</script>
</body></html>
"""
