import json
import os
from datetime import datetime, timezone
import requests

WALLET_ADDRESS = "0xfc667adba8d4837586078f4fdcdc29804337ca06"
HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"
STATE_FILE = "02_Wallet_History_3h.json"

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")


def fetch_wallet_state(address: str) -> dict:
    payload = {"type": "clearinghouseState", "user": address}
    response = requests.post(HYPERLIQUID_INFO_URL, json=payload, timeout=15)
    response.raise_for_status()
    return response.json()


def load_previous_state(filepath: str) -> dict:
    if not os.path.exists(filepath):
        return {}
    with open(filepath, "r", encoding="utf-8") as f:
        return json.load(f)


def save_current_state(filepath: str, state: dict) -> None:
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def format_usd(value: float) -> str:
    return f"{value:,.0f}".replace(",", " ")


def format_price(value: float) -> str:
    if value >= 1000:
        return f"{value:,.0f}".replace(",", " ")
    if value >= 1:
        return f"{value:,.2f}".replace(",", " ").replace(".", ",")
    return f"{value:.4f}".replace(".", ",")


def build_report(raw_data: dict, prev_positions: dict) -> tuple[str, dict]:
    margin_summary = raw_data.get("marginSummary", {})
    account_equity = float(margin_summary.get("accountValue", 0.0))
    total_margin = float(margin_summary.get("totalMarginUsed", 0.0))
    total_margin_pct = (total_margin / account_equity * 100) if account_equity > 0 else 0.0

    current_positions = {}
    for item in raw_data.get("assetPositions", []):
        pos = item.get("position", {})
        szi = float(pos.get("szi", 0.0))
        if szi == 0:
            continue

        coin = pos.get("coin", "UNKNOWN")
        side = "LONG" if szi > 0 else "SHORT"
        abs_size = abs(szi)
        pos_value = float(pos.get("positionValue", 0.0))
        margin_used = float(pos.get("marginUsed", 0.0))
        entry_px = float(pos.get("entryPx", 0.0))
        current_px = (pos_value / abs_size) if abs_size > 0 else entry_px
        upnl = float(pos.get("unrealizedPnl", 0.0))
        leverage = pos.get("leverage", {}).get("value", 1)

        current_positions[coin] = {
            "coin": coin,
            "side": side,
            "size": abs_size,
            "value_usd": pos_value,
            "margin_usd": margin_used,
            "entry_px": entry_px,
            "current_px": current_px,
            "upnl": upnl,
            "leverage": leverage,
        }

    # Sortowanie po wartości pozycji (największe najpierw) i wybór Top 5
    sorted_positions = sorted(
        current_positions.values(),
        key=lambda x: x["value_usd"],
        reverse=True,
    )
    top5 = sorted_positions[:5]

    now_str = datetime.now(timezone.utc).strftime("%d.%m.%Y, %H:%M UTC")
    short_addr = f"{WALLET_ADDRESS[:6]}...{WALLET_ADDRESS[-4:]}"

    lines = [
        f"📊 <b>RAPORT PORTFELA (co 3h)</b> | <code>{short_addr}</code>",
        f"🕒 {now_str}",
        f"💰 <b>Account Equity:</b> {format_usd(account_equity)} USD",
        f"🛡️ <b>Zajęty Margin:</b> {format_usd(total_margin)} USD (<b>{total_margin_pct:.1f}%</b> Equity)",
        "",
        "<b>TOP 5 POZYCJI:</b>",
    ]

    if not top5:
        lines.append("Brak otwartych pozycji na portfelu.")

    for idx, pos in enumerate(top5, start=1):
        coin = pos["coin"]
        side = pos["side"]
        side_icon = "🟢" if side == "LONG" else "🔴"
        margin_eq_pct = (pos["margin_usd"] / account_equity * 100) if account_equity > 0 else 0.0

        prev = prev_positions.
