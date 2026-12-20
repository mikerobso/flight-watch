import json
import os
import platform
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

NTFY_TOPIC = os.environ["NTFY_TOPIC"]
TARGET_PRICE = 2000
MIN_VALID_PRICE = 500
STATE_FILE = Path(__file__).with_name("prices.json")

FLIGHTS = [
    {
        "id": "may20_24",
        "label": "May 20-24 (AC 8674/8673)",
        "url": "https://www.google.com/travel/flights/booking?tfs=CBwQAhpHEgoyMDI3LTA1LTIwIiAKA1JEVRIKMjAyNy0wNS0yMBoDWVVMKgJBQzIEODY3NCgAagcIARIDUkRVcgwIAhIIL20vMDUycDcaRxIKMjAyNy0wNS0yNCIgCgNZVUwSCjIwMjctMDUtMjQaA1JEVSoCQUMyBDg2NzMoAGoMCAISCC9tLzA1MnA3cgcIARIDUkRVQAFAAUgBcAGCAQsI____________AZgBAQ&tfu=EgIIACIA&hl=en&gl=us&curr=USD",
    },
]


def load_state() -> dict:
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n")


def notify(title: str, body: str, url: str, priority: str = "default", tags: str = "airplane"):
    resp = requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=body.encode("utf-8"),
        headers={"Title": title, "Priority": priority, "Click": url, "Tags": tags},
        timeout=10,
    )
    resp.raise_for_status()
    print(f"Sent ntfy alert ({resp.status_code}): {title}")


def fetch_standard_price(url: str, debug: bool = False) -> int | None:
    try:
        with sync_playwright() as p:
            headless = os.environ.get("HEADLESS", "1") != "0"
            browser = p.chromium.launch(
                headless=headless,
                channel="chromium",
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            )
            os_token = (
                "X11; Linux x86_64"
                if platform.system() == "Linux"
                else "Macintosh; Intel Mac OS X 10_15_7"
            )
            context = browser.new_context(
                locale="en-US",
                timezone_id="America/New_York",
                viewport={"width": 1440, "height": 900},
                user_agent=(
                    f"Mozilla/5.0 ({os_token}) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    f"Chrome/{browser.version} Safari/537.36"
                ),
            )
            page = context.new_page()
            page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
            rpc_info = []

            def on_response(resp):
                if "GetBookingResults" in resp.url:
                    try:
                        body_txt = resp.text()
                        rpc_info.append(f"status={resp.status} len={len(body_txt)} has_std={'Standard' in body_txt}")
                    except Exception as ex:
                        rpc_info.append(f"status={resp.status} err={ex}")

            page.on("response", on_response)
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            try:
                page.wait_for_load_state("networkidle", timeout=20000)
            except Exception:
                page.wait_for_timeout(5000)
            final_url = page.url
            text = page.inner_text("body")
            browser.close()
    except Exception as e:
        print(f"Fetch error: {e}")
        return None

    raw_matches = re.findall(r"Standard.{0,140}?\$([\d,]+)", text, re.DOTALL | re.IGNORECASE)
    prices = [int(m.replace(",", "")) for m in raw_matches]
    valid = [price for price in prices if price >= MIN_VALID_PRICE]

    if debug:
        print(f"Final URL: {final_url}")
        print(f"GetBookingResults RPCs: {rpc_info}")
        print(f"Raw matches near 'Standard': {prices} -> Filtered: {valid}")
        if not valid:
            idx = text.lower().find("standard")
            snippet = text[max(0, idx - 100):idx + 300] if idx != -1 else text[:500]
            print(f"DEBUG SNIPPET:\n{snippet}\n---")

    return min(valid) if valid else None


def main():
    debug = "--debug" in sys.argv
    state = load_state()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    for flight in FLIGHTS:
        fid = flight["id"]
        entry = state.get(fid, {"last_price": None, "failures": 0})
        price = fetch_standard_price(flight["url"], debug=debug)

        if price is None:
            entry["failures"] = entry.get("failures", 0) + 1
            print(f"[{now}] {flight['label']}: Parse failed (streak: {entry['failures']})")
            if entry["failures"] == 3:
                notify(
                    title=f"Scraper Warning: {flight['label']}",
                    body="Failed to read Standard fare 3 times in a row.",
                    url=flight["url"],
                    priority="low",
                    tags="warning",
                )
            state[fid] = entry
            continue

        entry["failures"] = 0
        last_price = entry.get("last_price")
        print(f"[{now}] {flight['label']}: ${price} (was: {last_price})")

        if last_price is None:
            notify(
                title=f"Tracking Started: ${price}",
                body=f"{flight['label']} Standard baseline is ${price}. Alerting on all changes.",
                url=flight["url"],
                priority="default",
                tags="airplane",
            )
        elif price != last_price:
            diff = price - last_price
            sign = "+" if diff > 0 else "-"
            direction = "UP" if diff > 0 else "DOWN"
            if price < TARGET_PRICE:
                priority, tags, title = "urgent", "rotating_light,airplane", f"TARGET HIT: ${price} ({sign}${abs(diff)})"
            elif diff < 0:
                priority, tags, title = "high", "chart_with_downwards_trend,airplane", f"Price DROP: ${price} (-${abs(diff)})"
            else:
                priority, tags, title = "default", "chart_with_upwards_trend,airplane", f"Price UP: ${price} (+${abs(diff)})"

            notify(
                title=title,
                body=f"{flight['label']} Standard moved {direction} from ${last_price} to ${price}.",
                url=flight["url"],
                priority=priority,
                tags=tags,
            )

        if price != last_price:
            entry["last_price"] = price
            entry["updated_at"] = now
        state[fid] = entry

    save_state(state)


if __name__ == "__main__":
    main()