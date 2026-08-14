"""
Micro/Nano-Cap Momentum Scanner + Al-Sat Sinyal Botu
=====================================================

Akış:
  1) FMP screener ile aday hisseleri çek (Market Cap + Fiyat filtresi)
  2) Toplu quote çek (fiyat, değişim%, hacim, ortalama hacim)
  3) Relative Volume hesapla, filtrele
  4) Float verisini çek, filtrele (<10M)
  5) Relative Volume'a göre azalan sırala
  6) Her sembol için state machine:
        NONE  -> (erken sinyal şartı)  -> WATCH
        WATCH -> (kırılım şartı)       -> POSITION  (AL SİNYALİ)
        POSITION -> (hedefe ulaşma)    -> NONE       (SAT SİNYALİ)
        POSITION -> (stop-loss)        -> NONE       (STOP SİNYALİ, opsiyonel)
  7) State'i diske (Railway Volume) JSON olarak kaydet -> yeniden başlatmalarda kaybolmaz

Ortam değişkenleri (.env veya Railway Variables):
  FMP_API_KEY
  TELEGRAM_BOT_TOKEN
  TELEGRAM_CHAT_ID
  MARKET_CAP_MAX          (varsayılan 300000000  -> Micro; Nano için 50000000)
  PRICE_MAX               (varsayılan 3)
  FLOAT_MAX               (varsayılan 10000000)
  REL_VOL_MIN             (varsayılan 3)
  EARLY_WARNING_CHANGE_MIN(varsayılan 1.5)   -> %  (izlemeye alma eşiği)
  BREAKOUT_CHANGE_MIN     (varsayılan 5.0)   -> %  (AL sinyali eşiği)
  TARGET_PROFIT_USD       (varsayılan 3.0)   -> pozisyon başına hedef net kâr ($)
  POSITION_SIZE_USD       (varsayılan 100.0) -> her sinyalde varsayımsal yatırım tutarı
  STOP_LOSS_PCT           (varsayılan 5.0)   -> giriş fiyatından % kaç düşüşte stop
  COMMISSION_USD          (varsayılan 0.20)  -> işlem başına sabit komisyon varsayımı
  SORT_BY                 (varsayılan "rel_vol", alternatif "change")
  EXCHANGE                (varsayılan "NASDAQ")
  SCAN_INTERVAL_SECONDS   (varsayılan 60)
  STATE_FILE              (varsayılan /data/state.json  -> Railway Volume mount noktası)
  TOP_N                   (varsayılan 25 -> taranacak/sıralanacak azami hisse sayısı)
"""

import os
import json
import time
import logging
import requests
from datetime import datetime, timezone

# --------------------------------------------------------------------------
# Konfigürasyon
# --------------------------------------------------------------------------

FMP_API_KEY = os.environ["FMP_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

MARKET_CAP_MAX = float(os.environ.get("MARKET_CAP_MAX", 300_000_000))
PRICE_MAX = float(os.environ.get("PRICE_MAX", 3))
FLOAT_MAX = float(os.environ.get("FLOAT_MAX", 10_000_000))
REL_VOL_MIN = float(os.environ.get("REL_VOL_MIN", 3))

EARLY_WARNING_CHANGE_MIN = float(os.environ.get("EARLY_WARNING_CHANGE_MIN", 1.5))
BREAKOUT_CHANGE_MIN = float(os.environ.get("BREAKOUT_CHANGE_MIN", 5.0))

TARGET_PROFIT_USD = float(os.environ.get("TARGET_PROFIT_USD", 3.0))
POSITION_SIZE_USD = float(os.environ.get("POSITION_SIZE_USD", 100.0))
STOP_LOSS_PCT = float(os.environ.get("STOP_LOSS_PCT", 5.0))
COMMISSION_USD = float(os.environ.get("COMMISSION_USD", 0.20))

SORT_BY = os.environ.get("SORT_BY", "rel_vol")  # "rel_vol" | "change"
EXCHANGE = os.environ.get("EXCHANGE", "NASDAQ")
SCAN_INTERVAL_SECONDS = int(os.environ.get("SCAN_INTERVAL_SECONDS", 60))
STATE_FILE = os.environ.get("STATE_FILE", "/data/state.json")
TOP_N = int(os.environ.get("TOP_N", 25))

FMP_BASE = "https://financialmodelingprep.com"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("scanner_bot")


# --------------------------------------------------------------------------
# State (kalıcı hafıza)
# --------------------------------------------------------------------------

def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log.warning(f"State okunamadı, sıfırdan başlanıyor: {e}")
    return {}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    tmp_path = STATE_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, STATE_FILE)


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------

def send_telegram(text: str) -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "Markdown",
        "disable_web_page_preview": True,
    }
    try:
        r = requests.post(url, json=payload, timeout=15)
        if not r.ok:
            log.error(f"Telegram gönderim hatası: {r.status_code} {r.text}")
    except Exception as e:
        log.error(f"Telegram gönderim istisnası: {e}")


# --------------------------------------------------------------------------
# FMP veri çekimi
# --------------------------------------------------------------------------

def fetch_screener_candidates() -> list:
    """Market cap + fiyat filtresine uyan, aktif işlem gören adayları getirir."""
    url = f"{FMP_BASE}/api/v3/stock-screener"
    params = {
        "marketCapLowerThan": MARKET_CAP_MAX,
        "priceLowerThan": PRICE_MAX,
        "volumeMoreThan": 50_000,      # tamamen likit olmayanları ele
        "isActivelyTrading": "true",
        "exchange": EXCHANGE,
        "limit": 1000,
        "apikey": FMP_API_KEY,
    }
    r = requests.get(url, params=params, timeout=30)
    r.raise_for_status()
    data = r.json()
    return [row["symbol"] for row in data if row.get("symbol")]


def fetch_quotes(symbols: list) -> dict:
    """Sembolleri 50'lik gruplar halinde toplu quote çeker."""
    quotes = {}
    for i in range(0, len(symbols), 50):
        chunk = symbols[i:i + 50]
        url = f"{FMP_BASE}/api/v3/quote/{','.join(chunk)}"
        r = requests.get(url, params={"apikey": FMP_API_KEY}, timeout=30)
        r.raise_for_status()
        for row in r.json():
            quotes[row["symbol"]] = row
        time.sleep(0.2)  # rate-limit nezaketi
    return quotes


def fetch_float(symbol: str) -> float | None:
    url = f"{FMP_BASE}/api/v4/shares_float"
    r = requests.get(url, params={"symbol": symbol, "apikey": FMP_API_KEY}, timeout=15)
    if not r.ok:
        return None
    data = r.json()
    if not data:
        return None
    return data[0].get("floatShares")


# --------------------------------------------------------------------------
# Tarama mantığı
# --------------------------------------------------------------------------

def scan() -> list:
    """4 kriteri uygular ve sıralanmış aday listesini döner."""
    candidates = fetch_screener_candidates()
    if not candidates:
        return []

    quotes = fetch_quotes(candidates)

    rel_vol_passed = []
    for symbol, q in quotes.items():
        price = q.get("price")
        volume = q.get("volume")
        avg_volume = q.get("avgVolume")
        change_pct = q.get("changesPercentage")
        if not price or not volume or not avg_volume or avg_volume == 0:
            continue
        rel_vol = volume / avg_volume
        if rel_vol >= REL_VOL_MIN:
            rel_vol_passed.append({
                "symbol": symbol,
                "price": price,
                "change_pct": change_pct,
                "rel_vol": rel_vol,
                "market_cap": q.get("marketCap"),
                "day_high": q.get("dayHigh"),
            })

    # Float filtresi (rel_vol geçen küçük kümeye uygula -> API çağrısı tasarrufu)
    final_list = []
    for row in rel_vol_passed:
        float_shares = fetch_float(row["symbol"])
        if float_shares is not None and float_shares <= FLOAT_MAX:
            row["float"] = float_shares
            final_list.append(row)
        time.sleep(0.1)

    key = "rel_vol" if SORT_BY == "rel_vol" else "change_pct"
    final_list.sort(key=lambda r: r.get(key) or 0, reverse=True)

    return final_list[:TOP_N]


# --------------------------------------------------------------------------
# Sinyal state machine
# --------------------------------------------------------------------------

def process_signals(rows: list, state: dict) -> None:
    for row in rows:
        symbol = row["symbol"]
        price = row["price"]
        change_pct = row["change_pct"] or 0
        rel_vol = row["rel_vol"]

        entry = state.get(symbol, {"stage": "NONE"})
        stage = entry["stage"]

        # --- NONE -> WATCH: erken uyarı --------------------------------
        if stage == "NONE" and change_pct >= EARLY_WARNING_CHANGE_MIN:
            send_telegram(
                "⚠️ *DİKKAT / ERKEN UYARI*\n"
                f"Hisse: `{symbol}`\n"
                f"Fiyat: `${price:.2f}` (+%{change_pct:.1f})\n"
                f"Hacim Katı: `{rel_vol:.1f}x`\n"
                "Hisse sıcaklaşıyor, ekrana alın!"
            )
            state[symbol] = {
                "stage": "WATCH",
                "last_update": datetime.now(timezone.utc).isoformat(),
            }
            continue

        # --- WATCH -> POSITION: kırılım / AL sinyali --------------------
        if stage == "WATCH" and change_pct >= BREAKOUT_CHANGE_MIN:
            shares = POSITION_SIZE_USD / price
            target_price = price + (TARGET_PROFIT_USD / shares)
            stop_price = price * (1 - STOP_LOSS_PCT / 100)

            send_telegram(
                "🟢 *AL SİNYALİ*\n"
                f"Hisse: `{symbol}`\n"
                f"Giriş Fiyatı: `${price:.2f}`\n"
                f"🎯 HEDEF SATIŞ FİYATI: `${target_price:.2f}` "
                f"(Net ${TARGET_PROFIT_USD:.0f} kâr bırakır)\n"
                f"🛑 STOP-LOSS: `${stop_price:.2f}`"
            )
            state[symbol] = {
                "stage": "POSITION",
                "entry_price": price,
                "shares": shares,
                "target_price": target_price,
                "stop_price": stop_price,
                "last_update": datetime.now(timezone.utc).isoformat(),
            }
            continue

        # --- POSITION -> NONE: hedefe ulaşıldı / SAT sinyali -------------
        if stage == "POSITION":
            target_price = entry["target_price"]
            stop_price = entry["stop_price"]
            shares = entry["shares"]
            entry_price = entry["entry_price"]

            if price >= target_price:
                gross_profit = (price - entry_price) * shares
                net_profit = gross_profit - COMMISSION_USD
                send_telegram(
                    "🔴 *SAT (KÂR AL) SİNYALİ*\n"
                    f"Hisse: `{symbol}`\n"
                    f"Çıkış Fiyatı: `${price:.2f}`\n"
                    f"💰 Net Kâr: `+${net_profit:.2f}` (Komisyon Düşülmüş)"
                )
                state[symbol] = {"stage": "NONE", "last_update": datetime.now(timezone.utc).isoformat()}
                continue

            if price <= stop_price:
                loss = (price - entry_price) * shares - COMMISSION_USD
                send_telegram(
                    "🟠 *STOP-LOSS TETİKLENDİ*\n"
                    f"Hisse: `{symbol}`\n"
                    f"Çıkış Fiyatı: `${price:.2f}`\n"
                    f"Zarar: `${loss:.2f}`"
                )
                state[symbol] = {"stage": "NONE", "last_update": datetime.now(timezone.utc).isoformat()}
                continue

        # Değişiklik yoksa mevcut state'i koru
        state[symbol] = state.get(symbol, entry)

    # Kriterleri artık karşılamayan ama WATCH/POSITION'da kalan semboller
    # bu döngüde dokunulmadan state'te kalır; bir sonraki tarama tekrar
    # değerlendirecektir. İstenirse burada bir "expiry" (örn. 2 saat sonra
    # WATCH sıfırlansın) mantığı eklenebilir.


# --------------------------------------------------------------------------
# Ana döngü
# --------------------------------------------------------------------------

def run_once() -> None:
    state = load_state()
    try:
        rows = scan()
    except Exception as e:
        log.error(f"Tarama hatası: {e}")
        return

    log.info(f"{len(rows)} aday bulundu: {[r['symbol'] for r in rows]}")
    process_signals(rows, state)
    save_state(state)


def main() -> None:
    log.info("Scanner bot başlatıldı.")
    log.info(
        f"Kriterler -> MarketCap<${MARKET_CAP_MAX:,.0f} Price<${PRICE_MAX} "
        f"Float<{FLOAT_MAX:,.0f} RelVol>{REL_VOL_MIN}"
    )
    while True:
        run_once()
        time.sleep(SCAN_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
