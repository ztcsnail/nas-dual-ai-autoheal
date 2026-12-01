#!/usr/bin/env python3
"""Pre-synthesis deterministic bid & winning-price verifier for morning_nas.py.

Implements Codex-reviewed anti-stale architecture:
1. Structured record parsing (whole-record unit, never fragile line deletion).
2. Safe public URL validation (blocks private/loopback/link-local NAS IPs).
3. Exact Beijing date window comparison (catches 2024/2025 AND same-year >30d/60d stale bids).
4. Direct HTTP HTML publish-date verification (strips scripts/styles/footers/copyright to prevent false positives).
5. 3-way classification: verified / rejected / unverified (isolated, never enters Section 1/2 or formal radar).
6. Deterministic Markdown rendering for Sections 3 & 4 so LLM never rewrites dates or links.
"""
import ipaddress
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

MAX_HTML_BYTES = 262144
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"


def parse_json_records(raw_text):
    """Extract a JSON list of dicts from LLM output safely."""
    if not raw_text:
        return []
    txt = raw_text.strip()
    m_fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", txt, flags=re.I)
    if m_fence:
        txt = m_fence.group(1).strip()
    candidates = [txt]
    l_idx, r_idx = txt.find("["), txt.rfind("]")
    if l_idx != -1 and r_idx > l_idx:
        candidates.append(txt[l_idx:r_idx + 1])
    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, list):
                return [x for x in obj if isinstance(x, dict)]
        except Exception:
            continue
    return []


def parse_date_str(val):
    if not val:
        return None
    s = str(val).strip()
    m = re.search(r"(20\d{2})[-/年.](\d{1,2})[-/月.](\d{1,2})", s)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def extract_url_date(url):
    """Extract publish date embedded in Chinese procurement URLs like /202410/t20241010_123.htm."""
    if not url:
        return None
    # Pattern 1: tYYYYMMDD (ccgp.gov.cn, customs.gov.cn, etc.)
    m = re.search(r"t(20\d{2})(\d{2})(\d{2})(?:_|/|\.)", url)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    # Pattern 2: /YYYY-MM-DD/ or /YYYY/MM/DD/
    m = re.search(r"/(20\d{2})[-/](\d{1,2})[-/](\d{1,2})(?:/|_|\.)", url)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    # Pattern 3: /YYYYMMDD/
    m = re.search(r"/(20\d{2})(\d{2})(\d{2})(?:/|_|\.)", url)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    return None


def is_safe_public_url(url):
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        host = parsed.hostname.strip().lower()
        if host in ("localhost", "nas.home") or host.endswith(".local"):
            return False
        # Resolve and reject private/loopback/link-local/reserved IPs
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except Exception:
        return False


def extract_html_pub_date(html_text):
    """Extract explicit publish date from HTML without being fooled by footer copyright years."""
    if not html_text:
        return None, ""
    # 1. Check explicit meta tags first
    meta_pats = [
        r"<meta[^>]+(?:name|property)=[\x27\"](?:PubDate|publishdate|article:published_time|og:published_time)[\x27\"][^>]+content=[\x27\"]([^\x27\"]+)[\x27\"]",
        r"<meta[^>]+content=[\x27\"]([^\x27\"]+)[\x27\"][^>]+(?:name|property)=[\x27\"](?:PubDate|publishdate|article:published_time|og:published_time)[\x27\"]",
    ]
    for pat in meta_pats:
        m = re.search(pat, html_text, flags=re.I)
        if m:
            d = parse_date_str(m.group(1))
            if d:
                return d, f"meta:{m.group(1)[:25]}"

    # 2. Strip script/style/footer blocks and tags
    cleaned = re.sub(r"<(script|style|footer)[^>]*>[\s\S]*?</\1>", " ", html_text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", cleaned)
    text = re.sub(r"\s+", " ", text)
    # Remove copyright clauses
    text = re.sub(r"(?:copyright|版权所有|©)[^。；\n]{0,60}", " ", text, flags=re.I)

    # 3. Look for explicit Chinese publish-date labels near the top of the page
    label_pat = re.compile(
        r"(?:发布时间|发布日期|公告时间|公告日期|成文日期|发文日期|公开日期|日期)\s*[：:]\s*(20\d{2}[-/年.]\d{1,2}[-/月.]\d{1,2})"
    )
    m = label_pat.search(text[:8000])
    if m:
        d = parse_date_str(m.group(1))
        if d:
            return d, m.group(0)[:40]
    return None, ""


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every HTTP redirect hop against public-IP SSRF rules (max 3 hops)."""

    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_safe_public_url(newurl):
            raise urllib.error.URLError(f"unsafe_redirect:{newurl[:120]}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_page_pub_date(url, timeout=8):
    """Fetch public domestic procurement URL directly (no proxy) and extract publish date."""
    if not url:
        return "no_url", None, "", url
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if "vertexaisearch.cloud.google.com" in host:
        return "google_redirect", None, "", url
    if not is_safe_public_url(url):
        return "unsafe_url", None, "", url
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _SafeRedirectHandler())
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"})
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            raw = resp.read(MAX_HTML_BYTES)
        # Decode UTF-8 or GB18030
        html_text = ""
        for enc in ("utf-8", "gb18030", "gbk"):
            try:
                html_text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if not html_text:
            html_text = raw.decode("utf-8", errors="ignore")
        d, raw_match = extract_html_pub_date(html_text)
        if not d:
            d = extract_url_date(final_url)
            raw_match = f"final_url:{d}" if d else ""
        return ("ok" if d else "no_date_in_html"), d, raw_match, final_url
    except Exception as exc:
        return f"fetch_err:{type(exc).__name__}", None, "", url


def verify_bid_records(records, today_date, window_days=30, max_total_sec=45, enable_http=True):
    """Classify structured bid records into verified / rejected / unverified."""
    cutoff = today_date - timedelta(days=window_days)
    verified, rejected, unverified = [], [], []
    seen_keys = set()
    t0 = time.time()

    for rec in records:
        title = str(rec.get("title") or "").strip()
        url = str(rec.get("url") or "").strip()
        if not title:
            continue
        dedup_key = (title, url)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        item = dict(rec)
        claimed_date = parse_date_str(rec.get("publish_date"))
        url_date = extract_url_date(url)

        # Fast reject on embedded URL date older than window
        if url_date and url_date < cutoff:
            item["verify_status"] = "rejected"
            item["verify_reason"] = f"URL日期 {url_date.isoformat()} 早于窗口 {cutoff.isoformat()}"
            rejected.append(item)
            continue

        # Fast reject on claimed date older than window
        if claimed_date and claimed_date < cutoff:
            item["verify_status"] = "rejected"
            item["verify_reason"] = f"公告日期 {claimed_date.isoformat()} 早于窗口 {cutoff.isoformat()}"
            rejected.append(item)
            continue

        # Live HTML verification (within total budget)
        html_status, html_date, raw_match, final_url = "skipped", None, "", url
        if enable_http and url and (time.time() - t0) < max_total_sec:
            html_status, html_date, raw_match, final_url = fetch_page_pub_date(url, timeout=8)
            if final_url:
                item["final_url"] = final_url

        if html_date:
            if html_date < cutoff:
                item["verify_status"] = "rejected"
                item["verify_reason"] = f"原文发布日期 {html_date.isoformat()} 早于窗口 {cutoff.isoformat()} ({raw_match})"
                rejected.append(item)
                continue
            if html_date > today_date:
                item["verify_status"] = "unverified"
                item["verify_reason"] = f"原文日期异常(未来日期 {html_date.isoformat()})"
                unverified.append(item)
                continue
            item["verified_date"] = html_date.isoformat()
            item["verify_status"] = "verified"
            item["verify_source"] = f"原文核验({raw_match})"
            verified.append(item)
            continue

        # Fallback: embedded URL date is within valid window (e.g. ccgp.gov.cn/cggg/202611/t20261128_xxx.htm)
        if url_date and cutoff <= url_date <= today_date:
            item["verified_date"] = url_date.isoformat()
            item["verify_status"] = "verified"
            item["verify_source"] = f"URL日期核验({html_status})"
            verified.append(item)
            continue

        # Otherwise isolate as unverified — NEVER mix into formal radar!
        item["verify_status"] = "unverified"
        item["verify_reason"] = f"未能从原文或URL核实有效发布日期 ({html_status})"
        unverified.append(item)

    return {"verified": verified, "rejected": rejected, "unverified": unverified}


def render_track_a_section(res, cutoff_str, today_str):
    lines = ["## 三、区域最新商机雷达"]
    verified = res.get("verified") or []
    unverified = res.get("unverified") or []
    rejected = res.get("rejected") or []

    if not verified:
        lines.append(f"近 30 天（{cutoff_str} 至 {today_str}）暂无通过原文/URL 日期硬核验的新增目标设备商机。")
    else:
        for it in verified:
            title = it.get("title", "未命名项目")
            url = it.get("final_url") or it.get("url") or ""
            title_md = f"[{title}]({url})" if url else title
            buyer = it.get("buyer") or it.get("region") or "待核实"
            btype = it.get("bid_type") or "采购公告"
            vdate = it.get("verified_date") or it.get("publish_date") or "—"
            ddl = it.get("deadline") or "—"
            budget = it.get("budget") or "未披露"
            inst = it.get("instruments") or "—"
            contact = it.get("contact") or ""
            funnel_tag = " 【Funnel重合】" if it.get("funnel_match") else ""
            lines.append(f"- **{title_md}**{funnel_tag}")
            lines.append(f"  - 单位/类型：{buyer}｜{btype}｜核验发布日：**{vdate}**｜截止：{ddl}")
            lines.append(f"  - 预算/品目：**{budget}**｜{inst}" + (f"｜联系：{contact}" if contact else ""))

    if unverified or rejected:
        lines.append(f"\n> ℹ️ 商机门禁过滤：已拦截 **{len(rejected)}** 条过期旧公告；另有 **{len(unverified)}** 条因官网反爬/缺原文发布日期隔离至下方待核验（未计入正式商机）：")
        for u in unverified[:5]:
            ut = u.get("title", "")
            uu = u.get("url", "")
            ur = u.get("verify_reason", "")
            u_md = f"[{ut}]({uu})" if uu else ut
            lines.append(f"> - [待核验] {u_md}（{ur}）")
    return "\n".join(lines)


def render_track_b_section(res, cutoff_str, today_str):
    lines = ["## 四、自家与竞品最新中标价格弹药"]
    verified = res.get("verified") or []
    unverified = res.get("unverified") or []
    rejected = res.get("rejected") or []

    if not verified:
        lines.append(f"近 60 天（{cutoff_str} 至 {today_str}）暂无通过日期硬核验的新增中标价格记录。")
    else:
        for it in verified:
            buyer = it.get("buyer") or it.get("title") or "采购单位"
            bm = it.get("brand_model") or it.get("instruments") or "—"
            price = it.get("price") or it.get("budget") or "—"
            vdate = it.get("verified_date") or it.get("publish_date") or "—"
            url = it.get("final_url") or it.get("url") or ""
            link_md = f"[原文]({url})" if url else ""
            lines.append(f"- **{buyer}**｜{bm}｜**{price}**｜{vdate} {link_md}".strip())

    if unverified or rejected:
        lines.append(f"\n> ℹ️ 中标门禁：拦截 **{len(rejected)}** 条过期记录，隔离 **{len(unverified)}** 条待核验记录。")
    return "\n".join(lines)
