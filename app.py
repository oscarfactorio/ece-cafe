"""Ece Cafe — boutique cafe ordering app for Streamlit Community Cloud.

Menu content lives in menu.json (+ images/). Edit those on GitHub; no code changes needed.

Flow: browse menu -> checkout page -> animated "processing" -> success screen with confetti.
After payment the green tick turns into a yellow clock while the kitchen works. The kitchen can mark
each item ready (the customer's list ticks off item by item), and pressing the final "ready" button
brings back the big green tick.
Payment is a mock: no card data is collected or sent anywhere.
"""

import base64
import html
import json
import mimetypes
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

BASE_DIR = Path(__file__).parent.resolve()
MENU_FILE = BASE_DIR / "menu.json"
TR_TZ = timezone(timedelta(hours=3))  # Türkiye time

st.set_page_config(page_title="Ece Cafe", page_icon="☕", layout="wide")

# ----------------------------------------------------------------------------
# Palette
# ----------------------------------------------------------------------------
BLUSH = "#FFE5EC"       # page background
CHAMPAGNE = "#FFC2D1"   # cards, cart, containers
PASTEL = "#FFB3C6"      # borders, dividers, inactive pills
LIGHT = "#FF8FAB"       # secondary buttons, hover, price tags
WATERMELON = "#FB6F92"  # primary CTAs, active pills, headings
ESPRESSO = "#3D1E26"    # primary text
EMERALD = "#2ECC71"     # payment success
GOLD = "#F4C95D"        # confetti coins + waiting clock

TOKENS = {
    "BLUSH": BLUSH, "CHAMP": CHAMPAGNE, "PASTEL": PASTEL, "LIGHT": LIGHT,
    "WM": WATERMELON, "ESP": ESPRESSO, "EMER": EMERALD, "GOLD": GOLD, "RED": "#E5484D",
}


def themed(text: str) -> str:
    """Swap @@TOKEN@@ placeholders for palette colors (keeps CSS/JS free of brace-escaping)."""
    for key, value in TOKENS.items():
        text = text.replace(f"@@{key}@@", value)
    return text


TIP_OPTIONS = {"Bahşişsiz": 0, "%10": 10, "%15": 15, "%20": 20}
ORDER_TYPES = ["Gel Al", "Yerinde"]
PAY_METHODS = ["Kart", "Temassız Ödeme"]
# orders saved before the Turkish update still carry the English labels
LEGACY_LABELS = {"Pickup": "Gel Al", "Dine in": "Yerinde", "Card": "Kart", "Tap to Pay": "Temassız Ödeme"}


def tr_label(text: str) -> str:
    return LEGACY_LABELS.get(text, text)


# ----------------------------------------------------------------------------
# Data loading
# ----------------------------------------------------------------------------
def parse_sizes(raw) -> list[dict]:
    """menu.json 'sizes': [{"name": "Küçük", "extra": 0}, ...] (plain strings also work, extra = 0)."""
    sizes = []
    for s in raw or []:
        if isinstance(s, dict):
            sizes.append({"name": str(s["name"]), "extra": float(s.get("extra", 0))})
        else:
            sizes.append({"name": str(s), "extra": 0.0})
    return sizes


@st.cache_data(ttl=60)
def load_menu() -> list[dict]:
    """Read menu.json. Short TTL so GitHub updates show up within ~a minute."""
    try:
        raw = json.loads(MENU_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    items = []
    for entry in raw if isinstance(raw, list) else raw.get("items", []):
        try:
            items.append(
                {
                    "id": str(entry["id"]),
                    "name": str(entry["name"]),
                    "category": str(entry.get("category", "Other")),
                    "special_tags": [str(t) for t in entry.get("special_tags", [])],
                    "price": float(entry["price"]),
                    "description": str(entry.get("description", "")),
                    "image": str(entry.get("image", "")),
                    "options": [str(o) for o in entry.get("options", [])],
                    "sizes": parse_sizes(entry.get("sizes", [])),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue  # skip malformed entries instead of crashing the app
    return items


PLACEHOLDER_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 400 300'>"
    f"<rect width='400' height='300' fill='{PASTEL}'/>"
    f"<g fill='none' stroke='{ESPRESSO}' stroke-width='6' stroke-linecap='round' opacity='.55'>"
    "<path d='M140 130h110v50a45 45 0 0 1-45 45h-20a45 45 0 0 1-45-45z'/>"
    "<path d='M250 145h18a22 22 0 0 1 0 44h-22'/>"
    "<path d='M175 100c-8-10 8-18 0-28M210 100c-8-10 8-18 0-28'/></g></svg>"
)
PLACEHOLDER_URI = "data:image/svg+xml;base64," + base64.b64encode(PLACEHOLDER_SVG.encode()).decode()


@st.cache_data(ttl=60)
def image_src(image: str) -> str:
    """Return a src usable in <img>: external URL, base64 local file, or placeholder."""
    image = (image or "").strip()
    if not image:
        return PLACEHOLDER_URI
    if image.startswith(("http://", "https://", "data:")):
        return image
    path = (BASE_DIR / image).resolve()
    try:
        path.relative_to(BASE_DIR)  # keep reads inside the repo
        data = path.read_bytes()
    except (ValueError, OSError):
        return PLACEHOLDER_URI
    mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def money(value: float) -> str:
    return f"₺{value:,.2f}"


# ----------------------------------------------------------------------------
# Shared order store (in server memory, visible to every device)
# ----------------------------------------------------------------------------
@st.cache_resource
def order_store() -> dict:
    """One dict shared by every session. Lost if the app restarts or sleeps."""
    return {"orders": [], "counter": 0, "lock": threading.Lock()}


def next_order_no() -> str:
    store = order_store()
    with store["lock"]:
        store["counter"] += 1
        return f"EC-{store['counter']:03d}"


def status_of(o: dict) -> str:
    """Works for orders saved by older versions of the app (which had 'done' instead of 'status')."""
    if "status" in o:
        return o["status"]
    return "ready" if o.get("done") else "new"


def items_ready_of(o: dict) -> list[bool]:
    """Per-item ready flags. Works for orders saved before per-item tracking existed."""
    n = len(o.get("lines", []))
    if status_of(o) == "ready":
        return [True] * n
    flags = list(o.get("ready") or [])
    return flags if len(flags) == n else [False] * n


def save_order(receipt: dict):
    store = order_store()
    with store["lock"]:
        store["orders"].append({
            "no": receipt["order_no"],
            "name": receipt["name"],
            "type": receipt["type"],
            "method": receipt["method"],
            "lines": [(n, q) for n, q, _ in receipt["lines"]],
            "ready": [False] * len(receipt["lines"]),  # one flag per item line
            "total": receipt["total"],
            "time": datetime.now(TR_TZ).strftime("%H:%M"),
            "status": "new",  # new | ready | cancelled
        })


def set_status(order_no: str, status: str):
    store = order_store()
    with store["lock"]:
        for o in store["orders"]:
            if o.get("no") == order_no:
                o["status"] = status
                if status == "ready":  # final "ready" ticks every item as well
                    o["ready"] = [True] * len(o["lines"])
    st.session_state.pop("cancel_ask", None)


def set_item_ready(order_no: str, idx: int, value: bool):
    """Kitchen marks a single item of an order as ready (or undoes it)."""
    store = order_store()
    with store["lock"]:
        for o in store["orders"]:
            if o.get("no") == order_no and status_of(o) == "new":
                flags = items_ready_of(o)
                if 0 <= idx < len(flags):
                    flags[idx] = value
                    o["ready"] = flags


def ask_cancel(order_no: str):
    st.session_state.cancel_ask = order_no


def clear_cancel_ask():
    st.session_state.pop("cancel_ask", None)


def order_snapshot(order_no: str):
    """(status, item flags, lines) for one order, or (None, [], []) if it no longer exists."""
    store = order_store()
    with store["lock"]:
        for o in store["orders"]:
            if o.get("no") == order_no:
                return status_of(o), items_ready_of(o), [tuple(l) for l in o["lines"]]
    return None, [], []


def kitchen_pin() -> str:
    try:
        return str(st.secrets["KITCHEN_PIN"])
    except Exception:
        return "1234"  # change this by setting KITCHEN_PIN in Streamlit secrets


# ----------------------------------------------------------------------------
# State
# ----------------------------------------------------------------------------
def init_state():
    ss = st.session_state
    ss.setdefault("cart", {})             # {item_id: qty}
    ss.setdefault("stage", "browse")      # browse | checkout | processing | success
    ss.setdefault("celebrate", False)     # fire confetti once
    ss.setdefault("receipt", None)
    ss.setdefault("sel_cats", [])
    ss.setdefault("sel_tags", [])
    ss.setdefault("co_type", ORDER_TYPES[0])
    ss.setdefault("co_tip", "%10")
    if ss.co_tip not in TIP_OPTIONS:  # leftover value from an older version
        ss.co_tip = "%10"
    ss.setdefault("co_method", PAY_METHODS[0])
    ss.setdefault("cart_open", False)     # mobile cart bottom sheet


def open_cart():
    st.session_state.cart_open = True


def close_cart():
    st.session_state.cart_open = False


def go_checkout():
    st.session_state.cart_open = False
    st.session_state.stage = "checkout"


def toggle(key: str, value: str):
    sel = st.session_state[key]
    if value in sel:
        sel.remove(value)
    else:
        sel.append(value)


def clear_filters():
    st.session_state.sel_cats = []
    st.session_state.sel_tags = []


def set_value(key: str, value):
    st.session_state[key] = value


def add_item(item_id: str, name: str, has_options: bool = False, has_sizes: bool = False):
    """Cart keys are 'id', 'id::option', 'id::size' or 'id::option::size' so each variant is its own cart line."""
    parts = [item_id]
    labels = []
    if has_options:
        choice = str(st.session_state.get(f"opt_{item_id}"))
        parts.append(choice)
        labels.append(choice)
    if has_sizes:
        size = str(st.session_state.get(f"size_{item_id}"))
        parts.append(size)
        labels.append(size)
    key = "::".join(parts)
    label = f"{name} ({', '.join(labels)})" if labels else name
    cart = st.session_state.cart
    cart[key] = cart.get(key, 0) + 1
    st.toast(f"{label} sepete eklendi", icon="☕")


def change_qty(item_id: str, delta: int):
    cart = st.session_state.cart
    qty = cart.get(item_id, 0) + delta
    if qty <= 0:
        cart.pop(item_id, None)
    else:
        cart[item_id] = qty


def remove_item(item_id: str):
    st.session_state.cart.pop(item_id, None)


def start_payment(lines: list, subtotal: float, tip: float, total: float):
    st.session_state.receipt = {
        "lines": lines,
        "subtotal": subtotal,
        "tip": tip,
        "total": total,
        "order_no": next_order_no(),
        "name": (st.session_state.get("field_name") or "").strip(),
        "type": st.session_state.co_type,
        "method": st.session_state.co_method,
    }
    st.session_state.stage = "processing"


def finish_payment():
    if st.session_state.receipt:
        save_order(st.session_state.receipt)
    st.session_state.stage = "success"
    st.session_state.celebrate = True
    st.session_state.cart = {}


def new_order():
    st.session_state.pop("card_num", None)
    st.session_state.pop("card_exp", None)
    st.session_state.cart_open = False
    st.session_state.cart = {}
    st.session_state.stage = "browse"
    st.session_state.celebrate = False
    st.session_state.receipt = None


def cart_lines(menu: list[dict]):
    by_id = {i["id"]: i for i in menu}
    lines = []
    for key, q in st.session_state.cart.items():
        base, *rest = key.split("::")
        if base not in by_id:
            continue
        item = dict(by_id[base])
        labels = []
        if item["options"] and rest:
            labels.append(rest.pop(0))
        if item["sizes"] and rest:
            size_name = rest.pop(0)
            labels.append(size_name)
            item["price"] += next((s["extra"] for s in item["sizes"] if s["name"] == size_name), 0.0)
        item["id"] = key  # unique per variant, used for widget keys and cart updates
        if labels:
            item["name"] = f"{item['name']} ({', '.join(labels)})"
        lines.append((item, q))
    subtotal = sum(item["price"] * qty for item, qty in lines)
    return lines, subtotal


# ----------------------------------------------------------------------------
# Styling
# ----------------------------------------------------------------------------
CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Fraunces:ital,opsz,wght@0,9..144,500;0,9..144,600;0,9..144,700;1,9..144,500&family=Plus+Jakarta+Sans:wght@400;500;600;700&display=swap');

/* ---------- keyframes ---------- */
@keyframes fadeUp   { from { opacity: 0; translate: 0 20px; } to { opacity: 1; translate: 0 0; } }
@keyframes fadeIn   { from { opacity: 0; } to { opacity: 1; } }
@keyframes slideIn  { from { opacity: 0; translate: 24px 0; } to { opacity: 1; translate: 0 0; } }
@keyframes popIn    { 0% { scale: .6; opacity: 0; } 60% { scale: 1.12; opacity: 1; } 100% { scale: 1; } }
@keyframes bumpA    { 0% { scale: 1; } 40% { scale: 1.35; } 100% { scale: 1; } }
@keyframes bumpB    { 0% { scale: 1; } 40% { scale: 1.35; } 100% { scale: 1; } }
@keyframes wiggle   { 0%,100% { rotate: 0deg; } 25% { rotate: -5deg; } 75% { rotate: 5deg; } }
@keyframes drawLine { from { transform: scaleX(0); } to { transform: scaleX(1); } }
@keyframes steam    { 0% { opacity: 0; translate: 0 8px; } 40% { opacity: .85; } 100% { opacity: 0; translate: 0 -14px; } }
@keyframes bob      { 0%,100% { translate: 0 0; } 50% { translate: 0 -6px; } }
@keyframes ticker   { from { transform: translateX(0); } to { transform: translateX(-50%); } }
@keyframes spin     { to { transform: rotate(360deg); } }
@keyframes sheen    { 0% { left: -60%; } 55%,100% { left: 140%; } }
@keyframes payPulse { 0% { box-shadow: 0 0 0 0 @@WM@@88; } 70% { box-shadow: 0 0 0 16px @@WM@@00; } 100% { box-shadow: 0 0 0 0 @@WM@@00; } }
@keyframes frameBusy { 0%,100% { border-color: @@PASTEL@@; } 50% { border-color: @@WM@@; } }
@keyframes frameIn  { from { border-color: @@PASTEL@@; box-shadow: inset 0 0 0 transparent; }
                      to { border-color: @@EMER@@; box-shadow: inset 0 0 60px @@EMER@@88, inset 0 0 0 2px @@EMER@@; } }
@keyframes frameGlow { from { box-shadow: inset 0 0 40px @@EMER@@66, inset 0 0 0 2px @@EMER@@; }
                       to { box-shadow: inset 0 0 80px @@EMER@@aa, inset 0 0 0 2px @@EMER@@; } }
@keyframes glow     { from { box-shadow: 0 0 0 3px @@EMER@@33, 0 0 16px @@EMER@@77; }
                      to { box-shadow: 0 0 0 6px @@EMER@@55, 0 0 38px @@EMER@@bb; } }
@keyframes ringPulse { 0% { scale: 1; opacity: .55; } 100% { scale: 1.9; opacity: 0; } }
@keyframes tick     { to { stroke-dashoffset: 0; } }
@keyframes receiptIn { from { opacity: 0; translate: 0 -40px; rotate: -2deg; } to { opacity: 1; translate: 0 0; rotate: 0deg; } }
@keyframes barFill  { from { width: 0; } to { width: 100%; } }
@keyframes stepOn   { from { opacity: .35; translate: -6px 0; } to { opacity: 1; translate: 0 0; } }
@keyframes dotOn    { from { background: @@PASTEL@@; } to { background: @@WM@@; } }
@keyframes dotPulse { 0% { box-shadow: 0 0 0 0 @@WM@@88; } 100% { box-shadow: 0 0 0 10px @@WM@@00; } }
@keyframes lineFill { from { width: 0; } to { width: 100%; } }
@keyframes tapRing  { 0% { scale: .4; opacity: .9; } 100% { scale: 1.6; opacity: 0; } }
@keyframes iconOut  { to { opacity: 0; scale: .5; } }
@keyframes iconIn   { from { opacity: 0; scale: .5; } to { opacity: 1; scale: 1; } }

/* ---------- strip Streamlit chrome ---------- */
#MainMenu, header, footer, [data-testid="stToolbar"], [data-testid="stDecoration"],
[data-testid="stStatusWidget"], [data-testid="stHeader"] { display: none !important; }
.stApp { background: @@BLUSH@@; }
.block-container { padding: 1.6rem 2.6rem 4rem; max-width: 1280px; }
html, body, .stApp, p, span, label, div, button, input {
    font-family: 'Plus Jakarta Sans', sans-serif; color: @@ESP@@;
}
[data-testid="stIconMaterial"], .material-symbols-rounded { font-family: 'Material Symbols Rounded' !important; }
h1, h2, h3, h4 { font-family: 'Fraunces', serif !important; color: @@ESP@@; letter-spacing: -0.01em; }

/* ---------- masthead ---------- */
.masthead { padding: .4rem 0 1rem; animation: fadeUp .7s cubic-bezier(.2,.7,.3,1) backwards; }
.masthead-row { display: flex; justify-content: space-between; align-items: flex-end; gap: 1rem; }
.brand { position: relative; display: inline-block; font-family: 'Fraunces', serif; font-weight: 600; font-size: 3.1rem;
    line-height: 1; color: @@WM@@; letter-spacing: -0.02em; }
.brand em { font-style: italic; font-weight: 500; color: @@ESP@@; }
.steam { position: absolute; right: -34px; top: -22px; width: 30px; height: 34px; }
.steam path { fill: none; stroke: @@WM@@; stroke-width: 3; stroke-linecap: round; opacity: 0; animation: steam 2.8s ease-in-out infinite; }
.steam path:nth-child(2) { animation-delay: .9s; } .steam path:nth-child(3) { animation-delay: 1.8s; }
.tagline { margin-top: .55rem; font-size: .95rem; opacity: .75; letter-spacing: .02em; }
.bag { display: flex; align-items: center; gap: .55rem; background: @@CHAMP@@; border: 1.5px solid @@PASTEL@@;
    border-radius: 999px; padding: .4rem .5rem .4rem .9rem; font-weight: 700; font-size: .88rem; }
.bag svg { width: 20px; height: 20px; stroke: @@ESP@@; fill: none; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; }
.bag-count { background: @@WM@@; min-width: 1.6rem; height: 1.6rem; border-radius: 999px; display: inline-flex;
    align-items: center; justify-content: center; font-size: .8rem; }
.bag-count.a { animation: bumpA .45s; } .bag-count.b { animation: bumpB .45s; }

.ticker { overflow: hidden; border-top: 1.5px solid @@PASTEL@@; border-bottom: 1.5px solid @@PASTEL@@;
    margin: .6rem 0 1.4rem; padding: .5rem 0; animation: fadeIn 1.2s .3s backwards; }
.ticker-track { display: flex; width: max-content; animation: ticker 32s linear infinite; }
.ticker:hover .ticker-track { animation-play-state: paused; }
.ticker-track span { font-family: 'Fraunces', serif; font-style: italic; font-size: .98rem; white-space: nowrap; padding: 0 1.1rem; }
.ticker-track i { font-style: normal; color: @@WM@@; }

.filter-label, .co-label { font-size: .72rem; font-weight: 700; letter-spacing: .14em; text-transform: uppercase;
    margin: .5rem 0 .35rem; opacity: .7; }
.cat-heading { position: relative; font-family: 'Fraunces', serif; font-size: 1.7rem; font-weight: 600; color: @@WM@@;
    margin: 1.6rem 0 .6rem; padding-bottom: .35rem; border-bottom: 1.5px solid @@PASTEL@@;
    animation: fadeUp .6s cubic-bezier(.2,.7,.3,1) backwards; }
.cat-heading::after { content: ""; position: absolute; left: 0; bottom: -2px; height: 3px; width: 72px; border-radius: 2px;
    background: @@WM@@; transform-origin: left; animation: drawLine .9s .25s cubic-bezier(.2,.7,.3,1) backwards; }

/* ---------- buttons (base = secondary) ---------- */
.stButton > button {
    position: relative; overflow: hidden; border-radius: 12px; border: 1.5px solid transparent; font-weight: 600;
    font-size: .92rem; padding: .5rem 1rem; box-shadow: none;
    transition: transform .15s ease, background-color .25s ease, border-color .25s ease, box-shadow .25s ease;
}
.stButton > button p { color: inherit; font-weight: inherit; margin: 0; }
.stButton > button:hover { transform: translateY(-2px); }
.stButton > button:active { transform: scale(.94); }
.stButton > button::after { content: ""; position: absolute; top: 0; left: -120%; width: 55%; height: 100%;
    background: rgba(255,255,255,.38); transform: skewX(-20deg); transition: left .65s ease; pointer-events: none; }
.stButton > button:hover::after { left: 150%; }
[data-testid="stBaseButton-secondary"] { background: @@LIGHT@@; color: @@ESP@@; }
[data-testid="stBaseButton-secondary"]:hover { background: @@WM@@; border-color: @@ESP@@22; color: @@ESP@@; }
[data-testid="stBaseButton-primary"] { background: @@WM@@; color: @@ESP@@; }
[data-testid="stBaseButton-primary"]:hover { background: @@LIGHT@@; border-color: @@ESP@@33; color: @@ESP@@; }
.stButton > button:disabled { opacity: .45; }

/* ---------- filter / choice pills ---------- */
[class*="st-key-pills_"] { display: flex !important; flex-direction: row !important; flex-wrap: wrap; gap: .5rem !important; }
[class*="st-key-pills_"] > div { width: auto !important; flex: 0 0 auto; }
[class*="st-key-pill_"] button { border-radius: 999px; padding: .38rem 1.05rem; font-size: .86rem; }
[class*="st-key-pill_"] [data-testid="stBaseButton-secondary"] { background: @@PASTEL@@; }
[class*="st-key-pill_"] [data-testid="stBaseButton-secondary"]:hover { background: @@LIGHT@@; }
[class*="st-key-pill_"] [data-testid="stBaseButton-primary"] { background: @@WM@@; animation: popIn .35s cubic-bezier(.2,.7,.3,1); }

/* ---------- menu cards ---------- */
[class*="st-key-card_"] {
    background: @@CHAMP@@; border: 1.5px solid @@PASTEL@@; border-radius: 20px; padding: .8rem .8rem 1rem;
    transition: transform .3s cubic-bezier(.2,.7,.3,1), border-color .3s ease; gap: 1rem !important; padding-bottom: 1.3rem;
    animation: fadeUp .7s cubic-bezier(.2,.7,.3,1) backwards;
}
[data-testid="stColumn"]:nth-child(2) [class*="st-key-card_"] { animation-delay: .1s; }
[class*="st-key-card_"]:hover { transform: translateY(-6px); border-color: @@WM@@; }
.img-wrap { overflow: hidden; border-radius: 14px; }
.card-img { width: 100%; aspect-ratio: 4 / 3; object-fit: cover; display: block; transition: transform .7s cubic-bezier(.2,.7,.3,1); }
[class*="st-key-card_"]:hover .card-img { transform: scale(1.08); }
[class*="st-key-card_"]:hover .price-tag { animation: wiggle .55s; }
.card-top { display: flex; justify-content: space-between; align-items: baseline; gap: .6rem; margin-top: .55rem; }
.card-title { font-family: 'Fraunces', serif; font-weight: 600; font-size: 1.28rem; line-height: 1.2; }
.price-tag { background: @@LIGHT@@; font-weight: 700; font-size: .9rem; padding: .15rem .6rem; border-radius: 999px; white-space: nowrap; }
.card-desc { font-size: .88rem; line-height: 1.5; opacity: .85; margin: .35rem 0 .1rem; }
.chips { display: flex; flex-wrap: wrap; gap: .35rem; margin-top: .6rem; margin-bottom: .5rem; min-height: 1.4rem; }
.chip { font-size: .68rem; font-weight: 700; letter-spacing: .07em; text-transform: uppercase;
    border: 1.3px solid @@ESP@@55; border-radius: 999px; padding: .08rem .5rem; transition: background .25s, border-color .25s; }
.chip:hover { background: @@PASTEL@@; border-color: @@ESP@@; }

[data-testid="stRadio"] label p { font-size: .88rem; font-weight: 600; }
[data-testid="stRadio"] [role="radiogroup"] { gap: .4rem 1rem; }

/* ---------- panels (cart / checkout / hero) ---------- */
[data-testid="stColumn"]:has([class*="st-key-cart_panel"]) { position: sticky; top: 1.2rem; align-self: flex-start; }
[class*="st-key-cart_panel"], [class*="st-key-panel_"] {
    background: @@CHAMP@@; border: 1.5px solid @@PASTEL@@; border-radius: 22px; padding: 1.3rem 1.2rem 1.4rem;
    gap: .55rem !important; animation: fadeUp .7s cubic-bezier(.2,.7,.3,1) backwards; position: relative;
}
/* cart rows stay on one line even on narrow phones (Streamlit would otherwise stack the columns) */
[class*="st-key-cart_panel"] [data-testid="stHorizontalBlock"] { flex-wrap: nowrap !important; gap: .35rem !important; }
[class*="st-key-cart_panel"] [data-testid="stColumn"] { min-width: 0 !important; width: auto !important; flex: 1 1 0 !important; }
[class*="st-key-cart_panel"] [data-testid="stColumn"]:nth-child(5) { flex: 2.2 1 0 !important; }
.sheet-handle, [class*="st-key-sheet_close"], [class*="st-key-fab_cart"] { display: none; }
[class*="st-key-panel_summary"] { animation-delay: .12s; }
.cart-title, .panel-title { font-family: 'Fraunces', serif; font-size: 1.6rem; font-weight: 600; color: @@WM@@; margin-bottom: .2rem; }
.cart-empty { text-align: center; font-size: .92rem; opacity: .8; padding: .8rem 0 .4rem; }
.cart-empty svg { width: 64px; height: 64px; display: block; margin: 0 auto .5rem; animation: bob 3.2s ease-in-out infinite;
    stroke: @@ESP@@; fill: none; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; opacity: .7; }
.cart-name { font-weight: 600; font-size: .92rem; line-height: 1.25; }
.cart-sub { font-size: .8rem; opacity: .75; }
.cart-line-total { font-weight: 700; font-size: .92rem; text-align: right; }
.cart-divider { border: 0; border-top: 1.5px dashed @@PASTEL@@; margin: .5rem 0; }
.cart-total { display: flex; justify-content: space-between; font-family: 'Fraunces', serif; font-size: 1.45rem; font-weight: 600; }
.cart-total span:last-child.a { display: inline-block; animation: bumpA .45s; }
.cart-total span:last-child.b { display: inline-block; animation: bumpB .45s; }
.sum-row { display: flex; justify-content: space-between; font-size: .92rem; padding: .12rem 0; }
[class*="st-key-cart_panel"] [data-testid="stHorizontalBlock"] { align-items: center; animation: slideIn .45s cubic-bezier(.2,.7,.3,1) backwards; }
[class*="st-key-cart_"] [data-testid="stBaseButton-secondary"] { padding: .15rem .3rem; min-height: 0; font-size: .9rem; }

[class*="st-key-bigbtn_"] button { width: 100%; padding: .85rem 1rem; font-size: 1.05rem; border-radius: 14px; }
[class*="st-key-bigbtn_pay"] button, [class*="st-key-bigbtn_checkout"] button { animation: payPulse 2.2s ease-out infinite; }

/* inputs */
[data-baseweb="input"] { background: @@BLUSH@@ !important; border: 1.5px solid @@PASTEL@@ !important; border-radius: 12px !important;
    transition: border-color .25s, box-shadow .25s; }
[data-baseweb="input"]:focus-within { border-color: @@WM@@ !important; box-shadow: 0 0 0 4px @@WM@@33; }
[data-baseweb="input"] input { background: transparent !important; color: @@ESP@@ !important; }
[data-testid="stTextInput"] label p { font-size: .72rem; font-weight: 700; letter-spacing: .14em; text-transform: uppercase; opacity: .7; }

/* toast */
[data-testid="stToast"] { background: @@CHAMP@@ !important; border: 1.5px solid @@PASTEL@@; border-radius: 14px; }
[data-testid="stToast"] * { color: @@ESP@@ !important; }

/* ---------- checkout ---------- */
.co-heading { font-family: 'Fraunces', serif; font-size: 2.1rem; font-weight: 600; color: @@WM@@; margin: .2rem 0 .1rem;
    animation: fadeUp .6s cubic-bezier(.2,.7,.3,1) backwards; }
.co-sub { opacity: .75; font-size: .95rem; margin-bottom: 1rem; animation: fadeUp .6s .08s cubic-bezier(.2,.7,.3,1) backwards; }
.vcard { position: relative; overflow: hidden; border-radius: 18px; padding: 1.1rem 1.25rem; background: @@WM@@; max-width: 350px;
    aspect-ratio: 1.586; display: flex; flex-direction: column; justify-content: space-between; margin-top: .6rem;
    animation: popIn .6s cubic-bezier(.2,.7,.3,1), bob 5s 1s ease-in-out infinite; border: 1.5px solid @@ESP@@22; }
.vcard::after { content: ""; position: absolute; top: 0; left: -60%; width: 40%; height: 100%;
    background: rgba(255,255,255,.3); transform: skewX(-20deg); animation: sheen 4.5s ease-in-out infinite; }
.vcard .v-top { display: flex; justify-content: space-between; align-items: center; font-family: 'Fraunces', serif; font-weight: 600; font-size: 1.1rem; }
.vcard .v-chip { width: 40px; height: 29px; border-radius: 6px; background: @@PASTEL@@; border: 1.5px solid @@ESP@@55; }
.vcard .v-num { font-weight: 700; letter-spacing: .12em; font-size: 1.15rem; white-space: nowrap; }
.vcard .v-bot { display: flex; justify-content: space-between; font-size: .72rem; font-weight: 700; letter-spacing: .1em; text-transform: uppercase; }
.tapcard { position: relative; max-width: 350px; aspect-ratio: 1.586; margin-top: .6rem; border-radius: 18px; background: @@BLUSH@@;
    border: 1.5px dashed @@WM@@; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: .6rem;
    animation: popIn .6s cubic-bezier(.2,.7,.3,1); }
.tap-wrap { position: relative; width: 64px; height: 64px; display: flex; align-items: center; justify-content: center; }
.tap-wrap b { position: absolute; inset: 0; border: 3px solid @@WM@@; border-radius: 50%; animation: tapRing 2s ease-out infinite; }
.tap-wrap b:nth-child(2) { animation-delay: .65s; } .tap-wrap b:nth-child(3) { animation-delay: 1.3s; }
.tap-wrap i { width: 16px; height: 16px; border-radius: 50%; background: @@WM@@; }
.tapcard span { font-weight: 700; font-size: .9rem; }
.demo-note { font-size: .76rem; opacity: .7; margin-top: .5rem; }
.secure-note { text-align: center; font-size: .78rem; opacity: .7; margin-top: .4rem; }

/* ---------- processing overlay ---------- */
.proc { position: fixed; inset: 0; z-index: 10001; display: flex; align-items: center; justify-content: center;
    background: @@BLUSH@@ee; backdrop-filter: blur(6px); animation: fadeIn .35s; }
.proc-box { width: min(420px, 88vw); background: @@CHAMP@@; border: 1.5px solid @@PASTEL@@; border-radius: 26px; padding: 2rem 2rem 1.8rem;
    text-align: center; animation: popIn .5s cubic-bezier(.2,.7,.3,1); }
.ring { width: 64px; height: 64px; margin: 0 auto 1.1rem; border-radius: 50%; border: 5px solid @@PASTEL@@; border-top-color: @@WM@@;
    animation: spin .9s linear infinite; }
.proc-title { font-family: 'Fraunces', serif; font-size: 1.6rem; font-weight: 600; margin-bottom: 1rem; }
.proc-steps { text-align: left; display: grid; gap: .5rem; margin: 0 auto 1.2rem; width: fit-content; }
.proc-steps div { font-size: .95rem; font-weight: 600; opacity: .35; animation: stepOn .4s ease forwards; }
.proc-steps div::before { content: "✓ "; color: @@EMER@@; font-weight: 700; }
.proc-steps div:nth-child(1) { animation-delay: .2s; } .proc-steps div:nth-child(2) { animation-delay: 1s; } .proc-steps div:nth-child(3) { animation-delay: 1.8s; }
.proc-bar { height: 8px; border-radius: 999px; background: @@PASTEL@@; overflow: hidden; }
.proc-bar i { display: block; height: 100%; background: @@WM@@; border-radius: 999px; animation: barFill 2.7s cubic-bezier(.45,.05,.3,1) forwards; }

/* ---------- frame ---------- */
.frame { position: fixed; inset: 0; pointer-events: none; z-index: 9998; border: 10px solid @@PASTEL@@;
    transition: border-color .9s ease, box-shadow .9s ease; }
.frame.busy { animation: frameBusy 1.2s ease-in-out infinite; }
.frame.paid { border-color: @@EMER@@; box-shadow: inset 0 0 60px @@EMER@@88, inset 0 0 0 2px @@EMER@@;
    animation: frameIn 1.1s ease both, frameGlow 2.4s 1.1s ease-in-out infinite alternate; }

/* ---------- success ---------- */
.success-banner { background: @@EMER@@; font-weight: 700; text-align: center; padding: 1rem 1.4rem; border-radius: 16px;
    margin-bottom: 1.4rem; font-size: 1.12rem; animation: popIn .6s cubic-bezier(.2,.7,.3,1), glow 2.2s .6s ease-in-out infinite alternate; }
.hero { text-align: center; padding: .6rem 0 .2rem; }
.check-wrap { position: relative; width: 120px; height: 120px; margin: .4rem auto 1rem; }
.check-wrap::before, .check-wrap::after { content: ""; position: absolute; inset: 0; border-radius: 50%; border: 3px solid @@EMER@@;
    animation: ringPulse 2.4s ease-out infinite; }
.check-wrap::after { animation-delay: 1.2s; }
.check { position: relative; width: 120px; height: 120px; z-index: 1; }
.check .c-bg { fill: @@EMER@@; transform-box: fill-box; transform-origin: center; animation: popIn .6s cubic-bezier(.2,.7,.3,1) backwards; }
.check .c-tick { fill: none; stroke: #fff; stroke-width: 9; stroke-linecap: round; stroke-linejoin: round;
    stroke-dasharray: 90; stroke-dashoffset: 90; animation: tick .6s .5s ease forwards; }
.hero-title { font-family: 'Fraunces', serif; font-size: 2.2rem; font-weight: 600; animation: fadeUp .6s .5s backwards; }
.hero-sub { font-size: 1rem; margin-top: .2rem; animation: fadeUp .6s .65s backwards; }
.eta.ready { background: @@EMER@@; border-color: @@EMER@@; font-size: 1.05rem; padding: .6rem 1.3rem; animation: popIn .6s cubic-bezier(.2,.7,.3,1), glow 2.2s .6s ease-in-out infinite alternate; }

/* status icon: green tick -> yellow clock while the kitchen works */
.status-stack { position: relative; width: 120px; height: 120px; margin: .4rem auto 1rem; }
.status-stack .check-wrap { position: absolute; inset: 0; margin: 0; }
.status-stack.wait .check-wrap { animation: iconOut .5s 2.6s ease forwards; }   /* tick stays ~2.6s */
.clock { position: absolute; inset: 0; width: 120px; height: 120px; opacity: 0; }
.status-stack.wait .clock { animation: iconIn .6s 2.9s cubic-bezier(.2,.7,.3,1) forwards; }
.clk-face { fill: @@GOLD@@; stroke: @@ESP@@; stroke-width: 5; }
.clk-tick { stroke: @@ESP@@; stroke-width: 4; stroke-linecap: round; fill: none; }
.clk-hand { stroke: @@ESP@@; stroke-width: 6; stroke-linecap: round; transform-box: view-box; transform-origin: 60px 60px; }
.clk-min  { animation: spin 5s linear infinite; }
.clk-hour { animation: spin 60s linear infinite; }

/* customer item checklist */
.pi-list { max-width: 360px; margin: .2rem auto 1rem; display: grid; gap: .45rem; text-align: left; }
.pi-item { display: flex; align-items: center; gap: .7rem; font-size: 1rem; font-weight: 600; padding: .45rem .8rem;
    background: @@BLUSH@@; border: 1.5px solid @@PASTEL@@; border-radius: 12px; transition: border-color .4s; }
.pi-item.done { border-color: @@EMER@@; }
.pi-item.done .pi-name { opacity: .65; }
.pi-mark { position: relative; flex: 0 0 auto; width: 26px; height: 26px; border-radius: 50%;
    display: flex; align-items: center; justify-content: center; font-size: .85rem; font-weight: 800; }
.pi-mark.ok { background: @@EMER@@; color: #fff; animation: popIn .45s cubic-bezier(.2,.7,.3,1); }
.pi-mark.wait { background: @@GOLD@@; border: 1.5px solid @@ESP@@55; }
.pi-mark.wait::before { content: ""; position: absolute; left: 50%; top: 50%; width: 2px; height: 8px; margin: -8px 0 0 -1px;
    background: @@ESP@@; border-radius: 1px; transform-origin: 50% 100%; animation: spin 3s linear infinite; }

/* kitchen header: title left, revenue top right */
.k-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 1rem; flex-wrap: wrap; }
.k-rev { text-align: right; background: @@CHAMP@@; border: 1.5px solid @@PASTEL@@; border-radius: 16px; padding: .5rem 1rem;
    animation: fadeUp .6s cubic-bezier(.2,.7,.3,1) backwards; }
.k-rev-label { font-size: .68rem; font-weight: 700; letter-spacing: .14em; text-transform: uppercase; opacity: .7; }
.k-rev-amt { display: inline-block; font-family: 'Fraunces', serif; font-size: 1.7rem; font-weight: 600; line-height: 1.15; }
.k-rev-amt.a { animation: bumpA .45s; } .k-rev-amt.b { animation: bumpB .45s; }
.k-rev-sub { font-size: .75rem; font-weight: 600; opacity: .7; }
/* kitchen order cards: big, readable, item list scrolls inside the card */
[class*="st-key-panel_order_"] { padding: 1.4rem 1.4rem 1.5rem; gap: .9rem !important; margin-bottom: .6rem; }
.k-head { display: flex; justify-content: space-between; align-items: baseline; }
.k-no { font-family: 'Fraunces', serif; font-size: 2.1rem; font-weight: 600; color: @@WM@@; line-height: 1; }
.k-time { font-size: 1.05rem; font-weight: 700; opacity: .75; }
.k-name { font-size: 1.5rem; font-weight: 700; margin-top: .35rem; }
.k-meta { display: flex; flex-wrap: wrap; gap: .5rem; margin: .6rem 0 .8rem; }
.k-meta span { background: @@PASTEL@@; border-radius: 999px; padding: .25rem .8rem; font-size: .95rem; font-weight: 700; }
.k-items { margin-bottom: 1.2rem; max-height: 240px; overflow-y: auto; background: @@BLUSH@@; border: 1.5px solid @@PASTEL@@; border-radius: 14px;
    padding: .4rem 1rem; -webkit-overflow-scrolling: touch; }
.k-item { display: flex; gap: .7rem; font-size: 1.3rem; padding: .6rem 0; border-bottom: 1.5px dashed @@PASTEL@@; line-height: 1.3; }
.k-item:last-child { border-bottom: 0; }
.k-item b { color: @@WM@@; min-width: 2.4rem; }
.k-item.done { opacity: .55; }
.k-item.done span { text-decoration: line-through; }
.k-item.done::before { content: "✓"; color: @@EMER@@; font-weight: 800; }
/* kitchen: one row per item (text + its own ready button) */
[class*="st-key-kitem_"] { background: @@BLUSH@@; border: 1.5px solid @@PASTEL@@; border-radius: 14px; padding: .35rem .8rem; gap: 0 !important; }
[class*="st-key-kitem_"] .k-item { border-bottom: 0; padding: .3rem 0; font-size: 1.2rem; }
[class*="st-key-kitem_"] [data-testid="stHorizontalBlock"] { flex-wrap: nowrap !important; align-items: center; gap: .5rem !important; }
[class*="st-key-kitem_"] [data-testid="stColumn"] { min-width: 0 !important; }
[class*="st-key-panel_order_"] .stButton > button { min-height: 58px; font-size: 1.15rem; }
[class*="st-key-panel_order_"] [class*="st-key-kitem_"] .stButton > button { min-height: 46px; font-size: 1rem; }
.eta.cancelled { background: @@RED@@; border-color: @@RED@@; color: #fff; font-size: 1.02rem; padding: .6rem 1.3rem;
    animation: popIn .6s cubic-bezier(.2,.7,.3,1); }
.cross { width: 96px; height: 96px; display: block; margin: .6rem auto .4rem; }
.cross .c-bg { fill: @@RED@@; transform-box: fill-box; transform-origin: center; animation: popIn .6s cubic-bezier(.2,.7,.3,1) backwards; }
.cross .c-x { fill: none; stroke: #fff; stroke-width: 9; stroke-linecap: round; stroke-dasharray: 52; stroke-dashoffset: 52;
    animation: tick .5s .45s ease forwards; }
/* hidden helper iframes (sound / confetti scripts) take no space */
[data-testid="stElementContainer"]:has(iframe), .stElementContainer:has(iframe) {
    position: absolute !important; width: 1px; height: 1px; opacity: 0; overflow: hidden; pointer-events: none; }
.eta { display: inline-block; margin: .9rem 0 1.4rem; background: @@BLUSH@@; border: 1.5px solid @@PASTEL@@; border-radius: 999px;
    padding: .35rem 1rem; font-weight: 700; font-size: .88rem; animation: fadeUp .6s .8s backwards; }
.track { display: flex; align-items: flex-start; justify-content: center; margin: .2rem 0 1.4rem; animation: fadeUp .6s .95s backwards; }
.t-step { display: flex; flex-direction: column; align-items: center; gap: .4rem; width: 92px; font-size: .74rem; font-weight: 700; }
.t-step .dot { width: 20px; height: 20px; border-radius: 50%; background: @@PASTEL@@; }
.t-step.done .dot { background: @@EMER@@; animation: popIn .5s 1s backwards; }
.t-step.now .dot { animation: dotOn .4s 1.8s forwards, dotPulse 1.5s 2.2s ease-out infinite; }
.t-line { flex: 1; max-width: 70px; height: 4px; margin-top: 8px; border-radius: 2px; background: @@PASTEL@@; overflow: hidden; }
.t-line i { display: block; height: 100%; width: 0; background: @@EMER@@; animation: lineFill .7s 1.1s ease forwards; }
.receipt { background: @@CHAMP@@; border: 1.5px solid @@PASTEL@@; border-bottom: 0; border-radius: 20px 20px 0 0; padding: 1.4rem 1.3rem 1rem;
    animation: receiptIn .9s .3s cubic-bezier(.2,.7,.3,1) backwards; transform-origin: top center; }
.r-head { font-family: 'Fraunces', serif; font-size: 1.6rem; font-weight: 600; color: @@WM@@; text-align: center; }
.r-meta { text-align: center; font-size: .78rem; font-weight: 700; letter-spacing: .1em; text-transform: uppercase; opacity: .75; margin-bottom: .3rem; }
.r-line { display: flex; justify-content: space-between; gap: .8rem; font-size: .92rem; padding: .18rem 0; animation: fadeUp .5s backwards; }
.r-total { display: flex; justify-content: space-between; font-family: 'Fraunces', serif; font-size: 1.5rem; font-weight: 600; margin-top: .2rem; }
.r-foot { text-align: center; font-size: .74rem; opacity: .7; margin-top: .7rem; }
.r-edge { height: 14px; background: @@CHAMP@@; margin-top: -1px; animation: receiptIn .9s .3s cubic-bezier(.2,.7,.3,1) backwards;
    -webkit-mask: radial-gradient(circle at 50% 0, transparent 7px, #000 7.5px) 0 0 / 18px 14px repeat-x;
    mask: radial-gradient(circle at 50% 0, transparent 7px, #000 7.5px) 0 0 / 18px 14px repeat-x; }

@media (max-width: 900px) {
    .block-container { padding: 1.2rem 1rem 7rem; }
    .brand { font-size: 2.3rem; }
    .bag-label { display: none; }
    .bag { padding: .35rem .4rem; }

    /* floating cart button */
    [class*="st-key-fab_cart"] { display: block; position: fixed; left: 14px; right: auto; bottom: calc(16px + env(safe-area-inset-bottom)); width: auto !important;
        z-index: 9990; animation: popIn .45s cubic-bezier(.2,.7,.3,1); }
    [class*="st-key-fab_cart"] button { width: auto; border-radius: 999px; padding: .85rem 1.3rem; font-size: .98rem;
        box-shadow: 0 6px 18px @@WM@@66; animation: payPulse 2.4s ease-out infinite; }

    /* cart becomes a bottom sheet */
    [data-testid="stColumn"]:has([class*="st-key-cart_panel"]) {
        position: fixed !important; top: auto !important; left: 0; right: 0; bottom: 0; width: 100% !important; max-width: none;
        z-index: 9999; max-height: 82vh; overflow-y: auto; background: @@CHAMP@@; border-top: 1.5px solid @@PASTEL@@;
        border-radius: 24px 24px 0 0; padding-bottom: env(safe-area-inset-bottom);
        transform: translateY(105%); visibility: hidden;
        transition: transform .45s cubic-bezier(.2,.7,.3,1), visibility 0s .45s;
    }
    [data-testid="stColumn"]:has(.sheet-open) { transform: translateY(0); visibility: visible;
        transition: transform .45s cubic-bezier(.2,.7,.3,1), visibility 0s; }
    .stApp:has(.sheet-open)::after { content: ""; position: fixed; inset: 0; background: @@ESP@@55; z-index: 9990; animation: fadeIn .3s; }
    [class*="st-key-cart_panel"] { background: transparent; border: 0; border-radius: 0; padding: .6rem 1.1rem 1.4rem; animation: none; }
    .sheet-handle { display: block; width: 44px; height: 5px; border-radius: 3px; background: @@PASTEL@@; margin: 0 auto .5rem; }
    [class*="st-key-sheet_close"] { display: block; position: absolute; top: 1.1rem; right: 1.1rem; z-index: 2; }
    [class*="st-key-sheet_close"] [data-testid="stBaseButton-secondary"] { padding: .3rem .85rem; min-height: 0; font-size: .82rem; border-radius: 999px; }

    /* pay button stays reachable on the checkout page */
    [class*="st-key-bigbtn_pay"] { position: fixed; left: 14px; right: auto; width: calc(100vw - 28px) !important; max-width: none;
        bottom: calc(14px + env(safe-area-inset-bottom)); z-index: 9990; }
    [class*="st-key-bigbtn_pay"] button { box-shadow: 0 6px 18px @@WM@@55; }
}
@media (max-width: 900px) {
    .stApp { overflow-x: hidden; }
    .bag { display: none; }                       /* the floating cart button already shows the count */
    .steam { right: -26px; }
    .tagline { font-size: .88rem; }
    .co-heading { font-size: 1.7rem; }
    .cat-heading { font-size: 1.45rem; }
    .hero-title { font-size: 1.8rem; }
    .success-banner { font-size: .98rem; padding: .85rem 1rem; }
    .vcard, .tapcard { max-width: 100%; }
    .vcard .v-num { font-size: 1rem; letter-spacing: .08em; }
    .k-no { font-size: 1.8rem; } .k-name { font-size: 1.3rem; } .k-item { font-size: 1.15rem; }
    .eta, .eta.ready, .eta.cancelled { display: block; text-align: center; border-radius: 18px; }
    .stButton > button { min-height: 46px; }       /* comfortable thumb targets */
    [class*="st-key-pill_"] button { min-height: 42px; padding: .4rem 1.1rem; }
    [class*="st-key-cart_"] [data-testid="stBaseButton-secondary"] { min-height: 40px; }
    [data-testid="stRadio"] label { padding: .25rem 0; }
    [data-testid="stRadio"] label p { font-size: .95rem; }
    [data-baseweb="input"] input { font-size: 16px !important; }   /* stops iOS zooming into the field */
    [class*="st-key-panel_order_"] { padding: 1rem .9rem 1.1rem; }
}
@media (hover: none) {                            /* no sticky hover effects on touch screens */
    .stButton > button:hover, [class*="st-key-card_"]:hover { transform: none; }
    [class*="st-key-card_"]:hover .card-img { transform: none; }
}
@media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { animation-duration: .01ms !important; animation-iteration-count: 1 !important; transition-duration: .01ms !important; }
}
</style>
"""

CONFETTI_JS = """
<script>
(function () {
  try {
    const win = window.parent, doc = win.document;
    if (win.matchMedia && win.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    const old = doc.getElementById('ece-confetti'); if (old) old.remove();
    const c = doc.createElement('canvas'); c.id = 'ece-confetti';
    c.style.cssText = 'position:fixed;inset:0;width:100%;height:100%;pointer-events:none;z-index:10000;';
    c.width = win.innerWidth; c.height = win.innerHeight; doc.body.appendChild(c);
    const ctx = c.getContext('2d');
    const colors = ['@@WM@@', '@@LIGHT@@', '@@EMER@@', '@@ESP@@', '#ffffff', '@@PASTEL@@'];
    const parts = [];
    const rnd = (a, b) => a + Math.random() * (b - a);
    const pick = arr => arr[(Math.random() * arr.length) | 0];
    function make(x, y, vx, vy, g) {
      parts.push({ x, y, vx, vy, g, drag: .992, size: rnd(18, 38), rot: rnd(0, 6.28), vr: rnd(-.12, .12),
        spin: rnd(0, 6.28), vs: rnd(.05, .16), sway: rnd(0, 6.28), sws: rnd(.02, .05), swa: g < .1 ? rnd(.4, 1.2) : 0,
        coin: Math.random() < .35, color: pick(colors) });
    }
    function cannon(side) {
      for (let i = 0; i < 45; i++) {
        const ang = (side === 'l' ? rnd(-80, -50) : rnd(-130, -100)) * Math.PI / 180, sp = rnd(11, 19);
        make(side === 'l' ? -10 : c.width + 10, c.height * .9, Math.cos(ang) * sp, Math.sin(ang) * sp, .24);
      }
    }
    function burst() {
      for (let i = 0; i < 60; i++) {
        const ang = rnd(0, 6.28), sp = rnd(4, 11);
        make(c.width / 2, c.height * .32, Math.cos(ang) * sp, Math.sin(ang) * sp - 3, .16);
      }
    }
    cannon('l'); cannon('r');
    setTimeout(burst, 900);
    const start = performance.now();
    let last = 0;
    function frame(t) {
      const el = t - start;
      ctx.clearRect(0, 0, c.width, c.height);
      if (el < 4200 && t - last > 40) { last = t; make(rnd(0, c.width), -30, rnd(-.5, .5), rnd(2, 4.5), .03); make(rnd(0, c.width), -30, rnd(-.5, .5), rnd(2, 4.5), .03); }
      for (const p of parts) {
        p.vy += p.g; p.vx *= p.drag; p.sway += p.sws;
        p.x += p.vx + Math.sin(p.sway) * p.swa; p.y += p.vy; p.rot += p.vr; p.spin += p.vs;
        ctx.save(); ctx.translate(p.x, p.y); ctx.rotate(p.rot);
        if (p.coin) {
          ctx.scale(Math.cos(p.spin), 1);
          ctx.beginPath(); ctx.arc(0, 0, p.size / 2, 0, 6.283); ctx.fillStyle = '@@GOLD@@'; ctx.fill();
          ctx.lineWidth = 2; ctx.strokeStyle = '@@ESP@@'; ctx.stroke();
          ctx.fillStyle = '@@ESP@@'; ctx.font = '800 ' + (p.size * .62) + 'px "Plus Jakarta Sans", sans-serif';
        } else {
          ctx.fillStyle = p.color; ctx.font = '800 ' + p.size + 'px "Plus Jakarta Sans", sans-serif';
        }
        ctx.textAlign = 'center'; ctx.textBaseline = 'middle'; ctx.fillText('₺', 0, 1); ctx.restore();
      }
      const alive = parts.some(p => p.y < c.height + 60);
      if (el < 14000 && (alive || el < 4200)) win.requestAnimationFrame(frame); else c.remove();
    }
    win.requestAnimationFrame(frame);
  } catch (e) { /* sandboxed: skip confetti silently */ }
})();
</script>
"""

SOUND_JS = """
<script>
(function () {
  try {
    const win = window.parent, kind = '@@KIND@@';
    const Ctx = win.AudioContext || win.webkitAudioContext;
    if (!Ctx) return;
    const ac = win.__eceAudio || (win.__eceAudio = new Ctx());
    if (ac.state === 'suspended') ac.resume();
    const SOUNDS = {
      success: [[523, 0, .16, 'sine'], [659, .14, .16, 'sine'], [784, .28, .16, 'sine'], [1047, .42, .5, 'sine']],
      new:     [[880, 0, .18, 'sine'], [1175, .2, .45, 'sine']],
      item:    [[784, 0, .12, 'sine'], [988, .12, .3, 'sine']],
      ready:   [[659, 0, .16, 'sine'], [784, .16, .16, 'sine'], [988, .32, .16, 'sine'], [1319, .48, .6, 'sine']],
      cancel:  [[392, 0, .25, 'triangle'], [294, .28, .5, 'triangle']]
    };
    const t0 = ac.currentTime + .03;
    (SOUNDS[kind] || []).forEach(function (n) {
      const o = ac.createOscillator(), g = ac.createGain();
      o.type = n[3]; o.frequency.value = n[0];
      g.gain.setValueAtTime(0.0001, t0 + n[1]);
      g.gain.exponentialRampToValueAtTime(.35, t0 + n[1] + .02);
      g.gain.exponentialRampToValueAtTime(.0001, t0 + n[1] + n[2]);
      o.connect(g); g.connect(ac.destination);
      o.start(t0 + n[1]); o.stop(t0 + n[1] + n[2] + .05);
    });
    if ((kind === 'ready' || kind === 'cancel') && win.navigator.vibrate) win.navigator.vibrate([200, 100, 200]);
  } catch (e) { /* audio blocked: stay silent */ }
})();
</script>
"""

# Phones only allow audio after a tap; this unlocks it on the first touch/click/keypress.
UNLOCK_JS = """
<script>
(function () {
  try {
    const win = window.parent, doc = win.document;
    if (win.__eceUnlockSet) return;
    win.__eceUnlockSet = true;
    const Ctx = win.AudioContext || win.webkitAudioContext;
    if (!Ctx) return;
    function unlock() {
      const ac = win.__eceAudio || (win.__eceAudio = new Ctx());
      if (ac.state === 'suspended') ac.resume();
      const b = ac.createBuffer(1, 1, 22050), s = ac.createBufferSource();
      s.buffer = b; s.connect(ac.destination); s.start(0);
      ['pointerdown', 'touchend', 'keydown'].forEach(function (e) { doc.removeEventListener(e, unlock, true); });
    }
    ['pointerdown', 'touchend', 'keydown'].forEach(function (e) { doc.addEventListener(e, unlock, true); });
  } catch (e) {}
})();
</script>
"""


def run_js(code: str):
    """Run a small script in a hidden iframe (st.iframe on new Streamlit, components.html on old)."""
    try:
        if hasattr(st, "iframe"):
            st.iframe(code, height=1)
        else:
            components.html(code, height=0)
    except Exception:
        pass  # sound/confetti are extras; never let them break the page


def play_sound(kind: str):
    run_js(SOUND_JS.replace("@@KIND@@", kind))


TICKER_ITEMS = [
    "Taze çorbalar", "Özel Bomba", "Tatlılar", "Sevgiyle hazırlandı", "Afiyet olsun",
]


def inject_css():
    st.markdown(themed(CSS), unsafe_allow_html=True)


# ----------------------------------------------------------------------------
# Shared UI pieces
# ----------------------------------------------------------------------------
BAG_SVG = '<svg viewBox="0 0 24 24"><path d="M6 8h12l-1 12H7z"/><path d="M9 8V6a3 3 0 0 1 6 0v2"/></svg>'
CUP_SVG = ('<svg viewBox="0 0 64 64"><path d="M14 26h30v12a12 12 0 0 1-12 12h-6a12 12 0 0 1-12-12z"/>'
           '<path d="M44 29h5a6 6 0 0 1 0 12h-6"/><path d="M24 20c-3-3 3-5 0-9M33 20c-3-3 3-5 0-9"/></svg>')


def parity(n: int) -> str:
    """Alternating class so a CSS animation restarts each time a number changes."""
    return "a" if n % 2 == 0 else "b"


def render_masthead(bag_count: int):
    steam = '<svg class="steam" viewBox="0 0 30 34"><path d="M6 30c-5-6 5-9 0-16"/><path d="M15 30c-5-6 5-9 0-16"/><path d="M24 30c-5-6 5-9 0-16"/></svg>'
    st.markdown(
        '<div class="masthead"><div class="masthead-row"><div>'
        f'<div class="brand">Ece <em>Cafe</em>{steam}</div>'
        '<div class="tagline">Taze çorbalar, tatlılar ve içecekler.</div></div>'
        f'<div class="bag">{BAG_SVG}<span class="bag-label">Sepetim</span><span class="bag-count {parity(bag_count)}">{bag_count}</span></div>'
        '</div></div>',
        unsafe_allow_html=True,
    )
    track = "".join(f"<span>{html.escape(t)}</span><i>✦</i>" for t in TICKER_ITEMS) * 2
    st.markdown(f'<div class="ticker"><div class="ticker-track">{track}</div></div>', unsafe_allow_html=True)


def render_filters(menu: list[dict]):
    categories = list(dict.fromkeys(i["category"] for i in menu))
    tags = sorted({t for i in menu for t in i["special_tags"]})

    st.markdown('<div class="filter-label">Menü</div>', unsafe_allow_html=True)
    with st.container(key="pills_cat"):
        all_active = not st.session_state.sel_cats and not st.session_state.sel_tags
        st.button("Tümü", key="pill_all", type="primary" if all_active else "secondary", on_click=clear_filters)
        for cat in categories:
            active = cat in st.session_state.sel_cats
            st.button(cat, key=f"pill_cat_{cat}", type="primary" if active else "secondary",
                      on_click=toggle, args=("sel_cats", cat))
    if tags:
        st.markdown('<div class="filter-label">Özel</div>', unsafe_allow_html=True)
        with st.container(key="pills_tag"):
            for tag in tags:
                active = tag in st.session_state.sel_tags
                st.button(tag, key=f"pill_tag_{tag}", type="primary" if active else "secondary",
                          on_click=toggle, args=("sel_tags", tag))
    return categories


def render_card(item: dict):
    size_names = [s["name"] for s in item["sizes"]]
    size_extras = {s["name"]: s["extra"] for s in item["sizes"]}
    price = item["price"]
    if size_names:  # price tag follows the selected size
        price += size_extras.get(st.session_state.get(f"size_{item['id']}", size_names[0]), 0.0)

    chips = "".join(f'<span class="chip">{html.escape(t)}</span>' for t in item["special_tags"])
    card = (
        f'<div class="img-wrap"><img class="card-img" src="{image_src(item["image"])}" alt="{html.escape(item["name"])}"></div>'
        f'<div class="card-top"><span class="card-title">{html.escape(item["name"])}</span>'
        f'<span class="price-tag">{money(price)}</span></div>'
        f'<div class="card-desc">{html.escape(item["description"])}</div>'
        f'<div class="chips">{chips}</div>'
    )
    with st.container(key=f"card_{item['id']}"):
        st.markdown(card, unsafe_allow_html=True)
        if item["options"]:
            st.radio("Seçenek", item["options"], key=f"opt_{item['id']}", horizontal=True,
                     label_visibility="collapsed")
        if size_names:  # size picker sits below the item choice
            st.radio("Boyut", size_names, key=f"size_{item['id']}", horizontal=True, label_visibility="collapsed",
                     format_func=lambda n: f"{n} (+{money(size_extras[n])})" if size_extras[n] else n)
        st.button("Sepete Ekle", key=f"add_{item['id']}", type="primary", use_container_width=True,
                  on_click=add_item, args=(item["id"], item["name"], bool(item["options"]), bool(size_names)))


def render_menu(menu: list[dict], categories: list[str]):
    sel_cats, sel_tags = st.session_state.sel_cats, st.session_state.sel_tags
    shown = False
    for cat in categories:
        if sel_cats and cat not in sel_cats:
            continue
        items = [i for i in menu if i["category"] == cat and all(t in i["special_tags"] for t in sel_tags)]
        if not items:
            continue
        shown = True
        st.markdown(f'<div class="cat-heading">{html.escape(cat)}</div>', unsafe_allow_html=True)
        for start in range(0, len(items), 2):
            cols = st.columns(2, gap="medium")
            for col, item in zip(cols, items[start:start + 2]):
                with col:
                    render_card(item)
    if not shown:
        st.info("Bu filtrelerle eşleşen ürün yok. Bir filtreyi kaldırmayı deneyin.")


def render_cart(menu: list[dict]):
    lines, subtotal = cart_lines(menu)
    qty_total = sum(q for _, q in lines)

    with st.container(key="cart_panel"):
        state = " sheet-open" if st.session_state.cart_open else ""
        st.markdown(f'<span class="sheet-state{state}"></span><div class="sheet-handle"></div>', unsafe_allow_html=True)
        with st.container(key="sheet_close"):  # only visible on mobile (bottom sheet)
            st.button("Kapat", key="sheet_close_btn", on_click=close_cart)
        st.markdown('<div class="cart-title">Siparişiniz</div>', unsafe_allow_html=True)

        if not lines:
            st.markdown(f'<div class="cart-empty">{CUP_SVG}Sepetiniz boş.<br>Menüden güzel bir şey seçin.</div>',
                        unsafe_allow_html=True)
            return

        for item, qty in lines:
            iid = item["id"]
            st.markdown(
                f'<div class="cart-name">{html.escape(item["name"])}</div>'
                f'<div class="cart-sub">{money(item["price"])} / adet</div>', unsafe_allow_html=True)
            c1, c2, c3, c4, c5 = st.columns([1, 1, 1, 1, 2.2], gap="small")
            c1.button("−", key=f"cart_dec_{iid}", on_click=change_qty, args=(iid, -1), use_container_width=True)
            c2.markdown(f'<div style="text-align:center;font-weight:700">{qty}</div>', unsafe_allow_html=True)
            c3.button("+", key=f"cart_inc_{iid}", on_click=change_qty, args=(iid, 1), use_container_width=True)
            c4.button("✕", key=f"cart_rm_{iid}", on_click=remove_item, args=(iid,), use_container_width=True, help="Kaldır")
            c5.markdown(f'<div class="cart-line-total">{money(item["price"] * qty)}</div>', unsafe_allow_html=True)
            st.markdown('<hr class="cart-divider">', unsafe_allow_html=True)

        st.markdown(f'<div class="cart-total"><span>Ara toplam</span><span class="{parity(qty_total)}">{money(subtotal)}</span></div>',
                    unsafe_allow_html=True)
        st.write("")
        with st.container(key="bigbtn_checkout"):
            st.button(f"Ödemeye geç · {money(subtotal)}", type="primary", on_click=go_checkout,
                      use_container_width=True)


# ----------------------------------------------------------------------------
# Checkout
# ----------------------------------------------------------------------------
def choice_pills(label: str, container_key: str, state_key: str, options: list[str]):
    st.markdown(f'<div class="co-label">{label}</div>', unsafe_allow_html=True)
    with st.container(key=container_key):
        for opt in options:
            active = st.session_state[state_key] == opt
            st.button(opt, key=f"pill_{state_key}_{opt}", type="primary" if active else "secondary",
                      on_click=set_value, args=(state_key, opt))


def luhn_number(prefix: str, length: int = 16) -> str:
    """Random card-looking number that passes the Luhn check (display only, nothing is collected)."""
    digits = [int(c) for c in prefix] + [random.randint(0, 9) for _ in range(length - len(prefix) - 1)]
    total = 0
    for i, d in enumerate(reversed(digits)):  # check digit not added yet, so the first of these gets doubled
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    digits.append((10 - total % 10) % 10)
    return "".join(str(d) for d in digits)


def card_details() -> tuple[str, str]:
    """Generated once per order, so the card doesn't change every time the page refreshes."""
    ss = st.session_state
    if "card_num" not in ss:
        prefix = random.choice(["4", "4", "51", "52", "53", "54", "55"])
        ss.card_num = luhn_number(prefix)
        now = datetime.now(TR_TZ)
        months = random.randint(14, 58)
        ss.card_exp = f"{(now.month - 1 + months) % 12 + 1:02d}/{(now.year + (now.month - 1 + months) // 12) % 100:02d}"
    n = ss.card_num
    return " ".join(n[i:i + 4] for i in range(0, 16, 4)), ss.card_exp


def tr_upper(text: str) -> str:
    return text.replace("i", "İ").replace("ı", "I").upper()


def payment_visual(method: str, name: str):
    if method == "Temassız Ödeme":
        st.markdown(
            '<div class="tapcard"><div class="tap-wrap"><b></b><b></b><b></b><i></i></div>'
            '<span>Telefonunuzu okuyucuya yaklaştırın</span></div>', unsafe_allow_html=True)
    else:
        number, expiry = card_details()
        holder = html.escape(tr_upper(name or "Misafir")[:24])
        st.markdown(
            '<div class="vcard"><div class="v-top"><span>Ece Cafe</span><span class="v-chip"></span></div>'
            f'<div class="v-num">{number}</div>'
            f'<div class="v-bot"><span>{holder}</span><span>{expiry}</span></div></div>', unsafe_allow_html=True)


def render_checkout(menu: list[dict]):
    lines, subtotal = cart_lines(menu)
    if not lines:
        st.session_state.stage = "browse"
        st.rerun()

    st.button("← Menüye dön", key="back_menu", on_click=set_value, args=("stage", "browse"))
    st.markdown('<div class="co-heading">Ödeme</div>'
                '<div class="co-sub">Siparişinizi kontrol edin ve ödeme yönteminizi seçin.</div>', unsafe_allow_html=True)

    tip_pct = TIP_OPTIONS.get(st.session_state.co_tip, 0)
    tip = round(subtotal * tip_pct / 100, 2)
    total = subtotal + tip
    tip_label = "Bahşiş" if tip_pct == 0 else f"Bahşiş ({html.escape(st.session_state.co_tip)})"

    left, right = st.columns([1.2, 1], gap="large")
    with left:
        with st.container(key="panel_details"):
            st.text_input("Sipariş için isim", key="field_name", placeholder="örn. Ece", max_chars=24)
            choice_pills("Sipariş türü", "pills_type", "co_type", ORDER_TYPES)
            choice_pills("Bahşiş ekle", "pills_tip", "co_tip", list(TIP_OPTIONS))
            choice_pills("Ödeme yöntemi", "pills_method", "co_method", PAY_METHODS)
            payment_visual(st.session_state.co_method, (st.session_state.get("field_name") or "").strip())
    with right:
        with st.container(key="panel_summary"):
            st.markdown('<div class="panel-title">Sipariş özeti</div>', unsafe_allow_html=True)
            rows = "".join(
                f'<div class="sum-row"><span>{qty} × {html.escape(item["name"])}</span><span>{money(item["price"] * qty)}</span></div>'
                for item, qty in lines)
            st.markdown(rows, unsafe_allow_html=True)
            st.markdown('<hr class="cart-divider">', unsafe_allow_html=True)
            st.markdown(f'<div class="sum-row"><span>Ara toplam</span><span>{money(subtotal)}</span></div>'
                        f'<div class="sum-row"><span>{tip_label}</span><span>{money(tip)}</span></div>',
                        unsafe_allow_html=True)
            st.markdown(f'<div class="cart-total"><span>Toplam</span><span class="{parity(int(total * 100))}">{money(total)}</span></div>',
                        unsafe_allow_html=True)
            st.write("")
            receipt_lines = [(item["name"], qty, item["price"] * qty) for item, qty in lines]
            with st.container(key="bigbtn_pay"):
                st.button(f"Öde {money(total)}", type="primary", on_click=start_payment,
                          args=(receipt_lines, subtotal, tip, total), use_container_width=True)


def render_processing():
    st.markdown(
        '<div class="proc"><div class="proc-box"><div class="ring"></div>'
        '<div class="proc-title">Ödeme işleniyor</div>'
        '<div class="proc-steps"><div>Güvenli bağlantı kuruluyor</div><div>Ödeme onaylanıyor</div><div>Siparişiniz doğrulanıyor</div></div>'
        '<div class="proc-bar"><i></i></div></div></div>', unsafe_allow_html=True)


# ----------------------------------------------------------------------------
# Success
# ----------------------------------------------------------------------------
CROSS_SVG = ('<svg class="cross" viewBox="0 0 120 120"><circle class="c-bg" cx="60" cy="60" r="52"/>'
             '<path class="c-x" d="M42 42l36 36M78 42l-36 36"/></svg>')
CHECK_HTML = ('<div class="check-wrap"><svg class="check" viewBox="0 0 120 120"><circle class="c-bg" cx="60" cy="60" r="52"/>'
              '<path class="c-tick" d="M36 62l17 17 32-36"/></svg></div>')
CLOCK_SVG = ('<svg class="clock" viewBox="0 0 120 120"><circle class="clk-face" cx="60" cy="60" r="52"/>'
             '<path class="clk-tick" d="M60 14v8M60 98v8M14 60h8M98 60h8"/>'
             '<line class="clk-hand clk-hour" x1="60" y1="60" x2="60" y2="38"/>'
             '<line class="clk-hand clk-min" x1="60" y1="60" x2="60" y2="26"/>'
             f'<circle cx="60" cy="60" r="5" fill="{ESPRESSO}"/></svg>')


@st.fragment(run_every=3)
def order_status(order_no: str, thanks: str, fallback_lines: list, order_type: str = "Gel Al"):
    """Polls the shared store.

    Waiting:  green tick (stays ~2.6s) -> yellow clock, items listed with their own clock/tick.
    Ready:    every item ticked and the big green tick comes back with the pick-up message.
    """
    status, flags, lines = order_snapshot(order_no)
    if status is None:  # order vanished (e.g. app restarted): behave as "still preparing"
        status, lines = "new", fallback_lines
        flags = [False] * len(lines)
    n_ready = sum(flags)
    dine_in = tr_label(order_type) == "Yerinde"

    # sounds: whole order ready / cancelled, or one more item finished
    seen = st.session_state.setdefault("announced", {})
    if seen.get(order_no, "new") != status:
        seen[order_no] = status
        play_sound("ready" if status == "ready" else "cancel")
    items_seen = st.session_state.setdefault("items_seen", {})
    prev = items_seen.get(order_no, 0)
    items_seen[order_no] = n_ready
    if status == "new" and n_ready > prev:
        play_sound("item")

    if status == "ready":
        icon = f'<div class="status-stack">{CHECK_HTML}</div>'
        sub = "Siparişiniz hazır, masanıza getiriyoruz!" if dine_in else "Siparişiniz hazır, afiyet olsun!"
    elif status == "cancelled":
        icon, sub = CROSS_SVG, ""
    else:
        icon = f'<div class="status-stack wait">{CHECK_HTML}{CLOCK_SVG}</div>'
        sub = f"{thanks} Siparişinizi hazırlıyoruz."

    # Separate markdown blocks: the icon HTML stays identical while only the checklist changes,
    # so the tick -> clock animation is not restarted on every poll.
    st.markdown(f'<div class="hero">{icon}<div class="hero-title">Sipariş {html.escape(order_no)}</div>'
                f'<div class="hero-sub">{sub}</div></div>', unsafe_allow_html=True)

    if len(lines) > 1 and status != "cancelled":
        rows = "".join(
            f'<div class="pi-item{" done" if f else ""}"><div class="pi-mark {"ok" if f else "wait"}">{"✓" if f else ""}</div>'
            f'<span class="pi-name">{q} × {html.escape(n)}</span></div>'
            for (n, q), f in zip(lines, flags))
        st.markdown(f'<div class="pi-list">{rows}</div>', unsafe_allow_html=True)

    if status == "ready":
        msg = (f"Siparişiniz hazır! {html.escape(order_no)} numaralı siparişiniz masanıza getiriliyor." if dine_in else
               f"Siparişiniz hazır! Lütfen {html.escape(order_no)} numaralı siparişinizi tezgahtan teslim alın.")
        st.markdown(f'<div style="text-align:center"><div class="eta ready">{msg}</div></div>', unsafe_allow_html=True)
    elif status == "cancelled":
        st.markdown(f'<div style="text-align:center"><div class="eta cancelled">İptal edildi · '
                    f'{html.escape(order_no)} numaralı siparişiniz iptal edildi. Lütfen kasaya başvurun.</div></div>',
                    unsafe_allow_html=True)
    else:
        extra = f" · {n_ready}/{len(lines)} ürün hazır" if len(lines) > 1 else ""
        st.markdown(f'<div style="text-align:center"><div class="eta">Hazırlanıyor{extra}</div></div>',
                    unsafe_allow_html=True)


def render_success():
    r = st.session_state.receipt
    if st.session_state.celebrate:
        run_js(themed(CONFETTI_JS))
        play_sound("success")
        st.session_state.celebrate = False

    st.markdown('<div class="success-banner">Ödeme başarılı! Ece Cafe’den sipariş verdiğiniz için teşekkürler.</div>',
                unsafe_allow_html=True)

    name = html.escape(r["name"]) if r["name"] else ""
    thanks = f"Teşekkürler {name}!" if name else "Teşekkürler!"

    rows = "".join(
        f'<div class="r-line" style="animation-delay:{0.7 + i * 0.12:.2f}s"><span>{qty} × {html.escape(n)}</span><span>{money(sub)}</span></div>'
        for i, (n, qty, sub) in enumerate(r["lines"]))
    tip_row = (f'<div class="r-line" style="animation-delay:{0.7 + len(r["lines"]) * 0.12:.2f}s"><span>Bahşiş</span><span>{money(r["tip"])}</span></div>'
               if r["tip"] > 0 else "")
    receipt = (
        '<div class="receipt"><div class="r-head">Ece Cafe</div>'
        f'<div class="r-meta">{r["order_no"]} · {html.escape(tr_label(r["type"]))}</div><hr class="cart-divider">'
        f'{rows}{tip_row}<hr class="cart-divider">'
        f'<div class="r-total"><span>Ödenen toplam</span><span>{money(r["total"])}</span></div>'
        f'<div class="r-foot">Ödeme: {html.escape(tr_label(r["method"]))}</div></div><div class="r-edge"></div>')

    left, right = st.columns([1.15, 1], gap="large")
    with left:
        with st.container(key="panel_hero"):
            order_status(r["order_no"], thanks, [(n, q) for n, q, _ in r["lines"]], r["type"])
            with st.container(key="bigbtn_neworder"):
                st.button("Yeni Sipariş Ver", type="primary", on_click=new_order, use_container_width=True)
    with right:
        st.markdown(receipt, unsafe_allow_html=True)


# ----------------------------------------------------------------------------
# Kitchen screen (open the site with ?view=kitchen)
# ----------------------------------------------------------------------------
STATUS_LABEL = {"ready": "Hazır", "cancelled": "İptal edildi"}


@st.fragment(run_every=3)
def kitchen_orders():
    orders = list(order_store()["orders"])
    active = [o for o in orders if status_of(o) == "new"]
    finished = [o for o in orders if status_of(o) != "new"]

    # money gained: every order that wasn't cancelled (pending + ready)
    paid = [o for o in orders if status_of(o) != "cancelled"]
    revenue = sum(float(o.get("total", 0)) for o in paid)
    st.markdown(
        '<div class="k-top"><div class="co-heading">Mutfak</div>'
        '<div class="k-rev"><div class="k-rev-label">Toplam kazanç</div>'
        f'<div class="k-rev-amt {parity(int(revenue * 100))}">{money(revenue)}</div>'
        f'<div class="k-rev-sub">{len(paid)} sipariş</div></div></div>', unsafe_allow_html=True)

    # sound when a new order arrives (first load just records the count)
    seen = st.session_state.get("k_seen")
    if seen is None:
        st.session_state.k_seen = len(orders)
    elif len(orders) != seen:
        st.session_state.k_seen = len(orders)
        if len(orders) > seen:
            play_sound("new")

    st.markdown(f'<div class="co-sub">{len(active)} bekleyen sipariş · otomatik yenilenir</div>', unsafe_allow_html=True)

    if not active:
        st.info("Şu an bekleyen sipariş yok.")
    for o in active:  # oldest first
        flags = items_ready_of(o)
        multi = len(o["lines"]) > 1
        who = html.escape(o["name"]) if o["name"] else "İsimsiz"
        progress = f'<span>{sum(flags)}/{len(flags)} hazır</span>' if multi else ""
        with st.container(key=f"panel_order_{o['no']}"):
            st.markdown(
                f'<div class="k-head"><span class="k-no">{o["no"]}</span><span class="k-time">{o["time"]}</span></div>'
                f'<div class="k-name">{who}</div>'
                f'<div class="k-meta"><span>{html.escape(tr_label(o["type"]))}</span><span>{html.escape(tr_label(o["method"]))}</span>'
                f'<span>{money(o["total"])}</span>{progress}</div>', unsafe_allow_html=True)

            if multi:  # one row per item, each with its own ready button
                for i, ((n, q), done) in enumerate(zip(o["lines"], flags)):
                    with st.container(key=f"kitem_{o['no']}_{i}"):
                        c1, c2 = st.columns([3, 1.3], gap="small")
                        c1.markdown(f'<div class="k-item{" done" if done else ""}"><b>{q}×</b> <span>{html.escape(n)}</span></div>',
                                    unsafe_allow_html=True)
                        c2.button("Geri al" if done else "Hazır", key=f"item_{o['no']}_{i}",
                                  type="secondary" if done else "primary", use_container_width=True,
                                  on_click=set_item_ready, args=(o["no"], i, not done))
            else:
                items = "".join(f'<div class="k-item"><b>{q}×</b> <span>{html.escape(n)}</span></div>' for n, q in o["lines"])
                st.markdown(f'<div class="k-items">{items}</div>', unsafe_allow_html=True)

            if st.session_state.get("cancel_ask") == o["no"]:
                st.markdown('<div class="cart-name">Bu siparişi iptal etmek istediğinize emin misiniz?</div>', unsafe_allow_html=True)
                c1, c2 = st.columns(2)
                c1.button("Evet, iptal et", key=f"cancel_yes_{o['no']}", type="primary", use_container_width=True,
                          on_click=set_status, args=(o["no"], "cancelled"))
                c2.button("Vazgeç", key=f"cancel_no_{o['no']}", use_container_width=True, on_click=clear_cancel_ask)
            else:
                c1, c2 = st.columns(2)
                c1.button("Tümü hazır ✓" if multi else "Hazır ✓", key=f"done_{o['no']}", type="primary",
                          use_container_width=True, on_click=set_status, args=(o["no"], "ready"))
                c2.button("İptal edildi", key=f"cancel_{o['no']}", use_container_width=True,
                          on_click=ask_cancel, args=(o["no"],))
    if finished:
        with st.expander(f"Tamamlananlar ({len(finished)})"):
            for o in reversed(finished[-20:]):
                who = html.escape(o["name"]) if o["name"] else "İsimsiz"
                st.markdown(f'{o["no"]} · {who} · {o["time"]} · **{STATUS_LABEL.get(status_of(o), "")}**')


def render_kitchen():
    if not st.session_state.get("kitchen_ok"):
        st.markdown('<div class="co-heading">Mutfak</div>', unsafe_allow_html=True)
        pin = st.text_input("PIN", type="password", max_chars=12)
        if pin:
            if pin == kitchen_pin():
                st.session_state.kitchen_ok = True
                st.rerun()
            else:
                st.error("Yanlış PIN.")
        return
    kitchen_orders()


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main():
    init_state()
    inject_css()
    if not st.session_state.get("audio_unlock"):
        st.session_state.audio_unlock = True
        run_js(UNLOCK_JS)
    if st.query_params.get("view") == "kitchen":
        render_kitchen()
        return
    stage = st.session_state.stage

    frame_cls = {"success": " paid", "processing": " busy"}.get(stage, "")
    st.markdown(f'<div class="frame{frame_cls}"></div>', unsafe_allow_html=True)

    menu = load_menu()
    bag_count = sum(q for _, q in cart_lines(menu)[0]) if stage in ("browse", "checkout") else 0
    render_masthead(bag_count)

    if not menu:
        st.warning("Menü güncelleniyor. Lütfen birkaç dakika sonra tekrar deneyin.")
        return

    if stage == "processing":
        render_processing()
        time.sleep(2.9)  # lets the CSS progress animation play; payment itself is mocked
        finish_payment()
        st.rerun()
    elif stage == "success" and st.session_state.receipt:
        render_success()
    elif stage == "checkout":
        render_checkout(menu)
    else:
        # Mobile: floating cart button (hidden on desktop by CSS) opens the cart as a bottom sheet.
        lines, subtotal = cart_lines(menu)
        if lines and not st.session_state.cart_open:
            with st.container(key="fab_cart"):
                st.button(f"Sepeti gör · {bag_count} · {money(subtotal)}", key="fab_btn", type="primary",
                          on_click=open_cart)
        main_col, cart_col = st.columns([2.3, 1], gap="large")
        with main_col:
            categories = render_filters(menu)
            render_menu(menu, categories)
        with cart_col:
            render_cart(menu)


main()
