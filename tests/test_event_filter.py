# ============================================
# test_event_filter.py - イベント除外フィルタの単体・統合テスト
# ============================================
# GitHub Actions の最小CI環境 (pytestのみ) でも動作するよう、
# 標準ライブラリ中心で全コアロジックを検証する。
# ============================================

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

# リポジトリ直下から pytest / unittest を実行しても code/ を import できるようにする
REPO_ROOT = Path(__file__).resolve().parent.parent
CODE_DIR = REPO_ROOT / "code"
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

import event_filter as ef  # noqa: E402

try:
    import advanced_screen as adv  # noqa: E402
    HAS_ADVANCED_SCREEN = True
except ImportError:
    adv = None
    HAS_ADVANCED_SCREEN = False


SAMPLE_JPX_HTML = """
<html><body>
<h1>監理・整理銘柄一覧</h1>
<h2>現在の指定状況</h2>
<h3>監理銘柄（確認中）</h3>
<table>
  <tr><th>指定年月日</th><th>銘柄名</th><th>コード</th><th>市場区分（注）</th><th>詳細</th><th>備考</th></tr>
  <tr><td>2026/10/30</td><td>グローバルセキュリティエキスパート（株）</td><td>4417</td><td>グロース</td><td></td><td></td></tr>
  <tr><td>2026/12/20</td><td>テスト新コード（株）</td><td>２１２Ａ</td><td>プライム</td><td></td><td></td></tr>
</table>
<h3>監理銘柄（審査中）</h3>
<table>
  <tr><th>指定年月日</th><th>銘柄名</th><th>コード</th><th>市場区分（注）</th><th>詳細</th><th>備考</th></tr>
  <tr><td>2026/12/01</td><td>審査テスト（株）</td><td>9999</td><td>スタンダード</td><td></td><td></td></tr>
</table>
<h3>整理銘柄</h3>
<table>
  <tr><th>指定年月日</th><th>銘柄名</th><th>コード</th><th>市場区分（注）</th><th>詳細</th><th>備考</th></tr>
  <tr><td>2026/12/15</td><td>整理テスト（株）</td><td>5029</td><td>グロース</td><td></td><td></td></tr>
</table>
</body></html>
"""


class TestNormalizeCode(unittest.TestCase):
    """証券コード正規化のテスト。"""

    def test_valid_codes(self):
        self.assertEqual(ef.normalize_code4("4417"), "4417")
        self.assertEqual(ef.normalize_code4("4417.T"), "4417")
        self.assertEqual(ef.normalize_code4("44170"), "4417")
        self.assertEqual(ef.normalize_code4("212A0"), "212A")
        self.assertEqual(ef.normalize_code4("４４１７"), "4417")
        self.assertEqual(ef.normalize_code4("2871.0"), "2871")

    def test_invalid_codes(self):
        self.assertIsNone(ef.normalize_code4(None))
        self.assertIsNone(ef.normalize_code4(""))
        self.assertIsNone(ef.normalize_code4("ABCD"))
        self.assertIsNone(ef.normalize_code4("123"))


class TestJpxSupervisionLayer(unittest.TestCase):
    """層1: JPX監理銘柄・整理銘柄パーサーおよび取得フェイルセーフのテスト。"""

    def test_parse_jpx_supervision_html(self):
        mapping = ef.parse_jpx_supervision_html(SAMPLE_JPX_HTML)
        self.assertIn("4417.T", mapping)
        self.assertIn("監理銘柄（確認中）", mapping["4417.T"])
        self.assertIn("2026/10/30", mapping["4417.T"])
        self.assertIn("212A.T", mapping)
        self.assertIn("9999.T", mapping)
        self.assertIn("監理銘柄（審査中）", mapping["9999.T"])
        self.assertIn("5029.T", mapping)
        self.assertIn("整理銘柄", mapping["5029.T"])

    def test_fetch_jpx_failsafe_on_network_error(self):
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("timeout")):
            with self.assertLogs(ef.logger, level=logging.WARNING) as cm:
                mapping = ef.fetch_jpx_supervision_map()
        self.assertEqual(mapping, {})
        self.assertTrue(any("取得に失敗" in msg for msg in cm.output))


class TestEdinetTobLayer(unittest.TestCase):
    """層2: EDINET公開買付書類 (240/270/290) 抽出とAPIキー未設定時のスキップテスト。"""

    def test_extract_290_240_270_and_ignore_acquirer(self):
        payloads = [
            {
                "results": [
                    # 対象企業(4417)自身の意見表明報告書(290)
                    {
                        "edinetCode": "E37111",
                        "secCode": "44170",
                        "docTypeCode": "290",
                        "submitDateTime": "2026-11-02 09:00",
                        "withdrawalStatus": "0",
                        "disclosureStatus": "0",
                    },
                    # 上場買付者(9998)による240: 対象はE37111(4417)であり9998ではない
                    {
                        "edinetCode": "E99998",
                        "secCode": "99980",
                        "subjectEdinetCode": "E37111",
                        "docTypeCode": "240",
                        "submitDateTime": "2026-11-02 09:05",
                        "withdrawalStatus": "0",
                        "disclosureStatus": "0",
                    },
                    # 非上場買付者による公開買付報告書(270): 提出日が最新なので採用される
                    {
                        "edinetCode": "E00001",
                        "secCode": None,
                        "subjectEdinetCode": "E37111",
                        "docTypeCode": "270",
                        "submitDateTime": "2026-12-16 09:00",
                        "withdrawalStatus": "0",
                        "disclosureStatus": "0",
                    },
                    # 自社株TOB (subjectEdinetCode=None かつ自社secCodeあり)
                    {
                        "edinetCode": "E88888",
                        "secCode": "88880",
                        "subjectEdinetCode": None,
                        "docTypeCode": "240",
                        "submitDateTime": "2026-12-10 15:00",
                        "withdrawalStatus": "0",
                        "disclosureStatus": "0",
                    },
                    # 取下げ済み書類は無視
                    {
                        "edinetCode": "E77777",
                        "secCode": "77770",
                        "docTypeCode": "290",
                        "submitDateTime": "2026-12-11 10:00",
                        "withdrawalStatus": "1",
                        "disclosureStatus": "0",
                    },
                    # 対象外書類 (有価証券報告書=120)
                    {
                        "edinetCode": "E27670",
                        "secCode": "27670",
                        "docTypeCode": "120",
                        "submitDateTime": "2026-12-12 10:00",
                        "withdrawalStatus": "0",
                        "disclosureStatus": "0",
                    },
                ]
            }
        ]
        mapping = ef.extract_edinet_tob_map(payloads)
        self.assertIn("4417.T", mapping)
        self.assertIn("docTypeCode=270", mapping["4417.T"])
        self.assertIn("2026-12-16", mapping["4417.T"])
        # 買付者側(9998.T)には誤付与されない
        self.assertNotIn("9998.T", mapping)
        # 自社株TOBは対象
        self.assertIn("8888.T", mapping)
        # 取下げ済み・通常書類は対象外
        self.assertNotIn("7777.T", mapping)
        self.assertNotIn("2767.T", mapping)

    def test_fetch_edinet_skips_when_key_missing(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ef.EDINET_API_KEY_ENV, None)
            with mock.patch("urllib.request.urlopen") as m_open:
                with self.assertLogs(ef.logger, level=logging.INFO) as cm:
                    mapping = ef.fetch_edinet_tob_map("2026-12-30")
        self.assertEqual(mapping, {})
        m_open.assert_not_called()
        self.assertTrue(any("スキップ" in msg for msg in cm.output))

    def test_fetch_edinet_does_not_leak_api_key_on_error(self):
        dummy_key = "DUMMY_KEY_SHOULD_NOT_APPEAR_IN_LOGS"
        http_err = urllib.error.HTTPError(
            url=f"https://example.invalid/?Subscription-Key={dummy_key}",
            code=401,
            msg="Unauthorized",
            hdrs=None,
            fp=None,
        )
        with mock.patch("urllib.request.urlopen", side_effect=http_err):
            with self.assertLogs(ef.logger, level=logging.WARNING) as cm:
                mapping = ef.fetch_edinet_tob_map("2026-12-30", lookback_days=5, api_key=dummy_key)
        self.assertEqual(mapping, {})
        for msg in cm.output:
            self.assertNotIn(dummy_key, msg)


class TestPriceVolumeCompositeAnomaly(unittest.TestCase):
    """層3: 価格・出来高の複合異常検知 (単体条件非発火・複合条件発火) のテスト。"""

    def test_tob_pinning_detects_flat_even_with_last_day_spike(self):
        # 4417型: 19営業日TOB価格(8500円)張り付き後、最終日だけ9390円に急騰
        closes = [8480.0 + (i % 3) * 10.0 for i in range(19)] + [9390.0]
        highs = [c + 15.0 for c in closes[:-1]] + [9390.0]
        lows = [c - 15.0 for c in closes[:-1]] + [8500.0]
        vols = [10000.0] * 19 + [70000.0]
        stats = ef.compute_price_event_stats(highs, lows, closes, vols)
        flag, reason = ef.detect_price_volume_anomaly({"price": 9390.0}, stats)
        self.assertEqual(flag, "event_suspect")
        self.assertIn("TOB張り付き疑い", reason)

    def test_tob_pinning_does_not_trigger_on_normal_vcp_or_single_condition(self):
        # 通常のVCPベース（2767相当: 値幅中央値2.1%, 終値IQR 2.7%, 日次変動1.1%）
        normal_stats = {
            "range_med_20d_pct": 2.14,
            "close_iqr_20d_pct": 2.67,
            "day_chg_med_20d_pct": 1.10,
            "max_vol_ratio_5d": 0.66,
        }
        flag, reason = ef.detect_price_volume_anomaly({"price": 2591.0}, normal_stats)
        self.assertIsNone(flag)
        self.assertIsNone(reason)

        # 単体条件のみ満たすケース（値幅だけ極小だが終値は一方向に上昇トレンド）
        single_only = {
            "range_med_20d_pct": 0.40,
            "close_iqr_20d_pct": 3.50,
            "day_chg_med_20d_pct": 0.80,
            "max_vol_ratio_5d": 1.0,
        }
        flag, _ = ef.detect_price_volume_anomaly({"price": 1000.0}, single_only)
        self.assertIsNone(flag)

    def test_big_vol_pullback_detects_nichirei_pattern(self):
        # 2871 ニチレイ 2026-12-30 実数値相当
        nichirei = {
            "ticker": "2871.T",
            "name": "ニチレイ",
            "price": 2552.5,
            "pivot_v2": 2430.0,
            "stop_v2": 2235.6,
            "dist_high_pct": -7.1,
            "bo_vol_ratio": 8.18,
        }
        flag, reason = ef.detect_price_volume_anomaly(nichirei, None)
        self.assertEqual(flag, "event_suspect")
        self.assertIn("大出来高反落", reason)

    def test_big_vol_pullback_does_not_trigger_on_single_or_earnings_breakout(self):
        base = {
            "price": 2552.5,
            "pivot_v2": 2430.0,
            "stop_v2": 2235.6,
            "dist_high_pct": -7.1,
            "bo_vol_ratio": 8.18,
        }
        # 1) 好決算の大陽線ブレイク（出来高8倍だが高値張り付き＝反落していない）
        good_earnings = dict(base, dist_high_pct=-0.5)
        self.assertEqual(ef.detect_price_volume_anomaly(good_earnings), (None, None))

        # 2) ピボット超過が +5% 以内（適正買いゾーン内）
        in_zone = dict(base, price=2500.0)  # +2.88%
        self.assertEqual(ef.detect_price_volume_anomaly(in_zone), (None, None))

        # 3) 実効損切り幅が -10% 以内（リスク許容内）
        tight_stop = dict(base, stop_v2=2350.0)  # -7.9%
        self.assertEqual(ef.detect_price_volume_anomaly(tight_stop), (None, None))

        # 4) 出来高比が 5倍以下
        mod_vol = dict(base, bo_vol_ratio=3.5)
        self.assertEqual(ef.detect_price_volume_anomaly(mod_vol), (None, None))


class TestIntegrationFilterAndOutcomes(unittest.TestCase):
    """統合フィルタ適用・後方互換・outcomes除外ルールのテスト。"""

    def test_apply_event_filters_preserves_scores_and_separates_hard_excluded(self):
        cands = [
            {
                "ticker": "2871.T", "name": "ニチレイ", "score": 96.8, "grade": "S", "pool": "C",
                "price": 2552.5, "pivot_v2": 2430.0, "stop_v2": 2235.6,
                "dist_high_pct": -7.1, "bo_vol_ratio": 8.18,
            },
            {
                "ticker": "4417.T", "name": "GSX", "score": 95.9, "grade": "S", "pool": "C",
                "price": 9390.0, "pivot_v2": 8680.0, "stop_v2": 8286.3,
                "dist_high_pct": 0.0, "bo_vol_ratio": None,
            },
            {
                "ticker": "2767.T", "name": "円谷フィールズHD", "score": 94.8, "grade": "S", "pool": "A",
                "price": 2591.0, "pivot_v2": 2635.0, "stop_v2": 2439.4,
                "dist_high_pct": -3.2, "bo_vol_ratio": None,
            },
            {
                "ticker": "9990.T", "name": "TOB対象テスト", "score": 88.0, "grade": "S", "pool": "B",
                "price": 1000.0, "pivot_v2": 990.0, "stop_v2": 920.0,
                "dist_high_pct": -1.0, "bo_vol_ratio": 1.8,
            },
        ]
        jpx_map = {"4417.T": "JPX監理銘柄（確認中）(指定日 2026/10/30)"}
        edinet_map = {"9990.T": "EDINET 意見表明報告書(docTypeCode=290, 提出日 2026-12-20)"}

        kept, excluded = ef.apply_event_filters(cands, jpx_map, edinet_map)

        # 4417 はハード除外され candidates に残らない
        self.assertEqual([e["code"] for e in excluded], ["4417"])
        self.assertEqual(excluded[0]["ticker"], "4417.T")
        self.assertEqual(excluded[0]["name"], "GSX")
        self.assertIn("JPX監理銘柄", excluded[0]["reason"])
        self.assertNotIn("4417.T", [c["ticker"] for c in kept])

        by_ticker = {c["ticker"]: c for c in kept}
        # スコア・既存フィールドは不変
        self.assertEqual(by_ticker["2871.T"]["score"], 96.8)
        self.assertEqual(by_ticker["2871.T"]["event_flag"], "event_suspect")
        self.assertIn("大出来高反落", by_ticker["2871.T"]["event_reason"])

        self.assertEqual(by_ticker["9990.T"]["score"], 88.0)
        self.assertEqual(by_ticker["9990.T"]["event_flag"], "tob")
        self.assertIn("EDINET", by_ticker["9990.T"]["event_reason"])

        self.assertEqual(by_ticker["2767.T"]["score"], 94.8)
        self.assertIsNone(by_ticker["2767.T"]["event_flag"])
        self.assertIsNone(by_ticker["2767.T"]["event_reason"])

    def test_should_include_in_outcomes(self):
        excluded_set = {"4417.T"}
        self.assertFalse(ef.should_include_in_outcomes({"ticker": "4417.T", "event_flag": None}, excluded_set))
        self.assertFalse(ef.should_include_in_outcomes({"ticker": "9990.T", "event_flag": "tob"}, excluded_set))
        self.assertTrue(ef.should_include_in_outcomes({"ticker": "2871.T", "event_flag": "event_suspect"}, excluded_set))
        self.assertTrue(ef.should_include_in_outcomes({"ticker": "2767.T", "event_flag": None}, excluded_set))

    @unittest.skipUnless(HAS_ADVANCED_SCREEN, "advanced_screen の依存ライブラリが無い環境ではスキップ")
    def test_advanced_screen_funnel_and_update_outcomes(self):
        metrics = [
            {"ticker": "4417.T", "tt_pass": 7, "rs_pct": 99.6, "dist_high_pct": 0.0, "turnover_oku": 6.8},
            {"ticker": "2871.T", "tt_pass": 7, "rs_pct": 89.5, "dist_high_pct": -7.1, "turnover_oku": 39.5},
            {"ticker": "2767.T", "tt_pass": 7, "rs_pct": 96.1, "dist_high_pct": -3.2, "turnover_oku": 5.6},
        ]
        jpx_map = {"4417.T": "JPX監理銘柄（確認中）"}
        funnel = adv.funnel_counts(metrics, n_candidates=2, jpx_excluded_map=jpx_map)
        stages = {row["stage"]: row["count"] for row in funnel}
        self.assertEqual(stages["売買代金 3億円以上"], 3)
        self.assertEqual(stages["イベント除外後（監理・整理銘柄）"], 2)
        self.assertEqual(stages["候補"], 2)

        cands = [
            {
                "ticker": "2871.T", "name": "ニチレイ", "grade": "S", "type": "ブレイク",
                "score": 96.8, "pool": "C", "pivot_v2": 2430.0, "stop_v2": 2235.6,
                "price": 2552.5, "event_flag": "event_suspect", "event_reason": "大出来高反落",
            },
            {
                "ticker": "9990.T", "name": "TOBテスト", "grade": "S", "type": "ベース形成",
                "score": 90.0, "pool": "B", "pivot_v2": 1000.0, "stop_v2": 920.0,
                "price": 1010.0, "event_flag": "tob", "event_reason": "EDINET 意見表明報告書",
            },
            {
                "ticker": "2767.T", "name": "円谷フィールズHD", "grade": "S", "type": "ベース形成",
                "score": 94.8, "pool": "A", "pivot_v2": 2635.0, "stop_v2": 2439.4,
                "price": 2591.0, "event_flag": None, "event_reason": None,
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            out = adv.update_outcomes(
                "2026-12-30",
                cands,
                {"2871.T": 2552.5, "9990.T": 1010.0, "2767.T": 2591.0},
                base,
                bench_price=419.0,
                excluded_tickers={"4417.T"},
            )
            saved = json.loads((base / "outcomes.json").read_text(encoding="utf-8"))
            self.assertEqual(len(out["picks"]), 2)
            self.assertEqual(len(saved["picks"]), 2)
            by_t = {p["ticker"]: p for p in saved["picks"]}
            self.assertNotIn("9990.T", by_t)
            self.assertEqual(by_t["2871.T"]["event_flag"], "event_suspect")
            self.assertIsNone(by_t["2767.T"]["event_flag"])


if __name__ == "__main__":
    unittest.main()
