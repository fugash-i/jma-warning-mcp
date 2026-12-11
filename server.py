#!/usr/bin/env python3
"""気象庁の警報・注意報／天気予報を返す MCP サーバー（stdio）.

データ源（すべて気象庁の防災情報 JSON. APIキー・登録不要）:
    警報・注意報   {BASE}/warning/data/r8/{office}.json
    天気予報       {BASE}/forecast/data/forecast/{office}.json
    地域マスタ     {BASE}/common/const/area.json

`r8` は令和8年(2026)の警報名称改正にあわせて新設された現行パス.
旧パス `warning/data/warning/{office}.json` は全国的に 2026-05 下旬で
更新が止まっている（HTTP 200 で古いデータを返し続ける）ため使用しない.
"""

from __future__ import annotations

import json
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from mcp.server import MCPServer

BASE = "https://www.jma.go.jp/bosai"
WARNING_URL = BASE + "/warning/data/r8/{office}.json"
FORECAST_URL = BASE + "/forecast/data/forecast/{office}.json"
AREA_URL = BASE + "/common/const/area.json"

USER_AGENT = "jma-warning-mcp/0.1 (personal use)"
HTTP_TIMEOUT = 15
DATA_TTL = 60  # 気象庁側の cache-control: max-age=60 に合わせる
AREA_TTL = 7 * 24 * 3600

CACHE_DIR = Path(__file__).resolve().parent / ".cache"

# --------------------------------------------------------------------------
# 警報種別コード
#
# 気象庁はコード対応表を公開していないため、全58官署の r8 実データと
# headlineText の突き合わせから作成した表。`True` は実データで確認済み。
# r8 では旧体系から番号が振り直されている（旧 03=洪水警報 → 新 03=大雨警報）
# ので、未確認のコードを旧表から類推して埋めることはしない。
# --------------------------------------------------------------------------
WARNING_KINDS: dict[str, tuple[str, int]] = {
    # 大雨（浸水害）・洪水系 — VPWW55
    "33": ("大雨特別警報", 5),
    "43": ("大雨危険警報", 4),
    "03": ("大雨警報", 3),
    "10": ("大雨注意報", 2),
    # 土砂災害系 — VPWW56
    "49": ("土砂災害危険警報", 4),
    "09": ("土砂災害警報", 3),
    "29": ("土砂災害注意報", 2),
    # 風・波浪・その他 — VPWW58 / 59 / 61
    "15": ("強風注意報", 2),
    "16": ("波浪注意報", 2),
    "14": ("雷注意報", 2),
    "20": ("濃霧注意報", 2),
    "21": ("乾燥注意報", 2),
}

# 未知コードに出会ったときに、せめて種別の系統だけは示すための対応。
DATATYPE_FAMILY: dict[str, str] = {
    "VPWW55": "大雨・洪水",
    "VPWW56": "土砂災害",
    "VPWW57": "高潮・洪水など",
    "VPWW58": "風",
    "VPWW59": "波浪",
    "VPWW61": "雷・濃霧・乾燥など",
}

# status がこれらのときは「現在は出ていない」扱い。
# 「危険警報から警報」のような遷移表記は、遷移後の階級が今出ているので有効とする。
INACTIVE_STATUSES = {"解除"}

server = MCPServer("jma-warning", version="0.1.0")

_mem_cache: dict[str, tuple[float, Any]] = {}


# --------------------------------------------------------------------------
# HTTP / キャッシュ
# --------------------------------------------------------------------------
def _fetch_json(url: str, ttl: int) -> Any:
    now = time.time()
    hit = _mem_cache.get(url)
    if hit and now - hit[0] < ttl:
        return hit[1]
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as res:
        data = json.load(res)
    _mem_cache[url] = (now, data)
    return data


def _area_master() -> dict[str, Any]:
    """地域マスタ。滅多に変わらないのでディスクにも保存する。"""
    cached = CACHE_DIR / "area.json"
    if cached.exists() and time.time() - cached.stat().st_mtime < AREA_TTL:
        return json.loads(cached.read_text(encoding="utf-8"))
    data = _fetch_json(AREA_URL, AREA_TTL)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


# --------------------------------------------------------------------------
# 地域コードの解決
# --------------------------------------------------------------------------
# class10s を class15s より先に見る。同じコードが両方に存在することがあり
# （例 110030 秩父地方）、class15s 側は parent が自分自身を指していて遡れない。
LEVELS = ("class20s", "class10s", "class15s", "offices", "centers")


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s).strip().lower()


def _lookup_name(code: str) -> str:
    area = _area_master()
    for lv in LEVELS:
        if code in area[lv]:
            return area[lv][code]["name"]
    return code


def _office_of(code: str) -> str | None:
    """任意の地域コードから、データ取得単位である府県予報区コードまで遡る。

    同一コードが複数の階層に存在し、片方の parent が自分自身を指している
    ケースがあるため、「自分以外を指す親」だけを候補にして遡る。
    """
    area = _area_master()
    if code in area["offices"]:
        return code
    cur: str | None = code
    seen: set[str] = set()
    while cur and cur not in seen:
        seen.add(cur)
        parents = [
            p
            for lv in ("class20s", "class10s", "class15s")
            if cur in area[lv]
            for p in [area[lv][cur].get("parent")]
            if p and p != cur
        ]
        if not parents:
            return None
        # 府県予報区に直接届く親があればそれを優先する
        cur = next((p for p in parents if p in area["offices"]), parents[0])
        if cur in area["offices"]:
            return cur
    return None


def _resolve(query: str) -> list[tuple[str, str, str]]:
    """地名 or コードを (level, code, name) の候補リストに解決する。"""
    area = _area_master()
    q = _norm(query)

    # コード直指定
    for lv in LEVELS:
        if query in area[lv]:
            return [(lv, query, area[lv][query]["name"])]

    exact: list[tuple[str, str, str]] = []
    partial: list[tuple[str, str, str]] = []
    for lv in LEVELS:
        for code, v in area[lv].items():
            name = v["name"]
            n = _norm(name)
            if n == q or _norm(v.get("kana", "")) == q:
                exact.append((lv, code, name))
            elif q and (q in n or n in q):
                partial.append((lv, code, name))

    # 同じコードが複数階層に載っていることがあるので LEVELS の優先順で1件に畳む
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for cand in exact or partial:
        if cand[1] not in seen:
            seen.add(cand[1])
            out.append(cand)
    return out


# --------------------------------------------------------------------------
# 警報データの整形
# --------------------------------------------------------------------------
def _kind_label(code: str | None, datatype: str) -> tuple[str, int | None]:
    if code is None:
        return ("不明", None)
    if code in WARNING_KINDS:
        name, level = WARNING_KINDS[code]
        return (name, level)
    family = DATATYPE_FAMILY.get(datatype, "種別不明")
    return (f"{family}系の未対応コード(code={code})", None)


def _collect(doc: list[dict], granularity: str) -> tuple[dict[str, list], list[str], str]:
    """警報JSONから {地域コード: [(名称, レベル, status)]} を組み立てる。"""
    per_area: dict[str, list] = {}
    headlines: list[str] = []
    latest = ""
    for bulletin in doc:
        datatype = bulletin.get("dataTypeCode", "")
        report = bulletin.get("reportDatetime", "")
        latest = max(latest, report)
        head = (bulletin.get("headlineText") or "").strip()
        if head and head not in headlines and "解除します" not in head:
            headlines.append(head)
        for item in (bulletin.get("warning") or {}).get(granularity, []):
            code_area = item.get("areaCode")
            for kind in item.get("kinds", []):
                status = kind.get("status", "")
                kcode = kind.get("code")
                if kcode is None or status in INACTIVE_STATUSES:
                    continue
                name, level = _kind_label(kcode, datatype)
                per_area.setdefault(code_area, []).append((name, level, status))
    return per_area, headlines, latest


def _fmt_dt(iso: str) -> str:
    return iso.replace("T", " ")[:16] if iso else "不明"


def _sort_key(entry: tuple[str, int | None, str]) -> tuple[int, str]:
    return (-(entry[1] or 0), entry[0])


# --------------------------------------------------------------------------
# ツール
# --------------------------------------------------------------------------
@server.tool()
def get_warnings(area: str) -> str:
    """気象庁が今まさに発表している警報・注意報を返す。

    ユーザーが現在の防災状況を尋ねたとき（「今どこに警報が出ている?」「大田区は
    大丈夫?」「特別警報は出てる?」「外に出て平気?」など）に呼ぶこと。天気の
    "予報" ではなく "今発表中の警報" を扱うツールで、記憶から答えず必ずこれを使う。

    警戒レベル 2=注意報 / 3=警報 / 4=危険警報 / 5=特別警報（2026年の名称改正後）。

    Args:
        area: 地名。市区町村（例「大田区」「取手市」）を渡すとその市区町村に出て
            いるものだけを、都道府県（例「東京都」「茨城県」）を渡すと県内で
            発表中のものを種別ごとにまとめて返す。地域コードでも可。
    """
    cands = _resolve(area)
    if not cands:
        return f"「{area}」に一致する地域が見つかりませんでした。find_area で検索してください。"
    if len(cands) > 1:
        head = cands[:12]
        lines = [f"「{area}」に複数該当します。地域を特定してください:"]
        for _lv, c, n in head:
            off = _office_of(c)
            lines.append(f"  - {n}（{_lookup_name(off) if off else '?'} / code={c}）")
        if len(cands) > len(head):
            lines.append(f"  ... 他 {len(cands) - len(head)} 件")
        return "\n".join(lines)

    level, code, name = cands[0]
    office = _office_of(code)
    if office is None:
        return f"「{name}」から府県予報区を特定できませんでした（code={code}）。"

    try:
        doc = _fetch_json(WARNING_URL.format(office=office), DATA_TTL)
    except (urllib.error.URLError, TimeoutError) as e:
        return f"気象庁への接続に失敗しました: {e}"

    # 市区町村単位が既定。一次細分区域を明示で指定されたときだけ粗い方を使う。
    granularity = "class10Items" if level in ("class10s", "class15s") else "class20Items"
    per_area, headlines, latest = _collect(doc, granularity)
    office_name = _lookup_name(office)
    out = [f"【{office_name}】{_fmt_dt(latest)} 発表（気象庁）"]

    if level in ("class20s", "class10s", "class15s"):
        entries = sorted(per_area.get(code, []), key=_sort_key)
        out.append(f"■ {name} の発表状況")
        if not entries:
            out.append("  発表中の警報・注意報はありません。")
        for nm, lv, st in entries:
            tag = f"レベル{lv} " if lv else ""
            out.append(f"  {tag}{nm}（{st}）")
    else:
        # 都道府県まるごと: 種別ごとに市区町村を束ねる
        by_kind: dict[tuple[str, int | None], list[str]] = {}
        for acode, entries in per_area.items():
            for nm, lv, _st in entries:
                by_kind.setdefault((nm, lv), []).append(_lookup_name(acode))
        out.append("■ 県内で発表中（市区町村単位）")
        if not by_kind:
            out.append("  発表中の警報・注意報はありません。")
        for (nm, lv), areas in sorted(by_kind.items(), key=lambda kv: -(kv[0][1] or 0)):
            tag = f"レベル{lv} " if lv else ""
            uniq = sorted(set(areas))
            shown = "、".join(uniq[:15])
            more = f" ほか{len(uniq) - 15}市区町村" if len(uniq) > 15 else ""
            out.append(f"  {tag}{nm}: {shown}{more}")

    if headlines:
        out.append("")
        out.append("■ 気象庁の見出し")
        out += [f"  {h}" for h in headlines]
    return "\n".join(out)


@server.tool()
def get_forecast(area: str) -> str:
    """気象庁の天気予報（今日・明日の天気、降水確率、気温）を返す。

    「明日の天気は?」「傘いる?」など、これから先の天候を尋ねられたときに使う。
    今まさに発表中の警報を知りたい場合は get_warnings を使うこと。

    Args:
        area: 地名。都道府県名（例「東京都」）でも市区町村名でも可。
    """
    cands = _resolve(area)
    if not cands:
        return f"「{area}」に一致する地域が見つかりませんでした。"
    _lv, code, name = cands[0]
    office = _office_of(code)
    if office is None:
        return f"「{name}」から府県予報区を特定できませんでした。"

    try:
        doc = _fetch_json(FORECAST_URL.format(office=office), DATA_TTL)
    except (urllib.error.URLError, TimeoutError) as e:
        return f"気象庁への接続に失敗しました: {e}"

    near = doc[0]
    out = [f"【{_lookup_name(office)}】{_fmt_dt(near.get('reportDatetime',''))} 発表"
           f"（{near.get('publishingOffice','気象庁')}）"]

    series = near.get("timeSeries", [])
    if series:
        ts = series[0]
        days = [_fmt_dt(t)[:10] for t in ts["timeDefines"]]
        for a in ts["areas"]:
            out.append(f"■ {a['area']['name']} の天気")
            for d, w in zip(days, a.get("weathers", [])):
                out.append(f"  {d}: {' '.join(w.split())}")
            break
    if len(series) > 1:
        ts = series[1]
        for a in ts["areas"]:
            pops = ", ".join(
                f"{_fmt_dt(t)[11:16]} {p}%" for t, p in zip(ts["timeDefines"], a.get("pops", []))
            )
            if pops:
                out.append(f"■ 降水確率: {pops}")
            break
    if len(series) > 2:
        ts = series[2]
        for a in ts["areas"]:
            temps = ", ".join(
                f"{_fmt_dt(t)[5:16]} {v}℃" for t, v in zip(ts["timeDefines"], a.get("temps", []))
            )
            if temps:
                out.append(f"■ 気温（{a['area']['name']}）: {temps}")
            break
    return "\n".join(out)


@server.tool()
def find_area(query: str) -> str:
    """地名から気象庁の地域コードを検索する。

    get_warnings / get_forecast が「複数該当」や「見つからない」を返したときの
    絞り込みに使う。通常はこれを先に呼ぶ必要はない。

    Args:
        query: 地名の一部（例「府中」「秩父」）。
    """
    cands = _resolve(query)
    if not cands:
        return f"「{query}」に一致する地域はありませんでした。"
    label = {
        "class20s": "市区町村",
        "class15s": "地域",
        "class10s": "一次細分区域",
        "offices": "府県予報区",
        "centers": "地方",
    }
    lines = [f"「{query}」の検索結果 {len(cands)} 件:"]
    for lv, code, name in cands[:30]:
        office = _office_of(code)
        pref = _lookup_name(office) if office else "?"
        lines.append(f"  {name}（{label.get(lv, lv)} / code={code} / {pref}）")
    if len(cands) > 30:
        lines.append(f"  ... 他 {len(cands) - 30} 件")
    return "\n".join(lines)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        for q in ("大田区", "東京都", "取手市", "府中市"):
            print("=" * 60, "\nget_warnings:", q)
            print(get_warnings(q))
        print("=" * 60, "\nget_forecast: 東京都")
        print(get_forecast("東京都"))
        print("=" * 60, "\nfind_area: 秩父")
        print(find_area("秩父"))
    else:
        server.run(transport="stdio")
