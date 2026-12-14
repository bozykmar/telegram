"""03_Rebalance.py – wykonuje plan z 02_Wallet_Monitor_3h_summary.py (plik rebalance_plan.json).

1. Buduje zlecenia z planu i wysyła na Telegram podgląd z przyciskami [Zatwierdź] / [Odrzuć].
2. Czeka APPROVAL_MINUTES na kliknięcie WYŁĄCZNIE od TELEGRAM_CHAT_ID_PRIVATE. Bez kliknięcia nic nie jest handlowane
   (wyjątek: rodzaje akcji, które sam wpiszesz do AUTO_KINDS – domyślnie żadne).
3. Po zatwierdzeniu jeszcze raz sprawdza stan konta i cenę, wysyła zlecenia IOC (reduce-only przy redukcji i zamknięciu),
   ustawia stop loss (tylko własne stopy rozpoznawane po cloid; stopów ustawionych ręcznie nie dotyka) i raportuje wynik.
Klucz: wyłącznie API wallet (agent), który nie ma prawa do wypłat. Skrypt odmawia pracy z kluczem głównego portfela.
"""
import html
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN

import requests
from eth_account import Account
from hyperliquid.exchange import Exchange
from hyperliquid.utils import constants
from hyperliquid.utils.types import Cloid


def need(name):
    value = (os.environ.get(name) or "").strip()
    if not value:
        raise SystemExit(f"Brak zmiennej {name} (Settings -> Secrets and variables -> Actions).")
    return value


# ---------------- konfiguracja: zmienne vars.* + JEDEN sekret (klucz API wallet)
MY_ADDRESS = need("MY_ADDRESS")                          # Twój adres publiczny (konto główne)
HL_AGENT_KEY = need("HL_AGENT_KEY")                      # SEKRET: klucz prywatny API wallet (agenta), nigdy klucz głównego portfela
TELEGRAM_TOKEN = need("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = need("TELEGRAM_CHAT_ID")
TELEGRAM_THREAD = int(need("TELEGRAM_THREAD_BEST_SUMMARY"))
TELEGRAM_CHAT_ID_PRIVATE = int(need("TELEGRAM_CHAT_ID_PRIVATE"))  # Twoje numeryczne ID w Telegramie – tylko Ty możesz zatwierdzać
DRY_RUN = (os.environ.get("DRY_RUN") or "").strip().lower() == "true"   # ustawiane tylko przy ręcznym uruchomieniu

HL_URL = "https://api.hyperliquid.xyz/info"
PLAN_FILE = "rebalance_plan.json"
DEXES = ("", "xyz")
SL_MARK = "0x5afe"                 # prefiks cloid zleceń stop założonych przez ten skrypt (innych nie ruszamy)

# ---------------- zasady bezpieczeństwa (do dostrojenia)
AUTO_KINDS = set()                 # akcje wykonywane BEZ akceptacji, np. {"ZAMKNIJ", "REDUKUJ"}; puste = wszystko po akceptacji
APPROVAL_MINUTES = 25              # tyle czeka na Twoją decyzję w Telegramie
PLAN_MAX_AGE_MIN = 60              # starszego planu nie wykonujemy
MAX_SLIPPAGE = 0.01                # zlecenia IOC z limitem: cena rynkowa ± 1%
SL_SLIPPAGE = 0.05                 # zlecenie stop: najgorsza cena wykonania 5% za wyzwalaczem
MAX_PRICE_DRIFT = 0.015            # otwarcie/dokupienie pomijamy, gdy cena uciekła od planu o więcej niż 1,5%
MIN_ORDER_USD = 10.5               # minimalna wartość zlecenia na giełdzie to 10 USD (+ zapas)
MAX_GROSS_X = 15.0                 # bezpiecznik: plan otwarć/dokupień > 15x kapitału = prawdopodobny błąd danych

PRIORITY = {"ZAMKNIJ": 0, "REDUKUJ": 1, "OTWÓRZ": 2, "DOKUP": 3}   # najpierw zwalniamy margin, potem wchodzimy
KIND_ICON = {"ZAMKNIJ": "🏁", "REDUKUJ": "➖", "OTWÓRZ": "✅", "DOKUP": "➕"}


# ---------------- formatowanie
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


def fmt_sz(v):
    return format(Decimal(str(v)).normalize(), "f")


def esc(x):
    return html.escape(str(x))


# ---------------- zaokrąglanie zgodne z regułami giełdy
def size_down(x, sz_dec):
    return float(Decimal(str(x)).quantize(Decimal(1).scaleb(-sz_dec), rounding=ROUND_DOWN))


def size_up(x, sz_dec):
    return float(Decimal(str(x)).quantize(Decimal(1).scaleb(-sz_dec), rounding=ROUND_CEILING))


def round_px(px, sz_dec):
    """Cena: maks. 5 cyfr znaczących i (6 - szDecimals) miejsc po przecinku (reguły perpów Hyperliquid)."""
    return round(float(f"{px:.5g}"), 6 - sz_dec)


# ---------------- Telegram (token tylko w URL; błędy bez adresu URL)
class TelegramError(Exception):
    def __init__(self, method, status, description):
        super().__init__(f"Telegram {method}: {status} {description}")
        self.status = status
        self.description = description


def tg(method, http_timeout=20, **params):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"
    try:
        r = requests.post(url, json=params, timeout=http_timeout)
    except requests.RequestException as e:
        raise RuntimeError(f"Telegram {method}: {type(e).__name__}") from None
    try:
        data = r.json()
    except ValueError:
        data = {}
    if not r.ok or not data.get("ok"):
        raise TelegramError(method, r.status_code, str(data.get("description", r.text))[:300])
    return data.get("result")


def send(text, markup=None):
    payload = {"chat_id": TELEGRAM_CHAT_ID, "message_thread_id": TELEGRAM_THREAD,
               "text": text[:3900], "parse_mode": "HTML", "disable_web_page_preview": True}
    if markup:
        payload["reply_markup"] = markup
    try:
        return tg("sendMessage", **payload)["message_id"]
    except TelegramError as e:
        if e.status == 400 and "parse" in e.description.lower():
            payload.pop("parse_mode")
            payload["text"] = re.sub(r"<[^>]+>", "", text)[:3900]
            return tg("sendMessage", **payload)["message_id"]
        raise


def alert(text):
    try:
        send(text)
    except Exception as e:                      # alarm nie może przykryć właściwego błędu
        print("Nie udało się wysłać alarmu:", type(e).__name__)


def answer(callback_id, text, show_alert=False):
    try:
        tg("answerCallbackQuery", callback_query_id=callback_id, text=text, show_alert=show_alert)
    except Exception as e:                      # np. zbyt stare kliknięcie – nie może zatrzymać przebiegu
        print("answerCallbackQuery:", type(e).__name__)


def flush_updates():
    """Zapomina wszystkie stare aktualizacje, żeby stare kliknięcia nie wpłynęły na ten plan."""
    res = tg("getUpdates", offset=-1, timeout=0, allowed_updates=["callback_query"])
    return res[-1]["update_id"] + 1 if res else None


def wait_for_decision(plan_id, offset, deadline):
    """True = zatwierdzono, False = odrzucono, None = czas minął. Zatwierdza wyłącznie TELEGRAM_CHAT_ID_PRIVATE."""
    ok_data, no_data = f"ok:{plan_id}", f"no:{plan_id}"
    while True:
        remaining = deadline - time.time()
        if remaining <= 1:
            return None
        poll = int(min(30, remaining))
        params = {"timeout": poll, "allowed_updates": ["callback_query"]}
        if offset is not None:
            params["offset"] = offset
        started = time.time()
        updates = tg("getUpdates", http_timeout=poll + 15, **params)
        for u in updates:
            offset = u["update_id"] + 1
            cq = u.get("callback_query")
            if not cq:
                continue
            data = cq.get("data", "")
            if data not in (ok_data, no_data):
                answer(cq["id"], "Ten plan wygasł.", True)
                continue
            if (cq.get("from") or {}).get("id") != TELEGRAM_CHAT_ID_PRIVATE:
                answer(cq["id"], "Brak uprawnień do zatwierdzania.", True)
                continue
            approved = data == ok_data
            answer(cq["id"], "Zatwierdzono – wykonuję." if approved else "Odrzucono.")
            return approved
        if not updates and time.time() - started < 2:
            time.sleep(2)                       # zabezpieczenie przed pętlą, gdyby serwer odpowiadał od razu


def remove_buttons(message_id):
    try:
        tg("editMessageReplyMarkup", chat_id=TELEGRAM_CHAT_ID, message_id=message_id,
           reply_markup={"inline_keyboard": []})
    except Exception as e:
        print("Nie udało się usunąć przycisków:", type(e).__name__)


# ---------------- Hyperliquid: odczyt
def hl_info(body):
    r = requests.post(HL_URL, json=body, timeout=20)
    r.raise_for_status()
    return r.json()


def fetch_positions(address):
    out = {}
    for dex in DEXES:
        body = {"type": "clearinghouseState", "user": address}
        if dex:
            body["dex"] = dex
        for item in hl_info(body).get("assetPositions", []):
            p = item.get("position", {})
            szi = float(p.get("szi", 0) or 0)
            if szi != 0:
                out[p["coin"]] = {"side": "LONG" if szi > 0 else "SHORT", "size": abs(szi)}
    return out


def fetch_mids():
    mids = {}
    for dex in DEXES:
        body = {"type": "allMids"}
        if dex:
            body["dex"] = dex
        mids.update({k: float(v) for k, v in hl_info(body).items()})
    return mids


def fetch_open_orders(address):
    out = []
    for dex in DEXES:
        body = {"type": "frontendOpenOrders", "user": address}
        if dex:
            body["dex"] = dex
        out += hl_info(body)
    return out


def load_agent():
    try:
        return Account.from_key(HL_AGENT_KEY)
    except Exception:
        raise SystemExit("HL_AGENT_KEY ma nieprawidłowy format (oczekiwany: klucz prywatny API wallet, 64 znaki hex).") from None


def verify_agent(agent_address):
    """Odmawia pracy z kluczem głównego portfela i z agentem, który nie jest zatwierdzony dla Twojego konta."""
    if agent_address.lower() == MY_ADDRESS.lower():
        raise SystemExit("HL_AGENT_KEY to klucz GŁÓWNEGO portfela. Użyj osobnego API wallet (agenta) – nie ma on prawa do wypłat.")
    now_ms = int(time.time() * 1000)
    agents = hl_info({"type": "extraAgents", "user": MY_ADDRESS})
    if not any(a.get("address", "").lower() == agent_address.lower() and int(a.get("validUntil", 0) or 0) > now_ms
               for a in agents):
        raise SystemExit(f"API wallet {agent_address} nie jest zatwierdzony dla {MY_ADDRESS} albo wygasł "
                         f"(app.hyperliquid.xyz/API).")


def make_exchange(account):
    return Exchange(account, constants.MAINNET_API_URL, account_address=MY_ADDRESS, perp_dexs=list(DEXES))


# ---------------- budowa zleceń z planu
def build_orders(actions, positions, mids, info):
    """Zamienia akcje z planu na zlecenia, sprawdzając aktualny stan konta i cenę. Zwraca (zlecenia, pominięte)."""
    orders, skipped = [], []
    for a in sorted(actions, key=lambda x: PRIORITY[x["kind"]]):
        coin, kind = a["coin"], a["kind"]
        try:
            sz_dec = info.asset_to_sz_decimals[info.name_to_asset(coin)]
        except KeyError:
            skipped.append((a, "nieznany walor w danych giełdy"))
            continue
        mid = mids.get(coin)
        if not mid:
            skipped.append((a, "brak ceny rynkowej"))
            continue
        pos = positions.get(coin)

        if kind in ("OTWÓRZ", "DOKUP"):
            plan_px = a.get("price") or mid
            drift = abs(mid / plan_px - 1)
            if drift > MAX_PRICE_DRIFT:
                skipped.append((a, f"cena odjechała od planu o {drift * 100:.1f}% – poczekaj na następny plan"))
                continue
            if kind == "OTWÓRZ" and pos:
                skipped.append((a, "pozycja już istnieje – plan nieaktualny"))
                continue
            if kind == "DOKUP":
                if not pos or pos["side"] != a["side"]:
                    skipped.append((a, "brak pozycji w tym kierunku – plan nieaktualny"))
                    continue
                held_now = pos["size"] * mid
                held_plan = a.get("held", held_now)
                if abs(held_now - held_plan) > max(3.0, 0.2 * max(held_plan, a["notional"])):
                    skipped.append((a, "Twoja pozycja zmieniła się od czasu planu"))
                    continue
            is_buy = a["side"] == "LONG"
            sz = size_down(a["notional"] / mid, sz_dec)
            min_sz = size_up(MIN_ORDER_USD / mid, sz_dec)
            if sz < min_sz:
                if min_sz * mid <= a["notional"] * 1.2:
                    sz = min_sz
                else:
                    skipped.append((a, f"minimalne zlecenie to ~${MIN_ORDER_USD:g} – za mało przy tym kroku wielkości"))
                    continue
            side = a["side"]
        else:                                           # REDUKUJ / ZAMKNIJ
            if not pos or pos["side"] != a["side"]:
                skipped.append((a, "brak takiej pozycji – plan nieaktualny"))
                continue
            is_buy = pos["side"] == "SHORT"
            sz = pos["size"]
            if kind == "REDUKUJ":
                part = size_down(a["notional"] / mid, sz_dec)
                if part < pos["size"] * 0.95:
                    if part * mid < MIN_ORDER_USD:
                        skipped.append((a, f"redukcja poniżej ${MIN_ORDER_USD:g} – pomijam"))
                        continue
                    sz = part                           # częściowa redukcja; w przeciwnym razie zamykamy całość
            side = pos["side"]

        px = round_px(mid * (1 + MAX_SLIPPAGE) if is_buy else mid * (1 - MAX_SLIPPAGE), sz_dec)
        orders.append({
            "a": a, "coin": coin, "kind": kind, "side": side, "is_buy": is_buy, "sz": sz, "px": px, "mid": mid,
            "reduce_only": kind in ("REDUKUJ", "ZAMKNIJ"), "lev": a.get("lev"),
            "cross": a.get("lev_type") == "Cross", "lev_type": a.get("lev_type"), "stop_px": a.get("stop_px"),
        })
    return orders, skipped


# ---------------- wykonanie
def parse_fill(resp, want_sz):
    if not isinstance(resp, dict) or resp.get("status") != "ok":
        return {"ok": False, "msg": str(resp)[:300]}
    try:
        st = resp["response"]["data"]["statuses"][0]
    except (KeyError, IndexError, TypeError):
        return {"ok": False, "msg": "nieoczekiwana odpowiedź: " + str(resp)[:300]}
    if "filled" in st:
        sz, px = float(st["filled"]["totalSz"]), float(st["filled"]["avgPx"])
        return {"ok": True, "sz": sz, "px": px, "partial": sz < want_sz * 0.999}
    if "resting" in st:                                 # IOC nie powinno czekać w arkuszu – sprzątamy
        return {"ok": False, "msg": "zlecenie nie wypełniło się od razu (anulowane)", "oid": st["resting"]["oid"]}
    if "error" in st:
        return {"ok": False, "msg": st["error"]}
    return {"ok": False, "msg": str(st)[:300]}


def run_orders(ex, orders):
    results = []
    for o in orders:
        try:
            if o["kind"] == "OTWÓRZ" and o.get("lev"):   # nowa pozycja = lewar i tryb marginu jak u wieloryba
                r = ex.update_leverage(int(o["lev"]), o["coin"], o["cross"])
                if not (isinstance(r, dict) and r.get("status") == "ok"):
                    results.append((o, {"ok": False, "msg": f"nie ustawiono lewaru {o['lev']}x: {str(r)[:200]}"}))
                    continue
            resp = ex.order(o["coin"], o["is_buy"], o["sz"], o["px"], {"limit": {"tif": "Ioc"}},
                            reduce_only=o["reduce_only"])
            res = parse_fill(resp, o["sz"])
            if res.get("oid"):
                ex.cancel(o["coin"], res["oid"])
        except Exception as e:
            res = {"ok": False, "msg": f"{type(e).__name__}: {str(e)[:200]}"}
        results.append((o, res))
    return results


def own_stops(open_orders, coin):
    """Tylko stopy założone przez ten skrypt (rozpoznawane po prefiksie cloid)."""
    return [x for x in open_orders
            if x.get("coin") == coin and x.get("isTrigger") and x.get("reduceOnly")
            and str(x.get("cloid") or "").lower().startswith(SL_MARK)]


def cancel_stops(ex, coin, stops):
    errors = 0
    for x in stops:
        try:
            r = ex.cancel(coin, int(x["oid"]))
            if not (isinstance(r, dict) and r.get("status") == "ok"):
                errors += 1
        except Exception:
            errors += 1
    return errors


def sync_stops(ex, results):
    """Po zleceniach: ustawia (a przy dokupieniu tylko zaciska) stop dla otwartych i zwiększonych pozycji,
    a po całkowitym zamknięciu usuwa własny stop. Stopów założonych ręcznie nie dotyka."""
    notes = []
    done = [o for o, r in results if r["ok"]]
    if not done:
        return notes
    positions = fetch_positions(MY_ADDRESS)
    mids = fetch_mids()
    open_orders = fetch_open_orders(MY_ADDRESS)
    for o in done:
        coin = o["coin"]
        pos = positions.get(coin)
        own = own_stops(open_orders, coin)
        if o["kind"] in ("ZAMKNIJ", "REDUKUJ"):
            if pos is None and own:
                bad = cancel_stops(ex, coin, own)
                notes.append(f"🧹 {coin}: " + ("usunięto stary stop po zamknięciu pozycji" if not bad
                                              else "nie udało się usunąć starego stopa – sprawdź zlecenia"))
            continue
        if pos is None:
            notes.append(f"⚠️ {coin}: pozycja nie powstała – stopa nie ustawiam")
            continue
        mid, desired = mids.get(coin), o.get("stop_px")
        if not mid or not desired:
            continue
        long = pos["side"] == "LONG"
        old = [float(x["triggerPx"]) for x in own if float(x.get("triggerPx") or 0) > 0]
        if o["kind"] == "DOKUP" and old:                # stop tylko się zaciska, nigdy nie luzuje
            desired = max([desired] + old) if long else min([desired] + old)
        if (long and desired >= mid * 0.997) or (not long and desired <= mid * 1.003):
            notes.append(f"⚠️ {coin}: stop ${fmt_price(desired)} jest po złej stronie ceny ${fmt_price(mid)} – "
                         f"nie ustawiam, ustaw ręcznie")
            continue
        try:
            sz_dec = ex.info.asset_to_sz_decimals[ex.info.name_to_asset(coin)]
            trigger = round_px(desired, sz_dec)
            limit = round_px(trigger * (1 - SL_SLIPPAGE) if long else trigger * (1 + SL_SLIPPAGE), sz_dec)
            cloid = Cloid.from_str(SL_MARK + secrets.token_hex(14))
            resp = ex.order(coin, not long, pos["size"], limit,
                            {"trigger": {"triggerPx": trigger, "isMarket": True, "tpsl": "sl"}},
                            reduce_only=True, cloid=cloid)
            st = resp["response"]["data"]["statuses"][0] if resp.get("status") == "ok" else None
        except Exception as e:
            notes.append(f"⚠️ {coin}: stop nie ustawiony ({type(e).__name__}) – ustaw ręcznie")
            continue
        if st is not None and ("resting" in st or "waitingForTrigger" in st or "filled" in st):
            bad = cancel_stops(ex, coin, own)           # nowy stop działa; stare własne usuwamy
            notes.append(f"🛡 {coin}: stop ${fmt_price(trigger)} ustawiony" + (" (stary nie usunięty!)" if bad else ""))
        else:
            err = st.get("error") if isinstance(st, dict) else resp
            notes.append(f"⚠️ {coin}: stop nie ustawiony – {esc(str(err)[:200])} – ustaw ręcznie")
    return notes


# ---------------- teksty wiadomości
def order_block(i, o):
    side_icon = "🟢" if o["side"] == "LONG" else "🔴"
    auto = " <i>(automatycznie)</i>" if o["kind"] in AUTO_KINDS else ""
    verb = "kup" if o["is_buy"] else "sprzedaj"
    parts = []
    if o["kind"] == "OTWÓRZ":
        parts.append(f"lewar {o['lev_type']} {o['lev']}x")
    if o.get("stop_px"):
        parts.append(f"SL ${fmt_price(o['stop_px'])}")
    if o["reduce_only"]:
        parts.append("tylko redukcja")
    lines = [f"{i}. {KIND_ICON[o['kind']]} <b>{o['kind']}</b> {o['coin']} {side_icon} {o['side']}{auto}",
             f"• {verb} {fmt_sz(o['sz'])} szt. (≈ ${fmt_usd(o['sz'] * o['mid'])}) | cena ≈ ${fmt_price(o['mid'])} (±{MAX_SLIPPAGE * 100:g}%)"]
    if parts:
        lines.append("• " + " | ".join(parts))
    return "\n".join(lines)


def skipped_block(skipped):
    return "\n".join(f"⏭ {a['kind']} {a['coin']}: {esc(reason)}" for a, reason in skipped)


def plan_text(plan, orders, skipped, deadline, needs_approval):
    lines = [f"🛠 <b>PLAN REBALANCINGU</b> <code>#{plan['id']}</code>"]
    if DRY_RUN:
        lines.append("🧪 <b>DRY RUN</b> – tylko podgląd, nic nie zostanie wysłane na giełdę")
    lines.append(f"💼 Kapitał: ${fmt_m(float(plan.get('equity') or 0))}")
    if orders:
        lines += ["", f"<b>Zlecenia ({len(orders)}):</b>"]
        for i, o in enumerate(orders, 1):
            lines += [order_block(i, o), ""]
        lines.pop()
    if skipped:
        lines += ["", "<b>Pominięte:</b>", skipped_block(skipped)]
    if not orders:
        lines += ["", "Żadnej akcji nie da się teraz wykonać – nic nie zostanie zrobione."]
    if needs_approval and not DRY_RUN:
        until = datetime.fromtimestamp(deadline, timezone.utc).strftime("%H:%M UTC")
        lines += ["", f"⏳ Czekam na decyzję do {until} ({APPROVAL_MINUTES} min). Bez akceptacji nic nie zostanie zrobione."]
    return "\n".join(lines)


def result_line(o, r):
    if not r["ok"]:
        return f"❌ {o['kind']} {o['coin']}: {esc(r['msg'])}"
    part = f" (częściowo, zlecono {fmt_sz(o['sz'])})" if r.get("partial") else ""
    return (f"{KIND_ICON[o['kind']]} {o['kind']} {o['coin']}: {'kupiono' if o['is_buy'] else 'sprzedano'} "
            f"{fmt_sz(r['sz'])} @ ${fmt_price(r['px'])} (≈ ${fmt_usd(r['sz'] * r['px'])}){part}")


def report_text(plan, title, results, skipped, notes):
    lines = [f"{title} <code>#{plan['id']}</code>", ""]
    lines += [result_line(o, r) for o, r in results]
    if skipped:
        lines += ["", skipped_block(skipped)]
    if notes:
        lines += [""] + notes
    return "\n".join(lines)


# ---------------- główny przebieg
def main():
    if not os.path.exists(PLAN_FILE):
        print("Brak pliku planu – nic do zrobienia.")
        return
    with open(PLAN_FILE, "r", encoding="utf-8") as f:
        plan = json.load(f)
    actions = [a for a in plan.get("actions", []) if a.get("kind") in PRIORITY]
    if not actions:
        print("Plan pusty – nic do zrobienia.")
        return

    age = datetime.now(timezone.utc) - datetime.fromisoformat(plan["created"])
    if age > timedelta(minutes=PLAN_MAX_AGE_MIN):
        print(f"Plan {plan['id']} jest za stary ({age}) – pomijam.")
        return

    equity = float(plan.get("equity") or 0)
    gross = sum(a["notional"] for a in actions if a["kind"] in ("OTWÓRZ", "DOKUP"))
    if equity > 0 and gross > MAX_GROSS_X * equity:
        alert(f"⚠️ <b>Rebalancing</b> <code>#{plan['id']}</code>: plan otwarć ${fmt_usd(gross)} to "
              f"{gross / equity:.1f}x kapitału (limit {MAX_GROSS_X:g}x) – prawdopodobny błąd danych, nic nie robię.")
        raise SystemExit(1)

    account = load_agent()
    verify_agent(account.address)
    ex = make_exchange(account)

    orders, skipped = build_orders(actions, fetch_positions(MY_ADDRESS), fetch_mids(), ex.info)
    auto = [o for o in orders if o["kind"] in AUTO_KINDS]
    manual = [o for o in orders if o["kind"] not in AUTO_KINDS]
    deadline = time.time() + APPROVAL_MINUTES * 60

    if DRY_RUN:
        send(plan_text(plan, orders, skipped, deadline, bool(manual)))
        for o in orders:
            print("DRY RUN:", json.dumps({k: o[k] for k in ("kind", "coin", "is_buy", "sz", "px", "reduce_only", "lev", "stop_px")}))
        return
    if not orders:
        send(plan_text(plan, orders, skipped, deadline, False))
        return

    offset = None
    if manual:
        try:
            offset = flush_updates()
        except (TelegramError, RuntimeError) as e:
            alert(f"⚠️ <b>Rebalancing</b>: nie mogę odbierać przycisków z Telegrama ({esc(e)}) – nic nie wykonuję.")
            raise SystemExit(1) from None

    markup = None
    if manual:
        markup = {"inline_keyboard": [[{"text": "✅ Zatwierdź i wykonaj", "callback_data": f"ok:{plan['id']}"},
                                       {"text": "❌ Odrzuć", "callback_data": f"no:{plan['id']}"}]]}
    message_id = send(plan_text(plan, orders, skipped, deadline, bool(manual)), markup)

    skipped_auto = [s for s in skipped if s[0]["kind"] in AUTO_KINDS]
    skipped_manual = [s for s in skipped if s[0]["kind"] not in AUTO_KINDS]

    all_results = []
    if auto:                                            # tylko to, co świadomie dopuściłeś w AUTO_KINDS
        res = run_orders(ex, auto)
        all_results += res
        send(report_text(plan, "🤖 <b>REBALANCING AUTOMATYCZNY</b>", res, skipped_auto, sync_stops(ex, res)))

    if manual:
        try:
            decision = wait_for_decision(plan["id"], offset, deadline)
        finally:
            remove_buttons(message_id)                  # także przy błędzie – nieaktywne przyciski nie mogą wisieć
        if decision is True:
            fresh, fresh_skipped = build_orders([o["a"] for o in manual], fetch_positions(MY_ADDRESS),
                                                fetch_mids(), ex.info)
            res = run_orders(ex, fresh)
            all_results += res
            seen = {(a["coin"], a["kind"]) for a, _ in fresh_skipped}
            merged = fresh_skipped + [s for s in skipped_manual if (s[0]["coin"], s[0]["kind"]) not in seen]
            send(report_text(plan, "✅ <b>REBALANCING WYKONANY</b>", res, merged, sync_stops(ex, res)))
        elif decision is False:
            send(f"❌ Plan <code>#{plan['id']}</code> odrzucony – nic nie zostało wykonane.")
        else:
            send(f"⌛ Plan <code>#{plan['id']}</code> wygasł bez decyzji – nic nie zostało wykonane. "
                 f"Nowy plan pojawi się przy następnym raporcie.")

    if any(not r["ok"] for _, r in all_results):
        raise SystemExit(1)                              # czerwony przebieg w Actions = coś wymaga Twojej uwagi


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if e.code not in (None, 0, 1):                  # komunikat konfiguracyjny -> także na Telegram
            alert(f"⚠️ <b>Rebalancing</b>: {esc(e.code)}")
        raise
    except Exception as e:
        detail = f"{type(e).__name__}: {str(e)[:300]}"  # bez tracebacku: nie ma w nim tokenów ani klucza
        alert(f"⚠️ <b>Rebalancing</b>: błąd – {esc(detail)}")
        raise SystemExit(f"Błąd: {detail}") from None
