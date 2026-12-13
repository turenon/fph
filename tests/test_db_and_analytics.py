from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from fph.analytics import export_dataset, find_bargain_candidates, get_market_summary
from fph.config import (
    VALID_AUCTION_STATUSES,
    ProviderConfig,
    load_config,
    normalize_statuses,
)
from fph.db import CN_TZ, AuctionDB, normalize_target_price, normalize_watch_note
from fph.models import RawAuctionDetail, RawAuctionItem, SyncSummary


class DbAndAnalyticsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test.db"
        self.db = AuctionDB(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmpdir.cleanup()

    def test_lifecycle_tracking_market_stats_and_bargains(self) -> None:
        # Property 1 (Fuzhou Gulou): Round 1 failed -> Round 2 sold
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="fz_101_r1",
                url="https://sf-item.taobao.com/sf_item/fz_101_r1.htm",
                title="【一拍】福州市鼓楼区五四路温泉花园3幢501室房产",
                province="福建",
                city="福州",
                stage="一拍",
                status="failed",
                initial_price=2_000_000,
                current_price=2_000_000,
                consult_price=2_500_000,
                bid_count=0,
                end_time="2026-10-15 10:00:00",
                category_hint="50025969",
            )
        )
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="fz_101_r2",
                url="https://sf-item.taobao.com/sf_item/fz_101_r2.htm",
                title="【二拍】福州市鼓楼区五四路温泉花园3#楼501室不动产（按现状拍卖）",
                province="福建",
                city="福州",
                stage="二拍",
                status="sold",
                initial_price=1_600_000,
                current_price=1_750_000,
                consult_price=2_500_000,
                bid_count=5,
                end_time="2026-11-10 10:00:00",
                category_hint="50025969",
            )
        )
        self.db.apply_detail(
            RawAuctionDetail(
                platform="taobao",
                item_id="fz_101_r2",
                url="https://sf-item.taobao.com/sf_item/fz_101_r2.htm",
                notice_text="标的物建筑面积100平方米，已腾空，按国家规定各自承担税费。",
            )
        )

        # Property 2 (Fuzhou Cangshan): Active bargain candidate (2nd round, 64% discount, low risk)
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="fz_202_r2",
                url="https://sf-item.taobao.com/sf_item/fz_202_r2.htm",
                title="【二拍】福州市仓山区金山大道橘园洲花园8幢902室",
                province="福建",
                city="福州",
                stage="二拍",
                status="upcoming",
                initial_price=1_280_000,
                current_price=1_280_000,
                consult_price=2_000_000,
                apply_count=0,
                bid_count=0,
                end_time="2026-11-28 10:00:00",
                category_hint="50025969",
            )
        )
        self.db.apply_detail(
            RawAuctionDetail(
                platform="taobao",
                item_id="fz_202_r2",
                url="https://sf-item.taobao.com/sf_item/fz_202_r2.htm",
                notice_text="房屋建筑面积98.5平方米，空置状态，法院负责腾退。",
            )
        )

        # Property 3 (Longyan Xinluo): Parking spot (must be excluded from residential stats & bargains)
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="ly_parking_1",
                url="https://sf-item.taobao.com/sf_item/ly_parking_1.htm",
                title="龙岩市新罗区某小区地下二层B08车位",
                province="福建",
                city="龙岩",
                stage="二拍",
                status="upcoming",
                initial_price=50_000,
                current_price=50_000,
                consult_price=100_000,
                category_hint="50025969",
            )
        )

        # Property 4 (Longyan Xinluo): Active residential but high risk (occupied + no eviction)
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="ly_303_r2",
                url="https://sf-item.taobao.com/sf_item/ly_303_r2.htm",
                title="【二拍】龙岩市新罗区人民路中央苏区花园2幢301室",
                province="福建",
                city="龙岩",
                stage="二拍",
                status="ongoing",
                initial_price=600_000,
                current_price=600_000,
                consult_price=1_000_000,
                apply_count=1,
                category_hint="50025969",
            )
        )
        self.db.apply_detail(
            RawAuctionDetail(
                platform="taobao",
                item_id="ly_303_r2",
                url="https://sf-item.taobao.com/sf_item/ly_303_r2.htm",
                notice_text="建筑面积120平方米，目前有人占用，法院不负责腾退。",
            )
        )

        # Verify market stats for Fuzhou
        fz_stats = get_market_summary(self.db, city="福州")
        self.assertEqual(len(fz_stats), 1)
        row = fz_stats[0]
        self.assertEqual(row["unique_properties"], 2)
        self.assertEqual(row["total_rounds"], 3)
        self.assertEqual(row["sold_count"], 1)
        self.assertEqual(row["failed_count"], 1)
        self.assertEqual(row["clearance_rate_pct"], 50.0)
        self.assertEqual(row["avg_sold_discount"], 0.7)
        self.assertEqual(row["avg_sold_unit_price"], 17500.0)

        # Verify bargains exclude parking and high-risk items by default (max_risk_level='medium')
        bargains = find_bargain_candidates(self.db, max_discount=0.75, max_risk_level="medium")
        self.assertEqual(len(bargains), 1)
        self.assertEqual(bargains[0]["district"], "仓山区")
        self.assertEqual(bargains[0]["area_sqm"], 98.5)

        # Including high risk returns Longyan item too, still excluding parking
        bargains_all = find_bargain_candidates(self.db, max_discount=0.75, max_risk_level="high")
        self.assertEqual(len(bargains_all), 2)

        # Verify CSV (UTF-8-BOM) and JSON exports
        csv_path = Path(self.tmpdir.name) / "deals.csv"
        json_path = Path(self.tmpdir.name) / "all.json"
        self.assertEqual(export_dataset(self.db, csv_path, dataset="deals", fmt="csv"), 2)
        self.assertTrue(csv_path.read_bytes().startswith(b"\xef\xbb\xbf"))
        self.assertEqual(export_dataset(self.db, json_path, dataset="all", fmt="json"), 5)
        loaded = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(len(loaded), 5)

    def test_schema_migration_adds_retry_columns_to_legacy_db(self) -> None:
        legacy_path = Path(self.tmpdir.name) / "legacy.db"
        conn = sqlite3.connect(str(legacy_path))
        conn.executescript(
            """
            CREATE TABLE properties (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                property_key TEXT NOT NULL UNIQUE,
                province TEXT NOT NULL DEFAULT '',
                city TEXT NOT NULL DEFAULT '',
                district TEXT NOT NULL DEFAULT '',
                community_name TEXT NOT NULL DEFAULT '',
                normalized_address TEXT NOT NULL DEFAULT '',
                address TEXT NOT NULL DEFAULT '',
                property_type TEXT NOT NULL DEFAULT 'other',
                is_partial_share INTEGER NOT NULL DEFAULT 0,
                ownership_share TEXT NOT NULL DEFAULT '100%',
                area_sqm REAL,
                risk_tags_json TEXT NOT NULL DEFAULT '[]',
                risk_level TEXT NOT NULL DEFAULT 'low',
                first_seen_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE auction_rounds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                property_id INTEGER NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
                platform TEXT NOT NULL,
                item_id TEXT NOT NULL,
                url TEXT NOT NULL,
                title TEXT NOT NULL,
                stage TEXT NOT NULL DEFAULT '未知',
                status TEXT NOT NULL DEFAULT 'unknown',
                initial_price REAL,
                current_price REAL,
                consult_price REAL,
                deposit_price REAL,
                discount_rate REAL,
                unit_price REAL,
                bid_count INTEGER,
                apply_count INTEGER,
                watch_count INTEGER,
                start_time TEXT,
                end_time TEXT,
                court_name TEXT NOT NULL DEFAULT '',
                notice_text TEXT NOT NULL DEFAULT '',
                survey_text TEXT NOT NULL DEFAULT '',
                detail_fetched_at TEXT,
                raw_json TEXT NOT NULL DEFAULT '{}',
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                UNIQUE(platform, item_id)
            );
            INSERT INTO properties (property_key, province, city, property_type, first_seen_at, updated_at)
            VALUES ('legacy_key', '福建', '福州', 'residential', '2026-01-01 00:00:00', '2026-01-01 00:00:00');
            INSERT INTO auction_rounds (
                property_id, platform, item_id, url, title, status, first_seen_at, last_seen_at
            ) VALUES (
                1, 'taobao', 'legacy_1', 'https://sf-item.taobao.com/sf_item/1.htm',
                '福州市鼓楼区温泉花园1幢101室', 'ongoing', '2026-01-01 00:00:00', '2026-01-01 00:00:00'
            );
            """
        )
        conn.commit()
        conn.close()

        with AuctionDB(legacy_path, read_only=True) as ro_db:
            ro_preview = ro_db.cleanup_stale_data(
                min_date="2024-01-01 00:00:00",
                allowed_property_types=["residential"],
                dry_run=True,
            )
            self.assertEqual(ro_preview["total_delete_rounds"], 0)
            ro_cols = {
                r["name"]
                for r in ro_db.conn.execute("PRAGMA table_info(auction_rounds)").fetchall()
            }
            self.assertNotIn("detail_attempts", ro_cols)

        with AuctionDB(legacy_path) as migrated:
            cols = {
                r["name"]
                for r in migrated.conn.execute("PRAGMA table_info(auction_rounds)").fetchall()
            }
            self.assertTrue(
                {
                    "detail_attempts",
                    "detail_last_attempt_at",
                    "refresh_attempts",
                    "refresh_last_attempt_at",
                }.issubset(cols)
            )
            row = migrated.conn.execute(
                "SELECT detail_attempts, detail_last_attempt_at, refresh_attempts, refresh_last_attempt_at "
                "FROM auction_rounds WHERE item_id = 'legacy_1'"
            ).fetchone()
            self.assertEqual(row["detail_attempts"], 0)
            self.assertIsNone(row["detail_last_attempt_at"])
            self.assertEqual(row["refresh_attempts"], 0)
            self.assertIsNone(row["refresh_last_attempt_at"])
            # Idempotent re-init
            migrated.init_schema()

    def test_get_round_statuses_and_single_status(self) -> None:
        self.assertEqual(self.db.get_round_statuses("taobao", []), {})
        self.assertIsNone(self.db.get_round_status("taobao", "missing"))

        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="tb_1",
                url="https://sf-item.taobao.com/sf_item/tb_1.htm",
                title="福州市鼓楼区测试花园1幢101室",
                province="福建",
                city="福州",
                status="sold",
            )
        )
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="tb_2",
                url="https://sf-item.taobao.com/sf_item/tb_2.htm",
                title="福州市鼓楼区测试花园1幢201室",
                province="福建",
                city="福州",
                status="failed",
            )
        )
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="jd",
                item_id="tb_1",
                url="https://paimai.jd.com/tb_1",
                title="福州市鼓楼区测试花园2幢101室",
                province="福建",
                city="福州",
                status="ongoing",
            )
        )

        batch = self.db.get_round_statuses("taobao", ["tb_1", "tb_2", "tb_999", "tb_1"])
        self.assertEqual(batch, {"tb_1": "sold", "tb_2": "failed"})
        self.assertEqual(self.db.get_round_status("taobao", "tb_1"), "sold")
        self.assertEqual(self.db.get_round_status("jd", "tb_1"), "ongoing")

    def test_list_rounds_needing_detail_filters_and_backoff(self) -> None:
        now = datetime.now(CN_TZ)
        old_dt = (now - timedelta(days=900)).strftime("%Y-%m-%d %H:%M:%S")
        recent_dt = (now - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
        min_date = (now - timedelta(days=730)).strftime("%Y-%m-%d %H:%M:%S")

        items = [
            RawAuctionItem(
                platform="taobao",
                item_id="d_ongoing",
                url="https://sf-item.taobao.com/sf_item/1.htm",
                title="福州市鼓楼区测试小区1幢101室",
                province="福建",
                city="福州",
                status="ongoing",
                end_time=old_dt,  # active items should bypass min_date
            ),
            RawAuctionItem(
                platform="taobao",
                item_id="d_upcoming",
                url="https://sf-item.taobao.com/sf_item/2.htm",
                title="福州市鼓楼区测试小区2幢101室",
                province="福建",
                city="福州",
                status="upcoming",
                start_time=recent_dt,
            ),
            RawAuctionItem(
                platform="taobao",
                item_id="d_sold_recent",
                url="https://sf-item.taobao.com/sf_item/3.htm",
                title="福州市鼓楼区测试小区3幢101室",
                province="福建",
                city="福州",
                status="sold",
                end_time=recent_dt,
            ),
            RawAuctionItem(
                platform="taobao",
                item_id="d_sold_old",
                url="https://sf-item.taobao.com/sf_item/4.htm",
                title="福州市鼓楼区测试小区4幢101室",
                province="福建",
                city="福州",
                status="sold",
                end_time=old_dt,
            ),
            RawAuctionItem(
                platform="taobao",
                item_id="d_sold_nodate",
                url="https://sf-item.taobao.com/sf_item/5.htm",
                title="福州市鼓楼区测试小区5幢101室",
                province="福建",
                city="福州",
                status="sold",
            ),
        ]
        for it in items:
            self.db.upsert_list_item(it)

        # Filter by allowed_statuses
        active_rows = self.db.list_rounds_needing_detail(
            "taobao",
            limit=20,
            allowed_statuses=["ongoing", "upcoming"],
        )
        self.assertEqual([r["item_id"] for r in active_rows], ["d_ongoing", "d_upcoming"])

        # Filter by min_date: excludes d_sold_old, keeps active + recent + null-date
        recent_rows = self.db.list_rounds_needing_detail(
            "taobao",
            limit=20,
            min_date=min_date,
        )
        recent_ids = {r["item_id"] for r in recent_rows}
        self.assertEqual(recent_ids, {"d_ongoing", "d_upcoming", "d_sold_recent", "d_sold_nodate"})

        # Backoff: record 1 attempt -> excluded during cooldown_hours=12, included when cooldown_hours=0
        self.db.record_detail_attempt("taobao", "d_ongoing")
        rows_cooling = self.db.list_rounds_needing_detail(
            "taobao",
            limit=20,
            allowed_statuses=["ongoing", "upcoming"],
            max_attempts=2,
            cooldown_hours=12,
        )
        self.assertEqual([r["item_id"] for r in rows_cooling], ["d_upcoming"])

        # Backdate attempt timestamp past cooldown -> becomes eligible again
        past_attempt = (now - timedelta(hours=13)).strftime("%Y-%m-%d %H:%M:%S")
        self.db.conn.execute(
            "UPDATE auction_rounds SET detail_last_attempt_at = ? WHERE item_id = 'd_ongoing'",
            (past_attempt,),
        )
        self.db.conn.commit()
        rows_ready = self.db.list_rounds_needing_detail(
            "taobao",
            limit=20,
            allowed_statuses=["ongoing", "upcoming"],
            max_attempts=2,
            cooldown_hours=12,
        )
        self.assertEqual([r["item_id"] for r in rows_ready], ["d_ongoing", "d_upcoming"])

        # Second attempt hits max_attempts=2 -> permanently excluded even without cooldown
        self.db.record_detail_attempt("taobao", "d_ongoing")
        rows_capped = self.db.list_rounds_needing_detail(
            "taobao",
            limit=20,
            allowed_statuses=["ongoing", "upcoming"],
            max_attempts=2,
            cooldown_hours=0,
        )
        self.assertEqual([r["item_id"] for r in rows_capped], ["d_upcoming"])

        # Filter by allowed_districts (single & multi)
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="d_cangshan",
                url="https://sf-item.taobao.com/sf_item/6.htm",
                title="福州市仓山区测试小区6幢101室",
                province="福建",
                city="福州",
                status="ongoing",
            )
        )
        gulou_rows = self.db.list_rounds_needing_detail(
            "taobao",
            limit=20,
            allowed_statuses=["ongoing", "upcoming"],
            allowed_districts=["鼓楼区"],
        )
        self.assertEqual({r["item_id"] for r in gulou_rows}, {"d_ongoing", "d_upcoming"})
        both_rows = self.db.list_rounds_needing_detail(
            "taobao",
            limit=20,
            allowed_statuses=["ongoing", "upcoming"],
            allowed_districts=["鼓楼区", "仓山区"],
        )
        self.assertEqual({r["item_id"] for r in both_rows}, {"d_ongoing", "d_upcoming", "d_cangshan"})

        from fph.config import normalize_districts
        self.assertEqual(normalize_districts("鼓楼区, 仓山区, 鼓楼区"), ["鼓楼区", "仓山区"])
        with self.assertRaises(ValueError):
            normalize_districts(123)

    def test_list_rounds_needing_ended_refresh_filters_and_backoff(self) -> None:
        now = datetime.now(CN_TZ)
        recent_end = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
        stale_end = (now - timedelta(days=60)).strftime("%Y-%m-%d %H:%M:%S")
        future_end = (now + timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")
        min_end_time = (now - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")

        for item_id, status, end_t in [
            ("r_recent_ended", "ended", recent_end),
            ("r_stale_ended", "ended", stale_end),
            ("r_future_ongoing", "ongoing", future_end),
            ("r_recent_sold", "sold", recent_end),
        ]:
            self.db.upsert_list_item(
                RawAuctionItem(
                    platform="taobao",
                    item_id=item_id,
                    url=f"https://sf-item.taobao.com/sf_item/{item_id}.htm",
                    title=f"福州市鼓楼区测试小区{item_id}101室",
                    province="福建",
                    city="福州",
                    status=status,
                    end_time=end_t,
                )
            )

        rows = self.db.list_rounds_needing_ended_refresh(
            "taobao",
            limit=20,
            min_end_time=min_end_time,
            max_attempts=2,
            cooldown_hours=12,
        )
        self.assertEqual([r["item_id"] for r in rows], ["r_recent_ended"])

        # Record 1 attempt -> hidden by cooldown
        self.db.record_refresh_attempt("taobao", "r_recent_ended")
        self.assertEqual(
            self.db.list_rounds_needing_ended_refresh(
                "taobao",
                limit=20,
                min_end_time=min_end_time,
                max_attempts=2,
                cooldown_hours=12,
            ),
            [],
        )

        # Past cooldown -> reappears
        old_attempt = (now - timedelta(hours=14)).strftime("%Y-%m-%d %H:%M:%S")
        self.db.conn.execute(
            "UPDATE auction_rounds SET refresh_last_attempt_at = ? WHERE item_id = 'r_recent_ended'",
            (old_attempt,),
        )
        self.db.conn.commit()
        rows_after_cd = self.db.list_rounds_needing_ended_refresh(
            "taobao",
            limit=20,
            min_end_time=min_end_time,
            max_attempts=2,
            cooldown_hours=12,
        )
        self.assertEqual([r["item_id"] for r in rows_after_cd], ["r_recent_ended"])

        # Second attempt reaches max_attempts=2 -> excluded even with cooldown_hours=0
        self.db.record_refresh_attempt("taobao", "r_recent_ended")
        self.assertEqual(
            self.db.list_rounds_needing_ended_refresh(
                "taobao",
                limit=20,
                min_end_time=min_end_time,
                max_attempts=2,
                cooldown_hours=0,
            ),
            [],
        )

    def test_cleanup_stale_data_dry_run_and_execute(self) -> None:
        min_date = "2024-11-21 00:00:00"

        # 1. Expired residential (2015) -> expired only, orphan property
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="old_res",
                url="https://sf-item.taobao.com/sf_item/1.htm",
                title="福州市鼓楼区温泉花园1幢101室",
                province="福建",
                city="福州",
                status="sold",
                end_time="2015-05-01 10:00:00",
                category_hint="50025969",
            )
        )
        # 2. Expired + non-residential (2015 parking) -> in BOTH sets, counted once in union, orphan property
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="old_park",
                url="https://sf-item.taobao.com/sf_item/2.htm",
                title="福州市晋安区和声花园地下一层05车位",
                province="福建",
                city="福州",
                status="failed",
                end_time="2015-06-01 10:00:00",
                category_hint="50025969",
            )
        )
        # 3a. Recent non-residential (parking) -> non-target only, orphan property
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="jd",
                item_id="recent_park",
                url="https://paimai.jd.com/3",
                title="福州市晋安区鲁能花园地下1层0164车位",
                province="福建",
                city="福州",
                status="ongoing",
                end_time="2026-12-01 10:00:00",
                category_hint="12728",
            )
        )
        # 3b. Recent misclassified as residential in legacy DB (复式办公) -> caught by classify_property_type!
        p_office_id, _, _ = self.db.upsert_list_item(
            RawAuctionItem(
                platform="jd",
                item_id="recent_misclassified_office",
                url="https://paimai.jd.com/4",
                title="福州市马尾区信通观澜商务中心30#楼1层01复式办公",
                province="福建",
                city="福州",
                status="ongoing",
                end_time="2026-12-01 10:00:00",
                category_hint="12728",
            )
        )
        self.db.conn.execute(
            "UPDATE properties SET property_type = 'residential' WHERE id = ?",
            (p_office_id,),
        )
        self.db.conn.commit()

        # 3c. Detail-fetched property already classified commercial -> preserve non-residential classification
        p_comm_id, _, _ = self.db.upsert_list_item(
            RawAuctionItem(
                platform="jd",
                item_id="recent_fetched_comm",
                url="https://paimai.jd.com/5",
                title="福州市鼓楼区五四路某大厦808室",
                province="福建",
                city="福州",
                status="ongoing",
                end_time="2026-12-01 10:00:00",
                category_hint="12728",
            )
        )
        self.db.apply_detail(
            RawAuctionDetail(
                platform="jd",
                item_id="recent_fetched_comm",
                url="https://paimai.jd.com/5",
                notice_text="标的物说明",
            )
        )
        self.db.conn.execute(
            "UPDATE properties SET property_type = 'commercial' WHERE id = ?",
            (p_comm_id,),
        )
        self.db.conn.commit()

        # 4. Shared residential property: round 1 expired (deleted), round 2 recent (kept) -> property NOT orphan
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="shared_old",
                url="https://sf-item.taobao.com/sf_item/6.htm",
                title="【一拍】福州市仓山区橘园洲花园8幢902室",
                province="福建",
                city="福州",
                status="failed",
                end_time="2016-01-01 10:00:00",
                category_hint="50025969",
            )
        )
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="shared_new",
                url="https://sf-item.taobao.com/sf_item/7.htm",
                title="【二拍】福州市仓山区橘园洲花园8幢902室",
                province="福建",
                city="福州",
                status="sold",
                end_time="2026-08-01 10:00:00",
                category_hint="50025969",
            )
        )

        # 5. Kept recent residential with captcha-polluted notice_text -> should reset
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="kept_captcha",
                url="https://sf-item.taobao.com/sf_item/8.htm",
                title="福州市鼓楼区左海天骐园9#楼101单元",
                province="福建",
                city="福州",
                status="ongoing",
                end_time="2026-12-10 10:00:00",
                category_hint="50025969",
            )
        )
        self.db.apply_detail(
            RawAuctionDetail(
                platform="taobao",
                item_id="kept_captcha",
                url="https://sf-item.taobao.com/sf_item/8.htm",
                notice_text="请按住滑块拖动到最右边通过验证以确保正常访问",
                survey_text="污染内容",
            )
        )
        self.db.record_detail_attempt("taobao", "kept_captcha")

        # 6. Kept recent residential with status='unknown' + revocation in raw_json -> should fix to 'withdrawn'
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="kept_revocation",
                url="https://sf-item.taobao.com/sf_item/9.htm",
                title="福州市马尾区名城港湾23#楼501室",
                province="福建",
                city="福州",
                status="unknown",
                end_time="2026-09-01 10:00:00",
                category_hint="50025969",
                raw_payload={"id": "9", "status": "revocation"},
            )
        )
        # Force status='unknown' in case normalize_status is later updated to map revocation
        self.db.conn.execute(
            "UPDATE auction_rounds SET status = 'unknown' WHERE item_id = 'kept_revocation'"
        )
        self.db.conn.commit()

        # 7. Active upcoming residential with old start_time -> MUST NOT be treated as expired
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="active_old_ts",
                url="https://sf-item.taobao.com/sf_item/10.htm",
                title="福州市鼓楼区杨桥路某花园3幢601室",
                province="福建",
                city="福州",
                status="upcoming",
                start_time="2016-01-01 10:00:00",
                category_hint="50025969",
            )
        )

        # Also add captcha + revocation on expired round old_res -> must NOT be counted in kept resets/fixes
        self.db.conn.execute(
            "UPDATE auction_rounds SET notice_text = '拖动下方滑块验证', raw_json = '{\"status\":\"revocation\"}' "
            "WHERE item_id = 'old_res'"
        )
        self.db.conn.commit()

        before_rounds = self.db.conn.execute("SELECT COUNT(*) FROM auction_rounds").fetchone()[0]
        before_props = self.db.conn.execute("SELECT COUNT(*) FROM properties").fetchone()[0]

        # Dry run must not mutate DB
        preview = self.db.cleanup_stale_data(
            min_date=min_date,
            allowed_property_types=["residential"],
            reset_captcha_details=True,
            dry_run=True,
        )
        self.assertEqual(
            preview,
            {
                "expired_rounds": 3,  # old_res, old_park, shared_old
                "non_target_type_rounds": 4,  # old_park, recent_park, recent_misclassified_office, recent_fetched_comm
                "total_delete_rounds": 6,  # union of 3 and 4 with 1 overlap (old_park)
                "orphan_properties": 5,  # all deleted except shared_old's property
                "captcha_reset_rounds": 1,  # kept_captcha
                "revocation_fixed_rounds": 1,  # kept_revocation
                "dry_run": True,
            },
        )
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM auction_rounds").fetchone()[0],
            before_rounds,
        )
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM properties").fetchone()[0],
            before_props,
        )

        # Dry run with reset_captcha_details=False reports 0 captcha resets
        preview_no_captcha = self.db.cleanup_stale_data(
            min_date=min_date,
            allowed_property_types=["residential"],
            reset_captcha_details=False,
            dry_run=True,
        )
        self.assertEqual(preview_no_captcha["captcha_reset_rounds"], 0)

        # Execute real cleanup
        executed = self.db.cleanup_stale_data(
            min_date=min_date,
            allowed_property_types=["residential"],
            reset_captcha_details=True,
            dry_run=False,
        )
        self.assertEqual(executed["dry_run"], False)
        self.assertEqual(executed["total_delete_rounds"], 6)
        self.assertEqual(executed["orphan_properties"], 5)
        self.assertEqual(executed["captcha_reset_rounds"], 1)
        self.assertEqual(executed["revocation_fixed_rounds"], 1)

        remaining_ids = {
            r["item_id"]
            for r in self.db.conn.execute("SELECT item_id FROM auction_rounds").fetchall()
        }
        self.assertEqual(
            remaining_ids,
            {"shared_new", "kept_captcha", "kept_revocation", "active_old_ts"},
        )
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM properties").fetchone()[0],
            before_props - 5,
        )

        cap_row = self.db.conn.execute(
            "SELECT detail_fetched_at, notice_text, survey_text, detail_attempts, detail_last_attempt_at "
            "FROM auction_rounds WHERE item_id = 'kept_captcha'"
        ).fetchone()
        self.assertIsNone(cap_row["detail_fetched_at"])
        self.assertEqual(cap_row["notice_text"], "")
        self.assertEqual(cap_row["survey_text"], "")
        self.assertEqual(cap_row["detail_attempts"], 0)
        self.assertIsNone(cap_row["detail_last_attempt_at"])

        self.assertEqual(self.db.get_round_status("taobao", "kept_revocation"), "withdrawn")

    def test_config_normalize_statuses_defaults_and_validation(self) -> None:
        self.assertEqual(
            VALID_AUCTION_STATUSES,
            ("upcoming", "ongoing", "sold", "failed", "withdrawn", "suspended", "ended", "unknown"),
        )
        self.assertEqual(normalize_statuses(None), [])
        self.assertEqual(normalize_statuses(""), [])
        self.assertEqual(normalize_statuses("all"), [])
        self.assertEqual(normalize_statuses(["*"]), [])
        self.assertEqual(
            normalize_statuses("ongoing, UPCOMING, ongoing"),
            ["ongoing", "upcoming"],
        )
        self.assertEqual(
            normalize_statuses(["sold", "failed", "sold"]),
            ["sold", "failed"],
        )
        with self.assertRaises(ValueError):
            normalize_statuses(["ongoing", "bad_status"])
        with self.assertRaises(ValueError):
            normalize_statuses(123)  # type: ignore[arg-type]

        # Backward-compatible ProviderConfig() and SyncSummary defaults
        default_provider = ProviderConfig()
        self.assertEqual(default_provider.lookback_days, 0)
        self.assertEqual(default_provider.enrich_statuses, [])
        self.assertTrue(default_provider.stop_on_known_ended_page)
        self.assertEqual(default_provider.max_detail_attempts, 3)
        self.assertEqual(default_provider.max_refresh_attempts, 3)
        self.assertEqual(default_provider.retry_cooldown_hours, 12)
        self.assertEqual(default_provider.ended_refresh_window_days, 30)

        summary = SyncSummary(run_id=1, provider="taobao", region_name="福州", status="success")
        self.assertEqual(summary.items_skipped_old, 0)
        self.assertEqual(summary.items_skipped_existing, 0)

        # load_config valid & invalid values
        valid_cfg_path = Path(self.tmpdir.name) / "valid.toml"
        valid_cfg_path.write_text(
            """
[provider]
lookback_days = 730
enrich_statuses = ["ongoing", "upcoming"]
stop_on_known_ended_page = false
max_detail_attempts = 5
max_refresh_attempts = 4
retry_cooldown_hours = 6
ended_refresh_window_days = 15
""".strip(),
            encoding="utf-8",
        )
        cfg = load_config(valid_cfg_path)
        self.assertEqual(cfg.provider.lookback_days, 730)
        self.assertEqual(cfg.provider.enrich_statuses, ["ongoing", "upcoming"])
        self.assertFalse(cfg.provider.stop_on_known_ended_page)
        self.assertEqual(cfg.provider.max_detail_attempts, 5)
        self.assertEqual(cfg.provider.max_refresh_attempts, 4)
        self.assertEqual(cfg.provider.retry_cooldown_hours, 6)
        self.assertEqual(cfg.provider.ended_refresh_window_days, 15)

        for bad_snippet in [
            "lookback_days = -1",
            "max_detail_attempts = 0",
            "max_refresh_attempts = 0",
            "retry_cooldown_hours = -2",
            "ended_refresh_window_days = -5",
            'enrich_statuses = ["not_a_status"]',
        ]:
            bad_path = Path(self.tmpdir.name) / "bad.toml"
            bad_path.write_text(f"[provider]\n{bad_snippet}\n", encoding="utf-8")
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad_snippet}"):
                load_config(bad_path)

    def test_reset_checkpoints_escapes_like_and_readonly_avoids_immutable(self) -> None:
        fresh_db = Path(self.tmpdir.name) / "ro_fresh.db"
        with AuctionDB(fresh_db) as db:
            db.save_checkpoint("taobao", "福州市-住宅", "ended:2", next_page=4, backfill_completed=False, last_status="success")
            db.save_checkpoint("taobao", "100%_测试", "ended:2", next_page=2, backfill_completed=False, last_status="success")

            # '%' literal must NOT delete '福州市-住宅'
            deleted = db.reset_checkpoints(region_name="100%")
            self.assertEqual(deleted, 1)
            cp = db.get_checkpoint("taobao", "福州市-住宅", "ended:2")
            self.assertIsNotNone(cp)
            self.assertEqual(cp["next_page"], 4)

        # Even when -wal is absent after clean close, read_only must NOT use immutable=1 and must see new writes
        self.assertFalse(Path(f"{fresh_db}-wal").exists())
        with AuctionDB(fresh_db, read_only=True) as ro_db:
            with AuctionDB(fresh_db) as rw_db:
                rw_db.save_checkpoint("taobao", "福州市-住宅", "ended:2", next_page=9, backfill_completed=True, last_status="success")
            cp_after = ro_db.get_checkpoint("taobao", "福州市-住宅", "ended:2")
            self.assertIsNotNone(cp_after)
            self.assertEqual(cp_after["next_page"], 9)

    def test_watchlist_crud_latest_round_and_cleanup_protection(self) -> None:
        # Property 1: two rounds (expired failed round 1 -> active ongoing round 2)
        p1_id, r1_id, _ = self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="wl_p1_r1",
                url="https://sf-item.taobao.com/sf_item/wl_p1_r1.htm",
                title="【一拍】福州市鼓楼区左海公园旁8幢501室住宅",
                province="福建",
                city="福州",
                stage="一拍",
                status="failed",
                initial_price=2_000_000,
                current_price=2_000_000,
                end_time="2024-01-10 10:00:00",
                category_hint="50025969",
            )
        )
        p1_id_2, r2_id, _ = self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="wl_p1_r2",
                url="https://sf-item.taobao.com/sf_item/wl_p1_r2.htm",
                title="【二拍】福州市鼓楼区左海公园旁8#楼501室不动产",
                province="福建",
                city="福州",
                stage="二拍",
                status="ongoing",
                initial_price=1_600_000,
                current_price=1_650_000,
                consult_price=2_200_000,
                end_time="2026-12-20 10:00:00",
                category_hint="50025969",
            )
        )
        self.assertEqual(p1_id, p1_id_2)

        # Property 2 (watched, expired commercial): should also be protected by cleanup_stale_data
        p2_id, p2_r_id, _ = self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="wl_p2_old_shop",
                url="https://sf-item.taobao.com/sf_item/wl_p2_old_shop.htm",
                title="福州市台江区老店面商业用房",
                province="福建",
                city="福州",
                status="failed",
                initial_price=900_000,
                current_price=900_000,
                end_time="2024-02-01 10:00:00",
            )
        )
        # Property 3 (unwatched, expired commercial): should be deleted by cleanup_stale_data
        p3_id, _, _ = self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="wl_p3_unwatched",
                url="https://sf-item.taobao.com/sf_item/wl_p3_unwatched.htm",
                title="福州市台江区另一商铺商业用房",
                province="福建",
                city="福州",
                status="failed",
                initial_price=800_000,
                current_price=800_000,
                end_time="2024-02-01 10:00:00",
            )
        )

        # Missing property raises LookupError
        with self.assertRaises(LookupError):
            self.db.watch_property(999999)

        # Watch with note and target_price
        w1 = self.db.watch_property(p1_id, note="学区不错，需实地看采光", target_price=1_800_000)
        self.assertEqual(w1["property_id"], p1_id)
        self.assertEqual(w1["note"], "学区不错，需实地看采光")
        self.assertEqual(w1["target_price"], 1_800_000.0)

        # Idempotent re-watch without fields preserves note and target_price
        w1_again = self.db.watch_property(p1_id)
        self.assertEqual(w1_again["note"], "学区不错，需实地看采光")
        self.assertEqual(w1_again["target_price"], 1_800_000.0)

        # Watch p2 too
        self.db.watch_property(p2_id)
        self.assertEqual(self.db.count_watched_properties(), 2)

        # list_watched_properties deduplicates p1 across rounds and selects ongoing r2
        watched_list = self.db.list_watched_properties()
        self.assertEqual(len(watched_list), 2)
        p1_entry = next(it for it in watched_list if it["property_id"] == p1_id)
        self.assertEqual(p1_entry["round_id"], r2_id)
        self.assertEqual(p1_entry["total_rounds_for_property"], 2)
        self.assertTrue(p1_entry["is_watched"])
        self.assertEqual(p1_entry["price_vs_target"], -150_000.0)

        # Search by note and filter by status
        by_note = self.db.list_watched_properties(q="采光")
        self.assertEqual([it["property_id"] for it in by_note], [p1_id])
        by_active = self.db.list_watched_properties(status="active")
        self.assertEqual([it["property_id"] for it in by_active], [p1_id])

        # Update note and clear target_price
        w1_upd = self.db.update_watch_property(p1_id, note="已看房", target_price=None)
        self.assertEqual(w1_upd["note"], "已看房")
        self.assertIsNone(w1_upd["target_price"])

        # cleanup_stale_data protects watched properties (p1's expired round1 + p2), deletes p3
        clean_res = self.db.cleanup_stale_data(
            min_date="2025-01-01 00:00:00",
            allowed_property_types=["residential"],
            dry_run=False,
        )
        self.assertGreaterEqual(clean_res["protected_watched_rounds"], 2)
        self.assertIsNotNone(self.db.conn.execute("SELECT 1 FROM auction_rounds WHERE id = ?", (r1_id,)).fetchone())
        self.assertIsNotNone(self.db.conn.execute("SELECT 1 FROM auction_rounds WHERE id = ?", (p2_r_id,)).fetchone())
        self.assertIsNone(self.db.conn.execute("SELECT 1 FROM properties WHERE id = ?", (p3_id,)).fetchone())

        # Unwatch p2 removes watch row only, property remains intact
        self.assertTrue(self.db.unwatch_property(p2_id))
        self.assertFalse(self.db.unwatch_property(p2_id))
        self.assertEqual(self.db.count_watched_properties(), 1)
        self.assertIsNotNone(self.db.conn.execute("SELECT 1 FROM properties WHERE id = ?", (p2_id,)).fetchone())

    def test_watchlist_validation_count_consistency_and_readonly_legacy(self) -> None:
        # 1. normalize_target_price boundaries
        self.assertIsNone(normalize_target_price(None))
        self.assertIsNone(normalize_target_price(""))
        self.assertIsNone(normalize_target_price("   "))
        self.assertEqual(normalize_target_price("123456.789"), 123456.79)
        for bad_price in (-1, float("nan"), float("inf"), True, False, 1e13, "abc"):
            with self.assertRaises(ValueError, msg=f"bad_price={bad_price!r}"):
                normalize_target_price(bad_price)

        # 2. normalize_watch_note boundaries
        self.assertEqual(normalize_watch_note(None), "")
        self.assertEqual(normalize_watch_note("  备注  "), "备注")
        for bad_note in (123, ["a"], {"k": "v"}, "x" * 2001):
            with self.assertRaises(ValueError, msg=f"bad_note={type(bad_note)}"):
                normalize_watch_note(bad_note)

        # 3. update_watch_property on unwatched property raises LookupError
        p_id, _, _ = self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="wl_val_1",
                url="https://sf-item.taobao.com/sf_item/wl_val_1.htm",
                title="福州市鼓楼区测试小区100%住宅",
                province="福建",
                city="福州市",
                status="ongoing",
            )
        )
        with self.assertRaises(LookupError):
            self.db.update_watch_property(p_id, note="未关注")

        # 4. Property without rounds is NOT counted in count_watched_properties (consistent with list)
        self.db.conn.execute(
            """
            INSERT INTO properties (property_key, province, city, property_type, first_seen_at, updated_at)
            VALUES ('no_round_key', '福建', '福州', 'residential', '2026-01-01 00:00:00', '2026-01-01 00:00:00')
            """
        )
        no_round_pid = int(
            self.db.conn.execute("SELECT id FROM properties WHERE property_key = 'no_round_key'").fetchone()[0]
        )
        self.db.watch_property(no_round_pid, note="无轮次")
        self.assertEqual(self.db.count_watched_properties(), 0)
        self.assertEqual(self.db.list_watched_properties(), [])

        # 5. LIKE escaping & city/sort filters on watched property
        self.db.watch_property(p_id, note="重点50%折", target_price=1_000_000)
        self.assertEqual(self.db.count_watched_properties(), 1)
        self.assertEqual(len(self.db.list_watched_properties(q="50%", city="福州", sort="price_asc")), 1)
        self.assertEqual(self.db.list_watched_properties(q="50%", city="厦门"), [])

        # 6. Legacy read-only DB without watched_properties does not raise
        legacy_db = Path(self.tmpdir.name) / "legacy_watch.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.execute("CREATE TABLE properties (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE auction_rounds (id INTEGER PRIMARY KEY, property_id INTEGER)")
        conn.commit()
        conn.close()
        with AuctionDB(legacy_db, read_only=True) as ro:
            self.assertFalse(ro.has_watched_table())
            self.assertEqual(ro.count_watched_properties(), 0)
            self.assertEqual(ro.get_watch_map([1]), {})
            self.assertEqual(ro.list_watched_properties(), [])

    def test_consult_price_zero_guard_and_recompute_backfill(self) -> None:
        # 1. List item with consult_price=0.0 and raw marketPrice>0 extracts marketPrice
        _, tb_rid, _ = self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="cp_tb_1",
                url="https://sf-item.taobao.com/sf_item/cp_tb_1.htm",
                title="福州市晋安区大景城三期40#楼202单元",
                province="福建",
                city="福州",
                status="upcoming",
                initial_price=750_000,
                current_price=750_000,
                consult_price=0.0,
                raw_payload={"consultPrice": 0, "marketPrice": 1_061_084.72},
            )
        )
        row_tb = self.db.conn.execute(
            "SELECT consult_price, discount_rate FROM auction_rounds WHERE id = ?", (tb_rid,)
        ).fetchone()
        self.assertAlmostEqual(row_tb["consult_price"], 1_061_084.72)
        self.assertAlmostEqual(row_tb["discount_rate"], round(750_000 / 1_061_084.72, 4))

        # Subsequent sync with consult_price=0.0 and empty raw must NOT overwrite positive consult_price
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="taobao",
                item_id="cp_tb_1",
                url="https://sf-item.taobao.com/sf_item/cp_tb_1.htm",
                title="福州市晋安区大景城三期40#楼202单元",
                province="福建",
                city="福州",
                status="upcoming",
                initial_price=750_000,
                current_price=750_000,
                consult_price=0.0,
                raw_payload={},
            )
        )
        row_tb2 = self.db.conn.execute(
            "SELECT consult_price FROM auction_rounds WHERE id = ?", (tb_rid,)
        ).fetchone()
        self.assertAlmostEqual(row_tb2["consult_price"], 1_061_084.72)

        # 2. JD item with assessmentPrice=0 -> apply_detail extracts 网络询价总价 and computes discount
        _, jd_rid, _ = self.db.upsert_list_item(
            RawAuctionItem(
                platform="jd",
                item_id="cp_jd_1",
                url="https://paimai.jd.com/cp_jd_1",
                title="福州市晋安区琴亭湖畔8#楼3101单元",
                province="福建",
                city="福州",
                status="upcoming",
                initial_price=1_320_000,
                current_price=1_320_000,
                consult_price=0.0,
                raw_payload={"data": {"assessmentPrice": 0}},
            )
        )
        row_jd_before = self.db.conn.execute(
            "SELECT consult_price, discount_rate FROM auction_rounds WHERE id = ?", (jd_rid,)
        ).fetchone()
        self.assertIsNone(row_jd_before["consult_price"])
        self.assertIsNone(row_jd_before["discount_rate"])

        self.db.apply_detail(
            RawAuctionDetail(
                platform="jd",
                item_id="cp_jd_1",
                url="https://paimai.jd.com/cp_jd_1",
                status="upcoming",
                initial_price=1_320_000,
                current_price=1_320_000,
                consult_price=0.0,
                notice_text="网络询价基准日\t2026年10月26日\n\t网络询价总价\t1883149.25元",
            )
        )
        row_jd_after = self.db.conn.execute(
            "SELECT consult_price, discount_rate FROM auction_rounds WHERE id = ?", (jd_rid,)
        ).fetchone()
        self.assertAlmostEqual(row_jd_after["consult_price"], 1_883_149.25)
        self.assertAlmostEqual(row_jd_after["discount_rate"], round(1_320_000 / 1_883_149.25, 4))

        # 3. Legacy rows with consult_price=0.0 are cleared and backfilled by recompute_missing_consult_prices
        self.db.conn.execute(
            "UPDATE auction_rounds SET consult_price = 0.0, discount_rate = NULL WHERE id = ?",
            (jd_rid,),
        )
        self.db.conn.commit()
        stats = self.db.recompute_missing_consult_prices()
        self.assertEqual(stats["zeros_cleared"], 1)
        self.assertEqual(stats["consult_prices_filled"], 1)
        row_jd_re = self.db.conn.execute(
            "SELECT consult_price, discount_rate FROM auction_rounds WHERE id = ?", (jd_rid,)
        ).fetchone()
        self.assertAlmostEqual(row_jd_re["consult_price"], 1_883_149.25)
        self.assertAlmostEqual(row_jd_re["discount_rate"], round(1_320_000 / 1_883_149.25, 4))

    def test_cross_city_hijack_guard_and_repair_split_properties(self) -> None:
        # 1. Insert 1st round under Longyan
        p_ly, r1_id, _ = self.db.upsert_list_item(
            RawAuctionItem(
                platform="jd",
                item_id="311515686",
                url="https://paimai.jd.com/311515686",
                title="龙岩新罗区曹溪街道双龙路1号（龙岩万达广场D区）D2幢601的房产。",
                province="福建",
                city="龙岩",
                stage="一拍",
                status="failed",
                initial_price=730_000,
                current_price=730_000,
                consult_price=912_500,
            )
        )
        # Re-upserting the same item with mislabeled city='福州' must NOT split or hijack it
        p_re, r1_re, created_re = self.db.upsert_list_item(
            RawAuctionItem(
                platform="jd",
                item_id="311515686",
                url="https://paimai.jd.com/311515686",
                title="龙岩新罗区曹溪街道双龙路1号（龙岩万达广场D区）D2幢601的房产。",
                province="福建",
                city="福州",
                stage="一拍",
                status="failed",
                initial_price=730_000,
                current_price=730_000,
            )
        )
        self.assertEqual(p_re, p_ly)
        self.assertEqual(r1_re, r1_id)
        self.assertFalse(created_re)

        # 2. Simulate legacy split state (2nd round on watched Longyan prop, 1st round stuck on wrong Fuzhou prop + orphan)
        p2, r2_id, _ = self.db.upsert_list_item(
            RawAuctionItem(
                platform="jd",
                item_id="311727854",
                url="https://paimai.jd.com/311727854",
                title="龙岩新罗区曹溪街道双龙路1号（龙岩万达广场D区）D2幢601的房产。",
                province="福建",
                city="龙岩",
                stage="二拍",
                status="upcoming",
                initial_price=584_000,
                current_price=584_000,
                consult_price=912_500,
            )
        )
        self.assertEqual(p2, p_ly)
        self.db.watch_property(p_ly, note="重点关注", target_price=550_000)

        # Manually inject a legacy wrong-city duplicate property and move r1 there, plus an unrelated orphan
        cur = self.db.conn.execute(
            """
            INSERT INTO properties (
                property_key, province, city, district, community_name,
                normalized_address, address, property_type, is_partial_share,
                ownership_share, area_sqm, risk_tags_json, risk_level,
                first_seen_at, updated_at
            ) VALUES (?, '福建', '福州', '龙岩新罗区', '龙岩万达广场', ?, ?, 'residential', 0, '100%', 133.51, '["有人占用"]', 'high', '2026-11-27 23:13:06', '2026-11-29 21:08:44')
            """,
            (
                "legacy_wrong_city_key",
                "龙岩新罗区曹溪街道双龙路1号(龙岩万达广场d区)d2幢601的房产",
                "福建龙岩市新罗区曹溪街道双龙路1号（龙岩万达广场D区）D2幢601",
            ),
        )
        wrong_pid = int(cur.lastrowid)
        self.db.conn.execute("UPDATE auction_rounds SET property_id = ? WHERE id = ?", (wrong_pid, r1_id))
        self.db.conn.execute(
            """
            INSERT INTO properties (
                property_key, province, city, district, community_name,
                normalized_address, address, property_type, is_partial_share,
                ownership_share, area_sqm, risk_tags_json, risk_level,
                first_seen_at, updated_at
            ) VALUES ('orphan_key_1', '福建', '福州', '龙岩市新罗区', '', '龙岩市新罗区孤儿路1号', '龙岩市新罗区孤儿路1号', 'residential', 0, '100%', NULL, '[]', 'low', '2026-11-27 23:13:06', '2026-11-27 23:13:06')
            """
        )
        self.db.conn.commit()

        # Dry-run reports changes without modifying DB
        preview = self.db.repair_split_properties(dry_run=True)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["merged_groups"], 1)
        self.assertEqual(preview["rounds_moved"], 1)
        self.assertEqual(preview["orphans_deleted"], 1)

        # Actual repair merges r1 back to p_ly, preserves watch metadata, deletes wrong_pid and orphan
        repaired = self.db.repair_split_properties(dry_run=False)
        self.assertFalse(repaired["dry_run"])
        self.assertEqual(repaired["merged_groups"], 1)
        self.assertEqual(repaired["rounds_moved"], 1)
        self.assertEqual(repaired["orphans_deleted"], 1)

        rounds_on_ly = self.db.conn.execute(
            "SELECT item_id, stage FROM auction_rounds WHERE property_id = ? ORDER BY id",
            (p_ly,),
        ).fetchall()
        self.assertEqual([(r["item_id"], r["stage"]) for r in rounds_on_ly], [("311515686", "一拍"), ("311727854", "二拍")])
        watch_row = self.db.conn.execute(
            "SELECT note, target_price FROM watched_properties WHERE property_id = ?",
            (p_ly,),
        ).fetchone()
        self.assertEqual(watch_row["note"], "重点关注")
        self.assertEqual(watch_row["target_price"], 550_000)

        # Idempotent on second run
        second = self.db.repair_split_properties(dry_run=False)
        self.assertEqual(second["merged_groups"], 0)
        self.assertEqual(second["rounds_moved"], 0)
        self.assertEqual(second["orphans_deleted"], 0)

    def test_repair_split_properties_dry_run_parity_dual_watch_and_empty_norm_addr(self) -> None:
        # 1. Primary property has 0 rounds while secondary wrong-city property holds the round (5296/6664 pattern)
        cur_p = self.db.conn.execute(
            """
            INSERT INTO properties (
                property_key, province, city, district, community_name,
                normalized_address, address, property_type, is_partial_share,
                ownership_share, area_sqm, risk_tags_json, risk_level,
                first_seen_at, updated_at
            ) VALUES ('key_5296', '福建', '龙岩', '新罗区', '龙岩万嘉园',
                      '新罗区南城小溪路11号(龙岩万嘉园)2幢101室',
                      '龙岩市新罗区南城小溪路11号（龙岩万嘉园）2幢101室',
                      'residential', 0, '100%', 110.0, '[]', 'low', '2026-11-25 11:33:06', '2026-11-25 11:33:06')
            """
        )
        p_primary = int(cur_p.lastrowid)
        cur_s = self.db.conn.execute(
            """
            INSERT INTO properties (
                property_key, province, city, district, community_name,
                normalized_address, address, property_type, is_partial_share,
                ownership_share, area_sqm, risk_tags_json, risk_level,
                first_seen_at, updated_at
            ) VALUES ('key_6664', '福建', '福州', '龙岩市新罗区', '龙岩万嘉园',
                      '龙岩市新罗区南城小溪路11号(龙岩万嘉园)2幢101室',
                      '福建龙岩市新罗区南城小溪路11号（龙岩万嘉园）2幢101室',
                      'residential', 0, '100%', 110.0, '["有人占用"]', 'high', '2026-11-27 23:13:06', '2026-11-27 23:13:06')
            """
        )
        p_sec = int(cur_s.lastrowid)
        self.db.conn.execute(
            """
            INSERT INTO auction_rounds (
                property_id, platform, item_id, url, title, stage, status,
                first_seen_at, last_seen_at
            ) VALUES (?, 'jd', '311266695', 'https://paimai.jd.com/311266695',
                      '龙岩市新罗区南城小溪路11号（龙岩万嘉园）2幢101室', '变卖', 'failed',
                      '2026-11-25 11:33:06', '2026-11-29 21:08:27')
            """,
            (p_sec,),
        )
        # Dual watch notes must be concatenated instead of dropping secondary note
        self.db.watch_property(p_primary, note="主备注", target_price=None)
        self.db.watch_property(p_sec, note="次备注", target_price=480_000)

        # 2. Empty normalized_address property with wrong city: Pass 2 fixes city but preserves property_key
        cur_empty = self.db.conn.execute(
            """
            INSERT INTO properties (
                property_key, province, city, district, community_name,
                normalized_address, address, property_type, is_partial_share,
                ownership_share, area_sqm, risk_tags_json, risk_level,
                first_seen_at, updated_at
            ) VALUES ('fallback_item_key_keep', '福建', '福州', '', '',
                      '', '龙岩市新罗区无归一化地址测试',
                      'residential', 0, '100%', 90.0, '[]', 'low', '2026-11-26 10:00:00', '2026-11-26 10:00:00')
            """
        )
        p_empty = int(cur_empty.lastrowid)
        self.db.conn.execute(
            """
            INSERT INTO auction_rounds (
                property_id, platform, item_id, url, title, stage, status,
                first_seen_at, last_seen_at
            ) VALUES (?, 'jd', '999001', 'https://paimai.jd.com/999001', '空地址测试', '一拍', 'upcoming',
                      '2026-11-26 10:00:00', '2026-11-26 10:00:00')
            """,
            (p_empty,),
        )
        self.db.conn.commit()

        preview = self.db.repair_split_properties(dry_run=True)
        actual = self.db.repair_split_properties(dry_run=False)
        for field in ("merged_groups", "merged_properties", "rounds_moved", "cities_fixed", "keys_normalized", "orphans_deleted"):
            self.assertEqual(preview[field], actual[field], msg=f"dry_run mismatch on {field}")
        self.assertEqual(actual["orphans_deleted"], 0)
        self.assertEqual(actual["merged_groups"], 1)
        self.assertEqual(actual["rounds_moved"], 1)

        # Dual watch note and target_price preserved
        w = self.db.conn.execute(
            "SELECT note, target_price FROM watched_properties WHERE property_id = ?",
            (p_primary,),
        ).fetchone()
        self.assertIn("主备注", w["note"])
        self.assertIn("次备注", w["note"])
        self.assertEqual(w["target_price"], 480_000)

        # Empty normalized_address kept original property_key while city fixed to 龙岩
        empty_row = self.db.conn.execute(
            "SELECT property_key, city FROM properties WHERE id = ?",
            (p_empty,),
        ).fetchone()
        self.assertEqual(empty_row["property_key"], "fallback_item_key_keep")
        self.assertEqual(empty_row["city"], "龙岩")

    def test_init_schema_does_not_auto_scan_consult_prices(self) -> None:
        self.db.upsert_list_item(
            RawAuctionItem(
                platform="jd",
                item_id="no_auto_scan_1",
                url="https://paimai.jd.com/no_auto_scan_1",
                title="福州市鼓楼区五四路测试小区1幢101室",
                province="福建",
                city="福州",
                status="upcoming",
                initial_price=1_000_000,
                current_price=1_000_000,
            )
        )
        self.db.conn.execute(
            "UPDATE auction_rounds SET consult_price = 0.0 WHERE item_id = 'no_auto_scan_1'"
        )
        self.db.conn.commit()
        # Re-opening DB must NOT trigger full-table consult_price recomputation
        with AuctionDB(self.db.db_path) as db2:
            row = db2.conn.execute(
                "SELECT consult_price FROM auction_rounds WHERE item_id = 'no_auto_scan_1'"
            ).fetchone()
            self.assertEqual(row["consult_price"], 0.0)


if __name__ == "__main__":
    unittest.main()
