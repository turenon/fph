from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import urlsplit

from fph.config import ProviderConfig, RegionConfig
from fph.models import RawAuctionDetail, RawAuctionItem
from fph.normalizer import (
    extract_area_sqm,
    extract_consult_price,
    extract_consult_price_from_raw,
    extract_district,
    infer_city_from_text,
    normalize_datetime,
    normalize_stage,
    normalize_status,
    parse_price_yuan,
)
from fph.providers.base import AuctionProvider, PageResult, ProviderError
from fph.providers.ego_runtime import (
    MARKER_END,
    MARKER_START,
    TASK_SPACE_HELPER_JS,
    CommandRunner,
    EgoBrowserRunner,
    _to_int,
)
from fph.providers.jd_urls import (
    build_jd_item_url,
    build_jd_list_url,
    expand_jd_status_queries,
    resolve_jd_category_id,
)


logger = logging.getLogger(__name__)


def _normalize_jd_item_url(url: str, item_id: str = "") -> str:
    u = (url or "").strip()
    if u.startswith("//"):
        u = f"https:{u}"
    elif u.startswith("/"):
        u = f"https://paimai.jd.com{u}"
    if u:
        parsed = urlsplit(u)
        host = (parsed.hostname or "").lower()
        if parsed.scheme in {"http", "https"} and (host == "jd.com" or host.endswith(".jd.com")):
            return u
    return build_jd_item_url(item_id) if item_id else ""


def _extract_jd_item_id_from_url(url: str) -> str:
    m = re.search(r"paimai\.jd\.com/(\d+)", url)
    if m:
        return m.group(1)
    m = re.search(r"[?&]paimaiId=(\d+)", url)
    if m:
        return m.group(1)
    return ""


def _parse_optional_area(val: Any) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        num = float(val)
        return round(num, 2) if 5.0 <= num <= 50_000.0 else None
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)", str(val))
    if not m:
        return None
    num = float(m.group(1))
    return round(num, 2) if 5.0 <= num <= 50_000.0 else None


def _build_jd_list_script(task_space: str, url: str, page: int, page_timeout: int) -> str:
    """Build deterministic Node.js script to fetch a JD judicial auction list page via ego-browser."""
    cfg_json = json.dumps(
        {
            "taskSpace": task_space,
            "url": url,
            "page": max(1, page),
            "timeoutMs": max(5, page_timeout) * 1000,
            "markerStart": MARKER_START,
            "markerEnd": MARKER_END,
        },
        ensure_ascii=False,
    )
    return f"""
const CFG = {cfg_json};
{TASK_SPACE_HELPER_JS}

async function waitForListReady(page, timeoutMs) {{
  try {{
    await page.waitForFunction(
      () => {{
        const href = location.href || "";
        if (/passport\\.jd\\.com|plogin\\.m\\.jd\\.com|safe\\.jd\\.com|cfe\\.m\\.jd\\.com|verify/i.test(href)) return true;
        const text = (document.body && document.body.innerText) ? document.body.innerText : "";
        if (document.querySelectorAll('a[href*="paimai.jd.com/"]').length > 0) return true;
        if (/暂无相关标的物|暂无相关招商项目|网络环境异常|扫码登录|账号登录/.test(text)) return true;
        return false;
      }},
      undefined,
      {{ timeout: Math.min(timeoutMs, 15000) }}
    );
  }} catch (_) {{}}
  await page.waitForTimeout(1200);
}}

async function goToTargetPage(page, targetPage, timeoutMs) {{
  for (let hop = 0; hop < targetPage + 2; hop++) {{
    const state = await page.evaluate((p) => {{
      const nav = document.querySelector('nav[aria-label="搜索结果分页"]');
      if (!nav) return {{ hasNav: false, reached: false, hasBtn: false, hasNext: false }};
      const curBtn = nav.querySelector('button[aria-current="page"]');
      const cur = curBtn ? parseInt(curBtn.getAttribute("data-page") || curBtn.innerText || "1", 10) : 1;
      if (cur === p) return {{ hasNav: true, reached: true, cur }};
      const targetBtn = nav.querySelector('button[data-page="' + p + '"]');
      const nextBtn = nav.querySelector('button[data-page="下一页"]');
      return {{
        hasNav: true,
        reached: false,
        cur,
        hasBtn: Boolean(targetBtn && !targetBtn.disabled),
        hasNext: Boolean(nextBtn && !nextBtn.disabled),
      }};
    }}, targetPage);

    if (state.reached) return true;
    if (!state.hasNav || (!state.hasBtn && !state.hasNext)) return false;

    const selector = state.hasBtn
      ? `nav[aria-label="搜索结果分页"] button[data-page="${{targetPage}}"]`
      : 'nav[aria-label="搜索结果分页"] button[data-page="下一页"]';
    await page.evaluate((sel) => {{
      const btn = document.querySelector(sel);
      if (btn) btn.scrollIntoView({{ block: "center", inline: "center" }});
    }}, selector);
    await page.waitForTimeout(200);
    try {{
      await page.click(selector, {{
        label: state.hasBtn ? `go to page ${{targetPage}}` : "next result page",
        timeout: Math.min(timeoutMs, 10000),
      }});
    }} catch (_) {{
      const clicked = await page.evaluate((sel) => {{
        const btn = document.querySelector(sel);
        if (btn && !btn.disabled) {{
          btn.click();
          return true;
        }}
        return false;
      }}, selector);
      if (!clicked) return false;
    }}
    try {{
      await page.waitForFunction(
        (prevCur) => {{
          const nav = document.querySelector('nav[aria-label="搜索结果分页"]');
          if (!nav) return false;
          if (nav.getAttribute("aria-busy") === "true") return false;
          const curBtn = nav.querySelector('button[aria-current="page"]');
          const cur = curBtn ? parseInt(curBtn.getAttribute("data-page") || curBtn.innerText || "1", 10) : 1;
          return cur !== prevCur;
        }},
        state.cur,
        {{ timeout: Math.min(timeoutMs, 12000) }}
      );
    }} catch (_) {{}}
    await page.waitForTimeout(1000);
  }}
  return false;
}}

async function run() {{
  const {{ task, page }} = await getOrCreatePage(CFG.taskSpace);
  const currentTarget = await page.evaluate(() => window.__fphLastTargetUrl || "");
  if (CFG.page <= 1 || currentTarget !== CFG.url) {{
    await page.goto(CFG.url, {{ timeout: CFG.timeoutMs }});
    await waitForListReady(page, CFG.timeoutMs);
    await page.evaluate((u) => {{ window.__fphLastTargetUrl = u; }}, CFG.url);
  }}

  let pageFound = true;
  if (CFG.page > 1) {{
    pageFound = await goToTargetPage(page, CFG.page, CFG.timeoutMs);
  }}

  const result = await page.evaluate((pageOk) => {{
    const href = location.href || "";
    const title = document.title || "";
    const bodyText = (document.body && document.body.innerText) ? document.body.innerText : "";

    const isLoginOrVerify =
      /passport\\.jd\\.com|plogin\\.m\\.jd\\.com|safe\\.jd\\.com|cfe\\.m\\.jd\\.com|verify/i.test(href) ||
      (/扫码登录|账号登录|请登录|安全验证|滑块验证|人机验证/.test(bodyText) && document.querySelectorAll('a[href*="paimai.jd.com/"]').length === 0);

    if (isLoginOrVerify) {{
      return {{
        authRequired: true,
        reason: "检测到京东登录页或安全验证页，请在 ego(lite) 中切入对应 Space 手动登录/验证后重试",
        currentUrl: href,
        pageTitle: title,
      }};
    }}

    if (!pageOk) {{
      return {{
        authRequired: false,
        currentUrl: href,
        pageTitle: title,
        extractor: "empty-page",
        totalPages: null,
        hasNext: false,
        items: [],
      }};
    }}

    const DISPLAY_STATUS_MAP = {{
      1: "",
      3: "已暂停",
      5: "已撤回",
      6: "已暂缓",
      7: "已中止",
      8: "已清痕",
      10: "已下架",
    }};
    const AUCTION_STATUS_MAP = {{
      0: "upcoming",
      1: "ongoing",
      2: "ended",
    }};

    const extractFiberProps = (el) => {{
      const fiberKey = Object.keys(el).find((k) => k.startsWith("__reactFiber$") || k.startsWith("__reactInternalInstance$"));
      if (!fiberKey) return null;
      let cur = el[fiberKey];
      for (let i = 0; i < 8 && cur; i += 1, cur = cur.return) {{
        const props = cur.memoizedProps;
        if (props && props.item && props.item.data && props.item.data.paimaiId) {{
          return props;
        }}
      }}
      return null;
    }};

    let items = [];
    let extractor = "none";
    const articles = Array.from(document.querySelectorAll("article"));

    // Strategy 1: React fiber props on search result cards
    for (const art of articles) {{
      const props = extractFiberProps(art);
      if (!props) continue;
      const d = props.item.data || {{}};
      const rt = props.realtimeInfo || {{}};
      const paimaiId = String(d.paimaiId || "");
      if (!paimaiId) continue;

      const badgeEl = art.querySelector('[class*="_titleLabel_"]');
      const badgeText = badgeEl ? (badgeEl.innerText || "").trim() : "";
      const pillEl = art.querySelector('[class*="_statusPill_"]');
      const pillText = pillEl ? (pillEl.innerText || "").trim() : "";

      const dispCode = rt.displayStatus ?? d.displayStatus;
      const aucCode = rt.auctionStatus ?? d.paimaiStatus;
      const mappedStatus =
        (dispCode !== undefined && DISPLAY_STATUS_MAP[dispCode]) ||
        pillText ||
        (aucCode !== undefined && AUCTION_STATUS_MAP[aucCode]) ||
        "";

      const ha = (d.houseAttributes && typeof d.houseAttributes === "object") ? d.houseAttributes : {{}};
      const locText = Array.isArray(d.location) ? d.location.join(" ") : String(d.location || "");
      const labelArr = Array.isArray(d.labelSet) ? d.labelSet : [];
      const labelStage = labelArr.includes(1053)
        ? "变卖"
        : labelArr.includes(1052)
          ? "二拍"
          : labelArr.includes(1051)
            ? "一拍"
            : "";

      const firstPos = (...vals) => {{
        for (const v of vals) {{
          const n = Number(v);
          if (Number.isFinite(n) && n > 0) return v;
        }}
        return null;
      }};
      items.push({{
        id: paimaiId,
        title: String(d.title || "").trim(),
        url: `https://paimai.jd.com/${{paimaiId}}`,
        status: mappedStatus,
        stage: badgeText || labelStage || String(d.title || ""),
        initialPrice: rt.startPrice ?? d.startPrice ?? null,
        currentPrice: rt.currentPrice ?? d.currentPrice ?? null,
        consultPrice: firstPos(d.assessmentPrice, d.marketPrice, rt.assessmentPrice, rt.marketPrice),
        depositPrice: null,
        bidCount: rt.bidCount ?? d.bidCount ?? null,
        applyCount: null,
        watchCount: rt.accessNumber ?? d.accessNumber ?? d.accessNum ?? d.onlookersNum ?? null,
        start: rt.startTime ?? d.startTime ?? null,
        end: rt.endTime ?? d.endTime ?? null,
        areaSqm: ha.houseArea ?? null,
        housePurpose: ha.housePurpose ? String(ha.housePurpose).trim() : "",
        communityName: ha.plotName ? String(ha.plotName).trim() : "",
        location: locText,
        raw: {{ data: d, realtimeInfo: rt }},
      }});
    }}
    if (items.length > 0) {{
      extractor = "react-fiber";
    }}

    // Strategy 2: Generic DOM card fallback
    if (items.length === 0) {{
      const links = Array.from(document.querySelectorAll('a[href*="paimai.jd.com/"]'));
      const seen = new Set();
      for (const a of links) {{
        const hrefAttr = a.getAttribute("href") || a.href || "";
        const idMatch = hrefAttr.match(/paimai\\.jd\\.com\\/(\\d+)/);
        if (!idMatch) continue;
        const id = idMatch[1];
        if (seen.has(id)) continue;
        seen.add(id);

        const card = a.closest("article, li, [class*='_card_'], [class*='card']") || a.parentElement;
        const cardText = (card && card.innerText) ? card.innerText : (a.innerText || "");
        const titleEl = card ? card.querySelector('h3, [class*="_title_"], [class*="title"]') : null;
        const imgEl = card ? card.querySelector("img[alt]") : null;
        const badgeEl = card ? card.querySelector('[class*="_titleLabel_"]') : null;
        const badgeText = badgeEl ? (badgeEl.innerText || "").trim() : "";

        let itemTitle = imgEl && imgEl.getAttribute("alt") ? imgEl.getAttribute("alt").trim() : "";
        if (!itemTitle && titleEl) {{
          itemTitle = (titleEl.innerText || "").trim();
          if (badgeText && itemTitle.startsWith(badgeText)) {{
            itemTitle = itemTitle.slice(badgeText.length).trim();
          }}
        }}
        if (!itemTitle) continue;

        const pick = (re) => {{
          const m = cardText.match(re);
          return m ? m[1] : null;
        }};
        const pillEl = card ? card.querySelector('[class*="_statusPill_"]') : null;
        const priceLabelEl = card ? card.querySelector('[class*="_priceLabel_"]') : null;
        const priceLabel = priceLabelEl ? (priceLabelEl.innerText || "") : "";
        const priceValEl = card ? card.querySelector('[class*="_currentPriceValue_"]') : null;
        const priceVal = priceValEl ? (priceValEl.innerText || "").trim() : null;
        const assessEl = card ? card.querySelector('[class*="_assessValue_"]') : null;
        const assessVal = assessEl ? (assessEl.innerText || "").trim() : null;
        const infoItems = card ? Array.from(card.querySelectorAll('[class*="_infoItem_"]')).map((el) => (el.innerText || "").replace(/^｜/, "").trim()) : [];
        const timeEl = card ? card.querySelector('[class*="_statusTimeText_"]') : null;
        const timeText = timeEl ? (timeEl.innerText || "").trim() : "";

        let initialPrice = null;
        let currentPrice = null;
        if (priceVal) {{
          if (/起拍|变卖/.test(priceLabel)) initialPrice = priceVal;
          else currentPrice = priceVal;
        }}
        const areaMatch = cardText.match(/([0-9]+(?:\\.[0-9]+)?)\\s*(?:㎡|m²|平方米|平米)/i);

        items.push({{
          id,
          title: itemTitle,
          url: hrefAttr,
          status: (pillEl ? (pillEl.innerText || "").trim() : "") || pick(/(正在进行|进行中|即将开始|即将开拍|预告中|已成交|已流拍|已结束|已撤回|已中止|已暂缓|已下架)/) || "",
          stage: badgeText || pick(/(一拍|二拍|变卖|重新拍卖)/) || itemTitle,
          initialPrice,
          currentPrice,
          consultPrice: assessVal,
          depositPrice: null,
          bidCount: pick(/(\\d+)\\s*次出价/),
          applyCount: null,
          watchCount: pick(/(\\d+)\\s*人围观/),
          start: /开始/.test(timeText) ? timeText.replace(/开始.*$/, "").trim() : null,
          end: /结束/.test(timeText) ? timeText.replace(/结束.*$/, "").trim() : null,
          areaSqm: areaMatch ? areaMatch[1] : null,
          communityName: "",
          location: infoItems.join(" "),
          raw: {{ cardText: cardText.slice(0, 600) }},
        }});
      }}
      if (items.length > 0) {{
        extractor = "dom-cards";
      }}
    }}

    // Pagination detection
    let totalPages = null;
    const nav = document.querySelector('nav[aria-label="搜索结果分页"]');
    let hasNext = false;
    if (nav) {{
      const pageNums = Array.from(nav.querySelectorAll("button[data-page]"))
        .map((b) => parseInt(b.getAttribute("data-page") || "", 10))
        .filter((n) => Number.isFinite(n) && n > 0);
      if (pageNums.length > 0) {{
        totalPages = Math.max(...pageNums);
      }}
      const nextBtn = nav.querySelector('button[data-page="下一页"]');
      hasNext = Boolean(nextBtn && !nextBtn.disabled);
    }}

    return {{
      authRequired: false,
      currentUrl: href,
      pageTitle: title,
      extractor,
      totalPages,
      hasNext,
      items,
    }};
  }}, pageFound);

  if (result && result.authRequired) {{
    try {{
      await task.handOff();
    }} catch (_) {{}}
  }}

  console.log(CFG.markerStart + JSON.stringify(result) + CFG.markerEnd);
}}

run().catch((err) => {{
  console.log(CFG.markerStart + JSON.stringify({{ error: String(err && err.stack ? err.stack : err) }}) + CFG.markerEnd);
  process.exit(1);
}});
""".strip()


def _build_jd_detail_script(task_space: str, url: str, page_timeout: int) -> str:
    """Build deterministic Node.js script to extract JD judicial auction detail & announcement."""
    cfg_json = json.dumps(
        {
            "taskSpace": task_space,
            "url": url,
            "timeoutMs": max(5, page_timeout) * 1000,
            "markerStart": MARKER_START,
            "markerEnd": MARKER_END,
        },
        ensure_ascii=False,
    )
    return f"""
const CFG = {cfg_json};
{TASK_SPACE_HELPER_JS}

async function run() {{
  const {{ task, page }} = await getOrCreatePage(CFG.taskSpace);
  await page.goto(CFG.url, {{ timeout: CFG.timeoutMs }});
  for (let i = 0; i < 16; i += 1) {{
    await page.waitForTimeout(500);
    const ready = await page.evaluate(() => {{
      const href = location.href || "";
      const txt = (document.body && document.body.innerText) ? document.body.innerText : "";
      if (/passport\\.jd\\.com|plogin\\.m\\.jd\\.com|safe\\.jd\\.com|cfe\\.m\\.jd\\.com|verify/i.test(href)) return true;
      if (/扫码登录|账号登录|请登录|安全验证|滑块验证|人机验证/.test(txt) && txt.length < 1500) return true;
      const loadingOnly = txt.trim().startsWith("加载中") && txt.length < 300;
      return !loadingOnly && /(?:起拍价|当前价|成交价|变卖价|标的物所在地|处置机构|处置单位)/.test(txt);
    }});
    if (ready) break;
  }}
  await page.evaluate(() => window.scrollBy(0, 1200));
  await page.waitForTimeout(1000);

  const result = await page.evaluate(() => {{
    const href = location.href || "";
    const title = document.title || "";
    const bodyText = (document.body && document.body.innerText) ? document.body.innerText : "";

    const isLoginOrVerify =
      /passport\\.jd\\.com|plogin\\.m\\.jd\\.com|safe\\.jd\\.com|cfe\\.m\\.jd\\.com|verify/i.test(href) ||
      (/扫码登录|账号登录|请登录|安全验证|滑块验证|人机验证/.test(bodyText) && bodyText.length < 1500);

    if (isLoginOrVerify) {{
      return {{
        authRequired: true,
        reason: "京东详情页触发登录或安全验证，请在 ego(lite) 中切入对应 Space 手动处理后重试",
        currentUrl: href,
      }};
    }}

    const pick = (re, text = bodyText) => {{
      const m = text.match(re);
      return m ? m[1].trim() : null;
    }};

    const titleCandidates = Array.from(document.querySelectorAll('h1, .pm-name, .item-title, [class*="itemTitle" i], [class*="productName" i]'))
      .map((el) => (el.innerText || "").trim())
      .filter((t) => t.length >= 4 && t.length <= 150);
    const itemTitle = titleCandidates[0] || title.replace(/[-_].*京东.*$/, "").trim();

    // Scope price/status/bid extraction to the primary item header area to avoid matching bottom recommendations
    const mainArea = document.querySelector('.pm-main, .paimai-info, .product-intro, #main-info, [class*="detail-top"], [class*="item-info"]');
    const headRaw = mainArea ? (mainArea.innerText || "") : "";
    const headText = (headRaw.length >= 40 ? headRaw : bodyText).slice(0, 2500);
    const pickHead = (re) => {{
      const m = headText.match(re);
      return m ? m[1].trim() : null;
    }};

    const isGenericNotice = (t) =>
      t.startsWith("1. 参与司法拍卖需要做的准备工作") ||
      t.startsWith("一、保证金的缴纳") ||
      t.includes("标的物详情描述") ||
      /^(?:竞买须知|拍品位置信息)/.test(t);

    const noticeEls = Array.from(document.querySelectorAll('#J_NoticeDetail, .notice-detail, [id*="notice" i], [class*="notice" i], [class*="announcement" i]'));
    const bestNoticeEl = noticeEls
      .filter((el) => !/pmEnsureNotice|pmFaq/i.test(el.className || ""))
      .map((el) => (el.innerText || "").trim())
      .filter((t) => t.length >= 300 && !isGenericNotice(t))
      .sort((a, b) => b.length - a.length)[0] || "";

    let noticeFromText = "";
    const noticeMatches = Array.from(
      bodyText.matchAll(/(?:^|\\n)\\s*竞买公告\\s*\\n(?!\\s*竞买须知\\s*\\n)([\\s\\S]{{200,15000}}?)(?=\\n\\s*(?:竞买须知|拍品位置信息|保证金须知|出价记录|相关帮助)\\s*\\n|$)/g)
    );
    if (noticeMatches.length) {{
      const longestNotice = noticeMatches
        .map((m) => m[1].replace(/^1\\.\\s*参与司法拍卖需要做的准备工作[\\s\\S]*?更多热门问题>\\s*/m, "").trim())
        .sort((a, b) => b.length - a.length)[0];
      if (longestNotice) noticeFromText = longestNotice;
    }}
    const noticeText = noticeFromText || bestNoticeEl || "";

    const surveyEl = document.querySelector('#J_ItemDesc, .item-desc, [id*="intro" i], [class*="introduce" i], [class*="survey" i], [class*="itemDesc" i]');
    const surveyRaw = surveyEl ? (surveyEl.innerText || "").trim() : "";
    let surveyFromText = "";
    const surveySectionMatch = bodyText.match(/(?:^|\\n)\\s*标的物详情描述\\s*\\n([\\s\\S]{{40,8000}}?)(?=\\n\\s*竞买公告\\s*\\n|$)/);
    if (surveySectionMatch) {{
      surveyFromText = surveySectionMatch[1].trim();
    }}
    const surveyText = (surveyRaw.length >= 120 && !surveyRaw.startsWith("加载中"))
      ? surveyRaw
      : (surveyFromText || bodyText.replace(/^加载中\\.{0,3}\\s*/m, "").slice(0, 8000));

    const courtSelectors = Array.from(document.querySelectorAll('[class*="court" i], [class*="agency" i], [class*="organ" i], .unit-txt'))
      .map((el) => (el.innerText || "").trim())
      .filter((t) => t && t.length >= 4 && t.length <= 40 && !/[。，；]/.test(t) && !/^¥|万|元$/.test(t));
    const courtFromLabel = pick(/(?:处置机构|处置单位|送拍机构|处置法院|拍品所属)\\s*[：:]\\s*([^\\n]{{2,40}})/) || "";
    const courtFromBody = pick(/([\\u4e00-\\u9fa5]{{2,20}}(?:高级|中级|铁路运输|海事)?人民法院)/) || "";
    const rawCourt = courtSelectors[0] || courtFromLabel || courtFromBody;
    const courtName = (rawCourt && rawCourt.length <= 40 && !/[。，；：]/.test(rawCourt)) ? rawCourt : "";

    const addrFromDetail =
      pick(/(?:标的物所在地|标的物地址|房产坐落|房屋坐落)[：:\\s]+([^\\n]{{4,100}})/) ||
      pick(/(?:^|\\n)\\s*(?:坐落|地址)[：:\\s]+([^\\n]{{4,100}})/) ||
      "";
    const address = (addrFromDetail && addrFromDetail !== "查看地图") ? addrFromDetail : "";

    const areaSqm =
      pick(/(?:房屋)?建筑面积[：:约为\\s]*([0-9]+(?:\\.[0-9]+)?)\\s*(?:平方米|平米|㎡|m²|m2)/i) ||
      pick(/(?:^|\\n)\\s*面积[\\s\\n\\t：:]*[^\\d\\n]{0,12}([0-9]+(?:\\.[0-9]+)?)\\s*(?:平方米|平米|㎡|m²|m2)/i);

    return {{
      authRequired: false,
      currentUrl: href,
      title: itemTitle,
      status: pickHead(/(竞价成功|拍卖已成交|已成交|本场已流拍|已流拍|流标|正在进行|进行中|拍卖中|即将开始|即将开拍|预告中|已撤回|已下架|已中止|已暂缓|已暂停|已结束)/) || "",
      currentPrice: pickHead(/(?:成交价|当前价|变卖价)[：:\\s]*[¥￥]?([0-9.,]+\\s*[万亿]?)/),
      initialPrice: pickHead(/起\\s*拍\\s*价[：:\\s]*[¥￥]?([0-9.,]+\\s*[万亿]?)/),
      consultPrice: pickHead(/(?:评\\s*估\\s*价|市\\s*场\\s*价|网\\s*络\\s*询\\s*价)[：:\\s]*[¥￥]?([0-9.,]+\\s*[万亿]?)/),
      depositPrice: pickHead(/保\\s*证\\s*金[：:\\s]*[¥￥]?([0-9.,]+\\s*[万亿]?)/),
      bidCount: pickHead(/(\\d+)\\s*次出价/) || pickHead(/出价记录\\s*[（(](\\d+)[）)]/),
      applyCount: pickHead(/(\\d+)\\s*人报名/),
      watchCount: pickHead(/(\\d+)\\s*(?:次|人)?围观/),
      courtName,
      address,
      areaSqm,
      noticeText: noticeText.slice(0, 12000),
      surveyText: surveyText.slice(0, 8000),
    }};
  }});

  if (result && result.authRequired) {{
    try {{
      await task.handOff();
    }} catch (_) {{}}
  }}

  console.log(CFG.markerStart + JSON.stringify(result) + CFG.markerEnd);
}}

run().catch((err) => {{
  console.log(CFG.markerStart + JSON.stringify({{ error: String(err && err.stack ? err.stack : err) }}) + CFG.markerEnd);
  process.exit(1);
}});
""".strip()


class JdEgoProvider(AuctionProvider):
    """JD judicial auction provider backed by local ego(lite) / ego-browser."""

    platform = "jd"

    def __init__(
        self,
        config: ProviderConfig,
        runner: CommandRunner | None = None,
    ) -> None:
        self.config = config
        self._ego = EgoBrowserRunner(config, runner=runner)

    def check_ready(self) -> tuple[bool, str]:
        return self._ego.check_ready()

    def check_auth_cleared(self) -> bool:
        return self._ego.check_auth_cleared(self.platform)

    def close(self) -> None:
        self._ego.close_task_space()

    def expand_status_queries(self, status_scope: str) -> list[tuple[str, str]]:
        return expand_jd_status_queries(status_scope)

    def preview_list_url(self, region: RegionConfig, st_param: str, page: int = 1) -> str:
        return build_jd_list_url(region, st_param=st_param, page=page)

    def _run_ego_script(self, script: str) -> dict[str, Any]:
        return self._ego.run_script(script)

    def fetch_list_page(
        self,
        region: RegionConfig,
        status_scope: str,
        page: int,
    ) -> PageResult:
        url = build_jd_list_url(region, st_param=status_scope, page=page)
        script = _build_jd_list_script(
            task_space=self.config.task_space,
            url=url,
            page=page,
            page_timeout=self.config.page_timeout_seconds,
        )
        data = self._run_ego_script(script)

        items: list[RawAuctionItem] = []
        skipped_cross_city = 0
        cat_hint = resolve_jd_category_id(region)
        for raw in data.get("items") or []:
            item_url = _normalize_jd_item_url(str(raw.get("url") or ""))
            item_id = str(raw.get("id") or _extract_jd_item_id_from_url(item_url)).strip()
            title = str(raw.get("title") or "").strip()
            if not item_id or not title:
                continue

            bid_count = _to_int(raw.get("bidCount"))
            raw_status = str(raw.get("status") or "").strip()
            if not raw_status:
                if status_scope == "102":
                    raw_status = "upcoming"
                elif status_scope == "101":
                    raw_status = "ongoing"
                elif status_scope == "105":
                    raw_status = "ended"

            loc_text = str(raw.get("location") or "").strip()
            expected_city = region.city.replace("市", "").strip()
            inferred_city = infer_city_from_text(f"{loc_text} {title}", fallback_city=expected_city)
            if expected_city and inferred_city and inferred_city != expected_city:
                skipped_cross_city += 1
                logger.warning(
                    "跳过跨城串页 JD 条目: region=%s(%s), inferred_city=%s, item_id=%s, title=%s",
                    region.name,
                    expected_city,
                    inferred_city,
                    item_id,
                    title[:60],
                )
                continue

            district = extract_district(f"{loc_text} {title}", city=region.city)
            area_sqm = _parse_optional_area(raw.get("areaSqm"))
            raw_payload = raw.get("raw") if isinstance(raw.get("raw"), dict) else raw
            stage_hint = str(raw.get("stage") or "").strip()
            if not stage_hint and isinstance(raw_payload, dict):
                labels = (raw_payload.get("data") or {}).get("labelSet") or []
                if 1053 in labels:
                    stage_hint = "变卖"
                elif 1052 in labels:
                    stage_hint = "二拍"
                elif 1051 in labels:
                    stage_hint = "一拍"

            items.append(
                RawAuctionItem(
                    platform=self.platform,
                    item_id=item_id,
                    url=item_url or build_jd_item_url(item_id),
                    title=title,
                    province=region.province,
                    city=region.city,
                    district=district,
                    stage=normalize_stage(stage_hint, title),
                    status=normalize_status(raw_status, bid_count=bid_count),
                    initial_price=parse_price_yuan(raw.get("initialPrice")),
                    current_price=parse_price_yuan(raw.get("currentPrice")),
                    consult_price=(
                        parse_price_yuan(raw.get("consultPrice"))
                        or extract_consult_price_from_raw(raw.get("raw") if isinstance(raw.get("raw"), dict) else raw)
                    ),
                    deposit_price=parse_price_yuan(raw.get("depositPrice")),
                    bid_count=bid_count,
                    apply_count=_to_int(raw.get("applyCount")),
                    watch_count=_to_int(raw.get("watchCount")),
                    start_time=normalize_datetime(raw.get("start")),
                    end_time=normalize_datetime(raw.get("end")),
                    court_name=str(raw.get("courtName") or "").strip(),
                    category_hint=cat_hint,
                    purpose_hint=str(raw.get("housePurpose") or "").strip(),
                    raw_payload=raw.get("raw") if isinstance(raw.get("raw"), dict) else raw,
                    community_name=str(raw.get("communityName") or "").strip(),
                    area_sqm=area_sqm,
                )
            )

        total_pages = _to_int(data.get("totalPages"))
        has_next = bool(data.get("hasNext"))

        return PageResult(
            items=items,
            page=page,
            total_pages=total_pages,
            has_next=has_next,
            source_url=str(data.get("currentUrl") or url),
            extractor=str(data.get("extractor") or "unknown"),
            skipped_cross_city=skipped_cross_city,
        )

    def fetch_detail(self, item_id: str, url: str) -> RawAuctionDetail:
        target_url = _normalize_jd_item_url(url, item_id=item_id) or build_jd_item_url(item_id)
        script = _build_jd_detail_script(
            task_space=self.config.task_space,
            url=target_url,
            page_timeout=self.config.page_timeout_seconds,
        )
        data = self._run_ego_script(script)
        current_url = str(data.get("currentUrl") or target_url)
        url_id_match = re.search(r"paimai\.jd\.com/(\d+)", current_url)
        if url_id_match and item_id.isdigit() and url_id_match.group(1) != item_id:
            raise ProviderError(
                f"京东详情页返回了不匹配的标的 URL（期望 {item_id}，实际 {current_url}），疑似页面尚未完成切换"
            )
        bid_count = _to_int(data.get("bidCount"))
        title = str(data.get("title") or "").strip()
        notice_text = str(data.get("noticeText") or "").strip()
        survey_text = str(data.get("surveyText") or "").strip()
        area_sqm = _parse_optional_area(data.get("areaSqm")) or extract_area_sqm(
            title,
            f"{notice_text}\n{survey_text}",
        )

        detail_status = normalize_status(str(data.get("status") or ""), bid_count=bid_count)
        initial_price = parse_price_yuan(data.get("initialPrice"))
        current_price = parse_price_yuan(data.get("currentPrice"))
        if detail_status == "upcoming" and initial_price is not None:
            current_price = initial_price
        ref_price = initial_price or current_price
        head_consult = parse_price_yuan(data.get("consultPrice"))
        if head_consult is not None and ref_price is not None and ref_price > 0:
            min_ratio = 0.5 if initial_price is not None else 0.25
            if head_consult < ref_price * min_ratio or head_consult > ref_price * 10.0:
                head_consult = None
        consult_price = head_consult or extract_consult_price(
            f"{notice_text}\n{survey_text}",
            reference_price=ref_price,
        )

        return RawAuctionDetail(
            platform=self.platform,
            item_id=item_id,
            url=str(data.get("currentUrl") or target_url),
            title=title,
            status=detail_status,
            current_price=current_price,
            initial_price=initial_price,
            consult_price=consult_price,
            deposit_price=parse_price_yuan(data.get("depositPrice")),
            bid_count=bid_count,
            apply_count=_to_int(data.get("applyCount")),
            watch_count=_to_int(data.get("watchCount")),
            court_name=(
                lambda c: c if (c and len(c) <= 40 and not any(bad in c for bad in ("。", "，", "；", "保证金", "竞拍活动"))) else ""
            )(str(data.get("courtName") or "").strip()),
            address=str(data.get("address") or "").strip(),
            area_sqm=area_sqm,
            notice_text=notice_text,
            survey_text=survey_text,
            raw_payload=data,
        )
