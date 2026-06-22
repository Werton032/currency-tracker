# currency_tracker.py
# ------------------------------------------------------------
# Currency Tracker with dark UI, chart, threading and SQLite cache
#
# Dependencies:
#   pip install customtkinter requests matplotlib
#
# Python:
#   3.10+
#
# Optional:
#   If you want the app to try Fixer.io first, set an API key:
#       Windows (PowerShell):
#           $env:FIXER_API_KEY="your_key"
#       Linux/macOS:
#           export FIXER_API_KEY="your_key"
#
# Notes:
#   - If FIXER_API_KEY is not set, the app uses ЦБ РФ by default.
#   - Exchange rate is shown as: 1 selected currency = X RUB
#   - If API is unavailable, the app falls back to SQLite cache.
# ------------------------------------------------------------

from __future__ import annotations

import os
import sqlite3
import threading
import tkinter as tk
from tkinter import filedialog
from datetime import date, datetime, timedelta
import xml.etree.ElementTree as ET

import customtkinter as ctk
import requests

import matplotlib
matplotlib.use("TkAgg")

import matplotlib.dates as mdates
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter, MaxNLocator


# =========================
# Configuration
# =========================

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("dark-blue")

APP_TITLE = "Монитор курсов валют"
REQUEST_TIMEOUT = 10
AUTO_REFRESH_MS = 60_000

BASE_DIR = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
DB_PATH = os.path.join(BASE_DIR, "exchange_cache.sqlite3")

FIXER_API_KEY = os.getenv("FIXER_API_KEY", "").strip()
# Fixer free plan historically used HTTP in examples; if HTTPS does not work in your plan,
# replace with "http://data.fixer.io/api"
FIXER_BASE_URL = "http://data.fixer.io/api"

CBR_DAILY_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
CBR_DYNAMIC_URL = "https://www.cbr.ru/scripts/XML_dynamic.asp"

FONT_FAMILY = "Arial"

# Dark theme colors
BG_PRIMARY = "#0b1220"
BG_CARD = "#111827"
BG_PANEL = "#0f172a"
TEXT_PRIMARY = "#e5eef9"
TEXT_SECONDARY = "#94a3b8"
ACCENT_COLOR = "#00d4ff"
ACCENT_HOVER = "#00b8de"
GRID_COLOR = "#2b3648"
SUCCESS_COLOR = "#10b981"
WARNING_COLOR = "#f59e0b"
ERROR_COLOR = "#ef4444"

SUPPORTED_CURRENCIES = {
    "USD": {"cbr_id": "R01235", "name": "US Dollar"},
    "EUR": {"cbr_id": "R01239", "name": "Euro"},
    "CNY": {"cbr_id": "R01375", "name": "Chinese Yuan"},
    "GBP": {"cbr_id": "R01035", "name": "British Pound"},
    "JPY": {"cbr_id": "R01820", "name": "Japanese Yen"},
}

SOURCE_LABELS = {
    "fixer": "fixer.io",
    "cbr": "ЦБ РФ",
}


# =========================
# Exceptions
# =========================

class APIError(Exception):
    """Raised when API loading/parsing fails."""


# =========================
# Utility helpers
# =========================

def now_iso() -> str:
    """Return local timestamp in ISO format without microseconds."""
    return datetime.now().isoformat(timespec="seconds")


def parse_decimal(value: str) -> float:
    """Parse decimal values like '91,2345' from CBR XML."""
    return float(value.replace(",", ".").replace(" ", "").strip())


def cbr_date_to_iso(value: str) -> str:
    """Convert CBR date DD.MM.YYYY -> YYYY-MM-DD."""
    return datetime.strptime(value, "%d.%m.%Y").date().isoformat()


def format_datetime_for_ui(value: str | None) -> str:
    """Format ISO date/datetime to a friendly Russian UI string."""
    if not value:
        return "—"

    try:
        dt = datetime.fromisoformat(value)
        return dt.strftime("%d.%m.%Y %H:%M:%S")
    except ValueError:
        pass

    try:
        d = date.fromisoformat(value)
        return d.strftime("%d.%m.%Y")
    except ValueError:
        pass

    try:
        dt = datetime.strptime(value, "%d.%m.%Y")
        return dt.strftime("%d.%m.%Y")
    except ValueError:
        return value


def format_rate(rate: float) -> str:
    """Format rate for large center label."""
    if rate >= 100:
        text = f"{rate:.2f}"
    elif rate >= 1:
        text = f"{rate:.4f}"
    else:
        text = f"{rate:.5f}"

    return text.replace(".", ",").rstrip("0").rstrip(",")


def get_provider_chain() -> list[str]:
    """Provider priority: Fixer first if key exists, then CBR fallback."""
    return ["fixer", "cbr"] if FIXER_API_KEY else ["cbr"]


def make_warning_with_fallback(errors: list[str], source_label: str) -> str:
    """Build a user-friendly fallback warning."""
    if not errors:
        return ""
    return f"{errors[-1]} Использован резервный источник: {source_label}."


# =========================
# HTTP helpers
# =========================

def request_json(url: str, params: dict | None = None) -> dict:
    """GET JSON with friendly error handling."""
    headers = {"User-Agent": "CurrencyTracker/1.0"}
    try:
        response = requests.get(url, params=params, timeout=REQUEST_TIMEOUT, headers=headers)
        response.raise_for_status()
        return response.json()
    except requests.Timeout as exc:
        raise APIError("Превышено время ожидания ответа от API.") from exc
    except requests.ConnectionError as exc:
        raise APIError("Нет подключения к интернету или сервер недоступен.") from exc
    except requests.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else "?"
        raise APIError(f"Сервер вернул HTTP-ошибку: {code}.") from exc
    except ValueError as exc:
        raise APIError("Сервер вернул некорректный JSON.") from exc
    except requests.RequestException as exc:
        raise APIError(f"Ошибка запроса: {exc}") from exc


def request_xml(url: str, params: dict | None = None) -> ET.Element:
    """GET XML with friendly error handling."""
    headers = {"User-Agent": "CurrencyTracker/1.0"}
    try:
        response = requests.get(url, params=params, timeout=REQUEST_TIMEOUT, headers=headers)
        response.raise_for_status()
        return ET.fromstring(response.content)
    except requests.Timeout as exc:
        raise APIError("Превышено время ожидания ответа от API.") from exc
    except requests.ConnectionError as exc:
        raise APIError("Нет подключения к интернету или сервер недоступен.") from exc
    except requests.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else "?"
        raise APIError(f"Сервер вернул HTTP-ошибку: {code}.") from exc
    except ET.ParseError as exc:
        raise APIError("Сервер вернул некорректный XML.") from exc
    except requests.RequestException as exc:
        raise APIError(f"Ошибка запроса: {exc}") from exc


# =========================
# SQLite cache
# =========================

def create_cache_table() -> None:
    """Create SQLite cache table if it does not exist."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS exchange_rates (
                currency   TEXT NOT NULL,
                rate_date  TEXT NOT NULL,
                rate       REAL NOT NULL,
                source     TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (currency, rate_date)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_exchange_rates_currency_date
            ON exchange_rates(currency, rate_date DESC)
            """
        )
        conn.commit()


def save_rates_to_cache(currency: str, points: list[dict], source: str, fetched_at: str | None = None) -> None:
    """Save a list of historical/current points to cache."""
    if not points:
        return

    fetched_at = fetched_at or now_iso()
    rows = [
        (currency, point["date"], float(point["rate"]), source, fetched_at)
        for point in points
    ]

    with sqlite3.connect(DB_PATH) as conn:
        conn.executemany(
            """
            INSERT OR REPLACE INTO exchange_rates
            (currency, rate_date, rate, source, fetched_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()


def get_cached_latest_rate(currency: str) -> dict:
    """Load latest cached rate for a currency."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT rate_date, rate, source, fetched_at
            FROM exchange_rates
            WHERE currency = ?
            ORDER BY rate_date DESC
            LIMIT 1
            """,
            (currency,),
        ).fetchone()

    if not row:
        raise APIError("Кэш пуст: для выбранной валюты нет сохранённых данных.")

    return {
        "currency": currency,
        "date": row[0],
        "rate": float(row[1]),
        "source": row[2],
        "fetched_at": row[3],
        "is_cached": True,
    }


def get_cached_history(currency: str, days: int = 7) -> dict:
    """Load latest cached history for a currency."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT rate_date, rate, source, fetched_at
            FROM exchange_rates
            WHERE currency = ?
            ORDER BY rate_date DESC
            LIMIT ?
            """,
            (currency, days),
        ).fetchall()

    if not rows:
        raise APIError("Кэш пуст: исторические данные не найдены.")

    rows.reverse()
    fetched_at = max(row[3] for row in rows)
    source = rows[-1][2]

    history = [{"date": row[0], "rate": float(row[1])} for row in rows]

    return {
        "currency": currency,
        "history": history,
        "source": source,
        "fetched_at": fetched_at,
        "is_cached": True,
    }


# =========================
# Provider-specific loaders
# =========================

def fixer_error_to_message(payload: dict) -> str:
    """Map Fixer.io error JSON to a friendly message."""
    error = payload.get("error", {}) if isinstance(payload, dict) else {}
    code = error.get("code")
    info = error.get("info", "Неизвестная ошибка Fixer.io.")

    if code == 101:
        return "Fixer.io: невалидный API ключ."
    if code == 104:
        return "Fixer.io: месячный лимит запросов исчерпан."
    if code == 105:
        return "Fixer.io: доступ к функции ограничен текущим тарифом."
    if code == 106:
        return "Fixer.io: текущая подписка не поддерживает этот запрос."
    return f"Fixer.io: {info}"


def compute_fixer_cross_rate(rates: dict, currency: str) -> float:
    """
    Fixer free plan uses EUR as base.
    We compute: 1 CURRENCY = RUB / CURRENCY, using EUR-based rates.
    """
    rub_rate = rates.get("RUB")
    if rub_rate is None:
        raise APIError("Fixer.io не вернул курс RUB.")

    if currency == "EUR":
        return float(rub_rate)

    currency_rate = rates.get(currency)
    if currency_rate is None:
        raise APIError(f"Fixer.io не вернул курс {currency}.")

    return float(rub_rate) / float(currency_rate)


def fetch_current_from_fixer(currency: str, api_key: str) -> dict:
    """Fetch latest rate from Fixer.io."""
    if not api_key:
        raise APIError("Fixer.io API key не найден.")

    data = request_json(
        f"{FIXER_BASE_URL}/latest",
        params={"access_key": api_key, "symbols": f"RUB,{currency}"},
    )

    if not data.get("success", True):
        raise APIError(fixer_error_to_message(data))

    rates = data.get("rates", {})
    rate = compute_fixer_cross_rate(rates, currency)

    return {
        "currency": currency,
        "date": data.get("date", date.today().isoformat()),
        "rate": rate,
        "source": SOURCE_LABELS["fixer"],
        "fetched_at": now_iso(),
        "is_cached": False,
    }


def fetch_historical_from_fixer(currency: str, api_key: str, days: int = 7) -> dict:
    """Fetch last N calendar days from Fixer.io (one request per day)."""
    if not api_key:
        raise APIError("Fixer.io API key не найден.")

    today = date.today()
    dates = [today - timedelta(days=offset) for offset in range(days - 1, -1, -1)]
    history = []
    fetched_at = now_iso()

    for day in dates:
        data = request_json(
            f"{FIXER_BASE_URL}/{day.isoformat()}",
            params={"access_key": api_key, "symbols": f"RUB,{currency}"},
        )

        if not data.get("success", True):
            raise APIError(fixer_error_to_message(data))

        rates = data.get("rates", {})
        rate = compute_fixer_cross_rate(rates, currency)
        history.append({"date": day.isoformat(), "rate": rate})

    return {
        "currency": currency,
        "history": history,
        "source": SOURCE_LABELS["fixer"],
        "fetched_at": fetched_at,
        "is_cached": False,
    }


def fetch_current_from_cbr(currency: str) -> dict:
    """Fetch current official rate from the Central Bank of Russia."""
    currency_info = SUPPORTED_CURRENCIES.get(currency)
    if not currency_info:
        raise APIError(f"Валюта {currency} не поддерживается.")

    root = request_xml(CBR_DAILY_URL)
    cbr_id = currency_info["cbr_id"]

    for valute in root.findall("Valute"):
        if valute.attrib.get("ID") == cbr_id:
            nominal = int(valute.findtext("Nominal", "1"))
            value = parse_decimal(valute.findtext("Value", "0"))
            rate = value / nominal
            published_date = cbr_date_to_iso(root.attrib.get("Date", date.today().strftime("%d.%m.%Y")))

            return {
                "currency": currency,
                "date": published_date,
                "rate": rate,
                "source": SOURCE_LABELS["cbr"],
                "fetched_at": now_iso(),
                "is_cached": False,
            }

    raise APIError(f"ЦБ РФ не вернул данные для валюты {currency}.")


def build_filled_cbr_history(rate_map: dict[date, float], start_day: date, end_day: date) -> list[dict]:
    """
    Build a continuous daily series.
    If CBR has no record for weekends/holidays, use the latest known previous value.
    """
    if not rate_map:
        return []

    sorted_days = sorted(rate_map.keys())

    # Find last known rate on or before start_day
    last_rate = None
    for day in sorted_days:
        if day <= start_day:
            last_rate = rate_map[day]
        else:
            break

    result = []
    current_day = start_day

    while current_day <= end_day:
        if current_day in rate_map:
            last_rate = rate_map[current_day]

        if last_rate is not None:
            result.append({"date": current_day.isoformat(), "rate": last_rate})

        current_day += timedelta(days=1)

    return result


def fetch_historical_from_cbr(currency: str, days: int = 7) -> dict:
    """
    Fetch historical data from CBR.
    CBR may skip weekends/holidays, so we request a wider range and fill missing days.
    """
    currency_info = SUPPORTED_CURRENCIES.get(currency)
    if not currency_info:
        raise APIError(f"Валюта {currency} не поддерживается.")

    end_day = date.today()
    start_day = end_day - timedelta(days=days - 1)
    request_start = start_day - timedelta(days=30)  # Safe buffer for holidays

    root = request_xml(
        CBR_DYNAMIC_URL,
        params={
            "date_req1": request_start.strftime("%d/%m/%Y"),
            "date_req2": end_day.strftime("%d/%m/%Y"),
            "VAL_NM_RQ": currency_info["cbr_id"],
        },
    )

    rate_map: dict[date, float] = {}

    for record in root.findall("Record"):
        raw_date = record.attrib.get("Date")
        nominal = int(record.findtext("Nominal", "1"))
        value = parse_decimal(record.findtext("Value", "0"))
        record_day = datetime.strptime(raw_date, "%d.%m.%Y").date()
        rate_map[record_day] = value / nominal

    history = build_filled_cbr_history(rate_map, start_day, end_day)

    if not history:
        raise APIError("ЦБ РФ не вернул исторические данные.")

    return {
        "currency": currency,
        "history": history[-days:],
        "source": SOURCE_LABELS["cbr"],
        "fetched_at": now_iso(),
        "is_cached": False,
    }


# =========================
# Public data functions
# Required by the task
# =========================

def get_exchange_rate(currency: str, provider: str | None = None) -> dict:
    """
    Get current rate from selected provider or cache.
    Saves live data to SQLite cache.
    """
    provider = provider or ("fixer" if FIXER_API_KEY else "cbr")

    if provider == "cache":
        return get_cached_latest_rate(currency)

    if provider == "fixer":
        data = fetch_current_from_fixer(currency, FIXER_API_KEY)
    elif provider == "cbr":
        data = fetch_current_from_cbr(currency)
    else:
        raise APIError(f"Неизвестный источник данных: {provider}")

    save_rates_to_cache(
        currency=currency,
        points=[{"date": data["date"], "rate": data["rate"]}],
        source=data["source"],
        fetched_at=data["fetched_at"],
    )
    return data


def get_historical_data(currency: str, days: int = 7, provider: str | None = None) -> dict:
    """
    Get historical rates from selected provider or cache.
    Saves live data to SQLite cache.
    """
    provider = provider or ("fixer" if FIXER_API_KEY else "cbr")

    if provider == "cache":
        return get_cached_history(currency, days=days)

    if provider == "fixer":
        data = fetch_historical_from_fixer(currency, FIXER_API_KEY, days=days)
    elif provider == "cbr":
        data = fetch_historical_from_cbr(currency, days=days)
    else:
        raise APIError(f"Неизвестный источник данных: {provider}")

    save_rates_to_cache(
        currency=currency,
        points=data["history"],
        source=data["source"],
        fetched_at=data["fetched_at"],
    )
    return data


def update_ui(app: "CurrencyTrackerApp", current_data: dict, history_data: dict) -> None:
    """
    Update all visual elements in the app.
    Required by the task.
    """
    currency = current_data["currency"]
    app.last_currency = currency
    app.last_history = history_data

    app.rate_title_label.configure(text=f"Текущий курс {currency}/RUB")
    app.rate_value_label.configure(text=f"1 {currency} = {format_rate(current_data['rate'])} ₽")
    app.rate_date_label.configure(
        text=f"Актуально на: {format_datetime_for_ui(current_data['date'])}"
    )

    meta_time = history_data.get("fetched_at") or current_data.get("fetched_at") or current_data.get("date")
    app.meta_label.configure(
        text=f"Данные: {history_data['source']} • Последнее обновление: {format_datetime_for_ui(meta_time)}"
    )

    warning_text = history_data.get("warning") or current_data.get("warning") or ""
    app.warning_label.configure(
        text=warning_text,
        text_color=WARNING_COLOR if warning_text else TEXT_SECONDARY,
    )

    app.draw_chart(history_data)
    app.save_button.configure(state="normal")
    app.status_label.configure(text="Данные обновлены", text_color=SUCCESS_COLOR)


# =========================
# UI Application
# =========================

class CurrencyTrackerApp(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()

        self.title(APP_TITLE)
        self.geometry("1120x760")
        self.minsize(980, 700)
        self.configure(fg_color=BG_PRIMARY)

        self.is_loading = False
        self.auto_refresh_job: str | None = None
        self.last_history: dict | None = None
        self.last_currency: str = "USD"

        self.currency_var = tk.StringVar(value="USD")
        self.auto_refresh_var = tk.BooleanVar(value=True)

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self.on_close)

        # Initial load
        self.after(250, self.trigger_refresh)

    def _build_ui(self) -> None:
        """Create the full UI layout."""
        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=24, pady=24)

        # Header / controls
        header = ctk.CTkFrame(container, fg_color=BG_CARD, corner_radius=18)
        header.pack(fill="x", pady=(0, 18))

        title_frame = ctk.CTkFrame(header, fg_color="transparent")
        title_frame.pack(fill="x", padx=20, pady=(18, 6))

        title_label = ctk.CTkLabel(
            title_frame,
            text="Монитор курсов валют",
            font=ctk.CTkFont(family=FONT_FAMILY, size=28, weight="bold"),
            text_color=TEXT_PRIMARY,
        )
        title_label.pack(anchor="w")

        subtitle_label = ctk.CTkLabel(
            title_frame,
            text="Официальный курс выбранной валюты к российскому рублю",
            font=ctk.CTkFont(family=FONT_FAMILY, size=14),
            text_color=TEXT_SECONDARY,
        )
        subtitle_label.pack(anchor="w", pady=(4, 0))

        controls_frame = ctk.CTkFrame(header, fg_color="transparent")
        controls_frame.pack(fill="x", padx=20, pady=(8, 10))

        left_controls = ctk.CTkFrame(controls_frame, fg_color="transparent")
        left_controls.pack(side="left", fill="x", expand=True)

        currency_label = ctk.CTkLabel(
            left_controls,
            text="Валюта",
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
            text_color=TEXT_SECONDARY,
        )
        currency_label.pack(anchor="w", pady=(0, 6))

        self.currency_menu = ctk.CTkOptionMenu(
            left_controls,
            values=list(SUPPORTED_CURRENCIES.keys()),
            variable=self.currency_var,
            width=180,
            height=42,
            fg_color=BG_PANEL,
            button_color=ACCENT_COLOR,
            button_hover_color=ACCENT_HOVER,
            dropdown_fg_color=BG_CARD,
            dropdown_hover_color=BG_PANEL,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_FAMILY, size=14),
        )
        self.currency_menu.pack(anchor="w")

        switch_frame = ctk.CTkFrame(controls_frame, fg_color="transparent")
        switch_frame.pack(side="left", padx=(18, 0))

        self.auto_switch = ctk.CTkSwitch(
            switch_frame,
            text="Автообновление каждые 60 сек",
            variable=self.auto_refresh_var,
            command=self.on_auto_refresh_toggle,
            progress_color=ACCENT_COLOR,
            button_color=TEXT_PRIMARY,
            button_hover_color="#cbd5e1",
            switch_width=54,
            switch_height=28,
            font=ctk.CTkFont(family=FONT_FAMILY, size=14),
            text_color=TEXT_PRIMARY,
        )
        self.auto_switch.pack(anchor="w", pady=(24, 0))

        right_controls = ctk.CTkFrame(controls_frame, fg_color="transparent")
        right_controls.pack(side="right")

        self.refresh_button = ctk.CTkButton(
            right_controls,
            text="Обновить",
            command=self.trigger_refresh,
            width=220,
            height=50,
            corner_radius=14,
            fg_color=ACCENT_COLOR,
            hover_color=ACCENT_HOVER,
            text_color="#00141a",
            font=ctk.CTkFont(family=FONT_FAMILY, size=18, weight="bold"),
        )
        self.refresh_button.pack(pady=(16, 0))

        self.progress_bar = ctk.CTkProgressBar(
            header,
            mode="indeterminate",
            height=6,
            progress_color=ACCENT_COLOR,
            fg_color=BG_PANEL,
        )
        self.progress_bar.pack(fill="x", padx=20, pady=(0, 16))
        self.progress_bar.stop()
        self.progress_bar.set(0)

        # Rate card
        rate_card = ctk.CTkFrame(container, fg_color=BG_CARD, corner_radius=18)
        rate_card.pack(fill="x", pady=(0, 18))

        self.rate_title_label = ctk.CTkLabel(
            rate_card,
            text="Текущий курс USD/RUB",
            font=ctk.CTkFont(family=FONT_FAMILY, size=22, weight="bold"),
            text_color=TEXT_PRIMARY,
        )
        self.rate_title_label.pack(pady=(24, 8))

        self.rate_value_label = ctk.CTkLabel(
            rate_card,
            text="—",
            font=ctk.CTkFont(family=FONT_FAMILY, size=42, weight="bold"),
            text_color=ACCENT_COLOR,
        )
        self.rate_value_label.pack(pady=(0, 6))

        self.rate_date_label = ctk.CTkLabel(
            rate_card,
            text="Актуально на: —",
            font=ctk.CTkFont(family=FONT_FAMILY, size=14),
            text_color=TEXT_SECONDARY,
        )
        self.rate_date_label.pack(pady=(0, 24))

        # Chart card
        chart_card = ctk.CTkFrame(container, fg_color=BG_CARD, corner_radius=18)
        chart_card.pack(fill="both", expand=True)

        chart_top = ctk.CTkFrame(chart_card, fg_color="transparent")
        chart_top.pack(fill="x", padx=20, pady=(18, 8))

        chart_title = ctk.CTkLabel(
            chart_top,
            text="График изменения курса за последние 7 дней",
            font=ctk.CTkFont(family=FONT_FAMILY, size=18, weight="bold"),
            text_color=TEXT_PRIMARY,
        )
        chart_title.pack(side="left")

        self.save_button = ctk.CTkButton(
            chart_top,
            text="Сохранить PNG",
            command=self.save_chart,
            width=150,
            height=38,
            corner_radius=12,
            fg_color=BG_PANEL,
            hover_color="#1e293b",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
            state="disabled",
        )
        self.save_button.pack(side="right")

        chart_container = ctk.CTkFrame(chart_card, fg_color=BG_PANEL, corner_radius=14)
        chart_container.pack(fill="both", expand=True, padx=20, pady=(0, 12))

        self.figure = Figure(figsize=(10, 4.5), dpi=100, facecolor=BG_PANEL)
        self.canvas = FigureCanvasTkAgg(self.figure, master=chart_container)
        self.chart_widget = self.canvas.get_tk_widget()
        self.chart_widget.configure(bg=BG_PANEL, highlightthickness=0)
        self.chart_widget.pack(fill="both", expand=True, padx=8, pady=8)

        self.meta_label = ctk.CTkLabel(
            chart_card,
            text="Данные: — • Последнее обновление: —",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            text_color=TEXT_SECONDARY,
        )
        self.meta_label.pack(anchor="w", padx=22, pady=(0, 4))

        self.warning_label = ctk.CTkLabel(
            chart_card,
            text="",
            wraplength=980,
            justify="left",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            text_color=TEXT_SECONDARY,
        )
        self.warning_label.pack(anchor="w", padx=22, pady=(0, 8))

        self.status_label = ctk.CTkLabel(
            chart_card,
            text="Готово",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            text_color=TEXT_SECONDARY,
        )
        self.status_label.pack(anchor="w", padx=22, pady=(0, 18))

        self.render_placeholder_chart("Выберите валюту и нажмите «Обновить»")

    def render_placeholder_chart(self, text: str) -> None:
        """Show an empty placeholder in the chart area."""
        self.figure.clear()
        ax = self.figure.add_subplot(111)
        ax.set_facecolor(BG_PANEL)
        self.figure.patch.set_facecolor(BG_PANEL)
        ax.axis("off")
        ax.text(
            0.5,
            0.5,
            text,
            ha="center",
            va="center",
            color=TEXT_SECONDARY,
            fontsize=14,
            family=FONT_FAMILY,
            transform=ax.transAxes,
        )
        self.canvas.draw_idle()

    def draw_chart(self, history_data: dict) -> None:
        """Draw a styled matplotlib chart."""
        history = history_data.get("history", [])
        if not history:
            self.render_placeholder_chart("Нет исторических данных для отображения")
            return

        dates = [datetime.fromisoformat(item["date"]) for item in history]
        rates = [float(item["rate"]) for item in history]
        currency = history_data.get("currency", self.currency_var.get())

        self.figure.clear()
        self.figure.patch.set_facecolor(BG_PANEL)
        ax = self.figure.add_subplot(111)
        ax.set_facecolor(BG_PANEL)

        # Main line
        ax.plot(
            dates,
            rates,
            color=ACCENT_COLOR,
            linewidth=2.6,
            marker="o",
            markersize=5,
            markerfacecolor=ACCENT_COLOR,
            markeredgewidth=0,
            solid_capstyle="round",
        )

        # Subtle fill
        baseline = [min(rates)] * len(rates)
        ax.fill_between(dates, rates, baseline, color=ACCENT_COLOR, alpha=0.10)

        # Last point highlight
        ax.scatter(dates[-1], rates[-1], s=64, color=ACCENT_COLOR, zorder=5)
        ax.annotate(
            f"{format_rate(rates[-1])} ₽",
            xy=(dates[-1], rates[-1]),
            xytext=(10, 10),
            textcoords="offset points",
            color=TEXT_PRIMARY,
            fontsize=10,
            bbox=dict(boxstyle="round,pad=0.25", fc=BG_CARD, ec=ACCENT_COLOR, alpha=0.95),
        )

        # Title and labels
        ax.set_title(
            f"{currency}/RUB — последние 7 дней",
            color=TEXT_PRIMARY,
            fontsize=16,
            pad=14,
            loc="left",
        )
        ax.set_xlabel("Дата", color=TEXT_SECONDARY, fontsize=11, labelpad=10)
        ax.set_ylabel("Курс, ₽", color=TEXT_SECONDARY, fontsize=11, labelpad=10)

        # Axes style
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["left"].set_color(GRID_COLOR)
        ax.spines["bottom"].set_color(GRID_COLOR)

        ax.tick_params(axis="x", colors=TEXT_SECONDARY, labelsize=10)
        ax.tick_params(axis="y", colors=TEXT_SECONDARY, labelsize=10)

        ax.grid(True, linestyle="--", linewidth=0.8, color=GRID_COLOR, alpha=0.65)

        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))
        ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=4, maxticks=7))
        ax.yaxis.set_major_locator(MaxNLocator(nbins=6))
        ax.yaxis.set_major_formatter(FuncFormatter(lambda y, _: f"{y:.2f}".replace(".", ",")))

        ax.margins(x=0.03, y=0.18)
        self.figure.tight_layout(pad=2.0)
        self.canvas.draw_idle()

    def start_loading(self) -> None:
        """Start loading animation and lock buttons."""
        self.is_loading = True
        self.refresh_button.configure(state="disabled", text="Обновляем...")
        self.currency_menu.configure(state="disabled")
        self.progress_bar.start()
        self.status_label.configure(text="Загружаем данные...", text_color=TEXT_SECONDARY)

    def stop_loading(self) -> None:
        """Stop loading animation and unlock buttons."""
        self.is_loading = False
        self.refresh_button.configure(state="normal", text="Обновить")
        self.currency_menu.configure(state="normal")
        self.progress_bar.stop()
        self.progress_bar.set(0)

    def trigger_refresh(self) -> None:
        """Start data refresh in a background thread."""
        if self.is_loading:
            return

        self.cancel_auto_refresh()
        self.start_loading()

        worker = threading.Thread(target=self._refresh_worker, daemon=True)
        worker.start()

    def _refresh_worker(self) -> None:
        """Background thread: load current and historical data."""
        currency = self.currency_var.get()
        errors: list[str] = []

        # Try live providers
        for provider in get_provider_chain():
            try:
                current_data = get_exchange_rate(currency, provider=provider)
                history_data = get_historical_data(currency, days=7, provider=provider)

                fallback_warning = make_warning_with_fallback(errors, history_data["source"])
                if fallback_warning:
                    current_data["warning"] = fallback_warning
                    history_data["warning"] = fallback_warning

                self.after(0, lambda cd=current_data, hd=history_data: self._apply_success(cd, hd))
                return

            except Exception as exc:
                errors.append(str(exc))

        # Fallback to cache
        try:
            current_data = get_exchange_rate(currency, provider="cache")
            history_data = get_historical_data(currency, days=7, provider="cache")

            cache_time = history_data.get("fetched_at") or current_data.get("fetched_at") or current_data.get("date")
            warning = f"Данные кэшированы от {format_datetime_for_ui(cache_time)}"
            if errors:
                warning += f". Причина: {errors[0]}"

            current_data["warning"] = warning
            history_data["warning"] = warning

            self.after(0, lambda cd=current_data, hd=history_data: self._apply_success(cd, hd))
            return

        except Exception:
            pass

        error_message = errors[0] if errors else "Не удалось загрузить данные и кэш пуст."
        self.after(0, lambda: self._apply_error(error_message))

    def _apply_success(self, current_data: dict, history_data: dict) -> None:
        """Apply successful result on the main thread."""
        update_ui(self, current_data, history_data)
        self.stop_loading()
        self.schedule_auto_refresh()

    def _apply_error(self, message: str) -> None:
        """Apply error state on the main thread."""
        self.stop_loading()

        if self.last_history is None:
            self.rate_title_label.configure(text="Данные недоступны")
            self.rate_value_label.configure(text="—")
            self.rate_date_label.configure(text="Актуально на: —")
            self.meta_label.configure(text="Данные: — • Последнее обновление: —")
            self.render_placeholder_chart("Не удалось загрузить данные")

        self.warning_label.configure(text=message, text_color=ERROR_COLOR)
        self.status_label.configure(text="Ошибка обновления", text_color=ERROR_COLOR)

        self.schedule_auto_refresh()

    def on_auto_refresh_toggle(self) -> None:
        """Handle auto-refresh switch change."""
        if self.auto_refresh_var.get():
            self.status_label.configure(text="Автообновление включено", text_color=TEXT_SECONDARY)
            if not self.is_loading:
                self.schedule_auto_refresh()
        else:
            self.cancel_auto_refresh()
            self.status_label.configure(text="Автообновление выключено", text_color=TEXT_SECONDARY)

    def schedule_auto_refresh(self) -> None:
        """Schedule the next automatic refresh."""
        self.cancel_auto_refresh()
        if self.auto_refresh_var.get():
            self.auto_refresh_job = self.after(AUTO_REFRESH_MS, self.trigger_refresh)

    def cancel_auto_refresh(self) -> None:
        """Cancel scheduled auto-refresh if it exists."""
        if self.auto_refresh_job is not None:
            try:
                self.after_cancel(self.auto_refresh_job)
            except Exception:
                pass
            self.auto_refresh_job = None

    def save_chart(self) -> None:
        """Save the current matplotlib chart as PNG."""
        if not self.last_history:
            self.warning_label.configure(
                text="Нет графика для сохранения.",
                text_color=WARNING_COLOR,
            )
            return

        default_name = f"{self.last_currency.lower()}_rub_{datetime.now():%Y%m%d_%H%M%S}.png"
        path = filedialog.asksaveasfilename(
            title="Сохранить график",
            defaultextension=".png",
            initialfile=default_name,
            filetypes=[("PNG Image", "*.png")],
        )

        if not path:
            return

        try:
            self.figure.savefig(
                path,
                dpi=180,
                facecolor=self.figure.get_facecolor(),
                bbox_inches="tight",
            )
            self.status_label.configure(
                text=f"График сохранён: {os.path.basename(path)}",
                text_color=SUCCESS_COLOR,
            )
        except Exception as exc:
            self.warning_label.configure(
                text=f"Не удалось сохранить PNG: {exc}",
                text_color=ERROR_COLOR,
            )

    def on_close(self) -> None:
        """Handle window close."""
        self.cancel_auto_refresh()
        self.destroy()


# =========================
# Entry point
# =========================

if __name__ == "__main__":
    create_cache_table()
    app = CurrencyTrackerApp()
    app.mainloop()