"""Alert channels: ntfy (free phone push, no account) and Discord webhooks."""

from __future__ import annotations

import requests

from .config import AppConfig, ItemConfig
from .monitor import Candidate

SYMBOLS = {"USD": "$", "GBP": "£", "EUR": "€", "CAD": "C$", "AUD": "A$"}


def money(value: float, currency: str = "USD") -> str:
    sym = SYMBOLS.get(currency)
    return f"{sym}{value:,.2f}" if sym else f"{value:,.2f} {currency}"


def format_candidate(item: ItemConfig, c: Candidate, currency: str) -> tuple[str, str]:
    l = c.listing
    label = "DEAL" if c.kind == "deal" else "CHECK CAREFULLY"
    title = f"{label}: {item.name} at {money(l.total, currency)}"
    if l.shipping:
        price_line = f"{money(l.total, currency)} total ({money(l.price, currency)} + {money(l.shipping, currency)} ship)"
    else:
        price_line = f"{money(l.total, currency)} total" + (" (free ship)" if l.shipping == 0 else "")
    lines = [
        price_line,
        f"{c.pct_below:.0%} below {c.baseline_label} {money(c.baseline, currency)} (robust z {c.z:.1f})",
        l.title,
    ]
    if l.condition:
        lines.append(f"Condition: {l.condition}")
    if l.seller_score is not None:
        pct = f", {l.seller_pct:g}% positive" if l.seller_pct is not None else ""
        lines.append(f"Seller feedback: {l.seller_score}{pct}")
    lines += [f"! {f}" for f in c.flags]
    lines.append(l.url)
    return title, "\n".join(lines)


def should_push(item: ItemConfig, c: Candidate) -> bool:
    return c.kind == "deal" or item.notify_suspicious


def _post(url: str, payload: dict) -> str | None:
    """Send one request. Returns what went wrong, or None."""
    try:
        requests.post(url, json=payload, timeout=15).raise_for_status()
    except requests.RequestException as exc:
        return str(exc)
    return None


def send(cfg: AppConfig, item: ItemConfig, candidates: list[Candidate]) -> tuple[list[str], list[Candidate]]:
    """Push alerts. Returns (error strings, candidates that reached no channel at all) instead of
    raising, so one bad channel never stops a scan. A candidate that got through on one channel
    counts as delivered: sending it again would repeat it there on every scan."""
    errors: list[str] = []
    undelivered: list[Candidate] = []
    channels = bool(cfg.ntfy_topic) + bool(cfg.discord_webhook)
    for c in candidates:
        if not should_push(item, c):
            continue
        title, body = format_candidate(item, c, cfg.currency)
        deal = c.kind == "deal"
        errs = send_message(cfg, title, body, ["moneybag"] if deal else ["warning"], 4 if deal else 3, c.listing.url)
        errors += errs
        if channels and len(errs) == channels:
            undelivered.append(c)
    return errors, undelivered


def send_message(cfg: AppConfig, title: str, body: str, tags: list[str] | None = None, priority: int = 3,
                 click: str | None = None) -> list[str]:
    """One message to every configured channel. Returns error strings, at most one per channel."""
    errors: list[str] = []
    if cfg.ntfy_topic:
        msg = {"topic": cfg.ntfy_topic, "title": title, "message": body, "priority": priority}
        if tags:
            msg["tags"] = tags
        if click:
            msg["click"] = click
        err = _post(cfg.ntfy_server, msg)
        if err:
            errors.append(f"ntfy: {err}")
    if cfg.discord_webhook:
        err = _post(cfg.discord_webhook, {"content": f"**{title}**\n{body}"[:1900]})
        if err:
            errors.append(f"discord: {err}")
    return errors


def send_test(cfg: AppConfig) -> list[str]:
    """One test message to every configured channel."""
    return send_message(cfg, "pricewatch test", "Alerts work. Deals will arrive like this.", ["white_check_mark"], 4)
