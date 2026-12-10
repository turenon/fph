from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone, timedelta
from typing import Any

from fph.models import ParsedPropertyInfo

CN_TZ = timezone(timedelta(hours=8))

VALID_PROPERTY_TYPES: tuple[str, ...] = (
    "residential",
    "commercial",
    "parking",
    "industrial",
    "land",
    "other",
)

TERMINAL_STATUSES: tuple[str, ...] = ("sold", "failed", "withdrawn", "suspended")
ACTIVE_STATUSES: tuple[str, ...] = ("ongoing", "upcoming")

CITY_DISTRICTS: dict[str, tuple[str, ...]] = {
    "福州": (
        "鼓楼区",
        "台江区",
        "仓山区",
        "晋安区",
        "马尾区",
        "长乐区",
        "闽侯县",
        "连江县",
        "罗源县",
        "闽清县",
        "永泰县",
        "福清市",
        "平潭县",
        "平潭综合实验区",
        "高新区",
    ),
    "龙岩": (
        "新罗区",
        "永定区",
        "长汀县",
        "上杭县",
        "武平县",
        "连城县",
        "漳平市",
    ),
}

_GENERIC_DISTRICT_NAMES: frozenset[str] = frozenset({"高新区"})
_KNOWN_DISTRICT_CITIES: frozenset[str] = frozenset(
    dist for districts in CITY_DISTRICTS.values() for dist in districts if dist.endswith("市")
)
_OTHER_CITY_RE = re.compile(
    r"([\u4e00-\u9fa5]{2,4}市)(?![场民政委府中内区级立属标值价盈净销占面容井侩斤尺寸亩])"
)
_NON_CITY_PREFIX_CHARS: frozenset[str] = frozenset("区县镇乡街道路径村")
_NON_CITY_SUFFIXES: tuple[str, ...] = (
    "超市", "夜市", "集市", "菜市", "门市", "花市", "车市", "楼市", "房市",
    "股市", "债市", "黑市", "城市", "都市", "全市", "本市", "外市", "闹市",
)


def infer_city_from_text(text: str, *, fallback_city: str = "") -> str:
    """Infer a known city name from address/title text when it unambiguously points to one.

    Returns ``fallback_city`` unchanged when text has no clear city/district signal,
    mentions an unconfigured prefecture city (e.g. '南京市鼓楼区'), or mentions
    multiple known cities.
    """
    raw = (text or "").strip()
    if not raw:
        return fallback_city

    explicit_hits: set[str] = set()
    for city, districts in CITY_DISTRICTS.items():
        if (
            f"{city}市" in raw
            or f"福建省{city}" in raw
            or f"福建{city}" in raw
        ):
            explicit_hits.add(city)
            continue
        for dist in districts:
            if dist in _GENERIC_DISTRICT_NAMES:
                continue
            if f"{city}{dist}" in raw:
                explicit_hits.add(city)
                break

    if len(explicit_hits) == 1:
        return next(iter(explicit_hits))
    if len(explicit_hits) > 1:
        return fallback_city

    # Guard against cross-province duplicate district names (e.g. '南京市鼓楼区'):
    # if text explicitly mentions another city not in CITY_DISTRICTS, do not guess by district.
    known_city_tokens = {f"{c}市" for c in CITY_DISTRICTS} | _KNOWN_DISTRICT_CITIES
    for m in _OTHER_CITY_RE.finditer(raw):
        token = m.group(1)
        if any(token.endswith(k) for k in known_city_tokens):
            continue
        if len(token) >= 2 and token[-2] in _NON_CITY_PREFIX_CHARS:
            continue
        if token.endswith(_NON_CITY_SUFFIXES):
            continue
        return fallback_city

    district_hits: set[str] = set()
    for city, districts in CITY_DISTRICTS.items():
        for dist in districts:
            if dist in _GENERIC_DISTRICT_NAMES:
                continue
            if dist in raw:
                district_hits.add(city)
                break

    if len(district_hits) == 1:
        return next(iter(district_hits))
    return fallback_city

STAGE_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("变卖", ("变卖", "【变卖】", "（变卖）")),
    ("二拍", ("二拍", "第二次拍卖", "第2次拍卖", "【二拍】", "（二拍）")),
    ("一拍", ("一拍", "第一次拍卖", "第1次拍卖", "【一拍】", "（一拍）")),
    ("重新拍卖", ("重新拍卖", "重拍")),
]

RISK_RULES: list[tuple[str, str, str]] = [
    # (tag, severity, regex)
    ("不交吉/不腾退", "high", r"(不负责腾退|不予清场|不交吉|自行腾退|现状交付.{0,12}不负责清空|法院不负责清场)"),
    ("有人占用", "high", r"(有人居住|有人占用|被执行人.{0,8}居住|案外人.{0,8}占用|未腾空|尚未腾空)"),
    ("带租约", "high", r"(带租拍卖|有租赁|存在租赁|租赁合同.{0,12}(有效|未到期)|买卖不破租赁|承租人)"),
    ("部分产权", "high", r"(产权份额|共有份额|占\s*\d+(?:\.\d+)?%\s*(?:产权|份额)|(?:二分之一|三分之一|四分之一|1/2|1/3|1/4|50%|25%)\s*(?:产权|份额))"),
    ("无证/产权瑕疵", "high", r"(无房产证|无不动产权证|未办理产权证|未取得产权证|小产权|无法办理过户|权属瑕疵)"),
    ("非正常死亡/凶宅", "high", r"(非正常死亡|自杀|他杀|凶宅|命案)"),
    ("买受人全额担税", "medium", r"(一切税费.{0,10}买受人|全部税费.{0,10}买受人|买卖双方.{0,8}税费.{0,10}均由买受人|税费均由买受人承担)"),
    ("欠费风险", "medium", r"(欠缴.{0,10}(物业|水电|燃气|取暖)|物业费.{0,10}买受人承担|拖欠物业费)"),
    ("划拨土地", "medium", r"(划拨土地|土地性质.{0,6}划拨|需补缴土地出让金)"),
    ("有户口风险", "low", r"(户口.{0,12}不负责迁出|户籍.{0,12}自行解决)"),
]

TITLE_NOISE_PATTERNS = [
    r"[【\[\(（]\s*(?:一拍|二拍|三拍|变卖|重新拍卖|破|破产|涉刑|不限购|可贷款|捡漏|急售|降价|精选)[^】\]\)）]*[】\]\)）]",
    r"[（\(][^（）\(\)]*(?:详见评估报告|含室内|不含室内|按现状|现状拍卖|含家具|不含家具|附带|一拍|二拍|变卖)[^（）\(\)]*[）\)]",
    r"(?:关于拍卖|公开拍卖|司法拍卖|拍卖|变卖|位于|坐落于|坐落|标的物[:：]?)",
    r"(?:不动产(?:权)?|房产(?:一套|1套)?|房屋(?:一套|1套)?|住宅(?:一套|1套)?|房地产(?:一宗|一套)?)(?:的)?$",
    r"不动产单元号[:：]?\s*[A-Za-z0-9]+",
    r"不动产权证号[:：]?\s*[^\s，,。]+",
]

COMMUNITY_RE = re.compile(
    r"([\u4e00-\u9fa5A-Za-z0-9·]{2,16}(?:小区|花园|家园|雅苑|锦园|公馆|御府|华府|学府|名城|新城|广场|大厦|别墅|尚书院|世家|首府|府邸|茗居|豪庭|国际城|印象|中心|一期|二期|三期|四期|苑|庭|轩|阁|湾|郡|府|城|村))"
)

BUILDING_AREA_PATTERNS = [
    re.compile(r"建筑面积[：:约为\s]*([0-9]+(?:\.[0-9]+)?)\s*(?:平方米|平米|㎡|m²|m2)", re.IGNORECASE),
    re.compile(r"房屋面积[：:约为\s]*([0-9]+(?:\.[0-9]+)?)\s*(?:平方米|平米|㎡|m²|m2)", re.IGNORECASE),
    re.compile(r"套内(?:建筑)?面积[：:约为\s]*([0-9]+(?:\.[0-9]+)?)\s*(?:平方米|平米|㎡|m²|m2)", re.IGNORECASE),
    re.compile(r"(?<!土地)(?<!占地)(?<!宗地)面积[：:约为\s]*([0-9]+(?:\.[0-9]+)?)\s*(?:平方米|平米|㎡|m²|m2)", re.IGNORECASE),
]

OWNERSHIP_SHARE_RE = re.compile(
    r"((?:\d+(?:\.\d+)?%|\d+/\d+|二分之一|三分之一|四分之一|三分之二|四分之三)\s*(?:的)?(?:产权|份额|所有权))"
)


def parse_price_yuan(value: str | int | float | None, *, allow_zero: bool = False) -> float | None:
    """Parse Taobao/JD price text (e.g. '¥119.05万', '1.2亿', 524528) into yuan.

    By default returns None for non-positive values (<= 0), because platforms
    commonly emit 0 when assessment/consult price is absent.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        val = float(value)
        if not math.isfinite(val):
            return None
        if val < 0 or (not allow_zero and val <= 0):
            return None
        return round(val, 2)

    text = str(value).strip().replace(",", "").replace("￥", "").replace("¥", "").replace("元", "")
    if not text:
        return None

    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(亿|万)?", text)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2)
    if unit == "亿":
        val = round(num * 100_000_000, 2)
    elif unit == "万":
        val = round(num * 10_000, 2)
    else:
        val = round(num, 2)
    if not math.isfinite(val) or val < 0 or (not allow_zero and val <= 0):
        return None
    return val


_CONSULT_PRICE_PRIMARY_RE = re.compile(
    r"(?:网络询价总价|税务询价总价|定向询价总价|标的评估总价|标的询价总价|评估总价|询价总价|议价总价|处置参考价)"
    r"[：:\s\t]*(?:人民币|[¥￥])?\s*([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:万元|万|亿元|亿|元)?)"
)

_CONSULT_PRICE_SECONDARY_RE = re.compile(
    r"(?:评估价|市场价|询价价格|询价结果)"
    r"[：:\s\t]*(?:人民币|[¥￥])?\s*([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:万元|万|亿元|亿|元)?)"
)


def extract_consult_price_from_raw(raw_payload: Any) -> float | None:
    """Extract positive consult/assessment/market price from structured raw_json payload."""
    if raw_payload is None:
        return None
    obj: Any = raw_payload
    if isinstance(raw_payload, str):
        stripped = raw_payload.strip()
        if not stripped:
            return None
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            return None
    if not isinstance(obj, dict):
        return None

    containers: list[dict[str, Any]] = [obj]
    for nested_key in ("data", "realtimeInfo"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            containers.append(nested)

    for container in containers:
        for key in ("consultPrice", "assessmentPrice", "marketPrice", "assessPrice"):
            val = parse_price_yuan(container.get(key))
            if val is not None and val > 0:
                return val
    return None


def extract_consult_price(text: str, *, reference_price: float | None = None) -> float | None:
    """Extract assessment/inquiry total price from auction notice or survey text."""
    if not text:
        return None

    ref = reference_price if (reference_price is not None and reference_price > 0) else None
    for pattern in (_CONSULT_PRICE_PRIMARY_RE, _CONSULT_PRICE_SECONDARY_RE):
        for m in pattern.finditer(text):
            val = parse_price_yuan(m.group(1))
            if val is None or val <= 0:
                continue
            if ref is not None and (val < ref * 0.5 or val > ref * 10.0):
                continue
            return val
    return None


def normalize_datetime(value: str | int | float | None, reference_year: int | None = None) -> str | None:
    """Normalize timestamps (ms/s epoch) or Chinese date strings into 'YYYY-MM-DD HH:MM:SS'."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            return None
        if ts > 10_000_000_000:
            ts = ts / 1000.0
        return datetime.fromtimestamp(ts, tz=CN_TZ).strftime("%Y-%m-%d %H:%M:%S")

    text = str(value).strip()
    if not text:
        return None

    if text.isdigit():
        return normalize_datetime(int(text), reference_year=reference_year)

    # YYYY-MM-DD HH:MM(:SS) or YYYY/MM/DD HH:MM(:SS)
    m = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})[日\sT]+(\d{1,2}):(\d{2})(?::(\d{2}))?", text)
    if m:
        y, mo, d, h, mi, s = (int(x) if x is not None else 0 for x in m.groups())
        return f"{y:04d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}"

    # MM月DD日 HH:MM
    m = re.search(r"(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})(?::(\d{2}))?", text)
    if m:
        year = reference_year or datetime.now(CN_TZ).year
        mo, d, h, mi, s = (int(x) if x is not None else 0 for x in m.groups())
        return f"{year:04d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}"

    return text


def normalize_stage(stage_hint: str = "", title: str = "") -> str:
    combined = f"{stage_hint} {title}"
    for canonical, keywords in STAGE_PATTERNS:
        if any(k in combined for k in keywords):
            return canonical
    return "未知"


def normalize_status(status_hint: str = "", bid_count: int | None = None) -> str:
    s = (status_hint or "").strip().lower()
    if s in {"upcoming", "todo", "0", "即将开始", "即将开拍", "预告中"}:
        return "upcoming"
    if s in {"ongoing", "doing", "1", "正在进行", "进行中", "竞拍中", "拍卖中"}:
        return "ongoing"
    if s in {"sold", "done", "成交", "已成交", "拍卖成交", "变卖成交", "竞价成功"}:
        return "sold"
    if s in {"failed", "failure", "流拍", "已流拍", "无人出价", "流标"}:
        return "failed"
    if s in {
        "withdrawn",
        "revoke",
        "revocation",
        "revoked",
        "cancel",
        "cancelled",
        "撤回",
        "已撤回",
        "撤销",
        "撤拍",
        "已撤拍",
        "已下架",
        "下架",
    }:
        return "withdrawn"
    if s in {"suspended", "break", "中止", "已中止", "暂缓", "已暂缓", "暂停", "已暂停"}:
        return "suspended"
    if s in {"ended", "2", "已结束", "结束"}:
        if bid_count is not None:
            return "sold" if bid_count > 0 else "failed"
        return "ended"
    if "成交" in s or "竞价成功" in s:
        return "sold"
    if "流拍" in s or "流标" in s:
        return "failed"
    if "撤回" in s or "撤销" in s or "撤拍" in s or "下架" in s:
        return "withdrawn"
    if "中止" in s or "暂缓" in s or "暂停" in s:
        return "suspended"
    if "即将" in s or "预告" in s:
        return "upcoming"
    if "进行" in s or "拍卖中" in s:
        return "ongoing"
    return "unknown"


def extract_district(text: str, city: str = "", explicit_district: str = "") -> str:
    if explicit_district:
        return explicit_district.strip()

    city_clean = city.replace("市", "").strip()
    if city_clean in CITY_DISTRICTS:
        for dist in CITY_DISTRICTS[city_clean]:
            short = dist.rstrip("区县市")
            if dist in text or (len(short) >= 2 and short in text):
                return dist

    m = re.search(r"([\u4e00-\u9fa5]{2,5}(?:区|县|市))", text)
    if m:
        candidate = m.group(1)
        if candidate not in {"福建省", "福州市", "龙岩市", "拍卖市"}:
            return candidate
    return ""


def classify_property_type(
    title: str,
    detail_text: str = "",
    category_hint: str = "",
    purpose_hint: str = "",
) -> str:
    """Classify asset type accurately so non-residential items don't pollute residential stats."""
    t = (title or "").strip()
    p = (purpose_hint or "").strip()
    combined = f"{t} {detail_text[:600]}"

    # 1. Explicit non-residential structured purpose (e.g. JD houseAttributes.housePurpose)
    if p and "住宅" not in p:
        if re.search(r"(车位|车库|泊位|储藏室|杂物间)", p):
            return "parking"
        if re.search(r"(工业|厂房|仓库|车间|生产)", p):
            return "industrial"
        if re.search(r"(土地|宗地|林地|农用地|耕地)", p):
            return "land"
        if re.search(r"(商业|商铺|办公|写字楼|酒店|宾馆|商场|商办|金融|餐饮|旅馆|营业)", p):
            return "commercial"

    # Pure parking / storage (exclude residential unit that merely includes an accessory parking spot)
    has_residential_unit = bool(re.search(r"(\d+室|\d+单元|\d+户|住宅|别墅|公寓|商品房|复式(?!办公)|跃层)", t))
    has_real_estate_cue = has_residential_unit or bool(
        re.search(
            r"(房产|不动产|房屋|房地产|楼|幢|栋|座|层|花园|小区|新村|苑|大厦|广场|中心|公馆|家园|山庄|湾|郡|府|庭|轩|阁|商铺|店面|车位|车库|厂房|车间|仓库|土地|宗地)",
            t,
        )
    )

    # 2. Non-real-estate movables/intangible assets mixed into category list
    if not has_residential_unit and re.search(
        r"(摆件|把玩|玉石|字画|手串|白板纸|纸张|存货|物资|机器设备|机械设备|车辆|机动车|轿车|客车|货车|股权|债权|商标|专利)",
        t,
    ):
        return "other"

    # 3. Industrial assets (avoid false positive on street names like '工业路')
    if (
        re.search(r"(厂房|仓库|车间|生产用房|工业用地|工业用房|工业厂房|工业房地产|工业地产|工业物业|工业园区?)", t)
        and "住宅" not in t
    ):
        return "industrial"

    # 4. Land
    if re.search(r"(土地使用权|宗地|林地|农用地|耕地|宅基地)", t) and not has_residential_unit:
        return "land"

    # 5. Commercial / office assets (checked before parking and category_hint fallback)
    commercial_title_re = (
        r"(商铺|店面|铺面|门面|底商|商业服务网点|商业网点|商业用房|商业裙房|商业房产|"
        r"营业房|写字楼|办公楼|办公室|办公用房|复式办公|商务办公|商办|酒店|宾馆|商场|摊位|"
        r"(?:一|二|三|四|五|六|七|八|九|十|负一|地下一|\d+)[层楼]商业(?!街|广场|中心)|"
        r"\d+号店(?!附近|旁))"
    )
    if re.search(commercial_title_re, t) and "住宅" not in t:
        return "commercial"

    # 6. Pure parking / storage
    if not has_residential_unit and re.search(r"(车位|车库|泊位|储藏室|杂物间|地下室)", t):
        return "parking"

    # 7. Explicit non-residential planned purpose in detail text (search beyond first 1000 chars so survey_text after notice_text is covered)
    if detail_text and not has_residential_unit and "住宅" not in t:
        snippet = detail_text[:20000]
        purpose_label = r"(?:房屋用途|规划用途|设计用途|标的物用途|用途)"
        if re.search(rf"{purpose_label}[：:\s]+[^\n]{{0,40}}(?:车位|车库|泊位|储藏室|杂物间)", snippet):
            return "parking"
        if re.search(rf"{purpose_label}[：:\s]+[^\n]{{0,40}}(?:工业|厂房|仓储|车间)", snippet):
            return "industrial"
        if re.search(rf"{purpose_label}[：:\s]+[^\n]{{0,40}}(?:商业|商铺|办公|写字楼|商办|非住宅)", snippet):
            return "commercial"

    # 8. Residential unit / residential category fallback
    if has_residential_unit or "住宅" in combined or "住宅" in p:
        return "residential"
    if has_real_estate_cue and category_hint in {"50025969", "12728", "住宅用房"}:
        return "residential"

    if re.search(r"(商铺|商业服务网点|商业用房|商业|办公|写字楼|营业房)", combined):
        return "commercial"

    return "other"


def extract_ownership_share(title: str, detail_text: str = "") -> tuple[bool, str]:
    combined = f"{title} {detail_text[:1000]}"
    m = OWNERSHIP_SHARE_RE.search(combined)
    if m:
        share = m.group(1).strip()
        if not share.startswith("100%"):
            return True, share
    if "部分产权" in combined or "按份共有" in combined:
        return True, "部分产权"
    return False, "100%"


def extract_area_sqm(title: str, detail_text: str = "", explicit_area: float | None = None) -> float | None:
    if explicit_area is not None and 5.0 <= explicit_area <= 50_000.0:
        return round(float(explicit_area), 2)

    combined = f"{title}\n{detail_text}"
    for pattern in BUILDING_AREA_PATTERNS:
        m = pattern.search(combined)
        if m:
            val = float(m.group(1))
            if 5.0 <= val <= 50_000.0:
                return round(val, 2)
    return None


def extract_community_name(title: str, address: str = "") -> str:
    for text in (title, address):
        m = COMMUNITY_RE.search(text or "")
        if m:
            return m.group(1)
    return ""


def normalize_address_for_key(title: str, address: str = "", province: str = "", city: str = "") -> str:
    """Strip auction-round noise so 1st/2nd/sale rounds of the same unit share one key."""
    base = (address or title or "").strip()
    for pat in TITLE_NOISE_PATTERNS:
        base = re.sub(pat, "", base)

    # Full-width to half-width digits/letters & common separators
    trans = str.maketrans(
        "０１２３４５６７８９＃－—（）【】　",
        "0123456789#--()[] ",
    )
    base = base.translate(trans)

    # Normalize common Chinese building unit synonyms
    base = base.replace("号楼", "幢").replace("栋", "幢").replace("#楼", "幢").replace("#", "幢")
    base = re.sub(r"[\s,，。、;；:：'\"“”‘’]+", "", base)

    # Remove redundant province/city prefixes so '福建省福州市鼓楼区...' and '福州市鼓楼区...' match
    clean_prov = province.replace("省", "").strip()
    clean_city = city.replace("市", "").strip()
    for prefix in (
        f"{clean_prov}省{clean_city}市" if clean_prov and clean_city else "",
        f"{clean_prov}{clean_city}市" if clean_prov and clean_city else "",
        f"{clean_prov}省{clean_city}" if clean_prov and clean_city else "",
        f"{clean_prov}{clean_city}" if clean_prov and clean_city else "",
        f"{clean_city}市" if clean_city else "",
        f"{clean_prov}省" if clean_prov else "",
    ):
        if prefix and base.startswith(prefix):
            base = base[len(prefix) :]
            break

    # Also strip bare city name when immediately followed by one of its districts (e.g. '龙岩新罗区...')
    if clean_city and base.startswith(clean_city):
        rest = base[len(clean_city) :]
        for dist in CITY_DISTRICTS.get(clean_city, ()):
            if dist not in _GENERIC_DISTRICT_NAMES and rest.startswith(dist):
                base = rest
                break

    return base.lower()


def build_property_key(province: str, city: str, normalized_address: str, fallback_item_id: str) -> str:
    clean_prov = province.replace("省", "").strip()
    clean_city = city.replace("市", "").strip()
    seed = f"{clean_prov}|{clean_city}|{normalized_address}" if normalized_address else f"id|{fallback_item_id}"
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:20]


def extract_risk_tags(title: str, notice_text: str = "", survey_text: str = "") -> tuple[list[str], str]:
    combined = f"{title}\n{notice_text}\n{survey_text}"
    tags: list[str] = []
    max_rank = 0
    rank_map = {"low": 0, "medium": 1, "high": 2}

    for tag, severity, pattern in RISK_RULES:
        if re.search(pattern, combined):
            tags.append(tag)
            if rank_map[severity] > max_rank:
                max_rank = rank_map[severity]

    level = {0: "low", 1: "medium", 2: "high"}[max_rank]
    return tags, level


def parse_property_info(
    *,
    item_id: str,
    title: str,
    province: str = "",
    city: str = "",
    explicit_district: str = "",
    address: str = "",
    category_hint: str = "",
    purpose_hint: str = "",
    explicit_area: float | None = None,
    notice_text: str = "",
    survey_text: str = "",
) -> ParsedPropertyInfo:
    detail_text = f"{address}\n{notice_text}\n{survey_text}".strip()
    district = extract_district(f"{title} {address}", city=city, explicit_district=explicit_district)
    property_type = classify_property_type(
        title,
        detail_text=detail_text,
        category_hint=category_hint,
        purpose_hint=purpose_hint,
    )
    is_partial, share = extract_ownership_share(title, detail_text=detail_text)
    area_sqm = extract_area_sqm(title, detail_text=detail_text, explicit_area=explicit_area)
    community = extract_community_name(title, address=address)
    norm_addr = normalize_address_for_key(title, address=address, province=province, city=city)
    prop_key = build_property_key(province, city, norm_addr, fallback_item_id=item_id)
    risk_tags, risk_level = extract_risk_tags(title, notice_text=notice_text, survey_text=survey_text)

    if is_partial and "部分产权" not in risk_tags:
        risk_tags.append("部分产权")
        risk_level = "high"

    return ParsedPropertyInfo(
        property_key=prop_key,
        normalized_address=norm_addr,
        community_name=community,
        district=district,
        property_type=property_type,
        is_partial_share=is_partial,
        ownership_share=share,
        area_sqm=area_sqm,
        risk_tags=risk_tags,
        risk_level=risk_level,
    )
