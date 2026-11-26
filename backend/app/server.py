from __future__ import annotations

import hmac
import json
import os
import re
import threading
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from uuid import uuid4

from flask import Flask, Response, g, jsonify, render_template, request
from flask_cors import CORS

from app.auth import AuthError, AuthManager, SESSION_COOKIE_NAME
from app.deriv_service import (
    DEFAULT_REST_URL,
    DEFAULT_WS_URL,
    DerivBalanceSyncService,
    DerivCommunityClient,
    DerivServiceError,
    normalize_profit_table_rows,
)
from app.market_data import (
    DEFAULT_GRANULARITY,
    MarketDataError,
    provider_from_settings,
    validate_granularity,
)
from app.autotrader import (
    blocking_reason,
    clamp_duration_before_close,
    day_summary,
    default_auto_state,
    due_positions,
    evaluate_early_exit,
    is_insufficient_balance_error,
    paper_pnl,
    parse_market_closed_until,
    performance,
    pick_entries,
    recommended_server_stop_loss,
    record_close,
    resolve_live_stake,
    roll_day,
    update_peak_profit,
    utcnow,
)
from app.brokers import BrokerError, live_broker_from_settings
from app.journal import append_entry, export_csv
from app.notifications import notify_event
from app.backtest import clamp_int, run_backtest
from app.snapshot import build_market_snapshots

app = Flask(__name__)

DEFAULT_CORS_ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:4173",
    "http://127.0.0.1:4173",
)


def cors_origins() -> object:
    raw = os.getenv("COMMUNITY_CORS_ORIGINS", "").strip()
    if raw == "*":
        return "*"
    if raw:
        return [origin.strip() for origin in raw.split(",") if origin.strip()]
    return list(DEFAULT_CORS_ORIGINS)


_CORS_ORIGINS = cors_origins()
CORS(
    app,
    resources={r"/api/*": {"origins": _CORS_ORIGINS}},
    supports_credentials=_CORS_ORIGINS != "*",
)

PUBLIC_API_PATHS = {
    "/api/health",
    "/api/public/signals",
    "/api/public/suggestions-page",
    "/api/auth/status",
    "/api/auth/login",
    "/api/auth/setup",
    "/api/auth/logout",
}


def _extract_session_token() -> str:
    auth_header = str(request.headers.get("Authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return str(request.cookies.get(SESSION_COOKIE_NAME) or "").strip()


def _set_session_cookie(response: Response, token: str) -> Response:
    is_secure = bool(request.is_secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https")
    response.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        httponly=True,
        samesite="Lax",
        secure=is_secure,
        path="/",
    )
    return response


@app.before_request
def require_api_key():
    if request.method == "OPTIONS":
        return None
    if not request.path.startswith("/api/") or request.path in PUBLIC_API_PATHS:
        return None

    # 1. Check signed user session (cookie or Bearer token)
    session_user = AUTH.verify_token(_extract_session_token())
    g.auth_user = session_user

    # 2. Check optional shared API key (for scripts/automation/backwards compatibility)
    expected = os.getenv("COMMUNITY_API_KEY", "").strip()
    if expected:
        provided = request.headers.get("X-API-Key", "")
        if hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
            return None
        if session_user is not None:
            return None
        return jsonify({"error": "Missing or invalid API key. Send it in the X-API-Key header."}), 401

    # 3. Enforce account login whenever an admin account or auth-required flag is active
    if AUTH.is_enabled():
        if session_user is not None:
            return None
        return jsonify({"error": "Authentication required. Please sign in.", "auth_required": True}), 401

    return None


DEFAULT_DATA_DIR = Path(__file__).resolve().parents[1] / "data"

DEFAULT_DERIV_API_URL = DEFAULT_REST_URL
DEFAULT_DERIV_WS_URL = DEFAULT_WS_URL
SUPPORTED_ASSET_CLASSES = (
    "FOREX",
    "COMMODITIES",
    "CRYPTO",
    "SYNTHETICS",
    "INDICES",
    "STOCKS",
    "CUSTOM",
)


def resolve_data_dir() -> Path:
    candidates: list[Path] = []
    env_dir = os.getenv("COMMUNITY_DATA_DIR")
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    candidates.extend([DEFAULT_DATA_DIR, Path.home() / ".fx-scalper-community"])
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".write_test"
            probe.write_text("", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return candidate
        except Exception:
            continue
    return DEFAULT_DATA_DIR


DATA_DIR = resolve_data_dir()
STORE_PATH = DATA_DIR / "store.json"
AUTH = AuthManager(DATA_DIR / "auth_users.json")

DEFAULT_TARGET_ALLOCATIONS = {
    "FOREX": 0.40,
    "COMMODITIES": 0.20,
    "CRYPTO": 0.15,
    "SYNTHETICS": 0.25,
}

RULES = [
    {
        "id": "regime_detection",
        "name": "Regime Detection",
        "purpose": "Classify a market as trending, ranging, or low-volatility before signal generation.",
        "inputs": ["adx", "atr_ratio", "ema_fast", "ema_slow"],
        "conditions": [
            "Low-volatility when ATR ratio is below 0.85.",
            "Trending when ADX is above the configured threshold and EMA fast is separated from EMA slow.",
            "Ranging otherwise.",
        ],
        "outputs": ["market_regime"],
    },
    {
        "id": "trend_confirmation",
        "name": "Trend Confirmation",
        "purpose": "Allow paper trade entries only when structure, momentum, and price position agree.",
        "inputs": ["ema_fast", "ema_slow", "adx", "rsi", "price_vs_vwap"],
        "conditions": [
            "BUY when EMA fast > EMA slow, ADX is above threshold, RSI is inside the "
            "bullish band, and price is above VWAP.",
            "SELL when EMA fast < EMA slow, ADX is above threshold, RSI is inside the "
            "bearish band, and price is below VWAP.",
        ],
        "outputs": ["paper_signal"],
    },
    {
        "id": "overextension_guard",
        "name": "Overextension Guard",
        "purpose": "Reject entries that look stretched or late.",
        "inputs": ["rsi", "distance_to_band", "candle_quality"],
        "conditions": [
            "Reject BUY when RSI > 70.",
            "Reject SELL when RSI < 30.",
            "Reject entries when candle quality is stretched or band distance is extreme.",
        ],
        "outputs": ["validation_decision"],
    },
    {
        "id": "portfolio_rebalancing",
        "name": "Portfolio Rebalancing",
        "purpose": "Keep paper exposure aligned with target weights.",
        "inputs": ["positions", "target_allocations", "rebalance_tolerance", "rebalance_key_mode"],
        "conditions": [
            "Close overweight exposure when drift exceeds tolerance.",
            "Prioritize underweight buckets for new entries.",
        ],
        "outputs": ["rebalance_plan"],
    },
]

DEFAULT_STATE = {
    "settings": {
        "paper_trading_enabled": True,
        "live_trading_enabled": False,
        "broker_provider": "deriv",
        "deriv_app_id": "",
        "deriv_token": "",
        "deriv_api_url": DEFAULT_DERIV_API_URL,
        "deriv_ws_url": DEFAULT_DERIV_WS_URL,
        "deriv_options_account_mode": "demo",
        "deriv_options_account_id": "",
        "risk_profile": "balanced",
        "max_open_positions": 6,
        "live_trade_stake": 1.0,
        "live_trade_currency": "USD",
        "live_trade_duration": 5,
        "live_trade_duration_unit": "t",
        "rebalance_enabled": True,
        "rebalance_key_mode": "asset_class",
        "rebalance_tolerance": 0.08,
        "target_allocations": dict(DEFAULT_TARGET_ALLOCATIONS),
        "symbols": [],
        "market_snapshots": [],
        "market_source": "deriv",
        "market_replay_file": "",
        "binance_data_url": "https://data-api.binance.vision",
        "binance_api_key": "",
        "binance_api_secret": "",
        "binance_testnet": True,
        "binance_mainnet_url": "https://api.binance.com",
        "market_granularity": 300,
        "market_candle_count": 200,
        "trade_direction": "both",
        "daily_profit_target": 0.0,
        "daily_loss_limit": 0.0,
        "auto_scan_interval_seconds": 300,
        "auto_hold_minutes": 25,
        "auto_paper_exposure": 100.0,
        "paper_starting_balance": 10000.0,
        "active_exit_enabled": False,
        "early_take_profit_pct": 50.0,
        "early_stop_loss_pct": 50.0,
        "spike_grab_enabled": True,
        "spike_grab_min_profit_pct": 25.0,
        "trailing_profit_enabled": True,
        "trailing_arm_pct": 30.0,
        "trailing_pullback_pct": 12.0,
        "reversal_exit_enabled": True,
        "max_positions_per_symbol": 1,
        "scale_in_min_profit_pct": 20.0,
        "scale_in_cooldown_minutes": 5,
        "guardian_check_interval_seconds": 10,
        "stop_and_reverse_enabled": False,
        "max_flips_per_day": 3,
        "dynamic_stake_enabled": False,
        "dynamic_stake_pct": 2.0,
        "dynamic_stake_min": 0.50,
        "dynamic_stake_max": 5.0,
        "anchor_scalp_enabled": False,
        "scalp_duration": 30,
        "scalp_duration_unit": "m",
        "scalp_take_profit_pct": 30.0,
        "mtf_confirm_enabled": False,
        "mtf_granularity": 900,
        "auto_clamp_duration_enabled": False,
        "market_close_hour_utc": 21,
        "deriv_contract_mode": "rise_fall",
        "deriv_multiplier": 100,
        "breakeven_arm_pct": 0.0,
        "symbol_loss_cooldown_minutes": 0,
        "structure_exit_enabled": False,
        "auto_flatten_before_close_enabled": False,
        "daily_profit_ratchet_enabled": False,
        "daily_profit_ratchet_arm": 0.0,
        "daily_profit_ratchet_keep_pct": 50.0,
    },
    "portfolio": [],
    "trade_history": [],
    "last_backtest": None,
    "last_broker_status": None,
    "last_scan": None,
    "auto_trader": default_auto_state(),
}


@dataclass(frozen=True)
class RebalanceAction:
    action: str
    allocation_key: str
    reason: str
    current_weight: float
    target_weight: float
    drift: float
    position_id: Optional[str] = None
    symbol: Optional[str] = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def ensure_store() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not STORE_PATH.exists():
        STORE_PATH.write_text(json.dumps(DEFAULT_STATE, indent=2), encoding="utf-8")


def load_state() -> dict:
    ensure_store()
    try:
        stored = json.loads(STORE_PATH.read_text(encoding="utf-8"))
    except Exception:
        stored = deepcopy(DEFAULT_STATE)
    return sanitize_state(stored)


def save_state(state: dict) -> None:
    ensure_store()
    STORE_PATH.write_text(json.dumps(sanitize_state(state), indent=2), encoding="utf-8")


def normalize_key_mode(value: object) -> str:
    mode = str(value or "asset_class").strip().lower()
    return mode if mode in {"asset_class", "symbol"} else "asset_class"


def normalize_target_allocations(targets: object, key_mode: str = "asset_class") -> dict[str, float]:
    key_mode = normalize_key_mode(key_mode)
    if not isinstance(targets, dict):
        targets = DEFAULT_TARGET_ALLOCATIONS if key_mode == "asset_class" else {}
    cleaned: dict[str, float] = {}
    for raw_key, raw_value in targets.items():
        key = str(raw_key or "").strip().upper()
        if not key:
            continue
        try:
            value = float(raw_value)
        except Exception:
            continue
        if value <= 0:
            continue
        cleaned[key] = value
    total = sum(cleaned.values())
    if total <= 0:
        return dict(DEFAULT_TARGET_ALLOCATIONS) if key_mode == "asset_class" else {}
    return {key: value / total for key, value in cleaned.items()}


def normalize_asset_class(value: object) -> str:
    asset_class = str(value or "CUSTOM").strip().upper()
    return asset_class if asset_class in SUPPORTED_ASSET_CLASSES else "CUSTOM"


def normalize_symbols(symbols: object) -> list[dict]:
    if not isinstance(symbols, list):
        return []
    cleaned: list[dict] = []
    seen: set[str] = set()
    for item in symbols:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or "").strip()
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        cleaned.append(
            {
                "symbol": symbol,
                "label": str(item.get("label") or item.get("display_name") or symbol).strip() or symbol,
                "asset_class": normalize_asset_class(item.get("asset_class")),
                "auto_trade": bool(item.get("auto_trade", True)),
            }
        )
    return cleaned


def symbol_map_from_settings(settings: dict) -> dict[str, dict]:
    return {item["symbol"]: item for item in normalize_symbols(settings.get("symbols", []))}


def normalize_market_snapshots(snapshots: object, symbol_map: dict[str, dict]) -> list[dict]:
    if not isinstance(snapshots, list):
        return []
    cleaned: list[dict] = []
    for item in snapshots:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or "").strip()
        meta = symbol_map.get(symbol)
        if not meta:
            continue
        try:
            price = float(item.get("price") or 0.0)
        except Exception:
            continue
        if price <= 0:
            continue
        cleaned.append(
            {
                "symbol": symbol,
                "asset_class": meta["asset_class"],
                "price": round(price, 5),
                "ema_fast": float(item.get("ema_fast") or price),
                "ema_slow": float(item.get("ema_slow") or price),
                "adx": float(item.get("adx") or 0.0),
                "rsi": float(item.get("rsi") or 50.0),
                "atr": max(0.0, float(item.get("atr") or 0.0)),
                "atr_ratio": float(item.get("atr_ratio") or 1.0),
                "price_vs_vwap": (
                    "below"
                    if str(item.get("price_vs_vwap") or "above").strip().lower() == "below"
                    else "above"
                ),
                "candle_quality": (
                    "stretched"
                    if str(item.get("candle_quality") or "clean").strip().lower() == "stretched"
                    else "clean"
                ),
                "distance_to_band": float(item.get("distance_to_band") or 0.0),
            }
        )
    return cleaned


def runtime_setting_overrides() -> dict:
    overrides: dict[str, object] = {}
    mapping = {
        "COMMUNITY_DERIV_APP_ID": "deriv_app_id",
        "COMMUNITY_DERIV_TOKEN": "deriv_token",
        "COMMUNITY_DERIV_API_URL": "deriv_api_url",
        "COMMUNITY_DERIV_WS_URL": "deriv_ws_url",
    }
    for env_key, setting_key in mapping.items():
        value = os.getenv(env_key)
        if value:
            overrides[setting_key] = value
    return overrides


def sanitize_position(raw_position: object, symbol_map: dict[str, dict]) -> Optional[dict]:
    if not isinstance(raw_position, dict):
        return None
    symbol = str(raw_position.get("symbol") or "").strip()
    side = str(raw_position.get("side") or "").strip().upper()
    if symbol not in symbol_map or side not in {"BUY", "SELL"}:
        return None
    try:
        exposure = float(raw_position.get("exposure") or 0.0)
        entry_price = float(raw_position.get("entry_price") or 0.0)
        current_price = float(raw_position.get("current_price") or entry_price or 0.0)
    except Exception:
        return None
    if exposure <= 0 or entry_price <= 0 or current_price <= 0:
        return None
    asset_class = symbol_map[symbol]["asset_class"]
    return {
        "id": str(raw_position.get("id") or f"pos-{uuid4().hex[:8]}"),
        "symbol": symbol,
        "asset_class": asset_class,
        "side": side,
        "exposure": round(exposure, 2),
        "entry_price": round(entry_price, 5),
        "current_price": round(current_price, 5),
        "opened_at": str(raw_position.get("opened_at") or utc_now_iso()),
        "auto": bool(raw_position.get("auto")),
    }


def sanitize_trade_history(rows: object, symbol_map: dict[str, dict]) -> list[dict]:
    if not isinstance(rows, list):
        return []
    cleaned: list[dict] = []
    for row in rows[:100]:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol") or "").strip()
        if symbol and symbol not in symbol_map:
            continue
        try:
            exposure = round(float(row.get("exposure") or 0.0), 2)
        except Exception:
            exposure = 0.0
        cleaned.append(
            {
                "timestamp": str(row.get("timestamp") or utc_now_iso()),
                "type": str(row.get("type") or "INFO").strip().upper(),
                "symbol": symbol,
                "side": str(row.get("side") or "").strip().upper(),
                "exposure": exposure,
                "note": str(row.get("note") or "").strip(),
            }
        )
    return cleaned


def sanitize_state(state: object) -> dict:
    raw = state if isinstance(state, dict) else {}
    settings = normalize_settings(raw.get("settings") or {}, deepcopy(DEFAULT_STATE["settings"]))
    symbol_map = symbol_map_from_settings(settings)
    portfolio = [pos for pos in (sanitize_position(item, symbol_map) for item in raw.get("portfolio", [])) if pos]
    clean_state = deepcopy(DEFAULT_STATE)
    clean_state["settings"] = settings
    clean_state["portfolio"] = portfolio
    clean_state["trade_history"] = sanitize_trade_history(raw.get("trade_history", []), symbol_map)
    clean_state["last_backtest"] = raw.get("last_backtest")
    clean_state["last_broker_status"] = raw.get("last_broker_status")
    clean_state["last_scan"] = raw.get("last_scan")
    clean_state["auto_trader"] = sanitize_auto_state(raw.get("auto_trader"))
    return clean_state


def sanitize_auto_state(raw: object) -> dict:
    auto = default_auto_state()
    if isinstance(raw, dict):
        auto.update({key: raw[key] for key in auto if key in raw})
    if not isinstance(auto["pending_live"], list):
        auto["pending_live"] = []
    return auto


def record_event(state: dict, entry: dict) -> dict:
    """Add an event to the dashboard history, the CSV journal and any alert channels."""
    state.setdefault("trade_history", []).insert(0, entry)
    append_entry(entry)
    notify_event(entry)
    return entry


def error_response(message: str, status_code: int = 400):
    return jsonify({"error": message}), status_code


def json_payload() -> dict:
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else {}


def sanitize_live_amount(value: object, default: float = 1.0) -> float:
    try:
        amount = float(value)
    except Exception:
        amount = default
    return round(max(0.35, min(amount, 100000.0)), 2)


def sanitize_duration(value: object, default: int = 5) -> int:
    try:
        duration = int(value)
    except Exception:
        duration = default
    return max(1, min(duration, 365))


def sanitize_duration_unit(value: object, default: str = "t") -> str:
    unit = str(value or default).strip().lower()
    return unit if unit in {"t", "s", "m", "h", "d"} else default


def sanitize_trade_side(value: object, default: str = "BUY") -> str:
    side = str(value or default).strip().upper()
    return side if side in {"BUY", "SELL"} else default


def sanitize_live_contract_type(value: object, side: str = "BUY") -> str:
    contract_type = str(value or "").strip().upper()
    if contract_type in {"CALL", "PUT"}:
        return contract_type
    return "PUT" if sanitize_trade_side(side) == "SELL" else "CALL"


def sanitize_currency(value: object, default: str = "USD") -> str:
    currency = str(value or default).strip().upper()
    return currency[:10] or default


def payload_value(payload: dict, key: str, current: dict, merged: dict, default: object = "") -> object:
    if key in payload:
        return payload.get(key)
    if key in merged:
        return merged.get(key)
    if key in current:
        return current.get(key)
    return default


def signal_thresholds(risk_profile: str) -> dict[str, float]:
    profile = str(risk_profile or "balanced").strip().lower()
    if profile == "aggressive":
        return {"adx": 16.0, "rsi_buy_min": 42.0, "rsi_buy_max": 70.0, "rsi_sell_min": 30.0, "rsi_sell_max": 58.0}
    if profile == "conservative":
        return {"adx": 24.0, "rsi_buy_min": 48.0, "rsi_buy_max": 62.0, "rsi_sell_min": 38.0, "rsi_sell_max": 52.0}
    return {"adx": 20.0, "rsi_buy_min": 45.0, "rsi_buy_max": 68.0, "rsi_sell_min": 32.0, "rsi_sell_max": 55.0}


def configured_market_snapshots(settings: dict) -> list[dict]:
    symbol_map = symbol_map_from_settings(settings)
    return normalize_market_snapshots(settings.get("market_snapshots", []), symbol_map)


def deriv_client_from_settings(settings: dict) -> DerivCommunityClient:
    return DerivCommunityClient(
        app_id=str(settings.get("deriv_app_id") or "").strip(),
        token=str(settings.get("deriv_token") or "").strip(),
        rest_url=str(settings.get("deriv_api_url") or DEFAULT_DERIV_API_URL).strip() or DEFAULT_DERIV_API_URL,
        ws_url=str(settings.get("deriv_ws_url") or DEFAULT_DERIV_WS_URL).strip() or DEFAULT_DERIV_WS_URL,
        options_account_mode=str(settings.get("deriv_options_account_mode") or "demo").strip().lower() or "demo",
        options_account_id=str(settings.get("deriv_options_account_id") or "").strip(),
    )


def record_broker_status(state: dict, status: dict) -> dict:
    stored = {
        "checked_at": utc_now_iso(),
        **(status or {}),
    }
    state["last_broker_status"] = stored
    return stored


BALANCE_SYNC = DerivBalanceSyncService()


def ensure_balance_sync(settings: dict) -> None:
    if app.config.get("TESTING"):
        return
    BALANCE_SYNC.ensure_started(settings)


def sync_broker_snapshot(
    state: dict,
    snapshot: dict,
    *,
    message: str,
    source: str,
    extra: Optional[dict] = None,
) -> dict:
    options_account_id = str(
        snapshot.get("options_account_id") or snapshot.get("account_id") or snapshot.get("loginid") or ""
    ).strip()
    if options_account_id and not snapshot.get("account_mode_mismatch"):
        state["settings"]["deriv_options_account_id"] = options_account_id
    payload = {
        "ok": True,
        "connected": True,
        "message": message,
        **(extra or {}),
        **snapshot,
        "update_source": source,
    }
    status = record_broker_status(state, payload)
    BALANCE_SYNC.record_snapshot(snapshot, source=source)
    return status


def classify_regime(snapshot: dict, thresholds: dict[str, float]) -> str:
    if float(snapshot.get("atr_ratio") or 0.0) < 0.85:
        return "LOW_VOLATILITY"
    if (
        float(snapshot.get("adx") or 0.0) >= thresholds["adx"]
        and abs(float(snapshot.get("ema_fast") or 0.0) - float(snapshot.get("ema_slow") or 0.0)) > 0
    ):
        return "TRENDING"
    return "RANGING"


def recommended_exit_levels(snapshot: dict, decision: str) -> dict:
    """Return educational ATR-based exit levels (3 TPs, 3 SLs, and 3 MT5 entry plans) for a qualified signal."""
    if decision not in {"BUY", "SELL"}:
        return {
            "stop_loss": None,
            "take_profit": None,
            "risk_reward_ratio": None,
            "stop_losses": None,
            "take_profits": None,
            "mt5_entries": [],
            "exit_recommendation_basis": None,
        }
    price = float(snapshot.get("price") or 0.0)
    atr_value = float(snapshot.get("atr") or 0.0)
    if price <= 0 or atr_value <= 0:
        return {
            "stop_loss": None,
            "take_profit": None,
            "risk_reward_ratio": None,
            "stop_losses": None,
            "take_profits": None,
            "mt5_entries": [],
            "exit_recommendation_basis": "Unavailable because ATR data is missing.",
        }
    risk_distance = 1.5 * atr_value
    direction = 1.0 if decision == "BUY" else -1.0
    sl1 = round(price - direction * (1.0 * atr_value), 5)
    sl2 = round(price - direction * risk_distance, 5)
    sl3 = round(price - direction * (2.25 * atr_value), 5)
    tp1 = round(price + direction * (1.5 * atr_value), 5)
    tp2 = round(price + direction * (risk_distance * 2.0), 5)
    tp3 = round(price + direction * (4.5 * atr_value), 5)
    entry1 = round(price, 5)
    entry2 = round(price - direction * (0.5 * atr_value), 5)
    entry3 = round(price - direction * (1.0 * atr_value), 5)
    limit_type = "BUY LIMIT" if decision == "BUY" else "SELL LIMIT"
    mt5_entries = [
        {
            "label": "Entry 1 · Market (Quick)",
            "order_type": decision,
            "entry": entry1,
            "stop_loss": sl1,
            "take_profit": tp1,
            "risk_reward": 1.5,
        },
        {
            "label": "Entry 2 · Pullback Limit (Main)",
            "order_type": limit_type,
            "entry": entry2,
            "stop_loss": sl2,
            "take_profit": tp2,
            "risk_reward": 3.5,
        },
        {
            "label": "Entry 3 · Deep Retest Limit (Runner)",
            "order_type": limit_type,
            "entry": entry3,
            "stop_loss": sl3,
            "take_profit": tp3,
            "risk_reward": 4.4,
        },
    ]
    return {
        "stop_loss": sl2,
        "take_profit": tp2,
        "risk_reward_ratio": 2.0,
        "stop_losses": {"sl1": sl1, "sl2": sl2, "sl3": sl3},
        "take_profits": {"tp1": tp1, "tp2": tp2, "tp3": tp3},
        "mt5_entries": mt5_entries,
        "exit_recommendation_basis": "ATR-based: 3 scaled entries, 3 SL levels (1.0× / 1.5× / 2.25× ATR), and 3 TP targets (1.5× / 3.0× / 4.5× ATR).",
    }


def plain_language_trade_plan(snapshot: dict, decision: str, exits: dict) -> dict:
    """Explain an existing signal without changing how that signal is produced."""
    symbol = str(snapshot.get("symbol") or "this market")
    price = round(float(snapshot.get("price") or 0.0), 5)
    if decision not in {"BUY", "SELL"}:
        return {
            "action": "WAIT",
            "entry": "Do not place a trade yet.",
            "when_to_place": "Run another market check and wait for a BUY or SELL recommendation.",
            "when_to_stop": "No stop loss is needed because there is no recommended entry.",
            "when_to_take_profit": "No take-profit level is needed because there is no recommended entry.",
            "cancel_if": "Keep waiting while the recommendation remains HOLD.",
        }

    stop_loss = exits.get("stop_loss")
    take_profit = exits.get("take_profit")
    opposite = "SELL" if decision == "BUY" else "BUY"
    return {
        "action": decision,
        "entry": f"{decision} {symbol} near {price}.",
        "when_to_place": (
            f"Run a fresh market check immediately before entering. Place the trade only while "
            f"the recommendation still says {decision}."
        ),
        "when_to_stop": (
            f"Exit the trade if price reaches {stop_loss}."
            if stop_loss is not None
            else "A stop-loss level is unavailable, so do not place this trade."
        ),
        "when_to_take_profit": (
            f"Close the trade in profit if price reaches {take_profit}."
            if take_profit is not None
            else "A take-profit level is unavailable, so do not place this trade."
        ),
        "cancel_if": (
            f"Do not enter if the recommendation changes to HOLD or {opposite}, or if price has "
            "already moved beyond the suggested stop loss."
        ),
    }


def evaluate_snapshot(snapshot: dict, settings: dict) -> dict:
    thresholds = signal_thresholds(settings.get("risk_profile", "balanced"))
    regime = classify_regime(snapshot, thresholds)
    decision = "HOLD"
    reason = "No qualified setup."
    adx = float(snapshot.get("adx") or 0.0)
    rsi = float(snapshot.get("rsi") or 50.0)
    above_vwap = snapshot.get("price_vs_vwap") == "above"
    below_vwap = snapshot.get("price_vs_vwap") == "below"
    stretched = snapshot.get("candle_quality") != "clean" or float(snapshot.get("distance_to_band") or 0.0) > 0.88
    if regime == "TRENDING" and not stretched:
        if (
            float(snapshot.get("ema_fast") or 0.0) > float(snapshot.get("ema_slow") or 0.0)
            and adx >= thresholds["adx"]
            and thresholds["rsi_buy_min"] <= rsi <= thresholds["rsi_buy_max"]
            and above_vwap
        ):
            decision = "BUY"
            reason = "Trend structure, momentum, and price positioning are aligned."
        elif (
            float(snapshot.get("ema_fast") or 0.0) < float(snapshot.get("ema_slow") or 0.0)
            and adx >= thresholds["adx"]
            and thresholds["rsi_sell_min"] <= rsi <= thresholds["rsi_sell_max"]
            and below_vwap
        ):
            decision = "SELL"
            reason = "Downtrend structure, momentum, and price positioning are aligned."
    elif regime == "LOW_VOLATILITY":
        reason = "ATR compression suggests low opportunity quality."
    elif stretched:
        reason = "Overextension guard blocked a late or stretched entry."
    htf_trend = str(snapshot.get("htf_trend") or "").upper()
    if settings.get("mtf_confirm_enabled", False) and decision in {"BUY", "SELL"} and htf_trend:
        if htf_trend != decision:
            reason = f"Blocked by higher-timeframe trend (HTF is {htf_trend})."
            decision = "HOLD"
    exits = recommended_exit_levels(snapshot, decision)
    trade_plan = plain_language_trade_plan(snapshot, decision, exits)
    return {
        **snapshot,
        "regime": regime,
        "decision": decision,
        "reason": reason,
        **exits,
        "trade_plan": trade_plan,
        "generated_at": utc_now_iso(),
    }


def mt5_symbol_name(symbol: str) -> str:
    raw = str(symbol or "").strip()
    for prefix in ("frx", "cry", "OTC_"):
        if raw.startswith(prefix) and len(raw) > len(prefix):
            return raw[len(prefix):]
    return raw


def market_view(settings: dict) -> list[dict]:
    sym_map = symbol_map_from_settings(settings)
    rows = []
    for row in configured_market_snapshots(settings):
        evaluated = evaluate_snapshot(dict(row), settings)
        meta = sym_map.get(evaluated["symbol"]) or {}
        adx = float(evaluated.get("adx") or 0.0)
        strength = "Strong" if adx >= 30.0 else ("Moderate" if adx >= 22.0 else "Building")
        evaluated["auto_trade"] = bool(meta.get("auto_trade", True))
        evaluated["mt5_symbol"] = mt5_symbol_name(evaluated["symbol"])
        evaluated["signal_strength"] = strength
        rows.append(evaluated)
    return rows


def run_market_scan(state: dict) -> dict:
    """Fetch candles, rebuild the market snapshots and record what happened.

    This is what turns the engine from "evaluate whatever was pasted in" into
    something that reads the market by itself. Snapshots that come back are
    normalized through the same path as a manual paste, so the stored contract
    is identical either way.
    """
    settings = state.get("settings", {})
    symbols = normalize_symbols(settings.get("symbols", []))
    granularity = settings.get("market_granularity", DEFAULT_GRANULARITY)
    count = int(settings.get("market_candle_count", 200) or 200)
    report = {
        "at": utc_now_iso(),
        "source": str(settings.get("market_source") or "deriv"),
        "granularity": granularity,
        "configured_symbols": len(symbols),
        "scanned": 0,
        "errors": [],
    }
    if not symbols:
        report["errors"] = [{"symbol": "-", "error": "No symbols configured. Add symbols before scanning."}]
        state["last_scan"] = report
        return report
    try:
        provider = provider_from_settings(settings)
    except MarketDataError as exc:
        report["errors"] = [{"symbol": "-", "error": str(exc)}]
        state["last_scan"] = report
        return report
    result = build_market_snapshots(
        symbols, settings, provider, granularity=granularity, count=count
    )
    report["source"] = provider.name
    report["scanned"] = len(result.snapshots)
    report["errors"] = result.errors
    if result.snapshots:
        state["settings"]["market_snapshots"] = normalize_market_snapshots(
            result.snapshots, symbol_map_from_settings(settings)
        )
        market = market_view(state["settings"])
        report["signal_count"] = count_open_signals(market)
        report["regimes"] = sorted({row["regime"] for row in market})
    state["last_scan"] = report
    return report


def refresh_portfolio_prices(positions: list[dict], settings: dict) -> list[dict]:
    market_map = {row["symbol"]: row for row in configured_market_snapshots(settings)}
    refreshed: list[dict] = []
    for position in positions:
        updated = dict(position)
        latest_market = market_map.get(updated["symbol"])
        if latest_market:
            updated["current_price"] = round(float(latest_market["price"]), 5)
        refreshed.append(updated)
    return refreshed


def count_open_signals(market: list[dict]) -> int:
    return sum(1 for row in market if row["decision"] in {"BUY", "SELL"})


def summarize_positions(positions: list[dict], key_mode: str = "asset_class") -> tuple[float, dict[str, float]]:
    totals: dict[str, float] = {}
    total_exposure = 0.0
    mode = normalize_key_mode(key_mode)
    for pos in positions:
        exposure = float(pos.get("exposure") or 0.0)
        if exposure <= 0:
            continue
        key = str(pos.get("asset_class") if mode == "asset_class" else pos.get("symbol") or "UNKNOWN").upper()
        totals[key] = totals.get(key, 0.0) + exposure
        total_exposure += exposure
    if total_exposure <= 0:
        return 0.0, {}
    return total_exposure, {key: value / total_exposure for key, value in totals.items()}


def build_rebalance_plan(state: dict) -> dict:
    settings = state.get("settings", {})
    positions = state.get("portfolio", [])
    key_mode = normalize_key_mode(settings.get("rebalance_key_mode", "asset_class"))
    targets = normalize_target_allocations(settings.get("target_allocations"), key_mode)
    tolerance = max(0.0, min(float(settings.get("rebalance_tolerance", 0.08) or 0.08), 0.50))
    total_exposure, current_weights = summarize_positions(positions, key_mode)
    drift_score = sum(
        abs(current_weights.get(key, 0.0) - targets.get(key, 0.0))
        for key in set(current_weights) | set(targets)
    )
    actions: list[RebalanceAction] = []
    if total_exposure > 0:
        for key in sorted(set(current_weights) | set(targets)):
            current = current_weights.get(key, 0.0)
            target = targets.get(key, 0.0)
            drift = current - target
            if drift > tolerance:
                matching = [
                    pos
                    for pos in positions
                    if str(
                        pos.get("asset_class")
                        if key_mode == "asset_class"
                        else pos.get("symbol") or "UNKNOWN"
                    ).upper()
                    == key
                ]
                matching.sort(key=lambda item: float(item.get("exposure") or 0.0), reverse=True)
                if matching:
                    position = matching[0]
                    actions.append(
                        RebalanceAction(
                            action="CLOSE_POSITION",
                            allocation_key=key,
                            reason=(
                                f"{key} is overweight by {drift:.2%}; "
                                "reduce exposure until drift is within tolerance."
                            ),
                            current_weight=current,
                            target_weight=target,
                            drift=drift,
                            position_id=str(position.get("id")),
                            symbol=str(position.get("symbol")),
                        )
                    )
            elif target - current > tolerance:
                actions.append(
                    RebalanceAction(
                        action="PRIORITIZE_NEW_ENTRIES",
                        allocation_key=key,
                        reason=(
                            f"{key} is underweight by {(target - current):.2%}; "
                            "prioritize new paper trades in this bucket."
                        ),
                        current_weight=current,
                        target_weight=target,
                        drift=target - current,
                    )
                )
    return {
        "total_exposure": round(total_exposure, 2),
        "current_weights": {key: round(value, 4) for key, value in current_weights.items()},
        "target_weights": {key: round(value, 4) for key, value in targets.items()},
        "drift_score": round(drift_score, 4),
        "enabled": bool(settings.get("rebalance_enabled", True)),
        "tolerance": round(tolerance, 4),
        "key_mode": key_mode,
        "actions": [asdict(action) for action in actions],
    }


def clamp_float(value: object, default: float, low: float, high: float) -> float:
    try:
        return max(low, min(high, float(value)))
    except (TypeError, ValueError):
        return default


def https_url(value: object, default: str) -> str:
    url = str(value or "").strip().rstrip("/")
    return url if url.startswith("https://") else default


def candle_backtest(settings: dict, options: dict) -> dict:
    """Replay the rule engine over real candles for every configured symbol."""
    symbols = normalize_symbols(settings.get("symbols", []))
    target_symbol = str(options.get("symbol") or "").strip()
    if target_symbol:
        symbols = [row for row in symbols if row["symbol"] == target_symbol] or symbols
    granularity = settings.get("market_granularity", DEFAULT_GRANULARITY)
    horizon = clamp_int(options.get("horizon_bars"), 12, 1, 200)
    count = clamp_int(options.get("candle_count"), 1000, 150, 5000)
    window = clamp_int(options.get("window"), 100, 50, 1000)
    payout = clamp_float(options.get("payout_pct"), 0.0, 0.0, 500.0) / 100.0
    default_fee = 0.1 if str(settings.get("market_source")) == "binance" else 0.0
    fee = clamp_float(options.get("fee_pct", default_fee), default_fee, 0.0, 5.0)
    use_guardian = bool(options.get("use_guardian", False))
    contract_mode = str(
        options.get("contract_mode") or settings.get("deriv_contract_mode") or "rise_fall"
    ).strip().lower()
    if contract_mode not in {"rise_fall", "multiplier"}:
        contract_mode = "rise_fall"
    multiplier = clamp_int(options.get("multiplier"), int(settings.get("deriv_multiplier") or 100), 1, 2000)
    stake = clamp_float(options.get("stake"), float(settings.get("live_trade_stake") or 1.0), 0.35, 10000.0)
    spread_pct = clamp_float(options.get("spread_pct_of_stake"), 3.0, 0.0, 50.0)
    compare_multipliers = bool(options.get("compare_multipliers", False))
    bt_settings = dict(settings)
    for override_key in (
        "early_stop_loss_pct",
        "early_take_profit_pct",
        "breakeven_arm_pct",
        "trailing_arm_pct",
        "trailing_pullback_pct",
        "symbol_loss_cooldown_minutes",
    ):
        if options.get(override_key) is not None:
            bt_settings[override_key] = float(options[override_key])
    report = {
        "source": str(settings.get("market_source") or "deriv"),
        "granularity": granularity,
        "horizon_bars": horizon,
        "requested_candles": count,
        "payout_pct": round(payout * 100, 2),
        "fee_pct": fee,
        "use_guardian": use_guardian,
        "contract_mode": contract_mode,
        "multiplier": multiplier,
        "stake": stake,
        "spread_pct_of_stake": spread_pct,
        "results": [],
        "multiplier_comparison": [],
        "recommended_multiplier": None,
        "errors": [],
    }
    if not symbols:
        report["errors"].append({"symbol": "-", "error": "No symbols configured. Add symbols before backtesting."})
        return report
    try:
        provider = provider_from_settings(settings)
    except MarketDataError as exc:
        report["errors"].append({"symbol": "-", "error": str(exc)})
        return report
    report["source"] = provider.name
    fetched_candles: list[tuple[dict, list]] = []
    for entry in symbols:
        symbol = entry["symbol"]
        try:
            candles = provider.get_candles(symbol, granularity=granularity, count=count)
            fetched_candles.append((entry, candles))
            report["results"].append(
                run_backtest(
                    symbol,
                    entry["asset_class"],
                    candles,
                    bt_settings,
                    evaluate_snapshot,
                    horizon=horizon,
                    window=window,
                    direction=bt_settings.get("trade_direction", "both"),
                    payout=payout or None,
                    fee_pct=fee,
                    use_guardian=use_guardian,
                    contract_mode=contract_mode,
                    multiplier=multiplier,
                    stake=stake,
                    spread_pct_of_stake=spread_pct,
                )
            )
        except MarketDataError as exc:
            report["errors"].append({"symbol": symbol, "error": str(exc)})
        except Exception as exc:
            report["errors"].append({"symbol": symbol, "error": f"{type(exc).__name__}: {exc}"})

    if compare_multipliers and fetched_candles:
        compare_levels = options.get("compare_levels") or [50, 100, 200]
        comparisons = []
        for mult_level in compare_levels:
            lvl = clamp_int(mult_level, 100, 1, 2000)
            net_sum = gross_p = gross_l = max_dd = 0.0
            total_t = total_w = worst_streak = 0
            for entry, candles in fetched_candles:
                try:
                    res = run_backtest(
                        entry["symbol"],
                        entry["asset_class"],
                        candles,
                        bt_settings,
                        evaluate_snapshot,
                        horizon=horizon,
                        window=window,
                        direction=bt_settings.get("trade_direction", "both"),
                        contract_mode="multiplier",
                        multiplier=lvl,
                        stake=stake,
                        spread_pct_of_stake=spread_pct,
                    )
                    ms = res.get("multiplier_summary") or {}
                    total_t += int(res.get("trades") or 0)
                    total_w += int(res.get("wins") or 0)
                    net_sum += float(ms.get("net_pnl_usd") or 0.0)
                    gross_p += float(ms.get("gross_profit_usd") or 0.0)
                    gross_l += float(ms.get("gross_loss_usd") or 0.0)
                    max_dd = max(max_dd, float(ms.get("max_drawdown_usd") or 0.0))
                    worst_streak = max(worst_streak, int(ms.get("max_loss_streak") or 0))
                except Exception:
                    continue
            pf = round(gross_p / gross_l, 2) if gross_l > 0 else (99.0 if gross_p > 0 else 0.0)
            verdict = "strong" if (total_t >= 10 and pf >= 1.3 and net_sum > 0) else ("borderline" if (total_t >= 5 and net_sum > 0 and pf >= 1.05) else "not_ready")
            comparisons.append(
                {
                    "multiplier": lvl,
                    "trades": total_t,
                    "wins": total_w,
                    "win_rate": round(total_w / total_t, 4) if total_t else None,
                    "net_pnl_usd": round(net_sum, 2),
                    "profit_factor": pf,
                    "max_drawdown_usd": round(max_dd, 2),
                    "max_loss_streak": worst_streak,
                    "verdict": verdict,
                }
            )
        report["multiplier_comparison"] = comparisons
        if comparisons:
            best = max(comparisons, key=lambda r: (r["net_pnl_usd"], r["profit_factor"], -r["max_drawdown_usd"]))
            report["recommended_multiplier"] = best["multiplier"]

    trades = sum(row["trades"] for row in report["results"])
    wins = sum(row["wins"] for row in report["results"])
    report.update({"trades": trades, "wins": wins, "win_rate": round(wins / trades, 4) if trades else None})
    return report


def backtest_summary(state: dict, options: Optional[dict] = None) -> dict:
    settings = state.get("settings", {})
    scenarios = [
        {
            "name": "Fresh bullish trend",
            "snapshot": {
                "symbol": "scenario-bull",
                "asset_class": "FOREX",
                "price": 1.1042,
                "ema_fast": 1.1036,
                "ema_slow": 1.1022,
                "adx": 27.0,
                "rsi": 58.0,
                "atr_ratio": 1.05,
                "price_vs_vwap": "above",
                "candle_quality": "clean",
                "distance_to_band": 0.52,
            },
            "expected": "BUY",
        },
        {
            "name": "Low volatility skip",
            "snapshot": {
                "symbol": "scenario-flat",
                "asset_class": "FOREX",
                "price": 1.0991,
                "ema_fast": 1.0992,
                "ema_slow": 1.0991,
                "adx": 14.0,
                "rsi": 50.0,
                "atr_ratio": 0.72,
                "price_vs_vwap": "above",
                "candle_quality": "clean",
                "distance_to_band": 0.40,
            },
            "expected": "HOLD",
        },
        {
            "name": "Overextended rejection",
            "snapshot": {
                "symbol": "scenario-stretch",
                "asset_class": "COMMODITIES",
                "price": 2341.0,
                "ema_fast": 2335.0,
                "ema_slow": 2329.0,
                "adx": 31.0,
                "rsi": 74.0,
                "atr_ratio": 1.18,
                "price_vs_vwap": "above",
                "candle_quality": "stretched",
                "distance_to_band": 0.96,
            },
            "expected": "HOLD",
        },
    ]
    results = []
    passes = 0
    for scenario in scenarios:
        outcome = evaluate_snapshot(scenario["snapshot"], settings)
        passed = outcome["decision"] == scenario["expected"]
        passes += int(passed)
        results.append(
            {
                "name": scenario["name"],
                "expected": scenario["expected"],
                "actual": outcome["decision"],
                "passed": passed,
                "reason": outcome["reason"],
            }
        )
    rebalance = build_rebalance_plan(state)
    return {
        "run_at": utc_now_iso(),
        "scenario_passes": passes,
        "scenario_total": len(scenarios),
        "scenario_results": results,
        "candle_backtest": candle_backtest(settings, options or {}),
        "rebalance_check": {
            "passed": True,
            "drift_score": rebalance["drift_score"],
            "action_count": len(rebalance["actions"]),
        },
    }


def setup_status(settings: dict, market: list[dict]) -> dict:
    symbols = normalize_symbols(settings.get("symbols", []))
    deriv_app_id = str(settings.get("deriv_app_id") or "").strip()
    deriv_token = str(settings.get("deriv_token") or "").strip()
    live_enabled = bool(settings.get("live_trading_enabled", False))
    provider = settings.get("broker_provider", "deriv")
    if provider == "binance":
        deriv_app_id = str(settings.get("binance_api_key") or "").strip()
        deriv_token = str(settings.get("binance_api_secret") or "").strip()
    return {
        "broker_provider": provider,
        "broker_configured": bool(deriv_app_id and deriv_token),
        "symbols_configured": bool(symbols),
        "market_snapshots_configured": bool(market),
        "paper_trading_ready": bool(symbols),
        "live_trading_enabled": live_enabled,
        "live_trading_ready": bool(live_enabled and deriv_app_id and deriv_token and symbols),
        "recommended_next_step": (
            "Add symbols and market snapshots, then review settings before opening paper trades."
            if not symbols or not market
            else (
                f"Live trading is enabled. Test the {provider.title()} connection before placing a live trade."
                if live_enabled and deriv_app_id and deriv_token
                else "Configuration looks usable for paper trading."
            )
        ),
    }


def public_settings(settings: dict) -> dict:
    """Settings as returned to clients: the Deriv token never leaves the server."""
    token = str(settings.get("deriv_token") or "").strip()
    return {
        **settings,
        "deriv_token": "",
        "deriv_token_set": bool(token),
        "binance_api_key": "",
        "binance_api_secret": "",
        "binance_key_set": bool(str(settings.get("binance_api_key") or "").strip()),
        "binance_secret_set": bool(str(settings.get("binance_api_secret") or "").strip()),
        "deriv_token_mode": ("pat" if token.startswith("pat_") else "legacy") if token else None,
    }


SAST_TZ = timezone(timedelta(hours=2))
_EVENT_PNL_PATTERNS = (
    re.compile(r"P&L\s*([+-]?\d+(?:\.\d+)?)", re.IGNORECASE),
    re.compile(r"\bsettled\s+([+-]?\d+(?:\.\d+)?)", re.IGNORECASE),
    re.compile(r"\bclosed early\b.*?\bfor\s+([+-]?\d+(?:\.\d+)?)", re.IGNORECASE),
    re.compile(r"\bclosed(?:\s+early)?\s+manually\s+([+-]?\d+(?:\.\d+)?)", re.IGNORECASE),
)


def _sast_date_key(value: object) -> str:
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(SAST_TZ).date().isoformat()
    try:
        dt = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(SAST_TZ).date().isoformat()


def parse_event_pnl(entry: dict) -> Optional[float]:
    if not isinstance(entry, dict):
        return None
    if entry.get("pnl") is not None and entry.get("pnl") != "":
        try:
            return round(float(entry["pnl"]), 2)
        except (TypeError, ValueError):
            pass
    note = str(entry.get("note") or "")
    for pattern in _EVENT_PNL_PATTERNS:
        match = pattern.search(note)
        if match:
            try:
                return round(float(match.group(1)), 2)
            except ValueError:
                continue
    return None


def compute_today_results(
    state: dict,
    broker_sync: Optional[dict] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Summarize closed-trade P&L for today in SAST, including live Deriv account settlements."""
    today = _sast_date_key(now or utcnow())
    sync = broker_sync if isinstance(broker_sync, dict) else {}
    live_pnls: list[float] = []
    practice_pnls: list[float] = []
    used_deriv_profit_table = False

    if sync.get("profit_table_synced") and not sync.get("account_mode_mismatch"):
        used_deriv_profit_table = True
        for row in sync.get("recent_closed_trades") or []:
            if not isinstance(row, dict):
                continue
            if _sast_date_key(row.get("closed_at")) != today:
                continue
            pnl = parse_event_pnl(row)
            if pnl is not None:
                live_pnls.append(pnl)

    history = state.get("trade_history") or []
    practice_types = {"AUTO_CLOSE", "PAPER_CLOSE", "REBALANCE_CLOSE"}
    for entry in history:
        if not isinstance(entry, dict) or _sast_date_key(entry.get("timestamp")) != today:
            continue
        etype = str(entry.get("type") or "").upper()
        if etype in practice_types:
            pnl = parse_event_pnl(entry)
            if pnl is not None:
                practice_pnls.append(pnl)
        elif etype == "LIVE_SETTLED" and not used_deriv_profit_table:
            pnl = parse_event_pnl(entry)
            if pnl is not None:
                live_pnls.append(pnl)

    if not used_deriv_profit_table and not live_pnls:
        auto = state.get("auto_trader") or {}
        for row in auto.get("closed_trades") or []:
            if not isinstance(row, dict):
                continue
            if str(row.get("mode") or "").strip().lower() != "live":
                continue
            if _sast_date_key(row.get("closed_at")) != today:
                continue
            pnl = parse_event_pnl(row)
            if pnl is not None:
                live_pnls.append(pnl)

    all_pnls = live_pnls + practice_pnls
    gained = round(sum(p for p in all_pnls if p > 0), 2)
    lost = round(abs(sum(p for p in all_pnls if p < 0)), 2)
    return {
        "date_sast": today,
        "gained": gained,
        "lost": lost,
        "net": round(gained - lost, 2),
        "wins": sum(1 for p in all_pnls if p > 0),
        "losses": sum(1 for p in all_pnls if p < 0),
        "closed": len(all_pnls),
        "live_closed": len(live_pnls),
        "practice_closed": len(practice_pnls),
        "source": "deriv_live" if used_deriv_profit_table else "local",
        "account_id": str(sync.get("account_id") or ""),
        "account_type": str(sync.get("account_type") or ""),
        "currency": str(sync.get("currency") or "USD"),
    }


def compute_analytics(
    state: dict,
    broker_sync: Optional[dict] = None,
) -> dict:
    """Compute per-symbol and per-hour (SAST) performance analytics from live Deriv + local closed trades."""
    sync = broker_sync if isinstance(broker_sync, dict) else {}
    records: list[dict] = []
    used_deriv = False
    if sync.get("profit_table_synced") and not sync.get("account_mode_mismatch"):
        used_deriv = True
        for row in sync.get("recent_closed_trades") or []:
            if not isinstance(row, dict):
                continue
            pnl = parse_event_pnl(row)
            if pnl is None:
                continue
            records.append(
                {
                    "symbol": str(row.get("symbol") or "UNKNOWN"),
                    "closed_at": str(row.get("closed_at") or ""),
                    "pnl": pnl,
                    "mode": "live",
                }
            )
    if not used_deriv:
        auto = state.get("auto_trader") or {}
        for row in auto.get("closed_trades") or []:
            if not isinstance(row, dict):
                continue
            pnl = parse_event_pnl(row)
            if pnl is None:
                continue
            records.append(
                {
                    "symbol": str(row.get("symbol") or "UNKNOWN"),
                    "closed_at": str(row.get("closed_at") or ""),
                    "pnl": pnl,
                    "mode": str(row.get("mode") or "paper"),
                }
            )
        if not records:
            closed_types = {"LIVE_SETTLED", "AUTO_CLOSE", "PAPER_CLOSE", "REBALANCE_CLOSE"}
            for entry in state.get("trade_history") or []:
                if not isinstance(entry, dict) or str(entry.get("type") or "").upper() not in closed_types:
                    continue
                pnl = parse_event_pnl(entry)
                if pnl is None:
                    continue
                records.append(
                    {
                        "symbol": str(entry.get("symbol") or "UNKNOWN"),
                        "closed_at": str(entry.get("timestamp") or ""),
                        "pnl": pnl,
                        "mode": "live" if entry.get("type") == "LIVE_SETTLED" else "paper",
                    }
                )

    by_symbol: dict[str, dict] = {}
    by_hour: dict[int, dict] = {}
    pnls: list[float] = []
    for rec in records:
        pnl = float(rec["pnl"])
        pnls.append(pnl)
        sym = rec["symbol"]
        srow = by_symbol.setdefault(
            sym,
            {"symbol": sym, "mt5_symbol": mt5_symbol_name(sym), "trades": 0, "wins": 0, "losses": 0, "gained": 0.0, "lost": 0.0, "net": 0.0},
        )
        srow["trades"] += 1
        srow["net"] = round(srow["net"] + pnl, 2)
        if pnl > 0:
            srow["wins"] += 1
            srow["gained"] = round(srow["gained"] + pnl, 2)
        elif pnl < 0:
            srow["losses"] += 1
            srow["lost"] = round(srow["lost"] + abs(pnl), 2)

        raw_ts = rec.get("closed_at")
        if raw_ts:
            try:
                dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                h = dt.astimezone(SAST_TZ).hour
                hrow = by_hour.setdefault(
                    h,
                    {"hour_sast": h, "label": f"{h:02d}:00", "trades": 0, "wins": 0, "losses": 0, "net": 0.0},
                )
                hrow["trades"] += 1
                hrow["net"] = round(hrow["net"] + pnl, 2)
                if pnl > 0:
                    hrow["wins"] += 1
                elif pnl < 0:
                    hrow["losses"] += 1
            except ValueError:
                pass

    symbol_list = []
    for srow in by_symbol.values():
        srow["win_rate"] = round(srow["wins"] / srow["trades"], 4) if srow["trades"] else 0.0
        srow["profit_factor"] = round(srow["gained"] / srow["lost"], 2) if srow["lost"] > 0 else (99.0 if srow["gained"] > 0 else 0.0)
        srow["avg_win"] = round(srow["gained"] / srow["wins"], 2) if srow["wins"] else 0.0
        srow["avg_loss"] = round(srow["lost"] / srow["losses"], 2) if srow["losses"] else 0.0
        symbol_list.append(srow)
    symbol_list.sort(key=lambda r: r["net"], reverse=True)

    hour_list = sorted(by_hour.values(), key=lambda r: r["hour_sast"])
    for hrow in hour_list:
        hrow["win_rate"] = round(hrow["wins"] / hrow["trades"], 4) if hrow["trades"] else 0.0

    gained = round(sum(p for p in pnls if p > 0), 2)
    lost = round(abs(sum(p for p in pnls if p < 0)), 2)
    wins = sum(1 for p in pnls if p > 0)
    losses = sum(1 for p in pnls if p < 0)
    total = len(pnls)
    best_hour = max(hour_list, key=lambda r: (r["net"], r["win_rate"])) if hour_list else None
    worst_hour = min(hour_list, key=lambda r: (r["net"], r["win_rate"])) if hour_list else None
    return {
        "source": "deriv_live" if used_deriv else "local",
        "account_id": str(sync.get("account_id") or ""),
        "trades": total,
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / total, 4) if total else None,
        "gained": gained,
        "lost": lost,
        "net": round(gained - lost, 2),
        "profit_factor": round(gained / lost, 2) if lost > 0 else (99.0 if gained > 0 else 0.0),
        "avg_win": round(gained / wins, 2) if wins else 0.0,
        "avg_loss": round(lost / losses, 2) if losses else 0.0,
        "best_trade": round(max(pnls), 2) if pnls else 0.0,
        "worst_trade": round(min(pnls), 2) if pnls else 0.0,
        "by_symbol": symbol_list,
        "by_hour_sast": hour_list,
        "best_hour_sast": best_hour,
        "worst_hour_sast": worst_hour,
    }


def bootstrap_payload(state: dict) -> dict:
    settings = state.get("settings", {})
    state["portfolio"] = refresh_portfolio_prices(state.get("portfolio", []), settings)
    market = market_view(settings)
    total_exposure, current_weights = summarize_positions(
        state.get("portfolio", []),
        settings.get("rebalance_key_mode", "asset_class"),
    )
    ensure_balance_sync(settings)
    auto = state.get("auto_trader") or default_auto_state()
    starting_balance = float(settings.get("paper_starting_balance", 10000.0) or 10000.0)
    realized_pnl = round(
        sum(
            float(row.get("pnl") or 0.0)
            for row in auto.get("closed_trades", [])
            if str(row.get("mode") or "paper").strip().lower() != "live"
        ),
        2,
    )
    unrealized_pnl = round(
        sum(
            paper_pnl(position, float(position.get("current_price") or position["entry_price"]))
            for position in state.get("portfolio", [])
        ),
        2,
    )
    broker_sync = BALANCE_SYNC.get_status(settings, state.get("last_broker_status"))
    return {
        "settings": public_settings(settings),
        "market": market,
        "signals": [row for row in market if row["decision"] != "HOLD"],
        "portfolio": state.get("portfolio", []),
        "trade_history": state.get("trade_history", [])[:20],
        "rules": RULES,
        "rebalance_plan": build_rebalance_plan(state),
        "last_backtest": state.get("last_backtest"),
        "last_broker_status": state.get("last_broker_status"),
        "broker_sync": broker_sync,
        "today_results": compute_today_results(state, broker_sync),
        "analytics": compute_analytics(state, broker_sync),
        "last_scan": state.get("last_scan"),
        "auto_trader": auto,
        "auto_performance": performance(auto.get("closed_trades") or []),
        "symbols": normalize_symbols(settings.get("symbols", [])),
        "setup": setup_status(settings, market),
        "stats": {
            "market_count": len(market),
            "signal_count": count_open_signals(market),
            "open_positions": len(state.get("portfolio", [])),
            "total_exposure": round(total_exposure, 2),
            "paper_starting_balance": round(starting_balance, 2),
            "paper_realized_pnl": realized_pnl,
            "paper_unrealized_pnl": unrealized_pnl,
            "paper_equity": round(starting_balance + realized_pnl + unrealized_pnl, 2),
            "current_weights": {key: round(value, 4) for key, value in current_weights.items()},
        },
    }


AUTO_NUMBER_SETTINGS = (
    ("daily_profit_target", 0.0, 0.0, 1e9),
    ("daily_loss_limit", 0.0, 0.0, 1e9),
    ("auto_scan_interval_seconds", 300, 30, 3600),
    ("auto_hold_minutes", 25, 1, 1440),
    ("auto_paper_exposure", 100.0, 1.0, 1e9),
    ("paper_starting_balance", 10000.0, 1.0, 1e9),
    ("max_trades_per_day", 0, 0, 1000),
    ("max_loss_streak", 0, 0, 100),
    ("loss_cooldown_minutes", 0, 0, 1440),
    ("trading_hours_start", 0, 0, 23),
    ("trading_hours_end", 0, 0, 24),
    ("early_take_profit_pct", 50.0, 0.0, 500.0),
    ("early_stop_loss_pct", 50.0, 0.0, 100.0),
    ("spike_grab_min_profit_pct", 25.0, 1.0, 500.0),
    ("trailing_arm_pct", 30.0, 1.0, 500.0),
    ("trailing_pullback_pct", 12.0, 1.0, 200.0),
    ("max_positions_per_symbol", 1, 1, 10),
    ("scale_in_min_profit_pct", 20.0, 0.0, 500.0),
    ("scale_in_cooldown_minutes", 5, 0, 1440),
    ("guardian_check_interval_seconds", 10, 5, 60),
    ("max_flips_per_day", 3, 0, 50),
    ("dynamic_stake_pct", 2.0, 0.1, 25.0),
    ("dynamic_stake_min", 0.50, 0.35, 1000.0),
    ("dynamic_stake_max", 5.0, 0.35, 10000.0),
    ("scalp_duration", 30, 1, 1440),
    ("scalp_take_profit_pct", 30.0, 0.0, 500.0),
    ("mtf_granularity", 900, 60, 86400),
    ("market_close_hour_utc", 21, 0, 23),
    ("deriv_multiplier", 100, 1, 2000),
    ("breakeven_arm_pct", 0.0, 0.0, 200.0),
    ("symbol_loss_cooldown_minutes", 0, 0, 1440),
    ("daily_profit_ratchet_arm", 0.0, 0.0, 1e9),
    ("daily_profit_ratchet_keep_pct", 50.0, 10.0, 95.0),
)

AUTO_BOOL_SETTINGS = (
    ("active_exit_enabled", False),
    ("spike_grab_enabled", True),
    ("trailing_profit_enabled", True),
    ("reversal_exit_enabled", True),
    ("stop_and_reverse_enabled", False),
    ("dynamic_stake_enabled", False),
    ("anchor_scalp_enabled", False),
    ("mtf_confirm_enabled", False),
    ("auto_clamp_duration_enabled", False),
    ("structure_exit_enabled", False),
    ("auto_flatten_before_close_enabled", False),
    ("daily_profit_ratchet_enabled", False),
)


def normalize_auto_settings(payload: dict, current: dict) -> dict:
    direction = str(payload.get("trade_direction", current.get("trade_direction", "both")) or "both").strip().lower()
    cleaned: dict[str, object] = {"trade_direction": direction if direction in {"both", "buy", "sell"} else "both"}
    for key, default, low, high in AUTO_NUMBER_SETTINGS:
        try:
            value = float(payload.get(key, current.get(key, default)))
        except (TypeError, ValueError):
            value = float(current.get(key, default))
        value = max(low, min(high, value))
        cleaned[key] = int(value) if isinstance(default, int) else round(value, 2)
    for key, default in AUTO_BOOL_SETTINGS:
        cleaned[key] = bool(payload.get(key, current.get(key, default)))
    scalp_unit = str(payload.get("scalp_duration_unit", current.get("scalp_duration_unit", "m")) or "m").strip().lower()
    cleaned["scalp_duration_unit"] = scalp_unit if scalp_unit in {"t", "s", "m", "h", "d"} else "m"
    cmode = str(payload.get("deriv_contract_mode", current.get("deriv_contract_mode", "rise_fall")) or "rise_fall").strip().lower()
    cleaned["deriv_contract_mode"] = cmode if cmode in {"rise_fall", "multiplier"} else "rise_fall"
    return cleaned


def normalize_settings(payload: dict, current: dict) -> dict:
    merged = {**current, **runtime_setting_overrides()}
    merged["paper_trading_enabled"] = bool(
        payload.get("paper_trading_enabled", current.get("paper_trading_enabled", True))
    )
    merged["live_trading_enabled"] = bool(
        payload.get("live_trading_enabled", current.get("live_trading_enabled", False))
    )
    provider = str(payload.get("broker_provider", current.get("broker_provider", "deriv")) or "").strip().lower()
    merged["broker_provider"] = provider if provider in {"deriv", "binance"} else "deriv"
    for field in ("binance_api_key", "binance_api_secret"):
        incoming = str(payload.get(field) or "").strip()
        if payload.get("clear_binance_keys"):
            merged[field] = ""
        elif incoming:
            merged[field] = incoming
        else:
            merged[field] = str(current.get(field) or "").strip()
    merged["binance_testnet"] = bool(payload.get("binance_testnet", current.get("binance_testnet", True)))
    merged["binance_mainnet_url"] = https_url(
        payload.get("binance_mainnet_url", current.get("binance_mainnet_url")), "https://api.binance.com"
    )
    merged["deriv_app_id"] = str(payload_value(payload, "deriv_app_id", current, merged, "") or "").strip()
    incoming_token = str(payload.get("deriv_token") or "").strip()
    if payload.get("clear_deriv_token"):
        merged["deriv_token"] = ""
    elif incoming_token:
        merged["deriv_token"] = incoming_token
    else:
        merged["deriv_token"] = str(merged.get("deriv_token") or current.get("deriv_token") or "").strip()
    merged["deriv_api_url"] = str(
        payload_value(payload, "deriv_api_url", current, merged, DEFAULT_DERIV_API_URL)
        or DEFAULT_DERIV_API_URL
    ).strip()
    merged["deriv_ws_url"] = str(
        payload_value(payload, "deriv_ws_url", current, merged, DEFAULT_DERIV_WS_URL)
        or DEFAULT_DERIV_WS_URL
    ).strip()
    previous_mode = str(current.get("deriv_options_account_mode") or "demo").strip().lower()
    previous_account_id = str(current.get("deriv_options_account_id") or "").strip()
    account_mode = str(payload_value(payload, "deriv_options_account_mode", current, merged, "demo")).strip().lower()
    merged["deriv_options_account_mode"] = account_mode if account_mode in {"demo", "real"} else "demo"
    candidate_account_id = str(
        payload_value(payload, "deriv_options_account_id", current, merged, "") or ""
    ).strip()
    inferred_type = DerivCommunityClient.infer_account_type_from_id(candidate_account_id)
    if (
        merged["deriv_options_account_mode"] != previous_mode
        and (not candidate_account_id or candidate_account_id == previous_account_id)
    ):
        candidate_account_id = ""
    elif inferred_type and inferred_type != merged["deriv_options_account_mode"]:
        candidate_account_id = ""
    merged["deriv_options_account_id"] = candidate_account_id
    risk = str(payload.get("risk_profile", current.get("risk_profile", "balanced"))).strip().lower()
    merged["risk_profile"] = risk if risk in {"conservative", "balanced", "aggressive"} else "balanced"
    try:
        merged["max_open_positions"] = max(
            1,
            min(int(payload.get("max_open_positions", current.get("max_open_positions", 6))), 20),
        )
    except Exception:
        merged["max_open_positions"] = current.get("max_open_positions", 6)
    merged["live_trade_stake"] = sanitize_live_amount(
        payload.get("live_trade_stake", current.get("live_trade_stake", 1.0)),
        current.get("live_trade_stake", 1.0),
    )
    merged["live_trade_currency"] = sanitize_currency(
        payload.get("live_trade_currency", current.get("live_trade_currency", "USD")),
        "USD",
    )
    merged["live_trade_duration"] = sanitize_duration(
        payload.get("live_trade_duration", current.get("live_trade_duration", 5)),
        current.get("live_trade_duration", 5),
    )
    merged["live_trade_duration_unit"] = sanitize_duration_unit(
        payload.get("live_trade_duration_unit", current.get("live_trade_duration_unit", "t")),
        current.get("live_trade_duration_unit", "t"),
    )
    merged["rebalance_enabled"] = bool(payload.get("rebalance_enabled", current.get("rebalance_enabled", True)))
    merged["rebalance_key_mode"] = normalize_key_mode(
        payload.get("rebalance_key_mode", current.get("rebalance_key_mode", "asset_class"))
    )
    try:
        tolerance = float(payload.get("rebalance_tolerance", current.get("rebalance_tolerance", 0.08)))
    except Exception:
        tolerance = current.get("rebalance_tolerance", 0.08)
    merged["rebalance_tolerance"] = max(0.0, min(tolerance, 0.50))
    source = str(payload.get("market_source", current.get("market_source", "deriv")) or "deriv").strip().lower()
    merged["market_source"] = source if source in {"deriv", "replay", "binance"} else "deriv"
    merged["binance_data_url"] = https_url(
        payload.get("binance_data_url", current.get("binance_data_url")), "https://data-api.binance.vision"
    )
    merged["market_replay_file"] = str(
        payload.get("market_replay_file", current.get("market_replay_file", "")) or ""
    ).strip()
    try:
        merged["market_granularity"] = validate_granularity(
            payload.get("market_granularity", current.get("market_granularity", DEFAULT_GRANULARITY))
        )
    except MarketDataError:
        merged["market_granularity"] = current.get("market_granularity", DEFAULT_GRANULARITY)
    try:
        merged["market_candle_count"] = max(
            60,
            min(
                int(payload.get("market_candle_count", current.get("market_candle_count", 200))),
                5000,
            ),
        )
    except Exception:
        merged["market_candle_count"] = current.get("market_candle_count", 200)
    merged.update(normalize_auto_settings(payload, current))
    merged["symbols"] = normalize_symbols(payload.get("symbols", current.get("symbols", [])))
    merged["market_snapshots"] = normalize_market_snapshots(
        payload.get("market_snapshots", current.get("market_snapshots", [])),
        symbol_map_from_settings(merged),
    )
    merged["target_allocations"] = normalize_target_allocations(
        payload.get("target_allocations", current.get("target_allocations", DEFAULT_TARGET_ALLOCATIONS)),
        merged["rebalance_key_mode"],
    )
    return merged


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "service": "fx-scalper-community", "broker_provider": "deriv"})


@app.get("/api/auth/status")
def auth_status():
    user = AUTH.verify_token(_extract_session_token())
    enabled = AUTH.is_enabled()
    return jsonify(
        {
            "enabled": enabled,
            "has_users": AUTH.has_users(),
            "authenticated": bool(user) or not enabled,
            "signed_in": bool(user),
            "user": user,
            "api_key_required": bool(os.getenv("COMMUNITY_API_KEY", "").strip()),
        }
    )


@app.post("/api/auth/setup")
def auth_setup():
    payload = json_payload()
    try:
        result = AUTH.create_initial_user(payload.get("username", ""), payload.get("password", ""))
    except AuthError as exc:
        return error_response(str(exc), exc.status_code)
    resp = jsonify(
        {
            "ok": True,
            "message": "Admin account created and signed in.",
            "user": {"username": result["username"], "role": result["role"]},
            "token": result["token"],
        }
    )
    return _set_session_cookie(resp, result["token"])


@app.post("/api/auth/login")
def auth_login():
    payload = json_payload()
    client_ip = str(request.headers.get("X-Forwarded-For") or request.remote_addr or "local").split(",")[0].strip()
    try:
        result = AUTH.authenticate(payload.get("username", ""), payload.get("password", ""), client_key=client_ip)
    except AuthError as exc:
        return error_response(str(exc), exc.status_code)
    resp = jsonify(
        {
            "ok": True,
            "message": "Signed in successfully.",
            "user": {"username": result["username"], "role": result["role"]},
            "token": result["token"],
        }
    )
    return _set_session_cookie(resp, result["token"])


@app.post("/api/auth/logout")
def auth_logout():
    resp = jsonify({"ok": True, "message": "Signed out."})
    resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return resp


@app.post("/api/auth/password")
def auth_change_password():
    user = getattr(g, "auth_user", None) or AUTH.verify_token(_extract_session_token())
    if not user:
        return error_response("Sign in before changing your password.", 401)
    payload = json_payload()
    try:
        result = AUTH.change_password(
            user["username"],
            payload.get("current_password", ""),
            payload.get("new_password", ""),
        )
    except AuthError as exc:
        return error_response(str(exc), exc.status_code)
    resp = jsonify(
        {
            "ok": True,
            "message": "Password updated. Other sessions have been signed out.",
            "user": {"username": result["username"], "role": result["role"]},
            "token": result["token"],
        }
    )
    return _set_session_cookie(resp, result["token"])


@app.get("/api/bootstrap")
def bootstrap():
    return jsonify(bootstrap_payload(load_state()))


@app.get("/suggestions")
@app.get("/api/public/suggestions-page")
def public_suggestions_page():
    """Read-only share view. Trading controls and private broker data are intentionally absent."""
    return render_template("suggestions.html")


@app.get("/api/public/signals")
def public_signals():
    """Return only the fields needed by the public, read-only suggestions page."""
    state = load_state()
    market = market_view(state.get("settings", {}))
    signals = []
    public_fields = (
        "symbol", "mt5_symbol", "asset_class", "decision", "price", "regime", "stop_loss",
        "take_profit", "risk_reward_ratio", "reason", "trade_plan",
        "stop_losses", "take_profits", "mt5_entries",
        "exit_recommendation_basis", "adx", "signal_strength", "auto_trade",
    )
    for row in market:
        if row.get("decision") == "HOLD":
            continue
        signals.append({key: row.get(key) for key in public_fields})
    last_scan = state.get("last_scan") or {}
    response = jsonify(
        {
            "generated_at": utc_now_iso(),
            "last_updated": last_scan.get("finished_at") or last_scan.get("started_at"),
            "signals": signals,
            "signal_count": len(signals),
            "disclaimer": "Market suggestions are informational, not financial advice. Verify every trade before acting.",
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/rules")
def rules():
    return jsonify({"rules": RULES})


@app.get("/api/analytics")
def analytics_route():
    state = load_state()
    broker_sync = BALANCE_SYNC.get_status(state.get("settings"), state.get("last_broker_status"))
    return jsonify(
        {
            "analytics": compute_analytics(state, broker_sync),
            "today_results": compute_today_results(state, broker_sync),
        }
    )


@app.post("/api/scan")
def market_scan():
    state = load_state()
    report = run_market_scan(state)
    save_state(state)
    settings = state.get("settings", {})
    market = market_view(settings)
    signals = [row for row in market if row["decision"] != "HOLD"]
    scanned = int(report.get("scanned") or 0)
    return (
        jsonify(
            {
                "ok": bool(scanned),
                "message": (
                    f"Scanned {scanned} symbol(s) from {report.get('source')}."
                    if scanned
                    else "Scan produced no snapshots. Check last_scan.errors for detail."
                ),
                "scan": report,
                "market": market,
                "signals": signals,
                "stats": {
                    "market_count": len(market),
                    "signal_count": len(signals),
                },
            }
        ),
        200 if scanned else 400,
    )


@app.post("/api/config")
def update_config():
    state = load_state()
    previous = dict(state.get("settings", {}))
    updated = normalize_settings(json_payload(), previous)
    state["settings"] = updated
    broker_keys = (
        "broker_provider",
        "deriv_app_id",
        "deriv_token",
        "deriv_api_url",
        "deriv_ws_url",
        "deriv_options_account_mode",
        "deriv_options_account_id",
    )
    if any(previous.get(key) != updated.get(key) for key in broker_keys):
        last_status = state.get("last_broker_status")
        if isinstance(last_status, dict):
            last_type = str(last_status.get("account_type") or "").strip().lower()
            if (
                previous.get("broker_provider") != updated.get("broker_provider")
                or previous.get("deriv_token") != updated.get("deriv_token")
                or previous.get("deriv_options_account_mode") != updated.get("deriv_options_account_mode")
                or (last_type in {"demo", "real"} and last_type != updated.get("deriv_options_account_mode"))
            ):
                state["last_broker_status"] = None
        BALANCE_SYNC.reset()
        ensure_balance_sync(updated)
    save_state(state)
    return jsonify(
        {
            "message": "Settings updated",
            "settings": public_settings(state["settings"]),
            "broker_sync": BALANCE_SYNC.get_status(state["settings"], state.get("last_broker_status")),
        }
    )


@app.get("/api/broker/status")
def broker_status():
    state = load_state()
    settings = state.get("settings", {})
    ensure_balance_sync(settings)
    return jsonify(
        {
            "status": state.get("last_broker_status"),
            "broker_sync": BALANCE_SYNC.get_status(settings, state.get("last_broker_status")),
            "setup": setup_status(settings, market_view(settings)),
        }
    )


@app.get("/api/broker/balance")
def broker_balance():
    state = load_state()
    settings = state.get("settings", {})
    ensure_balance_sync(settings)
    return jsonify(
        {
            "broker_sync": BALANCE_SYNC.get_status(settings, state.get("last_broker_status")),
            "status": state.get("last_broker_status"),
        }
    )


@app.post("/api/broker/balance/refresh")
def broker_balance_refresh():
    state = load_state()
    settings = state.get("settings", {})
    if settings.get("broker_provider", "deriv") != "deriv":
        return error_response("Real-time balance refresh is only available for Deriv accounts.", 400)
    try:
        snapshot = BALANCE_SYNC.refresh_now(settings, source="refresh")
        status = sync_broker_snapshot(
            state,
            snapshot,
            message="Deriv account balance refreshed.",
            source="refresh",
        )
        ensure_balance_sync(state["settings"])
        save_state(state)
        return jsonify(
            {
                "ok": True,
                "message": status["message"],
                "status": status,
                "broker_sync": BALANCE_SYNC.get_status(state["settings"], status),
            }
        )
    except DerivServiceError as exc:
        return jsonify(
            {
                "ok": False,
                "error": str(exc),
                "message": str(exc),
                "broker_sync": BALANCE_SYNC.get_status(settings, state.get("last_broker_status")),
            }
        ), 400


def binance_broker_test(state: dict) -> dict:
    try:
        broker = live_broker_from_settings(state["settings"])
        account = broker.account()
        balances = [row for row in account.get("balances", []) if float(row.get("free") or 0) > 0]
        network = "testnet" if broker.testnet else "MAINNET"
        status = {"ok": True, "connected": True, "broker": "binance", "network": network,
                  "message": f"Binance {network} connection verified ({len(balances)} funded assets).",
                  "can_trade": bool(account.get("canTrade"))}
    except BrokerError as exc:
        status = {"ok": False, "connected": False, "broker": "binance", "message": str(exc)}
    status = record_broker_status(state, status)
    save_state(state)
    return {"ok": status["ok"], "message": status["message"], "status": status}


@app.post("/api/broker/test")
def broker_test():
    state = load_state()
    settings = state.get("settings", {})
    if settings.get("broker_provider") == "binance":
        return jsonify(binance_broker_test(state))
    if not str(settings.get("deriv_app_id") or "").strip() or not str(settings.get("deriv_token") or "").strip():
        status = record_broker_status(
            state,
            {
                "ok": False,
                "connected": False,
                "message": "Add a Deriv app ID and API token before testing the broker connection.",
                "token_mode": "pat" if str(settings.get("deriv_token") or "").strip().startswith("pat_") else "legacy",
            },
        )
        save_state(state)
        return jsonify({"ok": False, "message": status["message"], "status": status})
    client = deriv_client_from_settings(settings)
    try:
        snapshot = client.connect()
        active_symbols = client.get_active_symbols()
        try:
            pt_rows = client.get_profit_table(limit=50)
            snapshot["recent_closed_trades"] = normalize_profit_table_rows(
                pt_rows,
                account_id=str(snapshot.get("account_id") or snapshot.get("loginid") or ""),
                account_type=str(snapshot.get("account_type") or ""),
                currency=str(snapshot.get("currency") or "USD"),
            )
        except Exception:
            pass
        status = sync_broker_snapshot(
            state,
            snapshot,
            message="Deriv connection verified successfully.",
            source="broker_test",
            extra={"active_symbol_count": len(active_symbols)},
        )
        ensure_balance_sync(state["settings"])
        save_state(state)
        return jsonify(
            {
                "ok": True,
                "message": status["message"],
                "status": status,
                "broker_sync": BALANCE_SYNC.get_status(state["settings"], status),
            }
        )
    except DerivServiceError as exc:
        status = record_broker_status(
            state,
            {
                "ok": False,
                "connected": False,
                "message": str(exc),
                "app_id": client.app_id,
                "token_mode": client.token_mode,
                "options_account_mode": settings.get("deriv_options_account_mode", "demo"),
            },
        )
        save_state(state)
        return jsonify({"ok": False, "message": str(exc), "status": status})
    finally:
        client.close()


@app.post("/api/paper-trades/open")
def paper_trade_open():
    state = load_state()
    payload = json_payload()
    settings = state.get("settings", {})
    symbol_map = symbol_map_from_settings(settings)
    market_map = {row["symbol"]: row for row in configured_market_snapshots(settings)}
    if not settings.get("paper_trading_enabled", True):
        return error_response("Paper trading is disabled in settings.", 400)
    symbol = str(payload.get("symbol") or "").strip()
    side = sanitize_trade_side(payload.get("side"), "BUY")
    try:
        exposure = float(payload.get("exposure") or 0)
        price = float(payload.get("price") or 0)
    except Exception:
        return error_response("Exposure and price must be numeric.")
    if not symbol or side not in {"BUY", "SELL"} or exposure <= 0 or price <= 0:
        return error_response("Invalid paper trade payload.")
    if len(state.get("portfolio", [])) >= int(settings.get("max_open_positions", 6)):
        return error_response("Max open positions reached.")
    meta = symbol_map.get(symbol)
    if not meta:
        return error_response("Unknown symbol. Add it in settings before opening a paper trade.")
    latest_market = market_map.get(symbol)
    position = {
        "id": f"pos-{uuid4().hex[:8]}",
        "symbol": symbol,
        "asset_class": meta["asset_class"],
        "side": side,
        "exposure": round(exposure, 2),
        "entry_price": round(price, 5),
        "current_price": round(float((latest_market or {}).get("price") or price), 5),
        "opened_at": utc_now_iso(),
    }
    state.setdefault("portfolio", []).append(position)
    record_event(
        state,
        {
            "timestamp": utc_now_iso(),
            "type": "OPEN",
            "symbol": symbol,
            "side": side,
            "exposure": position["exposure"],
            "note": "Paper trade opened from community dashboard.",
        },
    )
    save_state(state)
    return jsonify({"message": "Paper trade opened", "position": position})


def binance_live_open(state: dict, symbol: str, side: str, amount: float):
    broker = None
    try:
        broker = live_broker_from_settings(state["settings"])
        trade = broker.open_trade(symbol=symbol, side=side, amount=amount)
    except BrokerError as exc:
        auto_event(state, "LIVE_ERROR", symbol, side, amount, str(exc))
        save_state(state)
        return error_response(str(exc), 400)
    finally:
        if broker is not None:
            broker.close()
    state["auto_trader"]["pending_live"].append(
        {"ref": trade["ref"], "symbol": symbol, "side": side, "stake": trade["price"],
         "opened_at": utc_now_iso(), "position": trade["position"]}
    )
    network = "testnet" if broker.testnet else "MAINNET"
    auto_event(state, "LIVE_OPEN", symbol, side, trade["price"],
               f"Binance {network} buy {trade['position']['qty']} @ {trade['position']['avg_price']}.")
    save_state(state)
    return jsonify({"message": f"Binance {network} buy filled.", "trade": trade})


def sync_open_live_positions(state: dict, broker) -> int:
    """Recover open contracts from the broker (e.g. after a redeploy wiped local state)."""
    if not hasattr(broker, "open_contracts"):
        return 0
    recovered = broker.open_contracts() or []
    pending = state["auto_trader"].setdefault("pending_live", [])
    known = {str(item.get("ref")) for item in pending}
    added = 0
    for row in recovered:
        ref = str(row.get("ref") or "").strip()
        if not ref or ref in known:
            continue
        pending.append(row)
        known.add(ref)
        added += 1
    if added:
        auto_event(
            state,
            "LIVE_SYNC",
            note=f"Recovered {added} open contract{'s' if added != 1 else ''} from {broker.name}.",
        )
    return added


@app.post("/api/live-positions/sync")
def live_positions_sync():
    state = load_state()
    broker = None
    try:
        broker = live_broker_from_settings(state["settings"])
        added = sync_open_live_positions(state, broker)
        # Immediately refresh live unrealized P&L for all tracked contracts
        for item in state["auto_trader"].get("pending_live", []):
            try:
                status = broker.trade_status(item["ref"])
                if not status.get("settled"):
                    item["is_valid_to_sell"] = bool(status.get("is_valid_to_sell"))
                    update_peak_profit(item, status.get("unrealized_profit"))
            except BrokerError:
                pass
    except BrokerError as exc:
        return error_response(str(exc), 400)
    finally:
        if broker is not None:
            broker.close()
    save_state(state)
    count = len(state["auto_trader"].get("pending_live", []))
    return jsonify({
        "message": f"Synced with broker: {added} recovered, {count} open total.",
        "added": added,
        "auto_trader": state["auto_trader"],
    })


@app.post("/api/live-positions/<ref>/close")
def live_position_close(ref: str):
    state = load_state()
    auto = state["auto_trader"]
    item = next((row for row in auto["pending_live"] if str(row.get("ref")) == ref), None)
    if item is None:
        return error_response("No open live position with that reference.", 404)
    broker = None
    refreshed = None
    try:
        broker = live_broker_from_settings(state["settings"])
        if getattr(broker, "settles_itself", True):
            result = broker.sell_early(ref, stake=float(item.get("stake") or 0.0))
        else:
            result = broker.close_trade(item.get("position") or {})
        if hasattr(broker, "refresh_balance"):
            try:
                refreshed = broker.refresh_balance(source="manual_close")
            except BrokerError:
                refreshed = None
    except BrokerError as exc:
        return error_response(str(exc), 400)
    finally:
        if broker is not None:
            broker.close()
    auto["pending_live"] = [row for row in auto["pending_live"] if row is not item]
    record_close(auto, state["settings"], symbol=item["symbol"], side=item["side"],
                 pnl=result["profit"], now=utcnow(), mode="live")
    auto_event(state, "LIVE_SETTLED", item["symbol"], item["side"], item["stake"],
               f"Contract {ref} closed early manually {float(result['profit']):+.2f}."
               if not item.get("position")
               else f"Position {ref} closed manually {float(result['profit']):+.2f}.")
    if isinstance(refreshed, dict):
        sync_broker_snapshot(
            state,
            refreshed,
            message="Deriv balance refreshed after manual early exit.",
            source="manual_close",
        )
    save_state(state)
    return jsonify({"message": "Position closed.", "result": result, "auto_trader": auto})


@app.post("/api/live-trades/open")
def live_trade_open():
    state = load_state()
    settings = state.get("settings", {})
    payload = json_payload()
    if not settings.get("live_trading_enabled", False):
        return error_response("Live trading is disabled in settings.", 400)
    symbol = str(payload.get("symbol") or "").strip()
    side = sanitize_trade_side(payload.get("side"), "BUY")
    symbol_map = symbol_map_from_settings(settings)
    if symbol not in symbol_map:
        return error_response("Unknown symbol. Add it in settings before placing a live trade.", 400)
    amount = sanitize_live_amount(
        payload.get("amount", settings.get("live_trade_stake", 1.0)),
        settings.get("live_trade_stake", 1.0),
    )
    duration = sanitize_duration(
        payload.get("duration", settings.get("live_trade_duration", 5)),
        settings.get("live_trade_duration", 5),
    )
    duration_unit = sanitize_duration_unit(
        payload.get("duration_unit", settings.get("live_trade_duration_unit", "t")),
        settings.get("live_trade_duration_unit", "t"),
    )
    currency = sanitize_currency(
        payload.get("currency", settings.get("live_trade_currency", "USD")),
        settings.get("live_trade_currency", "USD"),
    )
    if settings.get("broker_provider") == "binance":
        return binance_live_open(state, symbol, side, amount)
    contract_type = sanitize_live_contract_type(payload.get("contract_type"), side)
    client = deriv_client_from_settings(settings)
    try:
        snapshot = client.connect()
        proposal = client.propose(
            symbol=symbol,
            contract_type=contract_type,
            amount=amount,
            duration=duration,
            duration_unit=duration_unit,
            currency=currency,
        )
        proposal_id = str(proposal.get("id") or proposal.get("proposal_id") or "").strip()
        if not proposal_id:
            raise DerivServiceError("Deriv did not return a proposal ID for this trade.")
        ask_price = sanitize_live_amount(proposal.get("ask_price", amount), amount)
        buy = client.buy(proposal_id, ask_price)
        try:
            post_buy_snapshot = client.refresh_account_snapshot(update_source="purchase")
        except DerivServiceError:
            post_buy_snapshot = dict(snapshot)
            if buy.get("balance_after") is not None:
                post_buy_snapshot["balance"] = float(buy["balance_after"])
                post_buy_snapshot["balance_synced"] = True
                post_buy_snapshot["balance_synced_at"] = utc_now_iso()
            post_buy_snapshot["update_source"] = "purchase"
        status = sync_broker_snapshot(
            state,
            post_buy_snapshot,
            message="Deriv live trade submitted successfully.",
            source="purchase",
        )
        ensure_balance_sync(state["settings"])
        account_id = post_buy_snapshot.get("account_id") or post_buy_snapshot.get("loginid") or ""
        account_type = post_buy_snapshot.get("account_type") or ""
        account_tag = f" Account {account_id} ({account_type})." if account_id else ""
        record_event(
            state,
            {
                "timestamp": utc_now_iso(),
                "type": "LIVE_OPEN",
                "symbol": symbol,
                "side": side,
                "exposure": amount,
                "note": (
                    f"Live {contract_type} submitted via Deriv community flow. "
                    f"Contract {buy.get('contract_id') or buy.get('transaction_id') or 'pending'}."
                    f"{account_tag}"
                ),
            },
        )
        save_state(state)
        return jsonify(
            {
                "message": "Live trade submitted",
                "status": status,
                "broker_sync": BALANCE_SYNC.get_status(state["settings"], status),
                "proposal": proposal,
                "buy": buy,
                "request": {
                    "symbol": symbol,
                    "side": side,
                    "contract_type": contract_type,
                    "amount": amount,
                    "currency": currency,
                    "duration": duration,
                    "duration_unit": duration_unit,
                },
            }
        )
    except DerivServiceError as exc:
        status = record_broker_status(
            state,
            {
                "ok": False,
                "connected": False,
                "message": str(exc),
                "app_id": client.app_id,
                "token_mode": client.token_mode,
                "options_account_mode": settings.get("deriv_options_account_mode", "demo"),
            },
        )
        record_event(
            state,
            {
                "timestamp": utc_now_iso(),
                "type": "LIVE_ERROR",
                "symbol": symbol,
                "side": side,
                "exposure": amount,
                "note": str(exc),
            },
        )
        save_state(state)
        return jsonify({"error": str(exc), "status": status}), 400
    finally:
        client.close()


@app.post("/api/paper-trades/rebalance")
def paper_trade_rebalance():
    state = load_state()
    if not state.get("settings", {}).get("rebalance_enabled", True):
        return error_response("Rebalancing is disabled in settings.", 400)
    plan = build_rebalance_plan(state)
    prices = {row["symbol"]: float(row["price"]) for row in configured_market_snapshots(state["settings"])}
    closed = []
    for action in plan["actions"]:
        if action["action"] != "CLOSE_POSITION" or not action.get("position_id"):
            continue
        for index, position in enumerate(list(state.get("portfolio", []))):
            if str(position.get("id")) == action["position_id"]:
                close_price = prices.get(position["symbol"], float(position.get("current_price") or position["entry_price"]))
                pnl = paper_pnl(position, close_price)
                state["portfolio"].pop(index)
                if position.get("auto"):
                    record_close(
                        state["auto_trader"], state["settings"], symbol=position["symbol"],
                        side=position["side"], pnl=pnl, now=utcnow(), mode="paper",
                    )
                record_event(
                    state,
                    {
                        "timestamp": utc_now_iso(),
                        "type": "REBALANCE_CLOSE",
                        "symbol": position["symbol"],
                        "side": position["side"],
                        "exposure": position["exposure"],
                        "note": f"{action['reason']} Closed at {close_price}. P&L {pnl:+.2f}.",
                    },
                )
                closed.append(position)
                break
    save_state(state)
    return jsonify({"message": "Rebalance applied", "plan": plan, "closed_positions": closed})


@app.get("/api/journal.csv")
def journal_export():
    state = load_state()
    return Response(
        export_csv(state.get("trade_history", [])),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=trade_log.csv"},
    )


@app.post("/api/backtests/run")
def backtests_run():
    state = load_state()
    state["last_backtest"] = backtest_summary(state, json_payload())
    save_state(state)
    return jsonify({"message": "Backtests completed", "summary": state["last_backtest"]})


AUTO_LOCK = threading.RLock()
_auto_stop = threading.Event()
_auto_thread: Optional[threading.Thread] = None


def auto_event(
    state: dict, kind: str, symbol: str = "", side: str = "", exposure: object = 0.0, note: str = ""
) -> None:
    record_event(
        state,
        {
            "timestamp": utc_now_iso(),
            "type": kind,
            "symbol": symbol,
            "side": side,
            "exposure": round(float(exposure or 0.0), 2),
            "note": note,
        },
    )


def position_status(broker, item: dict, now, hold_minutes: object) -> dict:
    if getattr(broker, "settles_itself", True):
        return broker.trade_status(item["ref"])
    if not due_positions([{**item, "auto": True}], now, hold_minutes):
        return {"settled": False}
    return {"settled": True, **broker.close_trade(item.get("position") or {})}


def _current_live_balance(state: dict) -> Optional[float]:
    sync = BALANCE_SYNC.get_status(state.get("settings"), state.get("last_broker_status"))
    val = sync.get("balance")
    if val is not None:
        try:
            return float(val)
        except (TypeError, ValueError):
            return None
    last_status = state.get("last_broker_status") or {}
    if last_status.get("balance") is not None:
        try:
            return float(last_status["balance"])
        except (TypeError, ValueError):
            return None
    return None


def settle_live_trades(
    state: dict,
    auto: dict,
    broker,
    now,
    market_by_symbol: Optional[dict] = None,
) -> list:
    still_pending = []
    settled_any = False
    flip_signals = []
    settings = state["settings"]
    signals = market_by_symbol or {}
    for item in auto["pending_live"]:
        try:
            status = position_status(broker, item, now, settings.get("auto_hold_minutes", 25))
        except BrokerError as exc:
            auto["last_error"] = str(exc)
            still_pending.append(item)
            continue
        if not status.get("settled"):
            item["is_valid_to_sell"] = bool(status.get("is_valid_to_sell"))
            update_peak_profit(item, status.get("unrealized_profit"))
            signal = signals.get(item["symbol"])
            exit_reason = evaluate_early_exit(item, status, signal, settings, now=now)
            if exit_reason and hasattr(broker, "sell_early"):
                try:
                    sold = broker.sell_early(item["ref"], stake=float(item.get("stake") or 0.0))
                except BrokerError as exc:
                    auto["last_error"] = str(exc)
                    still_pending.append(item)
                    continue
                settled_any = True
                pnl = float(sold["profit"])
                record_close(
                    auto, settings, symbol=item["symbol"], side=item["side"],
                    pnl=pnl, now=now, mode="live",
                )
                auto_event(
                    state, "LIVE_SETTLED", item["symbol"], item["side"], item["stake"],
                    f"Contract {item['ref']} closed early ({exit_reason}) for {pnl:+.2f}.",
                )
                if (
                    exit_reason.startswith("Chart reversed to ")
                    and settings.get("stop_and_reverse_enabled", False)
                    and signal
                ):
                    max_flips = int(settings.get("max_flips_per_day") or 0)
                    flips_today = int(auto.get("flips_today") or 0)
                    if max_flips == 0 or flips_today < max_flips:
                        flip_signals.append({**signal, "_is_flip": True})
                continue
            new_sl = recommended_server_stop_loss(item, settings)
            if new_sl is not None and hasattr(broker, "update_stop_loss"):
                if broker.update_stop_loss(item["ref"], new_sl):
                    item["server_stop_loss"] = new_sl
                    auto_event(
                        state,
                        "LIVE_SL_UPDATE",
                        item["symbol"],
                        item["side"],
                        item["stake"],
                        f"Contract {item['ref']} server Stop Loss tightened to break-even (-{new_sl:.2f}).",
                    )
            still_pending.append(item)
            continue
        settled_any = True
        record_close(
            auto, settings, symbol=item["symbol"], side=item["side"],
            pnl=status["profit"], now=now, mode="live",
        )
        auto_event(
            state, "LIVE_SETTLED", item["symbol"], item["side"], item["stake"],
            f"{'Contract' if getattr(broker, 'settles_itself', True) else 'Position'} {item['ref']} "
            f"settled {float(status['profit']):+.2f}.",
        )
    auto["pending_live"] = still_pending
    if settled_any and hasattr(broker, "refresh_balance"):
        try:
            refreshed = broker.refresh_balance(source="settlement")
            if isinstance(refreshed, dict):
                sync_broker_snapshot(
                    state,
                    refreshed,
                    message="Deriv balance refreshed after contract settlement.",
                    source="settlement",
                )
        except BrokerError as exc:
            auto["last_error"] = str(exc)
    return flip_signals


def close_due_paper_positions(
    state: dict,
    auto: dict,
    now,
    market_by_symbol: Optional[dict] = None,
) -> None:
    settings = state["settings"]
    signals = market_by_symbol or {}
    prices = {row["symbol"]: row["price"] for row in configured_market_snapshots(settings)}
    due_ids = {
        position["id"]
        for position in due_positions(state.get("portfolio", []), now, settings.get("auto_hold_minutes", 25))
    }
    remaining = []
    for position in state.get("portfolio", []):
        if not position.get("auto"):
            remaining.append(position)
            continue
        price = float(prices.get(position["symbol"]) or position["current_price"])
        position["current_price"] = price
        pnl = paper_pnl(position, price)
        update_peak_profit(position, pnl)
        exit_reason = evaluate_early_exit(
            position,
            {"is_valid_to_sell": True, "unrealized_profit": pnl},
            signals.get(position["symbol"]),
            settings,
        )
        if exit_reason or position["id"] in due_ids:
            record_close(
                auto, settings, symbol=position["symbol"], side=position["side"], pnl=pnl, now=now, mode="paper"
            )
            note = (
                f"Closed early at {price} ({exit_reason}). P&L {pnl:+.2f}."
                if exit_reason
                else f"Closed at {price} after the hold time. P&L {pnl:+.2f}."
            )
            auto_event(state, "AUTO_CLOSE", position["symbol"], position["side"], position["exposure"], note)
        else:
            remaining.append(position)
    state["portfolio"] = remaining


def open_paper_auto_trade(state: dict, signal: dict) -> tuple:
    exposure = float(state["settings"].get("auto_paper_exposure", 100.0))
    price = round(float(signal["price"]), 5)
    state.setdefault("portfolio", []).append(
        {
            "id": f"pos-{uuid4().hex[:8]}",
            "symbol": signal["symbol"],
            "asset_class": signal["asset_class"],
            "side": signal["decision"],
            "exposure": round(exposure, 2),
            "entry_price": price,
            "current_price": price,
            "opened_at": utc_now_iso(),
            "auto": True,
        }
    )
    return exposure, f"Auto paper {signal['decision']} at {price}: {signal.get('reason', '')}"


def open_auto_trades(
    state: dict,
    auto: dict,
    broker,
    now,
    market_rows: Optional[list] = None,
    flip_signals: Optional[list] = None,
) -> None:
    settings = state["settings"]
    if auto["mode"] == "paper" and not settings.get("paper_trading_enabled", True):
        return
    held = list(state.get("portfolio", [])) + list(auto.get("pending_live", []))
    rows = market_rows if market_rows is not None else market_view(settings)
    paused_map = dict(auto.get("symbol_paused_until") or {})
    loss_cd_map = dict(auto.get("symbol_loss_cooldown_until") or {})
    merged_pauses = dict(paused_map)
    for sym, until in loss_cd_map.items():
        if sym not in merged_pauses or str(until) > str(merged_pauses[sym]):
            merged_pauses[sym] = until
    picks = pick_entries(rows, held, settings, len(held), now=now, symbol_paused_until=merged_pauses)
    flip_symbols = {sig["symbol"] for sig in (flip_signals or [])}
    # Ensure flip signals are tagged if already in picks, or appended if room permits
    picked_symbols = {sig["symbol"] for sig in picks}
    for sig in (flip_signals or []):
        if sig["symbol"] in picked_symbols:
            for item in picks:
                if item["symbol"] == sig["symbol"]:
                    item["_is_flip"] = True
        elif len(held) + len(picks) < int(settings.get("max_open_positions", 6)):
            picks.append(sig)

    live_balance = _current_live_balance(state) if auto["mode"] == "live" else None
    for signal in picks:
        symbol, side = signal["symbol"], signal["decision"]
        is_flip = bool(signal.get("_is_flip")) or (symbol in flip_symbols)
        if auto["mode"] == "live" and side not in getattr(broker, "sides", {"BUY", "SELL"}):
            allowed = "/".join(sorted(broker.sides))
            auto["paused_reason"] = f"{broker.name} only opens {allowed}; skipped {side} {symbol}."
            continue
        if auto["mode"] == "live":
            stake = resolve_live_stake(settings, live_balance)
            if live_balance is not None and live_balance < stake:
                reason = (
                    f"Insufficient balance ({live_balance:.2f} < {stake:.2f} stake). "
                    "Auto-trading halted until balance is topped up or stake is lowered."
                )
                auto["last_error"] = reason
                if not auto.get("halted_reason"):
                    auto_event(state, "AUTO_HALT", symbol, side, stake, reason)
                auto["halted_reason"] = reason
                break
            anchor_scalp = bool(settings.get("anchor_scalp_enabled", False))
            has_existing_symbol = any(row.get("symbol") == symbol for row in auto.get("pending_live", []))
            role = ("scalp" if has_existing_symbol else "anchor") if anchor_scalp else ""
            req_dur = int(settings.get("scalp_duration", 30)) if role == "scalp" else int(settings.get("live_trade_duration", 5))
            req_unit = str(settings.get("scalp_duration_unit", "m")) if role == "scalp" else str(settings.get("live_trade_duration_unit", "t"))
            is_mult = str(settings.get("deriv_contract_mode") or "rise_fall").lower() == "multiplier"
            if is_mult:
                clamped_dur, clamped_unit, was_clamped = req_dur, req_unit, False
                open_opts = {"contract_mode": "multiplier", "multiplier": int(settings.get("deriv_multiplier", 100))}
            else:
                clamped_dur, clamped_unit, was_clamped = clamp_duration_before_close(req_dur, req_unit, now, settings)
                open_opts = {}
                if role == "scalp" or was_clamped:
                    open_opts = {"duration": clamped_dur, "duration_unit": clamped_unit}
            try:
                trade = broker.open_trade(symbol=symbol, side=side, amount=stake, **open_opts)
            except BrokerError as exc:
                auto["last_error"] = str(exc)
                reopen_iso = parse_market_closed_until(str(exc), now)
                if reopen_iso:
                    paused_map[symbol] = reopen_iso
                    auto["symbol_paused_until"] = paused_map
                if is_mult:
                    context = f"{int(settings.get('deriv_multiplier', 100))}x Multiplier"
                else:
                    duration = settings.get("live_trade_duration", 5)
                    unit = settings.get("live_trade_duration_unit", "t")
                    units = {"t": "ticks", "s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
                    context = f"{duration} {units.get(str(unit), unit)}"
                pause_suffix = f" Paused {symbol} until {reopen_iso}." if reopen_iso else ""
                auto_event(
                    state, "AUTO_ERROR", symbol, side, stake,
                    f"Live trade rejected using {context}: {exc}{pause_suffix}",
                )
                if is_insufficient_balance_error(str(exc)):
                    halt_msg = f"Insufficient balance: {exc}"
                    if not auto.get("halted_reason"):
                        auto_event(state, "AUTO_HALT", symbol, side, stake, halt_msg)
                    auto["halted_reason"] = halt_msg
                    break
                continue
            exposure = trade["price"]
            account_snapshot = trade.get("account") if isinstance(trade.get("account"), dict) else None
            if account_snapshot:
                sync_broker_snapshot(
                    state,
                    account_snapshot,
                    message="Deriv balance refreshed after contract purchase.",
                    source="purchase",
                )
                if account_snapshot.get("balance") is not None:
                    live_balance = float(account_snapshot["balance"])
            auto["pending_live"].append(
                {"ref": trade["ref"], "symbol": symbol, "side": side, "stake": exposure,
                 "opened_at": utc_now_iso(), "position": trade.get("position"), "role": role,
                 "server_stop_loss": trade.get("stop_loss")}
            )
            account_id = (account_snapshot or {}).get("account_id") or (account_snapshot or {}).get("loginid") or ""
            account_type = (account_snapshot or {}).get("account_type") or ""
            account_tag = f" [{account_id} {account_type}]" if account_id else ""
            flip_tag = " [Stop-and-Reverse flip]" if is_flip else ""
            role_tag = f" [{role.title()}]" if role else ""
            clamp_tag = f" [Trimmed to {clamped_dur}{clamped_unit} before close]" if was_clamped else ""
            sl_val = trade.get("stop_loss")
            sl_tag = f" [Server SL -{float(sl_val):.2f}]" if sl_val else ""
            note = (
                f"Live {trade.get('contract_type', '')} via {broker.name}, "
                f"contract {trade['ref'] or 'pending'}.{account_tag}{role_tag}{clamp_tag}{sl_tag}{flip_tag}"
            )
            if is_flip:
                auto["flips_today"] = int(auto.get("flips_today") or 0) + 1
        else:
            exposure, note = open_paper_auto_trade(state, signal)
        auto["trades_today"] = int(auto["trades_today"]) + 1
        auto_event(state, "LIVE_OPEN" if auto["mode"] == "live" else "AUTO_OPEN", symbol, side, exposure, note)
        if blocking_reason(auto, settings, now)[0]:
            break


def auto_trade_tick(now=None) -> dict:
    """One pass of the loop: scan, settle/early-exit, close due paper trades, enforce daily limits, open trades."""
    now = now or utcnow()
    with AUTO_LOCK:
        state = load_state()
        auto = state["auto_trader"]
        if not auto["running"]:
            return auto
        summary = day_summary(auto, now)
        roll_day(auto, now)
        if summary:
            auto_event(state, "DAILY_SUMMARY", note=summary)
        broker = None
        flip_signals = []
        try:
            report = run_market_scan(state)
            if report.get("errors") and not report.get("scanned"):
                auto["last_error"] = report["errors"][0]["error"]
            elif report.get("scanned"):
                auto["last_error"] = ""
            market_rows = market_view(state["settings"])
            market_by_symbol = {row["symbol"]: row for row in market_rows}
            if auto["mode"] == "live":
                broker = live_broker_from_settings(state["settings"])
                flip_signals = settle_live_trades(state, auto, broker, now, market_by_symbol=market_by_symbol)
            close_due_paper_positions(state, auto, now, market_by_symbol=market_by_symbol)
            reason, halt = blocking_reason(auto, state["settings"], now)
            auto["paused_reason"] = "" if halt else reason
            if halt:
                if not auto["halted_reason"]:
                    auto_event(state, "AUTO_HALT", note=reason)
                auto["halted_reason"] = reason
            elif not reason:
                open_auto_trades(state, auto, broker, now, market_rows=market_rows, flip_signals=flip_signals)
        except BrokerError as exc:
            auto["last_error"] = str(exc)
        finally:
            if broker is not None:
                broker.close()
        auto["last_tick"] = utc_now_iso()
        state["auto_trader"] = auto
        save_state(state)
        return auto


def guardian_tick(now=None) -> dict:
    """Fast lightweight check of open live contracts between full candle scans."""
    now = now or utcnow()
    with AUTO_LOCK:
        state = load_state()
        auto = state["auto_trader"]
        settings = state["settings"]
        if (
            not auto.get("running")
            or auto.get("mode") != "live"
            or not auto.get("pending_live")
            or not settings.get("active_exit_enabled", False)
        ):
            return auto
        broker = None
        try:
            market_rows = market_view(settings)
            market_by_symbol = {row["symbol"]: row for row in market_rows}
            broker = live_broker_from_settings(settings)
            before_count = len(auto["pending_live"])
            flip_signals = settle_live_trades(state, auto, broker, now, market_by_symbol=market_by_symbol)
            if len(auto["pending_live"]) < before_count:
                reason, halt = blocking_reason(auto, settings, now)
                auto["paused_reason"] = "" if halt else reason
                if halt:
                    if not auto["halted_reason"]:
                        auto_event(state, "AUTO_HALT", note=reason)
                    auto["halted_reason"] = reason
                elif not reason:
                    open_auto_trades(state, auto, broker, now, market_rows=market_rows, flip_signals=flip_signals)
        except BrokerError as exc:
            auto["last_error"] = str(exc)
        finally:
            if broker is not None:
                broker.close()
        state["auto_trader"] = auto
        save_state(state)
        return auto


def _auto_loop() -> None:
    while True:
        try:
            auto = auto_trade_tick()
            if not auto.get("running"):
                return
            settings = load_state()["settings"]
            interval = int(settings.get("auto_scan_interval_seconds", 300))
            guardian_step = int(settings.get("guardian_check_interval_seconds", 10))
        except Exception:
            app.logger.exception("auto-trader tick failed")
            interval = 60
            guardian_step = 10
            auto = {}
            settings = {}

        remaining = float(interval)
        while remaining > 0:
            use_fast = (
                bool(auto.get("pending_live"))
                and auto.get("mode") == "live"
                and bool(settings.get("active_exit_enabled", False))
                and guardian_step < remaining
            )
            sleep_for = min(remaining, float(guardian_step)) if use_fast else remaining
            if _auto_stop.wait(sleep_for):
                return
            remaining -= sleep_for
            if use_fast and remaining > 0:
                try:
                    auto = guardian_tick()
                    if not auto.get("running"):
                        return
                except Exception:
                    app.logger.exception("guardian tick failed")


def start_auto_thread() -> None:
    global _auto_thread
    if _auto_thread is not None and _auto_thread.is_alive():
        return
    _auto_stop.clear()
    _auto_thread = threading.Thread(target=_auto_loop, name="auto-trader", daemon=True)
    _auto_thread.start()


def stop_auto_thread() -> None:
    _auto_stop.set()


def set_auto_running(running: bool, mode: str = "paper") -> dict:
    with AUTO_LOCK:
        state = load_state()
        auto = state["auto_trader"]
        was_running = bool(auto["running"])
        auto["running"] = running
        if running:
            auto.update(
                {
                    "mode": mode,
                    "started_at": utc_now_iso(),
                    "last_error": "",
                    "halted_reason": "",
                    "paused_reason": "",
                }
            )
            auto_event(state, "AUTO_START", note=f"Auto-trader started in {mode} mode.")
        elif was_running:
            auto_event(state, "AUTO_STOP", note=f"Auto-trader stopped ({auto.get('mode', 'paper')} mode).")
        save_state(state)
        return auto


@app.get("/api/auto")
def auto_status():
    return jsonify(load_state()["auto_trader"])


@app.post("/api/auto/start")
def auto_start():
    payload = json_payload()
    mode = str(payload.get("mode") or "paper").strip().lower()
    settings = load_state()["settings"]
    if mode not in {"paper", "live"}:
        return error_response("mode must be 'paper' or 'live'.")
    if mode == "live" and not settings.get("live_trading_enabled", False):
        return error_response("Enable live trading in settings before starting live auto-trading.")
    mainnet = settings.get("broker_provider") == "binance" and not settings.get("binance_testnet", True)
    if mode == "live" and mainnet and payload.get("confirm_mainnet") is not True:
        return error_response("Binance MAINNET uses real funds: resend with confirm_mainnet=true to start.")
    if mode == "paper" and not settings.get("paper_trading_enabled", True):
        return error_response("Paper trading is disabled in settings.")
    if not normalize_symbols(settings.get("symbols", [])):
        return error_response("Add symbols before starting the auto-trader.")
    auto = set_auto_running(True, mode)
    if not app.config.get("TESTING"):
        start_auto_thread()
    return jsonify({"message": f"Auto-trader started ({mode}).", "auto_trader": auto})


@app.post("/api/auto/stop")
def auto_stop():
    stop_auto_thread()
    return jsonify({"message": "Auto-trader stopped.", "auto_trader": set_auto_running(False)})


@app.post("/api/auto/tick")
def auto_tick():
    return jsonify({"auto_trader": auto_trade_tick()})


@app.get("/api/candles")
def candles_route():
    settings = load_state()["settings"]
    symbol = str(request.args.get("symbol") or "").strip()
    if symbol not in symbol_map_from_settings(settings):
        return error_response("Unknown symbol. Add it in settings first.", 404)
    count = clamp_int(request.args.get("count"), 120, 20, 500)
    try:
        provider = provider_from_settings(settings)
        rows = provider.get_candles(symbol, settings.get("market_granularity", DEFAULT_GRANULARITY), count)
    except MarketDataError as exc:
        return error_response(str(exc), 502)
    return jsonify({"symbol": symbol, "source": provider.name,
                    "candles": [{"epoch": c.epoch, "open": c.open, "high": c.high, "low": c.low, "close": c.close}
                                for c in rows]})


@app.get("/api/journal")
def journal_route():
    limit = clamp_int(request.args.get("limit"), 200, 1, 1000)
    return jsonify({"entries": load_state().get("trade_history", [])[:limit]})


@app.post("/api/demo")
def demo_setup():
    """Point the bot at the bundled replay candles so a fresh install has something to show."""
    state = load_state()
    state["settings"] = normalize_settings(
        {
            "market_source": "replay",
            "market_replay_file": str(DEFAULT_DATA_DIR / "replay_sample.json"),
            "symbols": [{"symbol": "frxEURUSD", "asset_class": "FOREX", "display_name": "EUR/USD (demo)"}],
            "paper_trading_enabled": True,
            "live_trading_enabled": False,
        },
        state["settings"],
    )
    report = run_market_scan(state)
    save_state(state)
    return jsonify({"message": "Demo data loaded: replay candles, paper trading only.", "scan": report})


@app.post("/api/reset")
def reset():
    stop_auto_thread()
    BALANCE_SYNC.reset()
    state = deepcopy(DEFAULT_STATE)
    save_state(state)
    return jsonify({"message": "Community edition state reset", "settings": public_settings(state["settings"])})


if __name__ == "__main__":
    # Never resume trading silently after a restart; the user presses Start again.
    set_auto_running(False)
    ensure_balance_sync(load_state()["settings"])
    app.run(
        host=os.getenv("FLASK_HOST", "127.0.0.1"),
        port=int(os.getenv("FLASK_PORT", "5001")),
        debug=os.getenv("FLASK_DEBUG", "0").strip().lower() in {"1", "true", "yes"},
    )
