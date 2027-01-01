# ============================================
# event_filter.py - イベント歪み銘柄の除外・フラグ付与モジュール
# ============================================
# TOB・監理銘柄・上場廃止予定・ニュース起因の異常スパイク等による
# スクリーニング歪みを検知し、以下の3層で処理する。
#
#   層1: JPX監理銘柄・整理銘柄一覧 -> 候補から完全除外（ハード除外）
#   層2: EDINET API v2 公開買付関連書類 (docTypeCode 240/270/290、直近90日)
#        -> event_flag="tob" を付与（APIキー未設定時はスキップ）
#   層3: 価格・出来高の複合異常
#        (a) TOB張り付き検知（直近20日の日次値幅率中央値・終値IQR・日次変動が極小）
#        (b) 大出来高反落（1日出来高比5倍超 + 高値から-5%以上反落
#                         + ピボット+5%超過 + 実効損切り幅-10%超の複合）
#        -> event_flag="event_suspect" を付与（単体条件では付けない）
#
# GitHub Actions の最小CI環境 (pytestのみ) でも単体テストが動作するよう、
# 本モジュールは Python 標準ライブラリのみで実装している。
# ============================================

from __future__ import annotations

import datetime
import json
import logging
import math
import os
import re
import statistics
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any

logger = logging.getLogger(__name__)

# 層1: JPX 監理・整理銘柄一覧（株式）公式ページ
JPX_SUPERVISION_URL = "https://www.jpx.co.jp/listing/market-alerts/supervision/index.html"

# 層2: EDINET API v2 書類一覧エンドポイントおよび対象書類コード
EDINET_DOCUMENTS_URL = "https://api.edinet-fsa.go.jp/api/v2/documents.json"
EDINET_API_KEY_ENV = "EDINET_API_KEY"
EDINET_LOOKBACK_DAYS = 90
EDINET_TOB_DOC_TYPES: dict[str, str] = {
    "240": "公開買付届出書",
    "270": "公開買付報告書",
    "290": "意見表明報告書",
}
# 同日提出時の優先表示順（結果報告 > 意見表明 > 届出）
_EDINET_DOC_PRIORITY: dict[str, int] = {"270": 3, "290": 2, "240": 1}

# 層3(a): TOB張り付き検知の複合閾値（すべてANDで判定）
TOB_PIN_WINDOW = 20
TOB_PIN_MAX_RANGE_MED_PCT = 0.60      # 直近20営業日の日次値幅率中央値の上限 (%)
TOB_PIN_MAX_CLOSE_IQR_PCT = 1.20      # 直近20営業日の終値四分位範囲率の上限 (%)
TOB_PIN_MAX_DAY_CHG_MED_PCT = 0.30    # 直近20営業日の終値前日比絶対値中央値の上限 (%)

# 層3(b): 大出来高反落検知の複合閾値（4条件すべてANDで判定）
SPIKE_MIN_VOL_RATIO = 5.0             # 1日出来高比 (50日平均比) がこの値を超える
SPIKE_MAX_DIST_HIGH_PCT = -5.0        # 52週高値からの乖離がこの値以下 (-5%以上反落)
SPIKE_MIN_EXT_PIVOT_PCT = 5.0         # ピボット超過率がこの値を超える (+5%超)
SPIKE_MAX_EFF_STOP_PCT = -10.0        # 現値から損切りまでの実効幅がこの値未満 (-10%超)

_CODE4_RE = re.compile(r"^[0-9][0-9A-Z]{3}$")


def normalize_code4(raw: Any) -> str | None:
    """東証4桁コード（英字混じり含む）または5桁EDINET証券コードから4桁コードを抽出する。"""
    if raw is None:
        return None
    s = unicodedata.normalize("NFKC", str(raw)).strip().upper()
    if s.endswith(".T"):
        s = s[:-2]
    if s.endswith(".0"):
        s = s[:-2]
    # EDINETのsecCodeは原則5桁（例: 44170, 212A0）
    if len(s) == 5 and s.endswith("0"):
        s = s[:4]
    if _CODE4_RE.match(s):
        return s
    return None


def code4_to_ticker(code4: str) -> str:
    """4桁コードを yfinance 形式ティッカー (<code4>.T) に変換する。"""
    return f"{code4}.T"


# --------------------------------------------
# 層1: JPX 監理銘柄・整理銘柄一覧
# --------------------------------------------

class _JpxSupervisionParser(HTMLParser):
    """JPX 監理・整理銘柄一覧HTMLからセクション見出しとテーブル行を抽出するパーサー。"""

    def __init__(self) -> None:
        super().__init__()
        self.sections: list[tuple[str, list[list[str]]]] = []
        self._cur_heading = ""
        self._in_heading = False
        self._heading_buf: list[str] = []
        self._in_table = False
        self._cur_table: list[list[str]] = []
        self._cur_row: list[str] | None = None
        self._cur_cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in ("h2", "h3", "h4"):
            self._in_heading = True
            self._heading_buf = []
        elif tag == "table":
            self._in_table = True
            self._cur_table = []
        elif tag == "tr" and self._in_table:
            self._cur_row = []
        elif tag in ("td", "th") and self._cur_row is not None:
            self._cur_cell = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("h2", "h3", "h4") and self._in_heading:
            text = " ".join("".join(self._heading_buf).split())
            if text:
                self._cur_heading = text
            self._in_heading = False
            self._heading_buf = []
        elif tag in ("td", "th") and self._cur_cell is not None and self._cur_row is not None:
            self._cur_row.append(" ".join("".join(self._cur_cell).split()))
            self._cur_cell = None
        elif tag == "tr" and self._cur_row is not None:
            if any(c for c in self._cur_row):
                self._cur_table.append(self._cur_row)
            self._cur_row = None
        elif tag == "table" and self._in_table:
            self.sections.append((self._cur_heading, self._cur_table))
            self._in_table = False
            self._cur_table = []

    def handle_data(self, data: str) -> None:
        if self._in_heading:
            self._heading_buf.append(data)
        if self._cur_cell is not None:
            self._cur_cell.append(data)


def parse_jpx_supervision_html(html: str) -> dict[str, str]:
    """
    JPX 監理・整理銘柄一覧のHTMLを解析し、{ティッカー: 除外理由} の辞書を返す。
    対象セクションは監理銘柄（確認中/審査中）および整理銘柄。
    """
    parser = _JpxSupervisionParser()
    parser.feed(html)

    result: dict[str, str] = {}
    for heading, rows in parser.sections:
        if not rows:
            continue
        # 監理・整理銘柄以外の汎用テーブルを誤読しないためのラベル判定
        is_target_heading = ("監理" in heading) or ("整理" in heading)
        header = rows[0]
        code_idx = next((i for i, h in enumerate(header) if "コード" in h), None)
        date_idx = next((i for i, h in enumerate(header) if "指定" in h and "日" in h), None)

        if not is_target_heading and code_idx is None:
            continue

        label = heading if is_target_heading else "監理・整理銘柄"
        data_rows = rows[1:] if code_idx is not None else rows

        for row in data_rows:
            code4 = None
            if code_idx is not None and code_idx < len(row):
                code4 = normalize_code4(row[code_idx])
            if code4 is None:
                # 列位置が変わった場合のフォールバック検索
                for cell in row:
                    cand = normalize_code4(cell)
                    if cand is not None:
                        code4 = cand
                        break
            if code4 is None:
                continue

            ticker = code4_to_ticker(code4)
            date_str = ""
            if date_idx is not None and date_idx < len(row):
                date_str = row[date_idx].strip()

            reason = f"JPX{label}"
            if date_str:
                reason = f"{reason}(指定日 {date_str})"

            if ticker in result:
                # 整理銘柄を優先し、重複時は理由を統合
                if "整理" in reason and "整理" not in result[ticker]:
                    result[ticker] = f"{reason} / {result[ticker]}"
                elif reason not in result[ticker]:
                    result[ticker] = f"{result[ticker]} / {reason}"
            else:
                result[ticker] = reason

    return result


def fetch_jpx_supervision_map(
    url: str = JPX_SUPERVISION_URL,
    timeout: int = 20,
) -> dict[str, str]:
    """
    JPX公式の監理・整理銘柄一覧を日次取得し、{ティッカー: 除外理由} を返す。
    取得または解析に失敗しても例外は投げず、ログを残して空辞書で続行する。
    """
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                logger.warning(f"JPX監理・整理銘柄一覧のHTTPステータス異常: {status}")
                return {}
            html = resp.read().decode("utf-8", errors="replace")
        mapping = parse_jpx_supervision_html(html)
        logger.info(f"JPX監理・整理銘柄一覧を取得: {len(mapping)} 銘柄")
        return mapping
    except Exception as e:
        logger.warning(f"JPX監理・整理銘柄一覧の取得に失敗（除外なしで続行）: {e}")
        return {}


# --------------------------------------------
# 層2: EDINET API v2 公開買付関連書類 (240/270/290)
# --------------------------------------------

def extract_edinet_tob_map(daily_payloads: list[dict[str, Any]]) -> dict[str, str]:
    """
    複数日分の EDINET 書類一覧レスポンスから、公開買付関連書類 (240/270/290) の
    対象銘柄を抽出し、{ティッカー: 理由} を返す。

    - docTypeCode="290" (意見表明報告書): 提出者自身が対象会社のため secCode を直接使用
    - docTypeCode="240"/"270" (公開買付届出書/報告書): subjectEdinetCode から対象会社の
      secCode を解決（全レコードの edinetCode -> secCode 対応表を利用）。
      自社株TOB等で subjectEdinetCode が空かつ secCode がある場合は secCode を使用。
    """
    edinet_to_ticker: dict[str, str] = {}
    all_docs: list[dict[str, Any]] = []

    for payload in daily_payloads:
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            continue
        for doc in results:
            if not isinstance(doc, dict):
                continue
            all_docs.append(doc)
            ecode = doc.get("edinetCode")
            code4 = normalize_code4(doc.get("secCode"))
            if ecode and code4:
                edinet_to_ticker[str(ecode).strip()] = code4_to_ticker(code4)

    # {ticker: (submit_date, priority, reason)}
    best: dict[str, tuple[str, int, str]] = {}

    for doc in all_docs:
        doc_type = str(doc.get("docTypeCode") or "").strip()
        if doc_type not in EDINET_TOB_DOC_TYPES:
            continue
        # 取下げ済み・不開示書類は対象外
        if str(doc.get("withdrawalStatus") or "0") == "1":
            continue
        if str(doc.get("disclosureStatus") or "0") == "1":
            continue

        subj_ecode = str(doc.get("subjectEdinetCode") or "").strip()
        own_code4 = normalize_code4(doc.get("secCode"))
        own_ticker = code4_to_ticker(own_code4) if own_code4 else None

        target_ticker: str | None = None
        if doc_type == "290":
            # 意見表明報告書の提出者は被買付会社（対象銘柄）そのもの
            target_ticker = own_ticker or (edinet_to_ticker.get(subj_ecode) if subj_ecode else None)
        else:
            # 240/270 の提出者は買付者側のため、対象会社の subjectEdinetCode を最優先で解決
            if subj_ecode:
                target_ticker = edinet_to_ticker.get(subj_ecode)
            elif own_ticker:
                # subjectEdinetCode が空で上場企業自身が提出する場合は自社株TOB
                target_ticker = own_ticker

        if not target_ticker:
            continue

        submit_raw = str(doc.get("submitDateTime") or "").strip()
        submit_date = submit_raw[:10] if len(submit_raw) >= 10 else submit_raw
        doc_name = EDINET_TOB_DOC_TYPES[doc_type]
        reason = (
            f"EDINET {doc_name}(docTypeCode={doc_type}, 提出日 {submit_date})"
            if submit_date
            else f"EDINET {doc_name}(docTypeCode={doc_type})"
        )
        prio = _EDINET_DOC_PRIORITY.get(doc_type, 0)
        rank = (submit_date, prio)
        prev = best.get(target_ticker)
        if prev is None or rank > (prev[0], prev[1]):
            best[target_ticker] = (submit_date, prio, reason)

    return {ticker: info[2] for ticker, info in best.items()}


def fetch_edinet_tob_map(
    asof: str,
    lookback_days: int = EDINET_LOOKBACK_DAYS,
    api_key: str | None = None,
    timeout: int = 15,
    base_url: str = EDINET_DOCUMENTS_URL,
) -> dict[str, str]:
    """
    基準日 asof から直近 lookback_days 暦日以内の EDINET 書類一覧を取得し、
    公開買付関連書類 (240/270/290) がある対象銘柄の {ティッカー: 理由} を返す。

    環境変数 EDINET_API_KEY が未設定の場合は API を呼ばずログを残して空辞書を返す。
    """
    key = (api_key if api_key is not None else os.environ.get(EDINET_API_KEY_ENV, "")).strip()
    if not key:
        logger.info(
            f"{EDINET_API_KEY_ENV} が未設定のため、EDINET公開買付書類チェックをスキップします。"
        )
        return {}

    try:
        asof_d = datetime.date.fromisoformat(asof)
    except ValueError as e:
        logger.warning(f"EDINETチェック用の基準日パースに失敗 ({asof}): {e}")
        return {}

    payloads: list[dict[str, Any]] = []
    errors = 0
    queried = 0

    for offset in range(max(lookback_days, 1)):
        d = asof_d - datetime.timedelta(days=offset)
        # EDINET は原則平日のみ提出されるため土日はスキップ
        if d.weekday() >= 5:
            continue
        date_str = d.isoformat()
        query = urllib.parse.urlencode({
            "date": date_str,
            "type": "2",
            "Subscription-Key": key,
        })
        url = f"{base_url}?{query}"
        queried += 1
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(body, dict):
                # EDINETはHTTP 200でもmetadata.statusで認証エラー等を返す場合がある
                meta_status = str((body.get("metadata") or {}).get("status", "200"))
                if meta_status in ("401", "403"):
                    logger.warning(
                        f"EDINET API 認証エラー (status={meta_status}) のためチェックを中断します。"
                    )
                    return {}
                payloads.append(body)
        except urllib.error.HTTPError as e:
            # ログにURL(APIキー)を含めないようステータスコードと日付のみ記録
            if e.code in (401, 403):
                logger.warning(
                    f"EDINET API 認証エラー (HTTP {e.code}) のためチェックを中断します。"
                )
                return {}
            errors += 1
            logger.warning(f"EDINET API 取得失敗 (date={date_str}, HTTP {e.code})")
        except Exception as e:
            errors += 1
            logger.warning(f"EDINET API 取得失敗 (date={date_str}, {type(e).__name__})")

    mapping = extract_edinet_tob_map(payloads)
    logger.info(
        f"EDINET公開買付チェック完了: {queried} 営業日照会 / 該当 {len(mapping)} 銘柄"
        + (f" (エラー {errors} 日)" if errors else "")
    )
    return mapping


# --------------------------------------------
# 層3: 価格・出来高の複合異常検知
# --------------------------------------------

def _is_valid_num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def compute_price_event_stats(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    volumes: list[float],
) -> dict[str, float | None]:
    """
    価格・出来高系列（古い順→新しい順）からイベント複合異常の判定用指標を算出する。
    pandas に依存せず標準ライブラリのみで動作する。
    """
    n = min(len(highs), len(lows), len(closes), len(volumes))
    clean_h: list[float] = []
    clean_l: list[float] = []
    clean_c: list[float] = []
    clean_v: list[float] = []
    for i in range(n):
        h, lo, c, v = highs[i], lows[i], closes[i], volumes[i]
        if _is_valid_num(h) and _is_valid_num(lo) and _is_valid_num(c) and c > 0:
            clean_h.append(float(h))
            clean_l.append(float(lo))
            clean_c.append(float(c))
            clean_v.append(float(v) if _is_valid_num(v) and v >= 0 else 0.0)

    m = len(clean_c)
    range_med_20d_pct: float | None = None
    close_iqr_20d_pct: float | None = None
    day_chg_med_20d_pct: float | None = None
    max_vol_ratio_5d: float | None = None

    if m >= TOB_PIN_WINDOW:
        h20 = clean_h[-TOB_PIN_WINDOW:]
        l20 = clean_l[-TOB_PIN_WINDOW:]
        c20 = clean_c[-TOB_PIN_WINDOW:]

        # 日次値幅率 (%) の中央値
        rng_pcts = [(h - lo) / c * 100.0 for h, lo, c in zip(h20, l20, c20) if c > 0]
        if rng_pcts:
            range_med_20d_pct = round(statistics.median(rng_pcts), 3)

        # 終値の四分位範囲率 (%) — 最終日の1日急騰など外れ値に耐性を持つ水平判定指標
        cs = sorted(c20)
        med_c = statistics.median(cs)
        if med_c > 0:
            q1 = cs[len(cs) // 4]
            q3 = cs[(3 * len(cs)) // 4]
            close_iqr_20d_pct = round((q3 - q1) / med_c * 100.0, 3)

        # 終値の前日比絶対値 (%) の中央値
        day_chgs = [
            abs(c20[i] / c20[i - 1] - 1.0) * 100.0
            for i in range(1, len(c20))
            if c20[i - 1] > 0
        ]
        if day_chgs:
            day_chg_med_20d_pct = round(statistics.median(day_chgs), 3)

    # 直近5営業日の最大1日出来高比（各日時点の50日平均出来高比）
    if m >= 50:
        ratios: list[float] = []
        for idx in range(m - 5, m):
            win_start = idx - 49
            if win_start < 0:
                continue
            avg50 = sum(clean_v[win_start:idx + 1]) / 50.0
            if avg50 > 0:
                ratios.append(clean_v[idx] / avg50)
        if ratios:
            max_vol_ratio_5d = round(max(ratios), 2)

    return {
        "range_med_20d_pct": range_med_20d_pct,
        "close_iqr_20d_pct": close_iqr_20d_pct,
        "day_chg_med_20d_pct": day_chg_med_20d_pct,
        "max_vol_ratio_5d": max_vol_ratio_5d,
    }


def detect_price_volume_anomaly(
    candidate: dict[str, Any],
    stats: dict[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    """
    価格・出来高の複合異常を判定し、(event_flag, event_reason) を返す。
    好決算ブレイク等の誤除外を防ぐため、必ず複数条件の複合(AND)のみで発火させる。

    (a) TOB張り付き検知:
        直近20営業日の日次値幅率中央値 <= 0.60%
        AND 終値IQR率 <= 1.20%
        AND 終値前日比絶対値中央値 <= 0.30%
    (b) 大出来高反落検知:
        1日出来高比 > 5.0倍
        AND 52週高値から -5.0%以上反落 (dist_high_pct <= -5.0)
        AND ピボット超過 > +5.0%
        AND 実効損切り幅 < -10.0%
    """
    reasons: list[str] = []
    st = stats or {}

    # (a) TOB張り付き検知（3条件すべて必須）
    rng_med = st.get("range_med_20d_pct")
    close_iqr = st.get("close_iqr_20d_pct")
    day_chg_med = st.get("day_chg_med_20d_pct")
    if (
        _is_valid_num(rng_med)
        and _is_valid_num(close_iqr)
        and _is_valid_num(day_chg_med)
        and rng_med <= TOB_PIN_MAX_RANGE_MED_PCT
        and close_iqr <= TOB_PIN_MAX_CLOSE_IQR_PCT
        and day_chg_med <= TOB_PIN_MAX_DAY_CHG_MED_PCT
    ):
        reasons.append(
            f"TOB張り付き疑い(20日値幅中央値{rng_med:.2f}%/終値IQR{close_iqr:.2f}%/日次変動中央値{day_chg_med:.2f}%)"
        )

    # (b) 大出来高反落検知（4条件すべて必須）
    bo_vr = candidate.get("bo_vol_ratio")
    max_vr = st.get("max_vol_ratio_5d")
    vol_candidates = [float(x) for x in (bo_vr, max_vr) if _is_valid_num(x)]
    vol_ratio = max(vol_candidates) if vol_candidates else None

    dist_high = candidate.get("dist_high_pct")
    price = candidate.get("price")
    pivot = candidate.get("pivot_v2") if _is_valid_num(candidate.get("pivot_v2")) else candidate.get("pivot_price")
    stop = candidate.get("stop_v2") if _is_valid_num(candidate.get("stop_v2")) else candidate.get("stop_price")

    if (
        vol_ratio is not None
        and _is_valid_num(dist_high)
        and _is_valid_num(price)
        and price > 0
        and _is_valid_num(pivot)
        and pivot > 0
        and _is_valid_num(stop)
        and stop > 0
    ):
        ext_pivot_pct = (float(price) / float(pivot) - 1.0) * 100.0
        eff_stop_pct = (float(stop) / float(price) - 1.0) * 100.0
        if (
            vol_ratio > SPIKE_MIN_VOL_RATIO
            and float(dist_high) <= SPIKE_MAX_DIST_HIGH_PCT
            and ext_pivot_pct > SPIKE_MIN_EXT_PIVOT_PCT
            and eff_stop_pct < SPIKE_MAX_EFF_STOP_PCT
        ):
            reasons.append(
                f"大出来高反落(出来高比{vol_ratio:.2f}倍/高値比{float(dist_high):.1f}%/"
                f"ピボット比{ext_pivot_pct:+.1f}%/実効損切り{eff_stop_pct:.1f}%)"
            )

    if reasons:
        return "event_suspect", " / ".join(reasons)
    return None, None


# --------------------------------------------
# 統合フィルタ適用 & outcomes pick 判定
# --------------------------------------------

def split_hard_excluded(
    items: list[dict[str, Any]],
    jpx_excluded_map: dict[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """
    JPX監理・整理銘柄に該当する候補をハード除外し、(残存リスト, 除外記録リスト) を返す。
    除外記録はコード・ティッカー・銘柄名・理由を保持する。
    """
    kept: list[dict[str, Any]] = []
    excluded: list[dict[str, str]] = []
    for item in items:
        ticker = str(item.get("ticker", ""))
        reason = jpx_excluded_map.get(ticker)
        if reason:
            code4 = normalize_code4(ticker) or ticker.replace(".T", "")
            excluded.append({
                "code": code4,
                "ticker": ticker,
                "name": str(item.get("name", "")),
                "reason": reason,
            })
        else:
            kept.append(item)
    return kept, excluded


def annotate_event_flags(
    cands: list[dict[str, Any]],
    edinet_tob_map: dict[str, str] | None = None,
    stats_map: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """
    残存候補の各件に event_flag (None / 'tob' / 'event_suspect') と event_reason を付与する。
    既存フィールド（score / grade / pool 等）は一切変更しない。
    """
    edinet_map = edinet_tob_map or {}
    st_map = stats_map or {}

    for m in cands:
        ticker = str(m.get("ticker", ""))
        tob_reason = edinet_map.get(ticker)
        anom_flag, anom_reason = detect_price_volume_anomaly(m, st_map.get(ticker))

        if tob_reason:
            m["event_flag"] = "tob"
            m["event_reason"] = f"{tob_reason} / {anom_reason}" if anom_reason else tob_reason
        elif anom_flag:
            m["event_flag"] = anom_flag
            m["event_reason"] = anom_reason
        else:
            m["event_flag"] = None
            m["event_reason"] = None

    return cands


def apply_event_filters(
    cands: list[dict[str, Any]],
    jpx_excluded_map: dict[str, str] | None = None,
    edinet_tob_map: dict[str, str] | None = None,
    stats_map: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """
    候補リストに対して層1(ハード除外)と層2/3(ソフトフラグ付与)を一括適用する。
    戻り値: (フラグ付与済みの残存候補リスト, ハード除外リスト)
    """
    kept, excluded = split_hard_excluded(cands, jpx_excluded_map or {})
    annotate_event_flags(kept, edinet_tob_map=edinet_tob_map, stats_map=stats_map)
    return kept, excluded


def should_include_in_outcomes(
    cand: dict[str, Any],
    excluded_tickers: set[str] | None = None,
) -> bool:
    """
    outcomes.json の pick 生成対象に含めるべきか判定する。
    - ハード除外銘柄および event_flag == 'tob' は検証母集団の汚染防止のため除外 (False)
    - event_flag == 'event_suspect' および None は pick 対象に残す (True)
    """
    ticker = str(cand.get("ticker", ""))
    if excluded_tickers and ticker in excluded_tickers:
        return False
    if cand.get("event_flag") == "tob":
        return False
    return True
