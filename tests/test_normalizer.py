from __future__ import annotations

import unittest

from fph.normalizer import (
    ACTIVE_STATUSES,
    TERMINAL_STATUSES,
    classify_property_type,
    extract_area_sqm,
    extract_consult_price,
    extract_consult_price_from_raw,
    extract_district,
    extract_risk_tags,
    infer_city_from_text,
    normalize_address_for_key,
    normalize_datetime,
    normalize_status,
    parse_price_yuan,
    parse_property_info,
)


class NormalizerTest(unittest.TestCase):
    def test_same_property_across_rounds_shares_property_key(self) -> None:
        r1 = parse_property_info(
            item_id="10001",
            title="【一拍】福建省福州市仓山区临江街道梅坞路57号聚龙明珠二期8#楼101室房产（详见评估报告）",
            province="福建",
            city="福州",
        )
        r2 = parse_property_info(
            item_id="10002",
            title="（二拍）福州市仓山区临江街道梅坞路57号聚龙明珠二期8幢101室不动产（按现状拍卖）",
            province="福建",
            city="福州",
        )
        self.assertEqual(r1.property_key, r2.property_key)
        self.assertEqual(r1.district, "仓山区")
        self.assertEqual(r1.property_type, "residential")

    def test_fuzhou_and_longyan_districts(self) -> None:
        self.assertEqual(extract_district("福州市鼓楼区五四路某小区101室", city="福州"), "鼓楼区")
        self.assertEqual(extract_district("福清市音西街道清昌大道某住宅", city="福州"), "福清市")
        self.assertEqual(extract_district("龙岩市新罗区西陂街道华莲社区某花园", city="龙岩"), "新罗区")
        self.assertEqual(extract_district("福建省龙岩市上杭县临江镇某室", city="龙岩"), "上杭县")

    def test_property_type_classification(self) -> None:
        self.assertEqual(
            classify_property_type("龙岩市新罗区某花园地下一层31号车位", category_hint="50025969"),
            "parking",
        )
        self.assertEqual(
            classify_property_type("福州市鼓楼区某小区3幢501室及地下一层车位", category_hint="50025969"),
            "residential",
        )
        self.assertEqual(
            classify_property_type("福州市台江区万达广场一层108号商铺", category_hint="50025969"),
            "commercial",
        )
        self.assertEqual(
            classify_property_type("龙岩市永定区工业园厂房及仓库", category_hint="50025969"),
            "industrial",
        )
        # Real-world Fuzhou edge cases
        self.assertEqual(
            classify_property_type(
                "福州市台江区茶亭街道八一七中路与工业路北侧交叉处君临盛世茶亭地块九2#楼3205单元",
                category_hint="12728",
            ),
            "residential",
        )
        self.assertEqual(
            classify_property_type(
                "仓山区盖山镇竹榄路以西清逸华庭11#楼1层11商业服务网点（兼容餐饮）",
                category_hint="12728",
            ),
            "commercial",
        )
        self.assertEqual(
            classify_property_type(
                "福州市马尾区亭江镇信通观澜商务中心30#楼1层01复式办公、05复式办公的房产",
                category_hint="12728",
            ),
            "commercial",
        )
        self.assertEqual(
            classify_property_type(
                "闽清县梅城镇解放大街（阳光城）5号楼自然层五层商业",
                category_hint="50025969",
            ),
            "commercial",
        )
        self.assertEqual(
            classify_property_type(
                "位于福州市鼓楼区武夷中心第十二层西侧办公用房及地下层40车位",
                category_hint="50025969",
            ),
            "commercial",
        )
        self.assertEqual(
            classify_property_type(
                "连江县凤城镇文山南路469号凤山商住楼1#-3#3号店、4号",
                category_hint="50025969",
            ),
            "commercial",
        )
        self.assertEqual(
            classify_property_type("钟馗摆件", category_hint="50025969"),
            "other",
        )
        self.assertEqual(
            classify_property_type("十二生肖把玩", category_hint="50025969"),
            "other",
        )
        self.assertEqual(
            classify_property_type("存放于罗源雄丰纸业有限公司厂房内的12070件白板纸", category_hint="50025969"),
            "other",
        )
        self.assertEqual(
            classify_property_type(
                "福州市鼓楼区五凤街道西二环路158号金泉公寓12#楼102单元、1层13附属间",
                category_hint="12728",
            ),
            "residential",
        )
        self.assertEqual(
            classify_property_type(
                "福州市晋安区鼓山镇远东路230号远洋农贸市场商住楼5#楼703单元",
                category_hint="12728",
            ),
            "residential",
        )
        self.assertEqual(
            classify_property_type(
                "福州市鼓楼区东街街道横锦巷25号3座501单元及C4#车库",
                category_hint="12728",
            ),
            "residential",
        )
        self.assertEqual(
            classify_property_type(
                "福州市仓山区金山街道金桔路826号金山湾（公园道",
                category_hint="50025969",
            ),
            "residential",
        )
        self.assertEqual(
            classify_property_type(
                "福州市某大楼房产",
                category_hint="12728",
                purpose_hint="商业",
            ),
            "commercial",
        )
        self.assertEqual(
            classify_property_type(
                "福州市鼓楼区某大楼12层房产",
                detail_text="标的物规划用途：办公",
                category_hint="50025969",
            ),
            "commercial",
        )

    def test_area_and_risk_extraction_from_notice(self) -> None:
        notice = (
            "标的物宗地面积5000平方米，其中房屋建筑面积：128.56平方米。"
            "特别提醒：本标的目前有人居住，法院不负责腾退，买卖双方一切税费均由买受人承担，"
            "且欠缴物业费约1.2万元由买受人承担。"
        )
        info = parse_property_info(
            item_id="20001",
            title="龙岩市新罗区龙腾路某某花园5幢1202室的50%产权份额",
            province="福建",
            city="龙岩",
            notice_text=notice,
        )
        self.assertEqual(info.area_sqm, 128.56)
        self.assertTrue(info.is_partial_share)
        self.assertEqual(info.risk_level, "high")
        self.assertIn("不交吉/不腾退", info.risk_tags)
        self.assertIn("有人占用", info.risk_tags)
        self.assertIn("买受人全额担税", info.risk_tags)
        self.assertIn("欠费风险", info.risk_tags)
        self.assertIn("部分产权", info.risk_tags)

    def test_area_ignores_land_area(self) -> None:
        self.assertEqual(extract_area_sqm("某小区住宅", "宗地面积20000㎡，建筑面积96.4㎡"), 96.4)

    def test_price_and_datetime_parsing(self) -> None:
        self.assertEqual(parse_price_yuan("¥119.05万"), 1_190_500.0)
        self.assertEqual(parse_price_yuan("1.2亿"), 120_000_000.0)
        self.assertEqual(parse_price_yuan("524,528元"), 524_528.0)
        self.assertEqual(normalize_datetime("11月19日18:00", reference_year=2026), "2026-11-19 18:00:00")
        self.assertTrue(normalize_datetime(1763546400000).startswith("2025-11-"))

    def test_status_constants_and_revocation_normalization(self) -> None:
        self.assertEqual(TERMINAL_STATUSES, ("sold", "failed", "withdrawn", "suspended"))
        self.assertEqual(ACTIVE_STATUSES, ("ongoing", "upcoming"))
        for raw in ("revocation", "REVOCATION", "revoked", "cancel", "cancelled", "撤拍", "已撤拍", "拍卖撤拍"):
            self.assertEqual(normalize_status(raw), "withdrawn", msg=f"failed for {raw!r}")
        self.assertEqual(normalize_status("doing"), "ongoing")
        self.assertEqual(normalize_status("todo"), "upcoming")
        self.assertEqual(normalize_status("done"), "sold")
        self.assertEqual(normalize_status("failure"), "failed")
        self.assertEqual(normalize_status("break"), "suspended")
        self.assertEqual(normalize_status("ended", bid_count=2), "sold")
        self.assertEqual(normalize_status("ended", bid_count=0), "failed")
        self.assertEqual(normalize_status("ended"), "ended")

    def test_risk_tags_exclude_illegal_construction_rule(self) -> None:
        tags, level = extract_risk_tags(
            "某小区住宅",
            "是否存在违章建筑、违法建筑、搭建物、改建或需自行拆除情形请自行核实。",
        )
        self.assertNotIn("违建/搭建", tags)
        self.assertEqual(tags, [])
        self.assertEqual(level, "low")

    def test_parking_classified_from_detail_planned_purpose_even_after_long_notice(self) -> None:
        long_notice = "拍卖公告正文\n" + ("条款内容说明。" * 250)
        survey_text = (
            "标的物状况\t规划用途\t城镇住宅用地（车位）/车位\n"
            "建筑面积\t39.22㎡\n"
            "总层数/层次\t共36层/第-2层\n"
        )
        ptype = classify_property_type(
            "龙岩市新罗区西陂街道龙腾中路582号龙岩国贸天琴湾（2013拍-30地块）C464",
            detail_text=f"{long_notice}\n{survey_text}",
            category_hint="50025969",
        )
        self.assertEqual(ptype, "parking")

    def test_consult_price_zero_filtering_raw_and_notice_extraction(self) -> None:
        # 1. Zero/non-positive prices normalize to None by default
        self.assertIsNone(parse_price_yuan(0))
        self.assertIsNone(parse_price_yuan(0.0))
        self.assertIsNone(parse_price_yuan("0"))
        self.assertIsNone(parse_price_yuan("0.00万"))
        self.assertEqual(parse_price_yuan(0, allow_zero=True), 0.0)

        # 2. Structured raw_json fallback (Taobao consultPrice=0 -> marketPrice>0)
        self.assertEqual(
            extract_consult_price_from_raw({"consultPrice": 0, "marketPrice": 1061084.72}),
            1061084.72,
        )
        self.assertEqual(
            extract_consult_price_from_raw('{"data": {"assessmentPrice": 0, "marketPrice": 1500000}}'),
            1500000.0,
        )
        self.assertIsNone(extract_consult_price_from_raw({"data": {"assessmentPrice": 0}}))

        # 3. Notice / survey text extraction for judicial inquiry/valuation tables
        self.assertEqual(
            extract_consult_price("网络询价基准日\t2026年10月26日\n\t网络询价总价\t1883149.25元", reference_price=1320000),
            1883149.25,
        )
        self.assertEqual(
            extract_consult_price("税务询价总价\t1522395元", reference_price=1070000),
            1522395.0,
        )
        self.assertEqual(
            extract_consult_price("标的物估值\t标的评估总价\t1061084.72元", reference_price=750000),
            1061084.72,
        )
        self.assertEqual(
            extract_consult_price("标的询价总价\t2715493.97元", reference_price=1910000),
            2715493.97,
        )
        self.assertEqual(
            extract_consult_price("询价价格：70.521605万元，起拍价：40万元", reference_price=400000),
            705216.05,
        )
        # Out-of-range noisy text price (e.g. polluted 70.5w vs 238w initial price) is rejected
        self.assertIsNone(
            extract_consult_price("询价价格：70.521605万元", reference_price=2380000)
        )

    def test_infer_city_and_bare_city_district_prefix_normalization(self) -> None:
        self.assertEqual(
            infer_city_from_text(
                "龙岩新罗区曹溪街道双龙路1号（龙岩万达广场D区）D2幢601的房产。",
                fallback_city="福州",
            ),
            "龙岩",
        )
        self.assertEqual(
            infer_city_from_text(
                "武平县平川街道城南村草鞋坡坑3层304室（北大园）",
                fallback_city="福州",
            ),
            "龙岩",
        )
        self.assertEqual(
            infer_city_from_text("福州市仓山区金山街道某花园3幢101室", fallback_city="龙岩"),
            "福州",
        )
        # No city signal falls back cleanly
        self.assertEqual(infer_city_from_text("高新区某路10号3幢201室", fallback_city="福州"), "福州")
        # Cross-province duplicate district ('南京市鼓楼区') must NOT be misclassified as 福州
        self.assertEqual(infer_city_from_text("江苏省南京市鼓楼区某路8号", fallback_city="龙岩"), "龙岩")
        self.assertEqual(infer_city_from_text("福建省厦门市思明区某小区1幢101", fallback_city="福州"), "福州")
        # Known county-level cities with leading words & common '市' phrases must still infer accurately
        self.assertEqual(infer_city_from_text("位于福清市音西街道某小区2幢301室", fallback_city="龙岩"), "福州")
        self.assertEqual(infer_city_from_text("福建省漳平市菁城街道某花园1幢101室", fallback_city="福州"), "龙岩")
        self.assertEqual(infer_city_from_text("武平县农贸市场旁3层304室", fallback_city="福州"), "龙岩")
        self.assertEqual(infer_city_from_text("新罗区市中心花园5幢601室", fallback_city="福州"), "龙岩")
        self.assertEqual(infer_city_from_text("连江县市民广场旁8幢202室", fallback_city="龙岩"), "福州")
        self.assertEqual(infer_city_from_text("鼓楼区市政府宿舍3幢501室", fallback_city="龙岩"), "福州")
        # Consult price with 人民币 prefix
        self.assertEqual(
            extract_consult_price("评估价：人民币1883149.25元", reference_price=1320000),
            1883149.25,
        )

        # Bare city + district ('龙岩新罗区...') and '龙岩市新罗区...' normalize to the same key
        a1 = normalize_address_for_key(
            "龙岩新罗区曹溪街道双龙路1号（龙岩万达广场D区）D2幢601的房产。",
            province="福建",
            city="龙岩",
        )
        a2 = normalize_address_for_key(
            "龙岩市新罗区曹溪街道双龙路1号（龙岩万达广场D区）D2幢601的房产。",
            province="福建",
            city="龙岩",
        )
        self.assertEqual(a1, a2)
        self.assertTrue(a1.startswith("新罗区"))


if __name__ == "__main__":
    unittest.main()
