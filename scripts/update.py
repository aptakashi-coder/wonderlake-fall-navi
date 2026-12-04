"""ワンダーレイク紅葉ナビ: 公開データを自動で取りに行き data/data.json を更新する。

GitHub Actions から実行される（人の手は要らない）。
- NOAA USCRN「AK Denali 27 N」（ワンダーレイクの基準観測点）の日別気温
    7/15〜10/15 は毎日。その年の8月後半の気温と初霜（最低気温 -2℃以下）を出す。
- 米国気象局（NWS）の7日予報（ワンダーレイク地点）
    7/25〜10/15 は毎日。
- NASA MODIS 植生の季節変化（MCD12Q2、ORNL DAAC の API）
    衛星から見た毎年の紅葉ピーク（緑が減る中間点）。翌年の秋〜冬に公開されるので、
    12月〜4月に、まだ入っていない年があれば取り込む。
取れなかったものは書き換えない（ページは前回の値のまま）。
"""
import datetime as dt
import json
import pathlib
import statistics
import sys
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "data.json"
UA = {"User-Agent": "wonderlake-fall-navi (GitHub Actions; https://github.com/aptakashi-coder/wonderlake-fall-navi)",
      "Accept": "application/json, text/plain, */*"}
AK = dt.timezone(dt.timedelta(hours=-8))  # アラスカ夏時間
USCRN = "https://www.ncei.noaa.gov/pub/data/uscrn/products/daily01/{y}/CRND0103-{y}-AK_Denali_27_N.txt"
NWS_POINT = "https://api.weather.gov/points/63.4520,-150.8747"
ORNL = "https://modis.ornl.gov/rst/api/v1/MCD12Q2"
LAT, LON = 63.47, -150.85  # ワンダーレイク南東のツンドラ（約6×6 km の中央値）
D0, D1 = 196, 288  # 7/15〜10/15（うるう年でない年の通し日）


def get(url, timeout=90):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def doy(d):
    """うるう年でも2月29日を数えない通し日（年をまたいで比べられるように）。"""
    n = d.timetuple().tm_yday
    if d.year % 4 == 0 and d.month > 2:
        n -= 1
    return n


def uscrn_year(y):
    rows = []
    for line in get(USCRN.format(y=y)).splitlines():
        f = line.split()
        if len(f) < 9:
            continue
        d = dt.date(int(f[1][:4]), int(f[1][4:6]), int(f[1][6:8]))
        val = lambda k: float(f[k]) if float(f[k]) > -99 else None
        rows.append((d, val(5), val(6), val(7)))
    return rows


def summarize(rows):
    frost, aug = None, []
    for d, tx, tn, tm in rows:
        n = doy(d)
        if n >= 201 and tn is not None and tn <= -2 and frost is None:
            frost = n
        if 222 <= n <= 243 and tm is not None:
            aug.append(tm)
    return {"frost": frost, "aug": round(sum(aug) / len(aug), 1) if aug else None, "n": len(aug)}


def update_station(data, today):
    changed = False
    y = today.year
    # 過去の年で抜けている要約を埋める
    for yy in range(2016, y):
        if str(yy) not in data["stn"]:
            s = summarize(uscrn_year(yy))
            if s["n"]:
                data["stn"][str(yy)] = s
                changed = True
    if not (D0 <= doy(today) <= D1 + 3):
        return changed
    rows = uscrn_year(y)
    season = [[doy(d), tx, tn, tm] for d, tx, tn, tm in rows if D0 <= doy(d) <= D1]
    valid = [r for r in season if r[3] is not None]
    if not valid:
        return changed
    asof = max(d for d, tx, tn, tm in rows if tm is not None and D0 <= doy(d) <= D1)
    if data["season"]["year"] != y:
        data["prev"] = {"year": data["season"]["year"], "daily": data["season"]["daily"]}
    new = {"year": y, "asof": asof.isoformat(), "daily": season}
    if new != data["season"]:
        data["season"] = new
        changed = True
    s = summarize(rows)
    if s["n"] and data["stn"].get(str(y)) != s:
        data["stn"][str(y)] = s
        changed = True
    return changed


def update_forecast(data, today):
    if not (206 <= doy(today) <= D1):
        return False
    point = json.loads(get(NWS_POINT))
    fc = json.loads(get(point["properties"]["forecast"]))
    periods = [{"n": p["name"], "s": p["startTime"], "day": p["isDaytime"], "tf": p["temperature"],
                "sf": p["shortForecast"], "pop": (p.get("probabilityOfPrecipitation") or {}).get("value")}
               for p in fc["properties"]["periods"]]
    data["fcst"] = {"fetched": dt.datetime.now(AK).strftime("%Y-%m-%d %H:%M"), "periods": periods}
    return True


def modis_band(year, band):
    url = (f"{ORNL}/subset?latitude={LAT}&longitude={LON}&band={band}"
           f"&startDate=A{year}001&endDate=A{year}001&kmAboveBelow=3&kmLeftRight=3")
    sub = json.loads(get(url, timeout=180))["subset"]
    return sub[0]["data"] if sub else []


def update_satellite(data, today):
    m = today.month
    if not (m == 12 or m <= 4):
        return False
    dates = json.loads(get(f"{ORNL}/dates?latitude={LAT}&longitude={LON}"))["dates"]
    have = {int(x["calendar_date"][:4]) for x in dates}
    changed = False
    for y in sorted(have):
        if y < 2001 or y >= today.year + (1 if m == 12 else 0):
            continue
        old = data["sat"].get(str(y))
        if old and old[0] is not None and old[1] is not None:
            continue
        qa = modis_band(y, "QA_Overall.Num_Modes_01")
        out = []
        for band in ("MidGreendown.Num_Modes_01", "Senescence.Num_Modes_01"):
            vals = []
            for i, v in enumerate(modis_band(y, band)):
                if v >= 32767 or i >= len(qa) or qa[i] > 1:
                    continue
                d = dt.date(1970, 1, 1) + dt.timedelta(days=int(v))
                if d.year == y and 150 < doy(d) < 320:
                    vals.append(doy(d))
            out.append(int(statistics.median(vals)) if len(vals) >= 30 else None)
        if out[0] is not None and out != old:
            data["sat"][str(y)] = out
            changed = True
            print(f"衛星 {y}: ピーク {out[0]}, 色づき始め {out[1]}")
    return changed


def main():
    data = json.loads(DATA.read_text(encoding="utf-8"))
    today = dt.datetime.now(AK).date()
    if len(sys.argv) > 1:
        today = dt.date.fromisoformat(sys.argv[1])
    changed = False
    for name, fn in (("観測点", update_station), ("予報", update_forecast), ("衛星", update_satellite)):
        try:
            c = fn(data, today)
            print(f"{name}: {'更新あり' if c else '変更なし'}")
            changed |= c
        except Exception as e:  # 1つ失敗しても他は続ける
            print(f"{name}: 取得できませんでした ({e})")
    if changed:
        data["updated"] = dt.datetime.now(AK).date().isoformat()
        DATA.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        print("data/data.json を更新しました")


if __name__ == "__main__":
    main()
