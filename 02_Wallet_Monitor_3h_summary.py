import json
import os
import re
from datetime import datetime, timezone
import requests


def need(name):
    value = (os.environ.get(name) or "").strip()
    if not value:
        raise SystemExit(f"Brak zmiennej {name} (Settings -> Secrets and variables -> Actions -> Variables).")
    return value


# ---------------- konfiguracja wyłącznie ze zmiennych vars.*
WHALE_ADDRESS = need("WHALE_ADDRESS")
MY_ADDRESS = need("MY_ADDRESS")                    # Twój adres publiczny (NIE klucz prywatny)
DEPOSIT_USD = float(need("DEPOSIT_USD"))
TELEGRAM_TOKEN = need("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = need("TELEGRAM_CHAT_ID")
TELEGRAM_THREAD = int(need("TELEGRAM_THREAD_BEST"))

HL_URL = "https://api.hyperliquid.xyz/info"
STATE_FILE = "02_wallet_monitor_3h_summary.json"
DEXES = ("", "xyz")
TELEGRAM_LIMIT = 3900

WATCHED = {
    "xyz:XYZ100", "xyz:NVDA", "xyz:ANT", "xyz:SP500", "xyz:AAPL", "BTC",
    "xyz:GOOGL", "XRP", "xyz:EWY", "xyz:CL", "HYPE", "ETH",
}

# ---------------- parametry strategii (do dostrojenia)
MARGIN_BUDGET = 0.6          # ile portfela wolno zablokować jako margin (reszta = bufor)
MAX_TOTAL_RISK = 0.15        # strata, gdy zadziałają wszystkie stopy naraz, % equity
MIN_NOTIONAL = 11.0          # min. wartość pozycji (Hyperliquid ~10 USD + zapas)
CHASE_MAX = 6.0              # wieloryb w zysku > 6% => nie goń ceny
PARTIAL_MAX = 2.0            # 2-6% => wejście częściowe (50%)
UNDERWATER_MAX = -6.0        # wieloryb pod wodą głębiej niż -6% => nie wchodź
REBALANCE_BAND = 0.25        # nie korygujemy odchyleń mniejszych niż 25% celu
HALT_DRAWDOWN = 0.15         # equity < 85% depozytu => STOP
MAX_LEVERAGE = 5             # twardy limit lewaru na Twojej pozycji
LIQ_BUFFER = 0.5             # lewar <= 0.5 / dystans stopa (likwidacja >= 2x dalej niż stop)
DEFAULT_STOP = 0.06
COIN_STOP = {                # dystans stopa od ceny wejścia (dostosuj do zmienności)
    "xyz:XYZ100": 0.04, "xyz:SP500": 0.04,
    "BTC": 0.07, "ETH": 0.08, "XRP": 0.10, "HYPE": 0.12, "xyz:ANT": 0.10,
}


def stop_pct(coin):
    return COIN_STOP.get(coin, DEFAULT_STOP)


def my_leverage(coin, w):
    """Lewar do ustawienia u Ciebie: min(lewar wieloryba, limit, limit z dystansu stopa)."""
    cap = max(1, int(LIQ_BUFFER / stop_pct(coin)))
    return max(1, min(w["lev"], MAX_LEVERAGE, cap))


# ---------------- dane
def fetch_all(address):
    states, errors = [], []
    for dex in DEXES:
        try:
            body = {"type": "clearinghouseState", "user": address}
            if dex:
                body["dex"] = dex
            r = requests.post(HL_URL, json=body, timeout=20)
            r.raise_for_status()
            states.append(r.json())
        except Exception as e:
            errors.append(f"dex '{dex or 'main'}': {e}")
    return states, errors


def parse(states):
    equity = sum(float(s.get("marginSummary", {}).get("accountValue", 0) or 0) for s in states)
    margin = sum(float(s.get("marginSummary", {}).get("totalMarginUsed", 0) or 0) for s in states)
    positions = {}
    for s in states:
        for item in s.get("assetPositions", []):
            p = item.get("position", {})
            szi = float(p.get("szi", 0) or 0)
            if szi == 0:
                continue
            size = abs(szi)
            value = float(p.get("positionValue", 0) or 0)
            lev = p.get("leverage", {}) or {}
            lev_val = max(1, int(float(lev.get("value", 1) or 1)))
            pos_margin = float(p.get("marginUsed", 0) or 0) or (value / lev_val)
            positions[p.get("coin", "?")] = {
                "side": "LONG" if szi > 0 else "SHORT",
                "size": size,
                "value": value,
                "margin": pos_margin,
                "entry": float(p.get("entryPx", 0) or 0),
                "price": value / size if size else 0.0,
                "lev": lev_val,
                "lev_type": str(lev.get("type", "cross")).capitalize(),
            }
    return equity, margin, positions


def load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(whale):
    data = {c: {"side": w["side"], "size": w["size"], "entry": w["entry"]} for c, w in whale.items()}
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


# ---------------- logika
def whale_edge(w):
    """% ruchu ceny od średniej ceny wejścia wieloryba, na korzyść jego kierunku."""
    if w["entry"] <= 0:
        return 0.0
    e = (w["price"] - w["entry"]) / w["entry"] * 100
    return -e if w["side"] == "SHORT" else e


def compute_targets(whale, my_equity):
    """Zwraca {coin: wartość pozycji w USD}.
    Margin rozdzielany wg udziałów margin wieloryba; pozycja = margin x Twój lewar.
    Suma marginów <= MARGIN_BUDGET * equity, suma strat ze stopów <= MAX_TOTAL_RISK * equity."""
    kept = {c for c in whale if whale[c]["margin"] > 0}
    budget = my_equity * MARGIN_BUDGET
    while kept:
        msum = sum(whale[c]["margin"] for c in kept)
        targets = {c: budget * whale[c]["margin"] / msum * my_leverage(c, whale[c]) for c in kept}
        risk = sum(t * stop_pct(c) for c, t in targets.items())
        cap = my_equity * MAX_TOTAL_RISK
        if risk > cap:
            k = cap / risk
            targets = {c: t * k for c, t in targets.items()}
        worst = min(targets, key=targets.get)
        if targets[worst] >= MIN_NOTIONAL:
            return targets
        kept.discard(worst)
    return {}


def entry_zone(edge):
    if edge > CHASE_MAX:
        return 0.0, f"cena uciekła ({edge:+.1f}% od wejścia wieloryba) – nie goń"
    if edge > PARTIAL_MAX:
        return 0.5, f"cena nieco uciekła ({edge:+.1f}%) – wejście połową"
    if edge >= UNDERWATER_MAX:
        return 1.0, ""
    return 0.0, f"wieloryb mocno pod wodą ({edge:+.1f}%) – poczekaj na odbicie"


KIND_ORDER = ["ZAMKNIJ", "REDUKUJ", "OTWÓRZ", "DOKUP", "CZEKAJ", "TRZYMAJ", "POMIŃ"]
KIND_ICON = {"ZAMKNIJ": "🏁", "REDUKUJ": "➖", "OTWÓRZ": "✅", "DOKUP": "➕",
             "CZEKAJ": "⏳", "TRZYMAJ": "🔒", "POMIŃ": "▫️"}


def fmt_usd(v):
    return f"{v:,.0f}".replace(",", " ")


def fmt_m(v):
    return f"{v:,.1f}".replace(",", " ").replace(".", ",")


def fmt_price(v):
    if v >= 1000:
        return f"{v:,.0f}".replace(",", " ")
    if v >= 1:
        return f"{v:,.2f}".replace(",", " ").replace(".", ",")
    return f"{v:.4f}".replace(".", ",")


def analyze(whale, prev_state, targets, my_pos):
    baseline = not prev_state
    rows = []

    for coin, w in whale.items():
        prev = prev_state.get(coin)
        edge = whale_edge(w)
        frac, reason = entry_zone(edge)
        change = "⏸ bez zmian"
        extra = []

        if prev is None:
            if baseline:
                change = "ℹ️ pierwszy odczyt"
            else:
                change = "🆕 nowa u wieloryba"
                frac = min(frac, 0.5)
                extra.append("nowa pozycja – wejdź połową, resztę przy kolejnym raporcie, jeśli ją utrzyma")
        elif prev["side"] != w["side"]:
            change = "🔄 odwrócony kierunek"
            frac = 0.0
            reason = "wieloryb odwrócił kierunek – zamknij starą, nową po potwierdzeniu w kolejnym raporcie"
        else:
            diff = (w["size"] - prev["size"]) / prev["size"] * 100 if prev["size"] > 0 else 0.0
            if diff <= -10:
                change = f"⬇️ redukcja {diff:+.0f}%"
                frac = 0.0
                reason = "wieloryb redukuje – nie dokupuj"
            elif diff >= 10:
                change = f"⬆️ dokłada {diff:+.0f}%"
                if edge < 0:
                    extra.append("⚠️ wieloryb uśrednia stratę – nie rób tego samego")

        mine = my_pos.get(coin)
        held = mine["value"] if mine and mine["side"] == w["side"] else 0.0
        opposite = mine is not None and mine["side"] != w["side"]
        target = targets.get(coin)
        side_icon = "🟢" if w["side"] == "LONG" else "🔴"

        if target is None:
            if mine:
                kind, text = "ZAMKNIJ", f"ZAMKNIJ pozycję ${fmt_usd(mine['value'])} (poza planem – za mała)"
            else:
                kind, text = "POMIŃ", "POMIŃ (po skalowaniu poniżej $11)"
            rows.append({"kind": kind, "target": 0, "lines": [
                f"<b>{coin}</b> {side_icon} {w['side']} → {KIND_ICON[kind]} <b>{text}</b>"]})
            continue

        lev = my_leverage(coin, w)
        lev_label = f"{w['lev_type']} {lev}x"
        allowed = target * frac
        if 0 < frac < 1:
            allowed = min(target, max(allowed, MIN_NOTIONAL))

        if opposite:
            kind, text = "ZAMKNIJ", f"ZAMKNIJ przeciwną pozycję (${fmt_usd(mine['value'])})"
        elif held > target * (1 + REBALANCE_BAND):
            kind, text = "REDUKUJ", f"REDUKUJ pozycję o ${fmt_usd(held - target)} do ${fmt_usd(target)}"
        elif allowed - held >= max(MIN_NOTIONAL, REBALANCE_BAND * target):
            delta = allowed - held
            kind = "DOKUP" if held > 0 else "OTWÓRZ"
            text = f"{kind} pozycję ${fmt_usd(delta)} (margin ${fmt_m(delta / lev)})"
        else:
            kind = "TRZYMAJ" if held > 0 else "CZEKAJ"
            text = kind

        margin = target / lev
        s = stop_pct(coin)
        stop_px = w["price"] * (1 - s) if w["side"] == "LONG" else w["price"] * (1 + s)
        qty = target / w["price"] if w["price"] else 0
        lines = [
            f"<b>{coin}</b> {side_icon} {w['side']} ({lev_label}) → {KIND_ICON[kind]} <b>{text}</b>",
            f"• cena: ${fmt_price(w['price'])} | cel: ${fmt_usd(target)} (margin ${fmt_m(margin)}, {qty:.4g} szt.) | stop loss: ${fmt_price(stop_px)} (−{s*100:.0f}%)",
            f"• wieloryb: {w['lev_type']} {w['lev']}x, {edge:+.1f}% od wej. ${fmt_price(w['entry'])}, {change}",
        ]
        if kind in ("CZEKAJ", "OTWÓRZ", "DOKUP", "TRZYMAJ") and reason:
            if kind == "CZEKAJ" and edge > CHASE_MAX:
                lvl = w["entry"] * (1 + PARTIAL_MAX / 100) if w["side"] == "LONG" else w["entry"] * (1 - PARTIAL_MAX / 100)
                sign = "≤" if w["side"] == "LONG" else "≥"
                reason += f"; wejście gdy cena {sign} ${fmt_price(lvl)}"
            lines.append(f"• {reason}")
        lines += [f"• {x}" for x in extra]
        rows.append({"kind": kind, "target": target, "lines": lines})

    for coin, p in prev_state.items():
        if coin in whale or coin not in WATCHED:
            continue
        mine = my_pos.get(coin)
        if mine:
            text = f"ZAMKNIJ pozycję ${fmt_usd(mine['value'])} (wieloryb zamknął)"
        else:
            text = "wieloryb zamknął – jeśli masz tę pozycję, zamknij"
        rows.append({"kind": "ZAMKNIJ", "target": 0, "lines": [f"<b>{coin}</b> → 🏁 <b>{text}</b>"]})

    rows.sort(key=lambda r: (KIND_ORDER.index(r["kind"]), -r["target"]))
    return rows


# ---------------- Telegram
def split_message(text, limit=TELEGRAM_LIMIT):
    chunks, current = [], ""
    for block in text.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) > limit and current:
            chunks.append(current)
            current = block
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def send_telegram(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for chunk in split_message(text):
        payload = {"chat_id": TELEGRAM_CHAT_ID, "message_thread_id": TELEGRAM_THREAD,
                   "text": chunk, "parse_mode": "HTML", "disable_web_page_preview": True}
        r = requests.post(url, json=payload, timeout=15)
        if r.status_code == 400 and "parse" in r.text.lower():
            print("Telegram odrzucił HTML:", r.text)
            payload.pop("parse_mode")
            payload["text"] = re.sub(r"<[^>]+>", "", chunk)   # wyślij jako zwykły tekst
            r = requests.post(url, json=payload, timeout=15)
        if not r.ok:
            raise SystemExit(f"Telegram {r.status_code}: {r.text}")


# ---------------- main
def main():
    prev_state = load_state()

    w_states, w_err = fetch_all(WHALE_ADDRESS)
    if w_err:
        send_telegram("⚠️ <b>Copy Advisor</b>: nie udało się pobrać danych wieloryba – brak rekomendacji.\n"
                      + "\n".join(w_err))
        raise SystemExit("; ".join(w_err))
    w_equity, w_margin, whale_all = parse(w_states)
    whale = {c: p for c, p in whale_all.items() if c in WATCHED}
    w_margin_pct = w_margin / w_equity * 100 if w_equity > 0 else 0.0

    my_equity, my_pos, notes = DEPOSIT_USD, {}, []
    m_states, m_err = fetch_all(MY_ADDRESS)
    if m_err:
        notes.append("⚠️ nie udało się pobrać Twojego konta – zakładam brak pozycji")
    else:
        eq, _, pos = parse(m_states)
        my_pos = {c: p for c, p in pos.items() if c in WATCHED}
        if eq > 0:
            my_equity = eq
        else:
            notes.append("ℹ️ Twoje equity na perpach = 0 – plan liczony od DEPOSIT_USD")

    now = datetime.now(timezone.utc).strftime("%d.%m.%Y, %H:%M UTC")
    header = [f"🧭 <b>COPY ADVISOR</b> | depozyt ${fmt_usd(DEPOSIT_USD)}",
              f"🐋 <code>{WHALE_ADDRESS[:6]}...{WHALE_ADDRESS[-4:]}</code>",
              f"🕒 {now}"]

    if my_equity < DEPOSIT_USD * (1 - HALT_DRAWDOWN):
        header += ["", f"🛑 <b>STOP:</b> equity ${fmt_usd(my_equity)} (spadek ≥ {HALT_DRAWDOWN*100:.0f}% od depozytu). "
                       "Zamknij wszystko i zrób pauzę min. 24h; nie dokupuj."]
        send_telegram("\n".join(header))
        save_state(whale)
        return

    targets = compute_targets(whale, my_equity)
    rows = analyze(whale, prev_state, targets, my_pos)

    gross = sum(targets.values())
    net = sum(t if whale[c]["side"] == "LONG" else -t for c, t in targets.items())
    risk = sum(t * stop_pct(c) for c, t in targets.items())
    margin_total = sum(t / my_leverage(c, whale[c]) for c, t in targets.items())
    w_gross = sum(p["value"] for p in whale.values())
    header += [
        f"💼 Twoje equity: ${fmt_usd(my_equity)}",
        f"🐋 Wieloryb: equity ${fmt_usd(w_equity)} | margin {w_margin_pct:.1f}% | ekspozycja {w_gross / w_equity:.2f}x" if w_equity > 0
        else "🐋 Wieloryb: brak danych o equity",
        f"🛡️ Margin z portfela: ${fmt_m(margin_total)} z ${fmt_usd(my_equity)} ({margin_total / my_equity * 100:.0f}%, limit {MARGIN_BUDGET*100:.0f}%) | wolne ${fmt_m(my_equity - margin_total)}",
        f"🎯 Pozycje łącznie: ${fmt_usd(gross)} ({gross / my_equity:.2f}x equity), netto {'LONG' if net >= 0 else 'SHORT'} ${fmt_usd(abs(net))}",
        f"🧯 Strata, jeśli wszystkie stopy zadziałają: ${fmt_usd(risk)} ({risk / my_equity * 100:.1f}% equity, limit {MAX_TOTAL_RISK*100:.0f}%)",
    ] + notes

    body = [f"<b>REKOMENDACJE ({len(targets)} z {len(whale)} pozycji wieloryba):</b>"]
    for i, r in enumerate(rows, 1):
        body += ["", f"{i}. " + r["lines"][0]] + r["lines"][1:]

    send_telegram("\n".join(header) + "\n\n" + "\n".join(body))
    save_state(whale)


if __name__ == "__main__":
    main()
