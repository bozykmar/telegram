import json
import os
from datetime import datetime, timezone
import requests

def need(name: str) -> str:
    value = (os.getenv(name) or "").strip()
    if not value:
        raise SystemExit(f"Brak zmiennej {name} (Settings -> Secrets and variables -> Actions -> Variables).")
    return value


WHALE_ADDRESS = need("WHALE_ADDRESS")
HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"
STATE_FILE = "02_Wallet_History_3h.json"
DEXES = ("", "xyz")  # główny rynek + HIP-3 dex "xyz"
TOP_N = 15           # automatycznie śledzi 15 największych pozycji wieloryba (jak w 02_Wallet_Monitor_3h_summary.py)

COINS_ENV = (os.getenv("COINS") or "").strip()
WATCHED = {c.strip() for c in COINS_ENV.split(",") if c.strip()} if COINS_ENV else None

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
TELEGRAM_THREAD_BEST = os.getenv("TELEGRAM_THREAD_BEST")
TELEGRAM_LIMIT = 3900


def fetch_wallet_state(address: str, dex: str) -> dict:
    payload = {"type": "clearinghouseState", "user": address}
    if dex:
        payload["dex"] = dex
    response = requests.post(HYPERLIQUID_INFO_URL, json=payload, timeout=20)
    response.raise_for_status()
    return response.json()


def load_previous_state(filepath: str) -> dict:
    if not os.path.exists(filepath):
        return {}
    with open(filepath, "r", encoding="utf-8") as f:
        return json.load(f)


def save_current_state(filepath: str, state: dict) -> None:
    data = {
        coin: {"side": p["side"], "size": p["size"], "entry": p["entry_px"]}
        for coin, p in state.items()
    }
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def format_usd(value: float) -> str:
    return f"{value:,.0f}".replace(",", " ")


def format_price(value: float) -> str:
    if value >= 1000:
        return f"{value:,.0f}".replace(",", " ")
    if value >= 1:
        return f"{value:,.2f}".replace(",", " ").replace(".", ",")
    return f"{value:.4f}".replace(".", ",")


def format_size(value: float) -> str:
    return f"{value:.3f}"


def format_pct(value: float, signed: bool = False) -> str:
    return f"{value:+.1f}" if signed else f"{value:.1f}"


def build_report(states: list, prev_positions: dict, had_errors: bool, errors: list) -> tuple[str, dict]:
    account_equity = sum(float(s.get("marginSummary", {}).get("accountValue", 0.0)) for s in states)
    total_margin = sum(float(s.get("marginSummary", {}).get("totalMarginUsed", 0.0)) for s in states)
    total_margin_pct = (total_margin / account_equity * 100) if account_equity > 0 else 0.0

    all_positions = {}
    for state in states:
        for item in state.get("assetPositions", []):
            pos = item.get("position", {})
            szi = float(pos.get("szi", 0.0) or 0.0)
            coin = pos.get("coin", "UNKNOWN")
            if szi == 0:
                continue

            abs_size = abs(szi)
            pos_value = float(pos.get("positionValue", 0.0) or 0.0)
            entry_px = float(pos.get("entryPx", 0.0) or 0.0)
            lev = pos.get("leverage", {}) or {}
            lev_val = max(1, int(float(lev.get("value", 1) or 1)))
            pos_margin = float(pos.get("marginUsed", 0.0) or 0.0) or (pos_value / lev_val)
            all_positions[coin] = {
                "coin": coin,
                "side": "LONG" if szi > 0 else "SHORT",
                "size": abs_size,
                "value_usd": pos_value,
                "margin_usd": pos_margin,
                "entry_px": entry_px,
                "current_px": (pos_value / abs_size) if abs_size > 0 else entry_px,
                "upnl": float(pos.get("unrealizedPnl", 0.0) or 0.0),
                "leverage": lev_val,
                "lev_type": str(lev.get("type", "cross")).capitalize(),
            }

    if WATCHED is not None:
        filtered = {c: p for c, p in all_positions.items() if c in WATCHED}
        sorted_positions = sorted(filtered.values(), key=lambda x: x["value_usd"], reverse=True)
        obs_label = f"{len(sorted_positions)}/{len(WATCHED)}"
    else:
        sorted_positions = sorted(all_positions.values(), key=lambda x: x["value_usd"], reverse=True)[:TOP_N]
        obs_label = f"{len(sorted_positions)} z {len(all_positions)}, top {TOP_N}"
    current_positions = {p["coin"]: p for p in sorted_positions}

    now_str = datetime.now(timezone.utc).strftime("%d.%m.%Y, %H:%M UTC")
    short_addr = f"{WHALE_ADDRESS[:6]}...{WHALE_ADDRESS[-4:]}"

    lines = [
        f"📊 <b>RAPORT PORTFELA (co 3h)</b> | <code>{short_addr}</code>",
        f"🕒 {now_str}",
        f"💰 <b>Account Equity:</b> {format_usd(account_equity)} USD",
        f"🛡️ <b>Zajęty Margin:</b> {format_usd(total_margin)} USD (<b>{total_margin_pct:.1f}%</b> Equity)",
        "",
        f"<b>OBSERWOWANE POZYCJE ({obs_label}):</b>",
    ]

    if not sorted_positions:
        lines.append("Brak otwartych pozycji na obserwowanych walorach.")

    for idx, pos in enumerate(sorted_positions, start=1):
        coin = pos["coin"]
        side = pos["side"]
        side_icon = "🟢" if side == "LONG" else "🔴"
        margin_eq_pct = (pos["margin_usd"] / account_equity * 100) if account_equity > 0 else 0.0

        prev = prev_positions.get(coin)
        if not prev:
            change_str = f"🆕 <b>NOWA POZYCJA</b> ({format_size(pos['size'])} {coin})"
        elif prev["side"] != side:
            change_str = (
                f"🔄 <b>ODWRÓCENIE KIERUNKU</b> "
                f"(było: {prev['side']} {format_size(prev['size'])} → jest: {side} {format_size(pos['size'])} {coin})"
            )
        else:
            prev_size = prev["size"]
            diff_pct = ((pos["size"] - prev_size) / prev_size * 100) if prev_size > 0 else 0.0
            if diff_pct <= -0.1:
                change_str = (
                    f"⬇️ <b>REDUKCJA {format_pct(diff_pct, True)}%</b> "
                    f"(było: {format_size(prev_size)} → jest: {format_size(pos['size'])} {coin})"
                )
            elif diff_pct >= 0.1:
                change_str = (
                    f"⬆️ <b>DOKŁADANIE {format_pct(diff_pct, True)}%</b> "
                    f"(było: {format_size(prev_size)} → jest: {format_size(pos['size'])} {coin})"
                )
            else:
                change_str = f"⏸️ <b>BEZ ZMIAN</b> ({format_size(pos['size'])} {coin})"

        price_diff_pct = (
            (pos["current_px"] - pos["entry_px"]) / pos["entry_px"] * 100 if pos["entry_px"] > 0 else 0.0
        )
        if side == "SHORT":
            price_diff_pct = -price_diff_pct

        upnl_sign = "+" if pos["upnl"] >= 0 else ""
        lines.extend([
            "",
            f"<b>{idx}. {coin} — {side_icon} {side} ({pos['lev_type']} {pos['leverage']}x) - ({format_pct(margin_eq_pct)}% Equity)</b>",
            f"• <b>Price:</b> ${format_price(pos['current_px'])} | <b>Avg. Price:</b> ${format_price(pos['entry_px'])} | {format_pct(price_diff_pct, True)}%",
            f"• <b>Wartość:</b> {format_usd(pos['value_usd'])} USD | <b>Margin:</b> {format_usd(pos['margin_usd'])} USD",
            f"• <b>Zmiana (3h):</b> {change_str}",
            f"• <b>uPnL:</b> {upnl_sign}{format_usd(pos['upnl'])} USD",
        ])

    # Zamknięte pozycje wykrywamy tylko, gdy wszystkie dexy odpowiedziały poprawnie
    if not had_errors:
        closed_coins = [
            c for c in prev_positions
            if c not in all_positions and (WATCHED is None or c in WATCHED)
        ]
        dropped_coins = [
            c for c in prev_positions
            if c in all_positions and c not in current_positions and WATCHED is None
        ]
        if closed_coins:
            lines.extend(["", "🏁 <b>ZAMKNIĘTE W OSTATNICH 3H:</b>"])
            for c in closed_coins:
                prev_p = prev_positions[c]
                prev_val = prev_p.get("value_usd")
                if prev_val is None:
                    prev_entry = prev_p.get("entry") or prev_p.get("entry_px") or 0.0
                    prev_val = float(prev_p.get("size", 0.0)) * float(prev_entry)
                val_txt = f", ~{format_usd(prev_val)} USD" if prev_val > 0 else ""
                lines.append(
                    f"• <b>{c}</b> (poprzednio: {prev_p['side']}{val_txt}) — zamknięta w 100%"
                )
        if dropped_coins:
            lines.extend(["", f"📉 <b>POZA TOP {TOP_N} (nadal otwarte u wieloryba):</b>"])
            for c in dropped_coins:
                p_now = all_positions[c]
                lines.append(
                    f"• <b>{c}</b> ({p_now['side']}, {format_usd(p_now['value_usd'])} USD)"
                )

    for e in errors:
        lines.extend(["", f"⚠️ {e}"])

    return "\n".join(lines), current_positions


def split_message(text: str, limit: int = TELEGRAM_LIMIT) -> list:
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


def send_telegram_message(text: str) -> None:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("BRAK TELEGRAM_TOKEN lub TELEGRAM_CHAT_ID - wiadomosc nie zostala wyslana")
        print(text)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for chunk in split_message(text):
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if TELEGRAM_THREAD_BEST:
            payload["message_thread_id"] = int(TELEGRAM_THREAD_BEST)
        response = requests.post(url, json=payload, timeout=15)
        response.raise_for_status()


def main() -> None:
    prev_state = load_previous_state(STATE_FILE)

    states, errors = [], []
    for dex in DEXES:
        try:
            states.append(fetch_wallet_state(WHALE_ADDRESS, dex))
        except Exception as e:
            errors.append(f"dex '{dex or 'main'}': {e}")

    if not states:
        raise SystemExit("Nie udało się pobrać danych z żadnego dexa: " + "; ".join(errors))

    report_text, new_state = build_report(states, prev_state, bool(errors), errors)
    send_telegram_message(report_text)

    # Przy błędzie nie nadpisujemy historii, żeby nie wygenerować fałszywych "NOWYCH POZYCJI"
    if not errors:
        save_current_state(STATE_FILE, new_state)


if __name__ == "__main__":
    main()
