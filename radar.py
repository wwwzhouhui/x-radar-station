#!/usr/bin/env python3
"""X 选题雷达 — FxTwitter (FxEmbed) 公开 API / RSS + 可选 LLM 中文翻译与选题转写.

用法:
  python radar.py verify        # 逐个验证候选池账号，自动替换死号/异常号补齐 100 个
  python radar.py run [hours]   # 抓过去 N 小时(默认24) -> LLM 中文翻译/转写 -> 简报 + 同步 Space + 推送
  python radar.py patrol        # 巡检官方+研究员 40 号最近 3 小时，有重大新发布才推送，无则静默
  python radar.py test-llm      # 测试 LLM 连通性与中文翻译效果
  python radar.py test-notify   # 测试消息推送 Webhook
  python radar.py serve [port]  # 启动本地预览服务(默认 8765) 打开实体雷达站 Space

通道顺序: /2/profile/{h}/statuses -> 隔一会儿重试一轮 -> RSS feed.xml -> /media 兜底.
关键词搜索 /2/search 实测 503 不可用，本程序不使用、不承诺全网搜帖。
低并发 + 重试 + 如实汇报成功/失败，绝不拿旧数据补。
"""
import copy
import email.utils
import hashlib
import hmac
import http.cookies
import http.server
import ipaddress
import json
import math
import os
import posixpath
import re
import secrets
import socketserver
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

# Windows 终端 UTF-8 兼容
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
BRIEFINGS = os.path.join(BASE, "briefings")
SPACE_HTML = os.path.join(BASE, "space", "index.html")
CONFIG_PATH = os.path.join(BASE, "config.json")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
CURL_BIN = "curl.exe" if os.name == "nt" else "curl"
CST = timezone(timedelta(hours=8))

os.makedirs(DATA, exist_ok=True)
os.makedirs(BRIEFINGS, exist_ok=True)

DEFAULT_CONFIG = {
    "llm": {
        "enabled": True,
        "api_base": "https://api.openai.com/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
        "timeout": 60,
        "max_posts": 40,
        "batch_size": 10,
        "translate_non_zh": True,
    },
    "notify": {
        "enabled": False,
        "feishu_webhook": "",
        "wecom_webhook": "",
        "dingtalk_webhook": "",
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        "generic_webhook": "",
    },
    "web": {
        "access_key": "",
        "require_auth": True,
        "horizon_summaries_dir": "",
    },
    "radar": {
        "hours": 24,
        "concurrency": 4,
        "max_per_author": 2,
        "min_text_len_no_media": 20,
        "min_followers_verify": 1000,
    },
}


def load_config():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                user_cfg = json.load(f)
            for sec in ("llm", "notify", "web", "radar"):
                if isinstance(user_cfg.get(sec), dict):
                    cfg[sec].update(user_cfg[sec])
        except Exception as e:
            print(f"[警告] 读取 config.json 失败，使用默认配置: {e}", flush=True)

    # 配置优先级：专属环境变量 RADAR_LLM_* > config.json > 通用环境变量 LLM_* / OPENAI_*
    if not cfg["llm"].get("api_key"):
        fallback_key = os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
        if fallback_key:
            cfg["llm"]["api_key"] = fallback_key.strip()
    if cfg["llm"].get("api_base") == DEFAULT_CONFIG["llm"]["api_base"]:
        fallback_base = os.environ.get("LLM_API_BASE") or os.environ.get("OPENAI_BASE_URL")
        if fallback_base:
            cfg["llm"]["api_base"] = fallback_base.strip()
    if cfg["llm"].get("model") == DEFAULT_CONFIG["llm"]["model"]:
        fallback_model = os.environ.get("LLM_MODEL")
        if fallback_model:
            cfg["llm"]["model"] = fallback_model.strip()

    if os.environ.get("RADAR_LLM_API_KEY"):
        cfg["llm"]["api_key"] = os.environ["RADAR_LLM_API_KEY"].strip()
    if os.environ.get("RADAR_LLM_API_BASE"):
        cfg["llm"]["api_base"] = os.environ["RADAR_LLM_API_BASE"].strip()
    if os.environ.get("RADAR_LLM_MODEL"):
        cfg["llm"]["model"] = os.environ["RADAR_LLM_MODEL"].strip()

    for env_name, field in [
        ("FEISHU_WEBHOOK", "feishu_webhook"),
        ("WECOM_WEBHOOK", "wecom_webhook"),
        ("DINGTALK_WEBHOOK", "dingtalk_webhook"),
        ("TELEGRAM_BOT_TOKEN", "telegram_bot_token"),
        ("TELEGRAM_CHAT_ID", "telegram_chat_id"),
        ("GENERIC_WEBHOOK", "generic_webhook"),
    ]:
        val = os.environ.get(env_name)
        if val:
            cfg["notify"][field] = val.strip()
            cfg["notify"]["enabled"] = True

    if os.environ.get("RADAR_WEB_KEY"):
        cfg["web"]["access_key"] = os.environ["RADAR_WEB_KEY"].strip()

    return cfg


def curl(url, timeout=15):
    try:
        p = subprocess.run(
            [CURL_BIN, "-s", "-L", "-m", str(timeout), "-A", UA, "-w", "\n__HTTP__%{http_code}", url],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        out = p.stdout or ""
    except Exception:
        return 0, ""
    m = re.search(r"\n__HTTP__(\d+)$", out)
    code = int(m.group(1)) if m else 0
    return code, (out[: m.start()] if m else out)


def get_json(url, tries=2):
    last = None
    for i in range(tries):
        code, body = curl(url)
        last = (code, body)
        if code == 200 and body.strip():
            try:
                j = json.loads(body)
                if j.get("code", 200) == 200:
                    return j, code
            except Exception:
                pass
        if code == 204:
            return {"results": []}, 204
        time.sleep(1.5 * (i + 1))
    return None, last[0] if last else 0


def is_mostly_chinese(text):
    if not text:
        return True
    zh = len(re.findall(r"[\u4e00-\u9fff]", text))
    en = len(re.findall(r"[A-Za-z]", text))
    return zh >= 6 and zh * 2 >= en


# ---------- verify accounts ----------
INACTIVE_RE = re.compile(r"(no longer active|inactive|archived|moved to|停更|已弃用)", re.I)


def verify_one(args):
    cat, handle, min_followers = args
    j, code = get_json(f"https://api.fxtwitter.com/2/profile/{handle}", tries=3)
    if j and j.get("user", {}).get("screen_name", "").lower() == handle.lower():
        u = j["user"]
        name = (u.get("name") or "").strip()
        followers = u.get("followers") or 0
        if INACTIVE_RE.search(name):
            return cat, {
                "handle": handle,
                "category": cat,
                "verified": False,
                "http": code,
                "reason": f"停更账号({name})",
            }
        if followers < min_followers:
            return cat, {
                "handle": handle,
                "category": cat,
                "verified": False,
                "http": code,
                "reason": f"粉丝数过低({followers}<{min_followers})",
            }
        return cat, {
            "handle": u["screen_name"],
            "name": name,
            "followers": followers,
            "id": u.get("id"),
            "category": cat,
            "verified": True,
        }
    return cat, {"handle": handle, "category": cat, "verified": False, "http": code, "reason": f"HTTP {code}"}


def cmd_verify():
    cfg = load_config()
    min_f = cfg["radar"].get("min_followers_verify", 1000)
    with open(os.path.join(BASE, "candidates.json"), "r", encoding="utf-8") as f:
        cand = json.load(f)
    tasks, seen = [], set()
    for cat, item in cand.items():
        for h in item["candidates"]:
            if h.lower() not in seen:
                seen.add(h.lower())
                tasks.append((cat, h, min_f))
    print(f"候选 {len(tasks)} 个，低并发 4 逐个验证 profile 接口（过滤停更号与粉丝<{min_f}异常号）…", flush=True)
    results = {}
    done = 0
    with ThreadPoolExecutor(max_workers=cfg["radar"].get("concurrency", 4)) as ex:
        for cat, r in ex.map(verify_one, tasks):
            results.setdefault(cat, []).append(r)
            done += 1
            if done % 10 == 0 or done == len(tasks):
                print(f"  验证进度：{done}/{len(tasks)}", flush=True)

    accounts, report = [], {}
    for cat, item in cand.items():
        ok = [r for r in results.get(cat, []) if r["verified"]]
        bad = [r for r in results.get(cat, []) if not r["verified"]]
        picked = ok[: item["need"]]
        accounts += picked
        report[cat] = {
            "label": item["label"],
            "need": item["need"],
            "candidates": len(item["candidates"]),
            "verified_ok": len(ok),
            "picked": len(picked),
            "failed": [{"handle": b["handle"], "http": b.get("http"), "reason": b.get("reason", "")} for b in bad],
            "spare_verified": [r["handle"] for r in ok[item["need"] :]],
        }
        print(
            f"{item['label']}: 需 {item['need']} / 验证通过 {len(ok)} / 入选 {len(picked)} / 剔除或失败 {len(bad)} 个"
        )
    out = {
        "verified_at": datetime.now(CST).isoformat(),
        "total": len(accounts),
        "report": report,
        "accounts": accounts,
    }
    with open(os.path.join(BASE, "accounts.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"总计入选 {len(accounts)} 个 -> accounts.json")
    return out


# ---------- fetch timelines ----------
def norm_post(p, account, channel):
    author = p.get("author") or {}
    author_handle = author.get("screen_name") or account["handle"]
    reposted_by = (p.get("reposted_by") or {}).get("screen_name")
    is_repost = bool(reposted_by) or (author_handle.lower() != account["handle"].lower())
    if is_repost and not reposted_by:
        reposted_by = account["handle"]
    return {
        "id": str(p.get("id")),
        "url": p.get("url") or f"https://x.com/{author_handle}/status/{p.get('id')}",
        "handle": author_handle,
        "name": author.get("name") or account.get("name", ""),
        "category": account["category"],
        "source_handle": account["handle"],
        "is_repost": is_repost,
        "reposted_by": reposted_by,
        "followers": author.get("followers", account.get("followers")),
        "text": (p.get("text") or "").strip(),
        "created_timestamp": p.get("created_timestamp"),
        "views": p.get("views"),
        "bookmarks": p.get("bookmarks"),
        "likes": p.get("likes"),
        "reposts": p.get("reposts"),
        "replies": p.get("replies"),
        "replying_to": p.get("replying_to"),
        "channel": channel,
        "has_media": bool((p.get("media") or {}).get("photos") or (p.get("media") or {}).get("videos")),
    }


def fetch_statuses(account, count=30):
    j, code = get_json(f"https://api.fxtwitter.com/2/profile/{account['handle']}/statuses?count={count}", tries=1)
    if j is None:
        return None, code
    return [norm_post(p, account, "statuses") for p in j.get("results", [])], code


def fetch_media(account, count=30):
    j, code = get_json(f"https://api.fxtwitter.com/2/profile/{account['handle']}/media?count={count}", tries=1)
    if j is None:
        return None, code
    return [norm_post(p, account, "media") for p in j.get("results", [])], code


def fetch_rss(account, count=30):
    code, body = curl(f"https://fxtwitter.com/{account['handle']}/feed.xml?count={count}")
    if code != 200 or "<rss" not in body:
        return None, code
    try:
        root = ET.fromstring(body)
    except Exception:
        return None, code
    posts = []
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        m = re.search(r"/status/(\d+)", link)
        pub = item.findtext("pubDate")
        ts = int(parsedate_to_datetime(pub).timestamp()) if pub else None
        desc = re.sub(r"<[^>]+>", " ", item.findtext("description") or "")
        posts.append(
            {
                "id": m.group(1) if m else link,
                "url": link,
                "handle": account["handle"],
                "name": account.get("name", ""),
                "category": account["category"],
                "source_handle": account["handle"],
                "is_repost": False,
                "reposted_by": None,
                "followers": account.get("followers"),
                "text": re.sub(r"\s+", " ", desc).strip(),
                "created_timestamp": ts,
                "views": None,
                "bookmarks": None,
                "likes": None,
                "reposts": None,
                "replies": None,
                "replying_to": None,
                "channel": "rss",
                "has_media": False,
            }
        )
    return posts, code


def interleave_accounts(accounts):
    """按类别交错排列账号，避免熔断检测只集中在单一类别."""
    buckets = {}
    for a in accounts:
        buckets.setdefault(a["category"], []).append(a)
    out = []
    while any(buckets.values()):
        for cat in list(buckets.keys()):
            if buckets[cat]:
                out.append(buckets[cat].pop(0))
    return out


def fetch_all(accounts, hours=24, count=30, concurrency=4):
    """返回 (posts, stats). 低并发 + 重试 + RSS + media 兜底，如实汇报成功/失败."""
    stats = {
        "total": len(accounts),
        "statuses_ok": 0,
        "retry_ok": 0,
        "rss_ok": 0,
        "media_ok": 0,
        "failed": [],
        "notes": [],
    }
    got = {}

    def run(fn, accs):
        """分批跑；跨类别抽样前 24 个全挂才判定通道故障熔断，不硬等."""
        ordered = interleave_accounts(accs)
        out, tried, ok = [], 0, 0
        for i in range(0, len(ordered), 12):
            batch = ordered[i : i + 12]
            with ThreadPoolExecutor(max_workers=concurrency) as ex:
                res = list(ex.map(lambda a: (a, fn(a, count)), batch))
            out += res
            tried += len(batch)
            ok += sum(1 for _, (p, _) in res if p is not None)
            if tried >= 24 and ok == 0 and i + 12 < len(ordered):
                stats["notes"].append(
                    f"{fn.__name__} 通道跨类抽样前 {tried} 个全失败，熔断跳过剩余 {len(ordered) - tried} 个转下一通道"
                )
                out += [(a, (None, 0)) for a in ordered[i + 12 :]]
                break
        return out

    pending = list(accounts)
    schedule = [
        (1, fetch_statuses, "statuses_ok", 0),
        (2, fetch_statuses, "retry_ok", 12),
        (3, fetch_rss, "rss_ok", 4),
        (4, fetch_media, "media_ok", 4),
        (5, fetch_media, "media_ok", 15),
        (6, fetch_statuses, "retry_ok", 8),
    ]
    for round_no, fn, key, pause in schedule:
        if not pending:
            break
        if pause:
            print(f"  第 {round_no} 轮 ({fn.__name__}): {len(pending)} 个待重试，等待 {pause} 秒…", flush=True)
            time.sleep(pause)
        nxt = []
        for acc, (posts, code) in run(fn, pending):
            if posts is None:
                nxt.append(acc)
            else:
                got[acc["handle"]] = posts
                stats[key] += 1
        pending = nxt
        print(f"  第 {round_no} 轮后: 累计成功 {len(got)}/{len(accounts)}，仍失败 {len(pending)}", flush=True)

    stats["failed"] = [a["handle"] for a in pending]
    cutoff = time.time() - hours * 3600
    posts = [
        p
        for ps in got.values()
        for p in ps
        if p["created_timestamp"] and p["created_timestamp"] >= cutoff
    ]
    return posts, stats


# ---------- clean & score ----------
AD_RE = re.compile(r"(sponsored|promoted|广告合作|恰饭|收购大额\s*key|资金收购|挂到台子上)", re.I)
AD_TAG_RE = re.compile(r"#ad\b", re.I)  # 羊毛号联盟标记不算广告过滤
URL_RE = re.compile(r"https?://\S+")


def clean(posts, min_text_len_no_media=20):
    seen_id, seen_text, out = set(), set(), []
    dropped = {"reply": 0, "ad": 0, "dup": 0, "short": 0}
    for p in sorted(posts, key=lambda x: -(x["views"] or 0)):
        if p.get("replying_to"):
            dropped["reply"] += 1
            continue
        if AD_RE.search(p["text"]) or (p["category"] != "deals" and AD_TAG_RE.search(p["text"])):
            dropped["ad"] += 1
            continue
        plain = URL_RE.sub("", p["text"]).strip()
        if not p.get("has_media") and len(plain) < min_text_len_no_media:
            dropped["short"] += 1
            continue
        tkey = re.sub(r"\W+", "", p["text"].lower())[:120]
        if p["id"] in seen_id or (tkey and tkey in seen_text):
            dropped["dup"] += 1
            continue
        seen_id.add(p["id"])
        if tkey:
            seen_text.add(tkey)
        out.append(p)

    for p in out:
        v, f, b = p["views"] or 0, p["followers"] or 0, p["bookmarks"] or 0
        p["ratio"] = round(v / f, 3) if f else None
        # 均衡综合分：浏览对数 + 收藏对数 + 浏览/粉丝比对数（防极小号低浏览反超百万爆帖）
        ratio_bonus = min(math.log10((p["ratio"] or 0) + 1) * 12, 25)
        p["score"] = round(math.log10(v + 1) * 10 + math.log10(b + 1) * 8 + ratio_bonus, 2)
    out.sort(key=lambda x: -x["score"])
    return out, dropped


# ---------- local fallback rules ----------
def has(p, words):
    t = (p.get("text") or "").lower()
    return any(
        (re.search(r"\b" + re.escape(w) + r"\b", t) if w.isascii() and w.isalpha() else w in t)
        for w in words
    )


DEAL = [
    "free", "deal", "discount", "% off", "credits", "giveaway", "coupon", "voucher",
    "免费", "羊毛", "优惠", "折扣", "限免", "白嫖", "赠送", "额度",
]
DEAL_STRONG = [
    "free giveaway", "% off", "giveaway", "coupon code", "promo code", "voucher",
    "免费领取", "限免", "白嫖", "赠送额度", "学生优惠",
]
MONEY = [
    "mrr", "arr", "revenue", "profit", "pricing", "monetiz", "saas", "business model",
    "赚钱", "收入", "变现", "副业", "定价", "客单价",
]
TECH = [
    "github", "open source", "open-source", "repo", "compiler", "framework", "benchmark", "cve-",
    "开源", "模型", "框架", "参数", "编译器", "代码仓库",
]

# 严格截止时间提取：必须带到期语义，避免把年份 2026 截成 20 或误抓历史日期
END_CN_RE = re.compile(r"(?:截止(?:至|于|时间|日期)?|有效期至|到期(?:时间)?)\s*[:：]?\s*([^\s,，。；;\n]{2,20})")
END_CN_REV_RE = re.compile(r"(\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}日)\s*(?:到期|截止)")
END_EN_RE = re.compile(
    r"(?:ends?|until|expires?|valid\s+(?:until|through|thru)|offer\s+ends?)\s+"
    r"(?:on\s+)?([A-Za-z0-9 ,:/\-\.]{3,36}?)(?=[)\],;.\n]|https?://|$)",
    re.I,
)


def extract_deadline(text):
    if not text:
        return "未注明"
    for rx in (END_CN_RE, END_CN_REV_RE, END_EN_RE):
        m = rx.search(text)
        if m:
            val = m.group(1).strip(" -:：,，.")
            if val and not re.fullmatch(r"\d{1,2}", val):
                return val
    return "未注明"


def fmt(n):
    if n is None:
        return "—"
    if n >= 1e8:
        return f"{n / 1e8:.2f}亿"
    return f"{n / 10000:.1f}万" if n >= 10000 else str(int(n))


def why_viral_local(p):
    raw = p.get("text") or ""
    t = raw.lower()
    reasons = [f"粉丝仅 {fmt(p['followers'])}，浏览冲到 {fmt(p['views'])}（{p['ratio']}×），跨圈层传播明显"]
    if re.search(r"\d+(\.\d+)?%", raw):
        reasons.append("开头带可验证的具体百分比/硬数据，可信度与点击欲高")
    elif re.search(r"\$\s?[\d,]+", raw):
        reasons.append("给出具体金额数字，利益点直观")
    bm_rate = (p.get("bookmarks") or 0) / p["views"] * 100 if p.get("views") else 0
    if bm_rate >= 0.3:
        reasons.append(f"收藏率达 {bm_rate:.2f}%，具备工具/资料属性")
    if "?" in raw or "？" in raw:
        reasons.append("抛出疑问/互动钩子，评论反哺推荐流")
    if p.get("has_media") and len(reasons) < 3:
        reasons.append("配有图片或视频演示，停留时长高")
    return "；".join(reasons[:3]) + "。"


def remake_local(p):
    body = p.get("text_zh") or p.get("text") or ""
    topic = re.sub(r"\s+", " ", URL_RE.sub("", body)).strip()[:36]
    return f"中文拆解/实测：围绕「{topic}…」做本土化复现或 3 点核心拆解，附实测对比图与可直接复用的步骤清单。"


def cap_per_author(items, limit, max_per_author=2):
    out, cnt = [], {}
    for p in items:
        h = (p.get("handle") or "").lower()
        if cnt.get(h, 0) >= max_per_author:
            continue
        cnt[h] = cnt.get(h, 0) + 1
        out.append(p)
        if len(out) >= limit:
            break
    return out


# ---------- LLM integration (OpenAI-compatible) ----------
def call_llm_json(cfg, system_prompt, user_prompt):
    llm = cfg["llm"]
    api_key = (llm.get("api_key") or "").strip()
    if not llm.get("enabled") or not api_key:
        return None, "未配置 LLM API Key"
    base = (llm.get("api_base") or "https://api.openai.com/v1").rstrip("/")
    url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    payload = {
        "model": llm.get("model") or "gpt-4o-mini",
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": UA,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=int(llm.get("timeout", 60))) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        content = data["choices"][0]["message"]["content"].strip()
        # 兼容 ```json ... ``` 包裹
        m = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", content)
        raw_json = m.group(1) if m else content
        return json.loads(raw_json), None
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        return None, f"HTTP {e.code}: {err_body}"
    except Exception as e:
        return None, str(e)


LLM_SYSTEM_PROMPT = """你是中文科技与自媒体选题雷达编辑。你的任务是把给定的 X(Twitter) 真实帖子批量处理成中文结构化结果。
严格要求：
1. 忠实于原文事实与数据，绝对不能编造原文没有的数字、功能或截止日期。
2. 英文或其他外语内容必须翻译成自然流畅的简体中文（保留常见专有名词如 OpenAI、GitHub、Cursor、API、SaaS 等）；如果原文已是中文，保留原意并润色通顺。
3. 为每条帖子判断最匹配的主分区 primary_section（五选一）：
   - "hot": 行业大事件/重磅动态/通用热点（不属于下面 4 类垂直区时选它）
   - "small": 小账号爆款（仅当粉丝<10万且浏览/粉丝比>=3且内容有选题价值时可选）
   - "money": 赚钱信息差（商业模式、定价策略、SaaS 变现、副业/增长经验；纯灰产诈骗广告标为 "other"）
   - "deals": 羊毛清单（明确折扣、免费额度、限免、优惠码、赠送活动；普通新闻即使带 free 字样也绝不能选 deals）
   - "tech": 技术开源（开源仓库、模型架构、开发框架、工程实践、安全漏洞修复）
   - "other": 无选题价值的灌水/政治口水/无关内容
4. deadline：仅当帖子是优惠/羊毛活动且原文明确写了截止时间时提取（翻译成中文表述），没写必须填 "未注明"，绝不猜测。
5. 如果帖子满足小账号爆款（followers < 100000 且 ratio >= 3 且 views >= 10000），必须给出针对这条帖子具体内容的 why_viral（为什么爆，50-90字中文）和 remake_idea（可直接落地的中文改版选题，含建议标题+内容结构，60-110字中文）；否则这两项填 ""。
6. 只返回合法 JSON 对象，格式：{"items": [{"id": "...", "text_zh": "...", "summary_zh": "...", "primary_section": "...", "deadline": "未注明", "why_viral": "", "remake_idea": ""}]}"""


def enrich_posts_with_llm(posts, cfg):
    """对候选帖子调用 LLM 进行中文翻译、精准分类、截止时间提取与爆款转写."""
    llm_cfg = cfg["llm"]
    meta = {
        "used": False,
        "model": llm_cfg.get("model") or "",
        "translated": 0,
        "total_sent": 0,
        "error": None,
    }
    if not llm_cfg.get("enabled") or not (llm_cfg.get("api_key") or "").strip():
        meta["error"] = "未配置 LLM API Key（已降级为本地规则模式）"
        return meta

    max_posts = int(llm_cfg.get("max_posts", 40))
    batch_size = max(1, int(llm_cfg.get("batch_size", 10)))

    # 优先确保五分区里将展示的所有帖子都被送入 LLM，再补充其他高分帖
    preview_secs = build_sections(posts, max_per_author=int(cfg["radar"].get("max_per_author", 2)))
    sec_posts = (
        preview_secs["hot"]
        + preview_secs["small"]
        + preview_secs["money"]
        + preview_secs["deals"]
        + preview_secs["tech"]
    )
    by_score = posts[:max_posts]
    picked_map = {}
    for p in sec_posts + by_score:
        if len(picked_map) >= max(max_posts, len(sec_posts)):
            break
        if p.get("text_zh") and is_mostly_chinese(p["text_zh"]):
            continue
        picked_map[p["id"]] = p
    targets = list(picked_map.values())
    meta["total_sent"] = len(targets)
    if not targets:
        meta["used"] = True
        return meta

    print(f"调用 LLM ({meta['model']}) 翻译与转写 {len(targets)} 条核心帖子（每批 {batch_size} 条）…", flush=True)
    ok_count = 0
    last_err = None
    for i in range(0, len(targets), batch_size):
        batch = targets[i : i + batch_size]
        req_items = [
            {
                "id": p["id"],
                "handle": p["handle"],
                "category": p["category"],
                "followers": p["followers"],
                "views": p["views"],
                "bookmarks": p["bookmarks"],
                "ratio": p["ratio"],
                "text": p["text"][:800],
            }
            for p in batch
        ]
        user_prompt = "请处理以下帖子列表并严格按 JSON 格式返回：\n" + json.dumps(req_items, ensure_ascii=False)
        res, err = call_llm_json(cfg, LLM_SYSTEM_PROMPT, user_prompt)
        if err or not isinstance(res, dict) or not isinstance(res.get("items"), list):
            last_err = err or "LLM 返回格式非预期 JSON"
            print(f"  [LLM 批次 {i // batch_size + 1} 失败] {last_err}", flush=True)
            if isinstance(last_err, str) and ("HTTP 401" in last_err or "HTTP 403" in last_err):
                print("  [LLM 熔断] 鉴权或权限错误，跳过剩余批次并降级为本地规则。", flush=True)
                break
            continue
        by_id = {str(it.get("id")): it for it in res["items"] if isinstance(it, dict)}
        for p in batch:
            it = by_id.get(p["id"])
            if not it:
                continue
            if it.get("text_zh"):
                p["text_zh"] = str(it["text_zh"]).strip()
            if it.get("summary_zh"):
                p["summary_zh"] = str(it["summary_zh"]).strip()
            if it.get("primary_section") in ("hot", "small", "money", "deals", "tech", "other"):
                p["llm_section"] = it["primary_section"]
            if it.get("deadline"):
                p["llm_deadline"] = str(it["deadline"]).strip()
            if it.get("why_viral"):
                p["llm_why_viral"] = str(it["why_viral"]).strip()
            if it.get("remake_idea"):
                p["llm_remake_idea"] = str(it["remake_idea"]).strip()
            ok_count += 1

    meta["translated"] = ok_count
    meta["used"] = ok_count > 0
    if ok_count == 0 and last_err:
        meta["error"] = f"LLM 调用失败（已降级为本地规则）: {last_err}"
    elif last_err:
        meta["error"] = f"部分批次失败: {last_err}"
    print(f"LLM 处理完成：成功 {ok_count}/{len(targets)} 条", flush=True)
    return meta


# ---------- briefing builder ----------
def build_sections(posts, max_per_author=2):
    # 1. 热点：按综合分（兼顾浏览、收藏、浏览/粉丝比）与高浏览混合，并限制单账号刷屏
    hot_pool = [p for p in posts if p.get("llm_section") != "other"]
    hot = cap_per_author(sorted(hot_pool, key=lambda x: (-x["score"], -(x["views"] or 0))), 10, max_per_author)

    used_vertical = set()

    # 2. 小账号爆款：粉丝 < 10 万、浏览/粉丝比 >= 3、浏览 >= 1 万
    small_cand = [
        p for p in posts
        if (p["followers"] or 10**9) < 100000
        and (p["ratio"] or 0) >= 3
        and (p["views"] or 0) >= 10000
        and p.get("llm_section") != "other"
    ]
    small = cap_per_author(sorted(small_cand, key=lambda x: -(x["views"] or 0)), 6, max_per_author)
    used_vertical.update(p["id"] for p in small)

    # 3. 羊毛清单：优先信 LLM 分类，未经过 LLM 则走严格本地规则；跨垂直区去重
    deals_cand = [
        p for p in posts
        if p["id"] not in used_vertical
        and (
            p.get("llm_section") == "deals"
            if p.get("llm_section")
            else ((p["category"] == "deals" and has(p, DEAL)) or has(p, DEAL_STRONG))
        )
    ]
    deals = cap_per_author(sorted(deals_cand, key=lambda x: -x["score"]), 10, max_per_author)
    used_vertical.update(p["id"] for p in deals)

    # 4. 赚钱信息差
    money_cand = [
        p for p in posts
        if p["id"] not in used_vertical
        and (
            p.get("llm_section") == "money"
            if p.get("llm_section")
            else (has(p, MONEY) and p["category"] in ("indie", "researchers", "official"))
        )
    ]
    money = cap_per_author(sorted(money_cand, key=lambda x: -x["score"]), 8, max_per_author)
    used_vertical.update(p["id"] for p in money)

    # 5. 技术开源
    tech_cand = [
        p for p in posts
        if p["id"] not in used_vertical
        and (
            p.get("llm_section") == "tech"
            if p.get("llm_section")
            else has(p, TECH)
        )
    ]
    tech = cap_per_author(sorted(tech_cand, key=lambda x: -x["score"]), 10, max_per_author)

    return {"hot": hot, "small": small, "money": money, "deals": deals, "tech": tech}


def line(p, extra=""):
    display_text = p.get("text_zh") or p.get("text") or ""
    t = re.sub(r"\s+", " ", display_text)[:180]
    via = f"（@{p['reposted_by']} 转发）" if p.get("reposted_by") else ""
    trans_tag = " [译]" if p.get("text_zh") and not is_mostly_chinese(p.get("text", "")) else ""
    return (
        f"- **@{p['handle']}**（粉丝 {fmt(p['followers'])}）{via}{trans_tag} {t} "
        f"[原帖]({p['url']}) · 浏览 {fmt(p['views'])} · 收藏 {fmt(p['bookmarks'])}"
        f" · 浏览/粉丝 {p['ratio'] if p['ratio'] is not None else '—'}{extra}"
    )


def build_briefing(posts, stats, dropped, llm_meta, hours=24, max_per_author=2):
    now = datetime.now(CST)
    sections = build_sections(posts, max_per_author=max_per_author)
    llm_note = (
        f"LLM 中文翻译/转写：已启用（{llm_meta['model']}，处理 {llm_meta['translated']}/{llm_meta['total_sent']} 条）"
        if llm_meta.get("used")
        else f"LLM 中文翻译/转写：{llm_meta.get('error') or '未启用（使用本地规则）'}"
    )
    L = [
        f"# X 选题雷达简报 · {now:%Y-%m-%d %H:%M} (Asia/Shanghai)",
        "",
        f"覆盖过去 {hours} 小时 · 账号 {stats['total']} 个：时间线成功 {stats['statuses_ok']}"
        f" + 重试成功 {stats['retry_ok']} + RSS 成功 {stats['rss_ok']} + media 兜底 {stats['media_ok']}"
        f" · 失败 {len(stats['failed'])} 个"
        f"{('（' + ', '.join('@' + h for h in stats['failed']) + '）') if stats['failed'] else ''}"
        f" · 过滤回复 {dropped['reply']} / 广告 {dropped['ad']} / 重复 {dropped['dup']} / 短口水帖 {dropped.get('short', 0)}"
        f" · 入选帖子 {len(posts)} 条。{llm_note}。"
        "关键词搜索接口不可用（503），本简报仅来自 100 个账号的时间线/RSS/media，不含全网搜帖。"
        + (f" 通道备注：{'；'.join(stats.get('notes', []))}。" if stats.get("notes") else "")
        + (
            " 本轮时间线与 RSS 全挂，全部靠 media 兜底，因此只有带图/视频的帖子，纯文字帖会漏，如实说明。"
            if stats["statuses_ok"] + stats["retry_ok"] + stats["rss_ok"] == 0 and stats["media_ok"] > 0
            else ""
        ),
        "",
        "## 一、热点（综合浏览、收藏、浏览/粉丝比，单账号限 2 条）",
        "",
    ]
    L += [line(p) for p in sections["hot"]] or ["- 本时段无数据（如实汇报，不拿旧数据补）"]

    L += ["", "## 二、小账号爆款（粉丝 < 10 万 且 浏览/粉丝 ≥ 3）", ""]
    for p in sections["small"]:
        why = p.get("llm_why_viral") or why_viral_local(p)
        idea = p.get("llm_remake_idea") or remake_local(p)
        L += [line(p), f"  - 为什么爆：{why}", f"  - 改版选题：{idea}"]
    if not sections["small"]:
        L.append("- 本时段没有达到门槛的小账号爆款")

    L += ["", "## 三、赚钱信息差", ""]
    L += [line(p) for p in sections["money"]] or ["- 本时段无明显赚钱信息差帖"]

    L += ["", "## 四、羊毛清单", ""]
    for p in sections["deals"]:
        dl = p.get("llm_deadline") or extract_deadline(p["text"])
        L.append(line(p, extra=f" · 截止：{dl}"))
    if not sections["deals"]:
        L.append("- 本时段无羊毛帖")

    L += ["", "## 五、技术开源", ""]
    L += [line(p) for p in sections["tech"]] or ["- 本时段无技术开源帖"]

    return "\n".join(L) + "\n", sections


# ---------- export standard RSS for Horizon (Plan B) ----------
def export_x_rss(posts, out_path=None, max_items=30):
    """将过滤并排序后的 X 精选帖导出为标准 RSS 2.0，供同机 Horizon 免 Apify 接入."""
    out_path = out_path or os.path.join(DATA, "x-radar-feed.xml")
    now_rfc = email.utils.formatdate(time.time(), usegmt=True)
    items_xml = []
    for p in posts[:max_items]:
        if p.get("llm_section") == "other":
            continue
        title_src = p.get("summary_zh") or p.get("text_zh") or p.get("text") or ""
        title_clean = re.sub(r"\s+", " ", title_src).strip()[:90]
        title = f"@{p.get('handle', '')}: {title_clean}"
        link = p.get("url") or ""
        guid = f"x-radar-{p.get('id', '')}"
        ts = p.get("created_timestamp") or time.time()
        pub_date = email.utils.formatdate(ts, usegmt=True)
        body_zh = p.get("text_zh") or ""
        body_en = p.get("text") or ""
        metrics = (
            f"账号: @{p.get('handle', '')} ({p.get('category', '')}) | "
            f"粉丝: {fmt(p.get('followers'))} | 浏览: {fmt(p.get('views'))} | "
            f"收藏: {fmt(p.get('bookmarks'))} | 浏览/粉丝比: {p.get('ratio') if p.get('ratio') is not None else '—'}"
        )
        desc_parts = [metrics]
        if body_zh:
            desc_parts.append("【中文译文】\n" + body_zh)
        if body_en and body_en != body_zh:
            desc_parts.append("【原文】\n" + body_en)
        desc = "\n\n".join(desc_parts)
        items_xml.append(
            "    <item>\n"
            f"      <title>{xml_escape(title)}</title>\n"
            f"      <link>{xml_escape(link)}</link>\n"
            f"      <guid isPermaLink=\"false\">{xml_escape(guid)}</guid>\n"
            f"      <pubDate>{pub_date}</pubDate>\n"
            f"      <description>{xml_escape(desc)}</description>\n"
            "    </item>"
        )
    rss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        "    <title>X 选题雷达精选 (100 账号)</title>\n"
        "    <link>https://x.com</link>\n"
        "    <description>X 选题雷达站每日高分精选帖子，供 Horizon 跨源深度整合</description>\n"
        f"    <lastBuildDate>{now_rfc}</lastBuildDate>\n"
        + "\n".join(items_xml)
        + "\n  </channel>\n</rss>\n"
    )
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(rss_xml)
    return out_path


def find_horizon_summaries_dir(cfg):
    candidates = [
        (cfg.get("web") or {}).get("horizon_summaries_dir") or "",
        os.environ.get("HORIZON_SUMMARIES_DIR") or "",
        os.path.join(os.path.dirname(BASE), "Horizon", "data", "summaries"),
        "/home/app/Horizon/data/summaries",
    ]
    for d in candidates:
        if d and os.path.isdir(d):
            return d
    return None


def _is_private_client(ip_str):
    try:
        ip = ipaddress.ip_address(ip_str)
        return ip.is_loopback or ip.is_private
    except Exception:
        return False


# ---------- sync snapshot to Space ----------
def sync_space_snapshot(snap, pool_meta):
    if not os.path.exists(SPACE_HTML):
        return False
    with open(SPACE_HTML, "r", encoding="utf-8") as f:
        html = f.read()
    snap_js = "var SNAP = " + json.dumps(snap, ensure_ascii=False) + ";"
    pool_js = "var POOL_META = " + json.dumps(pool_meta, ensure_ascii=False) + ";"
    new_html, n1 = re.subn(r"var SNAP = \{.*?\};", lambda _: snap_js, html, count=1, flags=re.S)
    if n1 == 0:
        return False
    if "var POOL_META =" in new_html:
        new_html, _ = re.subn(r"var POOL_META = \{.*?\};", lambda _: pool_js, new_html, count=1, flags=re.S)
    with open(SPACE_HTML, "w", encoding="utf-8") as f:
        f.write(new_html)
    return True


# ---------- notification webhooks ----------
def send_notify(cfg, title, markdown_text):
    ncfg = cfg["notify"]
    if not ncfg.get("enabled"):
        return []
    sent = []

    def post_json(url, obj):
        req = urllib.request.Request(
            url,
            data=json.dumps(obj, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": UA},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status

    if ncfg.get("feishu_webhook"):
        try:
            post_json(
                ncfg["feishu_webhook"],
                {"msg_type": "text", "content": {"text": f"{title}\n\n{markdown_text[:3500]}"}},
            )
            sent.append("feishu")
        except Exception as e:
            print(f"[推送失败] 飞书: {e}", flush=True)

    if ncfg.get("wecom_webhook"):
        try:
            post_json(
                ncfg["wecom_webhook"],
                {"msgtype": "markdown", "markdown": {"content": f"### {title}\n{markdown_text[:3800]}"}},
            )
            sent.append("wecom")
        except Exception as e:
            print(f"[推送失败] 企业微信: {e}", flush=True)

    if ncfg.get("dingtalk_webhook"):
        try:
            post_json(
                ncfg["dingtalk_webhook"],
                {"msgtype": "markdown", "markdown": {"title": title, "text": markdown_text[:3800]}},
            )
            sent.append("dingtalk")
        except Exception as e:
            print(f"[推送失败] 钉钉: {e}", flush=True)

    if ncfg.get("telegram_bot_token") and ncfg.get("telegram_chat_id"):
        try:
            tg_url = f"https://api.telegram.org/bot{ncfg['telegram_bot_token']}/sendMessage"
            post_json(
                tg_url,
                {
                    "chat_id": ncfg["telegram_chat_id"],
                    "text": f"{title}\n\n{markdown_text[:3800]}",
                    "disable_web_page_preview": True,
                },
            )
            sent.append("telegram")
        except Exception as e:
            print(f"[推送失败] Telegram: {e}", flush=True)

    if ncfg.get("generic_webhook"):
        try:
            post_json(ncfg["generic_webhook"], {"title": title, "content": markdown_text})
            sent.append("generic")
        except Exception as e:
            print(f"[推送失败] Generic Webhook: {e}", flush=True)

    return sent


# ---------- commands ----------
def cmd_run(hours=None):
    cfg = load_config()
    hours = int(hours if hours is not None else cfg["radar"].get("hours", 24))
    with open(os.path.join(BASE, "accounts.json"), "r", encoding="utf-8") as f:
        acc_doc = json.load(f)
    acc = acc_doc["accounts"]
    print(f"抓取 {len(acc)} 个账号过去 {hours} 小时…", flush=True)
    raw, stats = fetch_all(acc, hours=hours, concurrency=cfg["radar"].get("concurrency", 4))
    posts, dropped = clean(raw, min_text_len_no_media=cfg["radar"].get("min_text_len_no_media", 20))
    print(
        f"原始 {len(raw)} 条 -> 过滤后 {len(posts)} 条；"
        f"成功 {stats['total'] - len(stats['failed'])}/{stats['total']}，失败 {len(stats['failed'])} 个"
    )

    llm_meta = enrich_posts_with_llm(posts, cfg)
    max_per_author = int(cfg["radar"].get("max_per_author", 2))
    md, sections = build_briefing(posts, stats, dropped, llm_meta, hours=hours, max_per_author=max_per_author)

    stamp = datetime.now(CST).strftime("%Y-%m-%d-%H%M")
    bpath = os.path.join(BRIEFINGS, f"{stamp}.md")
    with open(bpath, "w", encoding="utf-8") as f:
        f.write(md)

    snap = {
        "generated_at": datetime.now(CST).isoformat(),
        "hours": hours,
        "stats": stats,
        "dropped": dropped,
        "llm": llm_meta,
        "post_count": len(posts),
        "accounts": acc,
        "posts": posts[:120],
        "sections": {k: [p["id"] for p in v] for k, v in sections.items()},
    }
    ok_count = stats["total"] - len(stats["failed"])
    if ok_count > 0:
        with open(os.path.join(DATA, "latest.json"), "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
        pool_meta = {"verified_at": acc_doc.get("verified_at", ""), "total": len(acc)}
        synced = sync_space_snapshot(snap, pool_meta)
        rss_path = export_x_rss(posts)
        print(f"简报 -> {bpath}\n快照 -> data/latest.json\nRSS -> {rss_path}\nSpace 同步 -> {'成功' if synced else '跳过'}")
    else:
        print(f"简报 -> {bpath}\n[保护] 本轮 0/{stats['total']} 全部失败，已保留原有 data/latest.json 与 Space 快照不覆盖。")

    sent = send_notify(cfg, f"X 选题雷达早报 · {datetime.now(CST):%Y-%m-%d}", md)
    if sent:
        print(f"推送成功 -> {', '.join(sent)}")
    return snap, md


def cmd_sync():
    """基于现有 data/latest.json 真实快照，重跑清洗/分类/LLM翻译并同步到 Space 与简报."""
    cfg = load_config()
    latest_path = os.path.join(DATA, "latest.json")
    if not os.path.exists(latest_path):
        print("未找到 data/latest.json，请先运行 python radar.py run 24")
        sys.exit(1)
    with open(latest_path, "r", encoding="utf-8") as f:
        snap = json.load(f)
    with open(os.path.join(BASE, "accounts.json"), "r", encoding="utf-8") as f:
        acc_doc = json.load(f)
    raw_posts = snap.get("posts", [])
    posts, dropped = clean(raw_posts, min_text_len_no_media=cfg["radar"].get("min_text_len_no_media", 20))
    # 合并原有过滤计数
    old_drop = snap.get("dropped") or {}
    merged_drop = {
        "reply": max(old_drop.get("reply", 0), dropped["reply"]),
        "ad": old_drop.get("ad", 0) + dropped["ad"],
        "dup": old_drop.get("dup", 0) + dropped["dup"],
        "short": dropped.get("short", 0),
    }
    llm_meta = enrich_posts_with_llm(posts, cfg)
    max_per_author = int(cfg["radar"].get("max_per_author", 2))
    md, sections = build_briefing(
        posts, snap["stats"], merged_drop, llm_meta, hours=snap.get("hours", 24), max_per_author=max_per_author
    )
    snap["dropped"] = merged_drop
    snap["llm"] = llm_meta
    snap["post_count"] = len(posts)
    snap["posts"] = posts[:120]
    snap["sections"] = {k: [p["id"] for p in v] for k, v in sections.items()}
    with open(latest_path, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False)
    pool_meta = {"verified_at": acc_doc.get("verified_at", ""), "total": len(acc_doc.get("accounts", []))}
    synced = sync_space_snapshot(snap, pool_meta)
    rss_path = export_x_rss(posts)
    stamp = datetime.now(CST).strftime("%Y-%m-%d-%H%M")
    bpath = os.path.join(BRIEFINGS, f"{stamp}-sync.md")
    with open(bpath, "w", encoding="utf-8") as f:
        f.write(md)
    print(f"已基于真实快照重新生成简报 -> {bpath}\nRSS -> {rss_path}\nSpace 同步 -> {'成功' if synced else '跳过'}")
    return snap, md


MAJOR = [
    "introducing", "announcing", "now available", "just launched", "we're launching",
    "we are launching", "just shipped", "now live", "open-sourcing", "open sourcing",
    "正式发布", "发布了", "上线了", "推出了", "开源了", "重磅发布",
]


def cmd_patrol():
    cfg = load_config()
    with open(os.path.join(BASE, "accounts.json"), "r", encoding="utf-8") as f:
        acc = [a for a in json.load(f)["accounts"] if a["category"] in ("official", "researchers")]
    state_path = os.path.join(DATA, "patrol_state.json")
    if os.path.exists(state_path):
        with open(state_path, "r", encoding="utf-8") as f:
            state = json.load(f)
    else:
        state = {"seen": [], "baseline": False}
    seen_list = list(state.get("seen", []))
    seen_set = set(seen_list)

    raw, stats = fetch_all(acc, hours=3, count=15, concurrency=cfg["radar"].get("concurrency", 4))
    posts, _ = clean(raw, min_text_len_no_media=15)
    alerts = []
    pool = {a["handle"].lower() for a in acc}
    for p in posts:
        if p["id"] in seen_set:
            continue
        if p["handle"].lower() not in pool and not (
            p.get("reposted_by") and has(p, ["introducing", "announcing", "正式发布"])
        ):
            continue
        if has(p, MAJOR):
            alerts.append(p)

    # 有序追加并截断，避免 set 无序截断导致重复报警
    for p in posts:
        if p["id"] not in seen_set:
            seen_list.append(p["id"])
            seen_set.add(p["id"])
    seen_list = seen_list[-3000:]

    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "seen": seen_list,
                "baseline": True,
                "last_run": datetime.now(CST).isoformat(),
                "stats": stats,
                "last_alerts": len(alerts),
            },
            f,
            ensure_ascii=False,
            indent=1,
        )

    if not state.get("baseline"):
        print(
            f"巡检基线已建立：{len(acc)} 个官方/研究员账号，"
            f"成功 {stats['total'] - len(stats['failed'])}/{stats['total']}，本轮不报警（基线）。"
        )
        return []

    print(
        f"巡检完成：成功 {stats['total'] - len(stats['failed'])}/{stats['total']}，"
        f"失败 {len(stats['failed'])} 个，重大新发布 {len(alerts)} 条"
    )
    if not alerts:
        return []

    # 有重大新发布时，若配置了 LLM 则翻译成中文再推送
    enrich_posts_with_llm(alerts, cfg)
    alert_lines = []
    for p in alerts:
        body = re.sub(r"\s+", " ", p.get("text_zh") or p["text"])[:220]
        msg = f"ALERT @{p['handle']}: {body} {p['url']}（浏览 {fmt(p['views'])}）"
        print(msg)
        alert_lines.append(f"- **@{p['handle']}**：{body} [原帖]({p['url']})（浏览 {fmt(p['views'])}）")

    send_notify(cfg, f"🚨 X 雷达重大发布提醒（{len(alerts)} 条）", "\n".join(alert_lines))
    return alerts


def cmd_test_llm():
    cfg = load_config()
    llm = cfg["llm"]
    print(f"测试 LLM 配置：api_base={llm.get('api_base')} | model={llm.get('model')} | key={'已配置' if llm.get('api_key') else '未配置'}")
    sample = [
        {
            "id": "test-1",
            "handle": "OpenAI",
            "category": "official",
            "followers": 5000000,
            "views": 1200000,
            "bookmarks": 5000,
            "ratio": 0.24,
            "text": "Introducing our new open-source reasoning benchmark suite on GitHub. Free API credits available until Dec 31, 2026.",
        }
    ]
    res, err = call_llm_json(cfg, LLM_SYSTEM_PROMPT, json.dumps(sample, ensure_ascii=False))
    if err:
        print(f"LLM 测试失败：{err}")
        sys.exit(1)
    print("LLM 测试成功，返回结果：")
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_test_notify():
    cfg = load_config()
    if not cfg["notify"].get("enabled"):
        print("推送未启用：请在 config.json 的 notify 节点填入 Webhook 并将 enabled 设为 true，或设置环境变量。")
        return
    sent = send_notify(cfg, "X 选题雷达推送测试", "这是一条来自 X 选题雷达站的连通性测试消息。")
    print(f"推送测试完成，成功通道：{sent or '无'}")


LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>X 选题雷达站 · 授权登录</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0}
  body{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px;
    background:radial-gradient(900px 500px at 50% 0%,#142219 0%,#070a08 65%);
    color:#d8e6d5;font-family:"Noto Sans SC","PingFang SC","Microsoft YaHei",system-ui,sans-serif}
  .card{width:min(100%,420px);background:linear-gradient(180deg,#111814,#0a0f0c);
    border:1px solid #26332a;border-radius:14px;padding:26px 24px;
    box-shadow:0 18px 42px rgba(0,0,0,.65),inset 0 1px 0 rgba(255,255,255,.06)}
  .badge{display:inline-flex;align-items:center;gap:7px;font-size:12px;color:#57ff8a;
    letter-spacing:.16em;margin-bottom:10px}
  .badge i{width:8px;height:8px;border-radius:50%;background:#57ff8a;box-shadow:0 0 8px #57ff8a}
  h1{font-size:22px;font-weight:900;letter-spacing:.08em;color:#f2fbf0;margin-bottom:8px}
  p{font-size:13.5px;color:#8fa892;line-height:1.6;margin-bottom:18px}
  .err{background:#2a1111;border:1px solid #7a2626;color:#ff9b9b;border-radius:8px;
    padding:8px 11px;font-size:13px;margin-bottom:14px}
  label{display:block;font-size:12.5px;color:#8fa892;margin-bottom:6px}
  input{width:100%;padding:11px 12px;border-radius:9px;border:1px solid #2a3a2f;
    background:#040705;color:#eaffef;font-family:ui-monospace,Consolas,monospace;font-size:14px;margin-bottom:14px}
  input:focus{outline:none;border-color:#57ff8a;box-shadow:0 0 0 2px rgba(87,255,138,.18)}
  button{width:100%;padding:11px;border-radius:10px;border:1px solid #0c2c16;cursor:pointer;
    background:linear-gradient(180deg,#8dffab,#3ddc6e 55%,#22b34d);color:#0a140c;
    font-size:15px;font-weight:900;letter-spacing:.2em;box-shadow:0 4px 0 #0e3d1e}
  button:active{transform:translateY(2px);box-shadow:0 2px 0 #0e3d1e}
  .tip{margin-top:14px;font-size:12px;color:#5d7263;text-align:center}
</style>
</head>
<body>
  <div class="card">
    <div class="badge"><i></i>ACCESS CONTROL</div>
    <h1>X 选题雷达站</h1>
    <p>本站已启用随机访问密钥保护。请使用带 <code>?k=...</code> 的专属链接进入，或在下方输入访问密钥。</p>
    __ERR__
    <form method="GET" action="/">
      <label for="k">访问密钥（Access Key）</label>
      <input id="k" name="k" type="password" placeholder="粘贴 32 位访问密钥" autocomplete="off" required autofocus>
      <button type="submit">授权进入</button>
    </form>
    <div class="tip">验证通过后将写入 HttpOnly 会话 Cookie，30 天内免重复输入</div>
  </div>
</body>
</html>"""


def _is_allowed_web_path(clean_path):
    """严格路径白名单：彻底禁止暴露 config.json / radar.py / 隐藏文件等敏感路径."""
    norm = posixpath.normpath(clean_path)
    if ".." in norm.split("/"):
        return False
    if norm == "/data/latest.json":
        return True
    if norm.startswith("/space/") and not os.path.basename(norm).startswith("."):
        return True
    if norm.startswith("/briefings/") and norm.endswith(".md"):
        return True
    return False


def cmd_serve(port=8765, host=None):
    cfg = load_config()
    bind_host = host or os.environ.get("RADAR_HOST", "127.0.0.1")
    require_auth = bool(cfg["web"].get("require_auth", True))
    access_key = (cfg["web"].get("access_key") or "").strip()
    auto_generated = False
    if require_auth and not access_key:
        access_key = secrets.token_hex(16)
        auto_generated = True
    cookie_token = (
        hmac.new(access_key.encode("utf-8"), b"x-radar-station-session-v1", hashlib.sha256).hexdigest()
        if access_key
        else ""
    )

    class RadarHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=BASE, **kwargs)

        def end_headers(self):
            if self.path.endswith(".html") or self.path.endswith(".json"):
                self.send_header("Cache-Control", "no-cache")
            super().end_headers()

        def log_message(self, format, *args):
            pass

        def _has_valid_cookie(self):
            if not require_auth:
                return True
            raw = self.headers.get("Cookie", "")
            if not raw:
                return False
            c = http.cookies.SimpleCookie()
            try:
                c.load(raw)
            except Exception:
                return False
            morsel = c.get("radar_auth")
            return bool(morsel and hmac.compare_digest(morsel.value, cookie_token))

        def _send_login_page(self, bad_key=False):
            err_html = '<div class="err">访问密钥无效，请核对后重试。</div>' if bad_key else ""
            body = LOGIN_HTML.replace("__ERR__", err_html).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json_err(self, code, msg):
            body = json.dumps({"error": msg}, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(parsed.path or "/")
            if path != "/api/translate":
                self._send_json(404, {"error": "接口不存在"})
                return
            if require_auth and not self._has_valid_cookie():
                self._send_json(401, {"error": "未授权访问，请先通过访问密钥登录"})
                return
            try:
                clen = int(self.headers.get("Content-Length", "0"))
                if clen <= 0 or clen > 2_000_000:
                    self._send_json(400, {"error": "请求体大小无效"})
                    return
                req_data = json.loads(self.rfile.read(clen).decode("utf-8", errors="replace"))
            except Exception as e:
                self._send_json(400, {"error": f"JSON 解析失败: {e}"})
                return

            live_cfg = load_config()
            if not live_cfg["llm"].get("enabled") or not (live_cfg["llm"].get("api_key") or "").strip():
                self._send_json(503, {"error": "服务端未配置 LLM API Key"})
                return

            in_posts = req_data.get("posts")
            if not isinstance(in_posts, list) or not in_posts:
                self._send_json(400, {"error": "缺少待翻译帖子列表 posts"})
                return

            # 限制单次最多 30 条，避免超时
            batch_posts = []
            for p in in_posts[:30]:
                if not isinstance(p, dict) or not p.get("id") or not p.get("text"):
                    continue
                batch_posts.append({
                    "id": str(p["id"]),
                    "handle": p.get("handle", ""),
                    "category": p.get("category", "hot"),
                    "followers": p.get("followers"),
                    "views": p.get("views"),
                    "bookmarks": p.get("bookmarks"),
                    "ratio": p.get("ratio"),
                    "text": str(p["text"])[:800],
                })
            if not batch_posts:
                self._send_json(200, {"ok": True, "translated": 0, "items": []})
                return

            batch_size = max(1, int(live_cfg["llm"].get("batch_size", 8)))
            translated_items = []
            last_err = None
            for i in range(0, len(batch_posts), batch_size):
                chunk = batch_posts[i : i + batch_size]
                prompt = "请处理以下帖子列表并严格按 JSON 格式返回：\n" + json.dumps(chunk, ensure_ascii=False)
                res, err = call_llm_json(live_cfg, LLM_SYSTEM_PROMPT, prompt)
                if err or not isinstance(res, dict) or not isinstance(res.get("items"), list):
                    last_err = err or "LLM 返回格式非预期 JSON"
                    if isinstance(last_err, str) and ("HTTP 401" in last_err or "HTTP 403" in last_err):
                        break
                    continue
                for it in res["items"]:
                    if isinstance(it, dict) and it.get("id"):
                        translated_items.append({
                            "id": str(it["id"]),
                            "text_zh": str(it.get("text_zh") or "").strip(),
                            "summary_zh": str(it.get("summary_zh") or "").strip(),
                            "llm_deadline": str(it.get("deadline") or "").strip(),
                            "llm_why_viral": str(it.get("why_viral") or "").strip(),
                            "llm_remake_idea": str(it.get("remake_idea") or "").strip(),
                        })

            # 回写持久化到 data/latest.json 与 space/index.html，刷新后仍保持中文
            if translated_items and os.path.exists(os.path.join(DATA, "latest.json")):
                try:
                    latest_path = os.path.join(DATA, "latest.json")
                    with open(latest_path, "r", encoding="utf-8") as f:
                        snap = json.load(f)
                    by_id = {it["id"]: it for it in translated_items}
                    changed = 0
                    for p in snap.get("posts", []):
                        it = by_id.get(str(p.get("id")))
                        if not it:
                            continue
                        if it["text_zh"]:
                            p["text_zh"] = it["text_zh"]
                        if it["summary_zh"]:
                            p["summary_zh"] = it["summary_zh"]
                        if it["llm_deadline"]:
                            p["llm_deadline"] = it["llm_deadline"]
                        if it["llm_why_viral"]:
                            p["llm_why_viral"] = it["llm_why_viral"]
                        if it["llm_remake_idea"]:
                            p["llm_remake_idea"] = it["llm_remake_idea"]
                        changed += 1
                    if changed:
                        snap.setdefault("llm", {})
                        snap["llm"]["used"] = True
                        snap["llm"]["model"] = live_cfg["llm"].get("model", "")
                        snap["llm"]["translated"] = sum(1 for p in snap.get("posts", []) if p.get("text_zh"))
                        with open(latest_path, "w", encoding="utf-8") as f:
                            json.dump(snap, f, ensure_ascii=False)
                        acc_doc = {}
                        if os.path.exists(os.path.join(BASE, "accounts.json")):
                            with open(os.path.join(BASE, "accounts.json"), "r", encoding="utf-8") as af:
                                acc_doc = json.load(af)
                        sync_space_snapshot(
                            snap,
                            {"verified_at": acc_doc.get("verified_at", ""), "total": len(acc_doc.get("accounts", []))},
                        )
                except Exception:
                    pass

            if not translated_items and last_err:
                self._send_json(502, {"error": f"LLM 翻译失败: {last_err}"})
                return
            self._send_json(
                200,
                {
                    "ok": True,
                    "model": live_cfg["llm"].get("model", ""),
                    "translated": len(translated_items),
                    "items": translated_items,
                },
            )

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(parsed.path or "/")
            qs = urllib.parse.parse_qs(parsed.query)

            # 1. 退出登录
            if path == "/logout":
                self.send_response(303)
                self.send_header("Set-Cookie", "radar_auth=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0")
                self.send_header("Location", "/")
                self.end_headers()
                return

            # 1.5 内网专用 X 雷达 RSS Feed（供同机 Horizon Docker 拉取，公网 IP 一律 403）
            if path == "/internal/x-radar-feed.xml":
                client_ip = self.client_address[0] if self.client_address else ""
                if not _is_private_client(client_ip):
                    self._send_json_err(403, "仅限本机或内网访问")
                    return
                rss_path = os.path.join(DATA, "x-radar-feed.xml")
                if not os.path.isfile(rss_path):
                    latest_p = os.path.join(DATA, "latest.json")
                    if os.path.isfile(latest_p):
                        try:
                            snap = json.load(open(latest_p, encoding="utf-8"))
                            export_x_rss(snap.get("posts", []), rss_path)
                        except Exception:
                            pass
                if not os.path.isfile(rss_path):
                    self._send_json_err(404, "尚未生成 x-radar-feed.xml")
                    return
                with open(rss_path, "rb") as rf:
                    raw_xml = rf.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/rss+xml; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(raw_xml)))
                self.end_headers()
                self.wfile.write(raw_xml)
                return

            # 2. URL 参数 ?k=<KEY> 一次性授权登录（参考 yetone/magpie）
            if require_auth and "k" in qs:
                cand = (qs["k"][0] or "").strip()
                if cand and hmac.compare_digest(cand, access_key):
                    target = path if _is_allowed_web_path(path) else "/space/index.html"
                    self.send_response(303)
                    self.send_header(
                        "Set-Cookie",
                        f"radar_auth={cookie_token}; HttpOnly; SameSite=Lax; Path=/; Max-Age=2592000",
                    )
                    self.send_header("Location", target)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                self._send_login_page(bad_key=True)
                return

            # 3. 校验 Cookie 会话
            if require_auth and not self._has_valid_cookie():
                if path.startswith("/data/") or path.startswith("/api/") or path.endswith(".json"):
                    self._send_json_err(401, "未授权访问，请先通过 ?k=<access_key> 登录")
                else:
                    self._send_login_page(bad_key=False)
                return

            # 3.5 Horizon 融合日报只读 API（方案 A：同站同密钥一键阅读 Horizon 中文日报）
            if path == "/api/horizon/list":
                hdir = find_horizon_summaries_dir(load_config())
                if not hdir:
                    self._send_json(200, {"available": False, "items": []})
                    return
                items = []
                for fn in sorted(os.listdir(hdir), reverse=True):
                    if not fn.endswith(".md") or fn.startswith("."):
                        continue
                    fp = os.path.join(hdir, fn)
                    if not os.path.isfile(fp):
                        continue
                    st = os.stat(fp)
                    m = re.match(r"horizon-(\d{4}-\d{2}-\d{2})(?:-([a-zA-Z]+))?\.md$", fn)
                    items.append({
                        "name": fn,
                        "date": m.group(1) if m else fn[:-3],
                        "lang": (m.group(2) or "zh").lower() if m else "md",
                        "size": st.st_size,
                        "mtime": datetime.fromtimestamp(st.st_mtime, CST).strftime("%Y-%m-%d %H:%M"),
                    })
                self._send_json(200, {"available": True, "items": items})
                return

            if path == "/api/horizon/read":
                hdir = find_horizon_summaries_dir(load_config())
                if not hdir:
                    self._send_json(404, {"error": "未检测到 Horizon 日报目录"})
                    return
                name = os.path.basename((qs.get("name") or [""])[0])
                if not name or not name.endswith(".md") or "/" in name or "\\" in name:
                    self._send_json(400, {"error": "非法文件名"})
                    return
                fp = os.path.join(hdir, name)
                if not os.path.isfile(fp):
                    self._send_json(404, {"error": "日报文件不存在"})
                    return
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    self._send_json(200, {"name": name, "content": f.read()})
                return

            # 4. 根路径重定向到实体雷达站首页
            if path in ("/", "/index.html"):
                self.send_response(302)
                self.send_header("Location", "/space/index.html")
                self.end_headers()
                return

            # 5. 严格路径白名单拦截（禁止访问 config.json / radar.py 等敏感文件）
            if not _is_allowed_web_path(path):
                self._send_json_err(403, "禁止访问该路径")
                return

            self.path = path
            return super().do_GET()

        def do_HEAD(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(parsed.path or "/")
            if require_auth and not self._has_valid_cookie():
                self.send_response(401)
                self.end_headers()
                return
            if not _is_allowed_web_path(path):
                self.send_response(403)
                self.end_headers()
                return
            self.path = path
            return super().do_HEAD()

    class ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    show_host = "127.0.0.1" if bind_host in ("0.0.0.0", "::") else bind_host
    if require_auth:
        print(f"● X 选题雷达站已启用密钥鉴权保护（监听 {bind_host}:{port}）", flush=True)
        print(f"  授权登录链接：http://{show_host}:{port}/?k={access_key}", flush=True)
        if auto_generated:
            print("  提示：本次为临时随机密钥；如需重启保持不变，请写入 config.json 的 web.access_key 或设置 RADAR_WEB_KEY。", flush=True)
    else:
        print(f"X 选题雷达站服务已启动（未开启鉴权）：http://{show_host}:{port}/space/index.html", flush=True)
    print("按 Ctrl+C 停止服务。", flush=True)
    with ReusableTCPServer((bind_host, port), RadarHandler) as httpd:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n服务已停止。")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "verify":
        cmd_verify()
    elif cmd == "run":
        cmd_run(int(sys.argv[2]) if len(sys.argv) > 2 else None)
    elif cmd == "sync":
        cmd_sync()
    elif cmd == "patrol":
        cmd_patrol()
    elif cmd == "test-llm":
        cmd_test_llm()
    elif cmd == "test-notify":
        cmd_test_notify()
    elif cmd == "serve":
        cmd_serve(
            int(sys.argv[2]) if len(sys.argv) > 2 else 8765,
            sys.argv[3] if len(sys.argv) > 3 else None,
        )
    else:
        print(__doc__)
