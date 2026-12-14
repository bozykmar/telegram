import json
import os
import re
import secrets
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
TELEGRAM_TOKEN = need("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = need("TELEGRAM_CHAT_ID")
TELEGRAM_THREAD = int(need("TELEGRAM_THREAD_BEST_SUMMARY"))

HL_URL = "https://api.hyperliquid.xyz/info"
STATE_FILE = "02_wallet_monitor_3h_summary.json"
PLAN_FILE = "02_Wallet_Monitor_Rebalance.json"
DEXES = ("", "xyz")
TELEGRAM_LIMIT = 3900
UNIFIED_MODES = ("unifiedAccount", "portfolioMargin")   # Spot i Perp to jedno wspólne saldo

WATCHED = {
    "xyz:XYZ100", "xyz:NVDA", "xyz:ANT", "xyz:SP500", "xyz:AAPL", "BTC",
    "xyz:GOOGL", "XRP", "xyz:EWY", "xyz:CL", "HYPE", "ETH",
}

# ---------------- parametry strategii (do dostrojenia)
CAPITAL_USE = 0.95           # jaka część kapitału jest rozdzielana jako margin
MIN_NOTIONAL = 11.0          # min. wartość pozycji wymagana przez giełdę (~10 USD + zapas)
MIN_ROUND_USD = 5.5          # poniżej $5.50 pomijamy DOKUP/SPRZEDAJ; $5.50-$11 zaokrąglamy do $11
CHASE_MAX = 6.0              # wieloryb w zysku > 6% => nie goń ceny
PARTIAL_MAX = 2.0            # 2-6% => wejście częściowe (50%)
UNDERWATER_MAX = -6.0        # wieloryb pod wodą głębiej niż -6% => nie wchodź
REBALANCE_BAND = 0.25        # nie korygujemy odchyleń mniejszych niż 25% celu
LIQ_BUFFER = 0.5             # stop nie dalej niż 0.5 / lewar od ceny (połowa dystansu do likwidacji)
DEFAULT_STOP = 0.06
COIN_STOP = {                # bazowy dystans stopa od ceny wejścia (dostosuj do zmienności)
    "xyz:XYZ100": 0.04, "xyz:SP500": 0.04,
    "BTC": 0.07, "ETH": 0.08, "XRP": 0.10, "HYPE": 0.12, "xyz:ANT": 0.10,
}


def stop_pct(coin, lev):
    """Stop = mniejsza z wartości: bazowej dla waloru albo połowa dystansu do likwidacji."""
    return min(COIN_STOP.get(coin, DEFAULT_STOP), LIQ_BUFFER / max(1, lev))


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


def fetch_spot_usdc(address):
    """Saldo USDC na koncie Spot."""
    r = requests.post(HL_URL, json={"type": "spotClearinghouseState", "user": address}, timeout=20)
    r.raise_for_status()
    for b in r.json().get("balances", []):
        if b.get("coin") == "USDC":
            return float(b.get("total", 0) or 0)
    return 0.0


def fetch_account_mode(address):
    """Tryb konta: unifiedAccount / portfolioMargin (wspólne saldo) albo disabled / default (osobne salda)."""
    r = requests.post(HL_URL, json={"type": "userAbstraction", "user": address}, timeout=20)
    r.raise_for_status()
    return str(r.json())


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
                "upnl": float(p.get("unrealizedPnl", 0) or 0),
                "roe": float(p.get("returnOnEquity", 0) or 0) * 100,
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


def save_plan(actions, equity):
    """Zapisuje 02_Wallet_Monitor_Rebalance.json dla 02_Wallet_Monitor_Rebalance.py albo usuwa stary, gdy brak akcji."""
    if not actions:
        if os.path.exists(PLAN_FILE):
            os.remove(PLAN_FILE)
        print("Brak akcji do rebalancingu – plik planu nie został utworzony.")
        return
    plan = {
        "id": secrets.token_hex(4),
        "created": datetime.now(timezone.utc).isoformat(),
        "equity": equity,
        "actions": actions,
    }
    with open(PLAN_FILE, "w", encoding="utf-8") as f:
        json.dump(plan, f, indent=2)
    print(f"Zapisano plan rebalancingu ({len(actions)} akcji) do {PLAN_FILE}.")


# ---------------- logika
def whale_edge(w):
    """% ruchu ceny od średniej ceny wejścia wieloryba, na korzyść jego kierunku."""
    if w["entry"] <= 0:
        return 0.0
    e = (w["price"] - w["entry"]) / w["entry"] * 100
    return -e if w["side"] == "SHORT" else e


def compute_targets(whale, my_equity):
    """Zwraca {coin: docelowa wartość pozycji w USD (zlewarowana)}.
    Udział każdego waloru w Twoim portfelu (Target / suma Targetów) jest równy udziałowi
    u wieloryba (Position Value / suma Position Value) przy wykorzystaniu CAPITAL_USE Twojego kapitału.
    Pozycje poniżej MIN_NOTIONAL są odrzucane, a ich udział przechodzi na pozostałe."""
    kept = {c for c in whale if whale[c]["value"] > 0}
    budget = my_equity * CAPITAL_USE
    while kept:
        vsum = sum(whale[c]["value"] for c in kept)
        shares = {c: whale[c]["value"] / vsum for c in kept}
        margin_per_usd = sum(shares[c] / whale[c]["lev"] for c in kept)
        total_notional = budget / margin_per_usd if margin_per_usd > 0 else 0.0
        targets = {c: total_notional * shares[c] for c in kept}
        worst = min(targets, key=targets.get)
        if targets[worst] >= MIN_NOTIONAL:
            return targets
        kept.discard(worst)
    return {}


def entry_zone(edge):
    if edge > CHASE_MAX:
        return 0.0, "⛔", f"cena uciekła ({edge:+.1f}% od wejścia wieloryba) – nie goń"
    if edge > PARTIAL_MAX:
        return 0.5, "🟡", f"cena nieco uciekła ({edge:+.1f}%) – wejście połową"
    if edge >= UNDERWATER_MAX:
        return 1.0, "✅", f"cena w strefie wejścia ({edge:+.1f}% od wejścia wieloryba) – wejście pełne"
    return 0.0, "⛔", f"wieloryb mocno pod wodą ({edge:+.1f}%) – poczekaj na odbicie"


KIND_ICON = {"ZAMKNIJ": "🏁", "SPRZEDAJ": "🔴➖", "OTWÓRZ": "✅", "DOKUP": "🟢➕",
             "CZEKAJ": "⏳", "TRZYMAJ": "🔒", "POMIŃ": "▫️"}


def fmt_usd(v):
    return f"{v:,.0f}".replace(",", " ")


def fmt_m(v):
    return f"{v:,.1f}".replace(",", " ").replace(".", ",")


def fmt_signed_usd(v):
    s = f"{abs(v):,.2f}".replace(",", " ").replace(".", ",")
    return f"{'+' if v >= 0 else '−'}${s}"


def fmt_pct(v):
    return f"{v:+.1f}%".replace("-", "−").replace(".", ",")


def fmt_price(v):
    if v >= 1000:
        return f"{v:,.0f}".replace(",", " ")
    if v >= 1:
        return f"{v:,.2f}".replace(",", " ").replace(".", ",")
    return f"{v:.4f}".replace(".", ",")


def fmt_delta_badge(delta):
    """Strzałka w górę / dół / dwie kreski + kwota w dolarach (pogrubiona)."""
    if delta >= 0.5:
        return f"<b>⬆️ ${fmt_usd(delta)}</b>"
    if delta <= -0.5:
        return f"<b>⬇️ ${fmt_usd(abs(delta))}</b>"
    return "<b>⏸ $0</b>"


def analyze(whale, prev_state, targets, my_pos, my_equity, my_margin):
    baseline = not prev_state
    rows, plan_actions = [], []

    # Wolny margin w limicie CAPITAL_USE (0.95) + margin zwolniony przez ZAMKNIJ/SPRZEDAJ
    free_margin = max(0.0, my_equity * CAPITAL_USE - my_margin)
    for coin, w in whale.items():
        mine = my_pos.get(coin)
        if not mine:
            continue
        target = targets.get(coin, 0.0)
        if mine["side"] != w["side"] or target < MIN_NOTIONAL:
            free_margin += mine["margin"]
        elif mine["value"] > target * (1 + REBALANCE_BAND) and (mine["value"] - target) >= MIN_ROUND_USD:
            delta = min(mine["value"], max(MIN_NOTIONAL, mine["value"] - target))
            free_margin += delta / max(1, mine["lev"])
    for coin in prev_state:
        if coin not in whale and coin in my_pos:
            free_margin += my_pos[coin]["margin"]

    # Przetwarzamy od największego Target, żeby najważniejsze pozycje miały pierwszeństwo do wolnego marginu
    ordered_whale = sorted(whale.items(), key=lambda kv: -targets.get(kv[0], 0.0))

    for coin, w in ordered_whale:
        prev = prev_state.get(coin)
        edge = whale_edge(w)
        frac, zicon, reason = entry_zone(edge)
        change = "⏸ bez zmian"
        extra = []

        if prev is None:
            if baseline:
                change = "ℹ️ pierwszy odczyt"
            else:
                change = "🆕 nowa u wieloryba"
                if frac > 0:
                    frac, zicon = 0.5, "🟡"
                    reason = "nowa pozycja u wieloryba – wejście połową, resztę przy kolejnym raporcie, jeśli ją utrzyma"
        elif prev["side"] != w["side"]:
            change = "🔄 odwrócony kierunek"
            frac, zicon = 0.0, "⛔"
            reason = "wieloryb odwrócił kierunek – zamknij starą, nową po potwierdzeniu w kolejnym raporcie"
        else:
            diff = (w["size"] - prev["size"]) / prev["size"] * 100 if prev["size"] > 0 else 0.0
            if diff <= -10:
                change = f"⬇️ redukcja {diff:+.0f}%"
                frac, zicon = 0.0, "⛔"
                reason = "wieloryb redukuje – nie dokupuj"
            elif diff >= 10:
                change = f"⬆️ dokłada {diff:+.0f}%"
                if edge < 0:
                    extra.append("⚠️ wieloryb uśrednia stratę – nie rób tego samego")

        mine = my_pos.get(coin)
        held = mine["value"] if mine and mine["side"] == w["side"] else 0.0
        opposite = mine is not None and mine["side"] != w["side"]
        target = targets.get(coin, 0.0)
        side_icon = "🟢" if w["side"] == "LONG" else "🔴"

        if target < MIN_NOTIONAL and not mine:
            kind, text = "POMIŃ", f"POMIŃ (po skalowaniu poniżej ${fmt_usd(MIN_NOTIONAL)})"
            rows.append({"kind": kind, "target": 0, "lines": [
                f"<b>{coin}</b> - {side_icon} <b>{w['side']}</b>",
                f"{KIND_ICON[kind]} {text}"]})
            continue

        lev = w["lev"]                                   # lewar kopiowany od wieloryba
        lev_label = f"{w['lev_type']} {lev}x"
        allowed = target * frac
        if 0 < frac < 1:
            allowed = min(target, max(allowed, MIN_NOTIONAL))

        s = stop_pct(coin, lev)
        ref_px = w["price"]                              # cena, po której realnie wejdziesz
        stop_px = ref_px * (1 - s) if w["side"] == "LONG" else ref_px * (1 + s)

        order_delta = None
        if opposite:
            kind, text = "ZAMKNIJ", f"ZAMKNIJ przeciwną pozycję (${fmt_usd(mine['value'])})"
            plan_actions.append({
                "coin": coin, "kind": "ZAMKNIJ", "side": mine["side"],
                "notional": mine["value"], "held": mine["value"], "price": w["price"],
            })
        elif held > 0 and target < MIN_NOTIONAL:
            kind, text = "ZAMKNIJ", f"ZAMKNIJ pozycję ${fmt_usd(held)} (poza planem – za mała)"
            plan_actions.append({
                "coin": coin, "kind": "ZAMKNIJ", "side": mine["side"],
                "notional": held, "held": held, "price": w["price"],
            })
        elif held > target * (1 + REBALANCE_BAND) and (held - target) >= MIN_ROUND_USD:
            delta = max(MIN_NOTIONAL, held - target)
            order_delta = -delta
            kind, text = "SPRZEDAJ", "SPRZEDAJ"
            plan_actions.append({
                "coin": coin, "kind": "SPRZEDAJ", "side": mine["side"],
                "notional": delta, "held": held, "price": w["price"],
            })
        elif held > 0 and target > held * (1 + REBALANCE_BAND) and (target - held) >= MIN_ROUND_USD:
            delta = max(MIN_NOTIONAL, target - held)
            req_margin = delta / lev
            if free_margin >= req_margin:
                free_margin -= req_margin
                order_delta = delta
                kind, text = "DOKUP", "DOKUP"
                plan_actions.append({
                    "coin": coin, "kind": "DOKUP", "side": w["side"],
                    "notional": delta, "held": held, "price": w["price"],
                    "lev": lev, "lev_type": w["lev_type"], "stop_px": stop_px,
                })
            else:
                kind, text = "TRZYMAJ", "TRZYMAJ"
                extra.append(f"⚠️ brak wolnego marginu na DOKUP ${fmt_usd(delta)} (potrzeba ${fmt_m(req_margin)}, wolne ${fmt_m(free_margin)})")
        elif held == 0 and allowed >= MIN_NOTIONAL:
            req_margin = allowed / lev
            if free_margin >= req_margin:
                free_margin -= req_margin
                order_delta = allowed
                kind, text = "OTWÓRZ", f"OTWÓRZ (margin ${fmt_m(req_margin)})"
                plan_actions.append({
                    "coin": coin, "kind": "OTWÓRZ", "side": w["side"],
                    "notional": allowed, "held": 0.0, "price": w["price"],
                    "lev": lev, "lev_type": w["lev_type"], "stop_px": stop_px,
                })
            else:
                kind, text = "CZEKAJ", "CZEKAJ"
                extra.append(f"⚠️ brak wolnego marginu na OTWÓRZ ${fmt_usd(allowed)} (potrzeba ${fmt_m(req_margin)}, wolne ${fmt_m(free_margin)})")
        else:
            kind = "TRZYMAJ" if held > 0 else "CZEKAJ"
            text = kind

        if kind == "CZEKAJ" and edge > CHASE_MAX:
            ref_px = w["entry"] * (1 + PARTIAL_MAX / 100) if w["side"] == "LONG" else w["entry"] * (1 - PARTIAL_MAX / 100)
            stop_px = ref_px * (1 - s) if w["side"] == "LONG" else ref_px * (1 + s)

        pos_val = mine["value"] if mine else 0.0
        delta_usd = order_delta if order_delta is not None else (-pos_val if opposite else (target - pos_val))
        header_line = f"<b>{coin}</b> - {side_icon} <b>{w['side']} ({lev_label})</b> - Position: ${fmt_usd(pos_val)}"
        action = f"{KIND_ICON[kind]} {text} | {fmt_delta_badge(delta_usd)} | <b>Target: ${fmt_usd(target)}</b>"

        if mine:
            my_line = (f"• Entry Avg: ${fmt_price(mine['entry'])} | "
                       f"uPnL: {fmt_signed_usd(mine['upnl'])} ({fmt_pct(mine['roe'])}) | "
                       f"SL Price: ${fmt_price(stop_px)} (−{s*100:g}%)")
        else:
            my_line = (f"• Market Price: ${fmt_price(w['price'])} | "
                       f"SL Price: ${fmt_price(stop_px)} (−{s*100:g}%)")

        whale_upnl = f"{'+' if w['upnl'] >= 0 else '−'}${fmt_usd(abs(w['upnl']))}"
        whale_line = f"• 🐋 Entry Avg: ${fmt_price(w['entry'])} | uPnL: {whale_upnl} ({fmt_pct(w['roe'])}) | {change}"

        lines = [header_line, action, my_line]
        if kind in ("CZEKAJ", "OTWÓRZ"):
            if kind == "CZEKAJ" and edge > CHASE_MAX:
                sign = "≤" if w["side"] == "LONG" else "≥"
                reason += f"; wejście gdy cena {sign} ${fmt_price(ref_px)}"
            lines.append(f"• {zicon} {reason}")
        lines.append(whale_line)
        lines += [f"• {x}" for x in extra]
        rows.append({"kind": kind, "target": target, "lines": lines})

    for coin, p in prev_state.items():
        if coin in whale or coin not in WATCHED:
            continue
        mine = my_pos.get(coin)
        if mine:
            text = f"ZAMKNIJ pozycję ${fmt_usd(mine['value'])} (wieloryb zamknął)"
            plan_actions.append({
                "coin": coin, "kind": "ZAMKNIJ", "side": mine["side"],
                "notional": mine["value"], "held": mine["value"], "price": mine["price"],
            })
        else:
            text = "wieloryb zamknął – jeśli masz tę pozycję, zamknij"
        rows.append({"kind": "ZAMKNIJ", "target": 0, "lines": [
            f"<b>{coin}</b>", f"{KIND_ICON['ZAMKNIJ']} <b>{text}</b>"]})

    rows.sort(key=lambda r: -r["target"])               # od największej pozycji; bez celu na końcu
    return rows, plan_actions


# ---------------- Telegram
def split_message(blocks, limit=TELEGRAM_LIMIT):
    """Składa bloki (np. pozycje) w wiadomości do limitu znaków; blok nigdy nie jest rozcinany."""
    chunks, current = [], ""
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) > limit and current:
            chunks.append(current)
            current = block
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def send_telegram(blocks):
    if isinstance(blocks, str):
        blocks = [blocks]
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for chunk in split_message(blocks):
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

    m_states, m_err = fetch_all(MY_ADDRESS)
    spot_usdc, mode = 0.0, ""
    try:
        spot_usdc = fetch_spot_usdc(MY_ADDRESS)
        mode = fetch_account_mode(MY_ADDRESS)
    except Exception as e:
        m_err.append(f"spot/tryb konta: {e}")
    if m_err:
        send_telegram("⚠️ <b>Copy Advisor</b>: nie udało się pobrać Twojego konta – brak rekomendacji.\n"
                      + "\n".join(m_err))
        raise SystemExit("; ".join(m_err))
    perp_equity, my_margin, pos = parse(m_states)
    my_pos = {c: p for c, p in pos.items() if c in WATCHED}

    unified = mode in UNIFIED_MODES
    if unified:
        my_equity = spot_usdc                           # wspólne saldo: Spot USDC zawiera już zabezpieczenie perpów
        capital_line = f"💼 Twój kapitał łącznie: ${fmt_m(my_equity)} (konto Unified – Spot i Perp to jedno saldo)"
    else:
        my_equity = perp_equity + spot_usdc             # osobne salda: zainwestowane + wolne
        capital_line = f"💼 Twój kapitał łącznie: ${fmt_m(my_equity)} (Perp ${fmt_m(perp_equity)} + Spot ${fmt_m(spot_usdc)})"

    now = datetime.now(timezone.utc).strftime("%d.%m.%Y, %H:%M UTC")
    header = ["🧭 <b>COPY ADVISOR</b>",
              f"🐋 <code>{WHALE_ADDRESS[:6]}...{WHALE_ADDRESS[-4:]}</code>",
              f"🕒 {now}"]

    if my_equity <= 0:
        header += ["", "ℹ️ Twój kapitał wynosi $0 – wpłać środki. Brak rekomendacji."]
        send_telegram("\n".join(header))
        save_state(whale)
        save_plan([], 0.0)
        return

    targets = compute_targets(whale, my_equity)
    rows, plan_actions = analyze(whale, prev_state, targets, my_pos, my_equity, my_margin)

    active_targets = {c: t for c, t in targets.items() if t >= MIN_NOTIONAL}
    gross = sum(active_targets.values())
    net = sum(t if whale[c]["side"] == "LONG" else -t for c, t in active_targets.items())
    risk = sum(t * stop_pct(c, whale[c]["lev"]) for c, t in active_targets.items())
    header += [
        capital_line,
        f"🐋 Wieloryb: equity ${fmt_usd(w_equity)} | margin {w_margin_pct:.1f}%" if w_equity > 0
        else "🐋 Wieloryb: brak danych o equity",
        f"🎯 Pozycje łącznie: ${fmt_usd(gross)} ({gross / my_equity:.2f}x kapitału), netto {'LONG' if net >= 0 else 'SHORT'} ${fmt_usd(abs(net))}",
        f"🧯 Strata, jeśli wszystkie stopy zadziałają: ${fmt_usd(risk)} ({risk / my_equity * 100:.1f}% kapitału)",
    ]

    if not unified:                                     # w trybie Unified nic się nie przenosi
        needed_margin = sum(t / whale[c]["lev"] for c, t in active_targets.items())
        transfer = min(needed_margin - perp_equity, spot_usdc)
        if transfer >= 1:
            header.append(f"➡️ Przenieś ze Spot na Perps: ${fmt_m(transfer)} (margin pod pozycje)")

    blocks = ["\n".join(header),
              f"<b>REKOMENDACJE ({len(active_targets)} z {len(whale)} pozycji wieloryba):</b>"]
    for i, r in enumerate(rows, 1):
        blocks.append(f"{i}. " + "\n".join(r["lines"]))

    send_telegram(blocks)
    save_state(whale)
    save_plan(plan_actions, my_equity)


if __name__ == "__main__":
    main()
