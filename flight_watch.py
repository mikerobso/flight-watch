import base64
import json
import os
import platform
import re
import sys
import urllib.parse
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


def parse_tfs_legs(url: str) -> dict:
    """Extract origin, destination, dates, flight numbers, and adult count from a Google Flights tfs URL."""
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    tfs = qs["tfs"][0]
    raw = base64.urlsafe_b64decode(tfs + "=" * (-len(tfs) % 4))
    legs = re.findall(
        rb"([A-Z]{3}).{1,4}(\d{4}-\d{2}-\d{2}).{1,4}([A-Z]{3}).{1,6}AC.{1,4}(\d{3,4})",
        raw,
        re.DOTALL,
    )
    if len(legs) < 2:
        raise ValueError(f"Could not parse round-trip AC legs from tfs URL (found {len(legs)})")
    (org0, dep0, dst0, flt0), (org1, dep1, dst1, flt1) = legs[0], legs[1]
    adults = max(1, raw.count(b"@\x01"))
    return {
        "org0": org0.decode(),
        "dst0": dst0.decode(),
        "dep0": dep0.decode(),
        "flt0": flt0.decode(),
        "org1": org1.decode(),
        "dst1": dst1.decode(),
        "dep1": dep1.decode(),
        "flt1": flt1.decode(),
        "adults": adults,
    }


def _to_ac_date(iso_date: str) -> str:
    yyyy, mm, dd = iso_date.split("-")
    return f"{dd}/{mm}/{yyyy}"


def _find_standard_fare(gql_json: dict, flight_num: str) -> tuple[int, dict] | None:
    recs = (
        gql_json.get("data", {})
        .get("getFlightRecommendations", {})
        .get("responseData", {})
        .get("recommendations", [])
    )
    for idx, rec in enumerate(recs):
        segs = rec.get("boundDetails", {}).get("segments", [])
        if (
            len(segs) == 1
            and str(segs[0].get("flight", {}).get("marketingAirline", {}).get("airlineNumber"))
            == str(flight_num)
        ):
            for cab in rec.get("fareDetails", {}).get("cabin", []):
                if cab.get("cabinCode") == "Y":
                    for offer in cab.get("offers", []):
                        if offer.get("fareFamilyCode") == "STANDARD":
                            return idx, offer["prices"]["priceSummary"]
    return None


def fetch_standard_price(url: str, debug: bool = False) -> int | None:
    try:
        info = parse_tfs_legs(url)
    except Exception as e:
        print(f"URL parse error: {e}")
        return None

    ac_url = (
        "https://www.aircanada.com/booking/us/en/aco/search"
        f"?org0={info['org0']}&dest0={info['dst0']}&orgType0=A&destType0=A"
        f"&departureDate0={_to_ac_date(info['dep0'])}"
        f"&org1={info['org1']}&dest1={info['dst1']}&orgType1=A&destType1=A"
        f"&departureDate1={_to_ac_date(info['dep1'])}"
        f"&adt={info['adults']}&yth=0&chd=0&inf=0&ins=0"
        "&marketCode=TBT&tripType=RoundTrip&isFlexible=false"
    )

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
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

            gql_responses: list[dict] = []

            def on_response(resp):
                if "graphql" in resp.url and resp.status == 200:
                    try:
                        data = resp.json()
                        if "getFlightRecommendations" in (data.get("data") or {}):
                            gql_responses.append(data)
                    except Exception:
                        pass

            page.on("response", on_response)
            page.goto(ac_url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_selector("button[aria-label^='Select Economy seats']", timeout=30000)
            page.wait_for_timeout(1500)

            if not gql_responses:
                if debug:
                    print("No outbound getFlightRecommendations GraphQL response captured")
                browser.close()
                return None

            out_match = _find_standard_fare(gql_responses[-1], info["flt0"])
            if not out_match:
                if debug:
                    print(f"Outbound AC {info['flt0']} Standard fare not found")
                browser.close()
                return None
            out_idx, out_summary = out_match

            # Click Economy column for the matching outbound flight, then Standard
            econ_btns = page.locator("button[aria-label^='Select Economy seats']")
            btn_idx = out_idx if out_idx < econ_btns.count() else 0
            econ_btns.nth(btn_idx).click()
            page.wait_for_selector("button[aria-label^='Select Economy Standard']", timeout=10000)
            page.locator("button[aria-label^='Select Economy Standard']").first.click()

            # Air Canada may show a Flex upsell dialog; confirm "Continue with Standard"
            try:
                keep_std = page.locator("button:has-text('Continue with Standard')").first
                keep_std.wait_for(state="visible", timeout=5000)
                keep_std.click()
            except Exception:
                pass

            # Wait for the inbound getFlightRecommendations GraphQL response
            before_count = len(gql_responses)
            for _ in range(30):
                if len(gql_responses) > before_count:
                    break
                page.wait_for_timeout(500)

            if len(gql_responses) <= before_count:
                if debug:
                    print(f"No inbound GraphQL response captured (URL: {page.url})")
                browser.close()
                return None

            ret_match = _find_standard_fare(gql_responses[-1], info["flt1"])
            browser.close()
    except Exception as e:
        print(f"Fetch error: {e}")
        return None

    if not ret_match:
        if debug:
            print(f"Return AC {info['flt1']} Standard fare not found")
        return None

    _, ret_summary = ret_match
    total = round(out_summary["totalFareAllPax"] + ret_summary["totalFareAllPax"])

    if debug:
        print(
            f"Air Canada Economy Standard ({info['adults']} pax): "
            f"AC {info['flt0']} ${out_summary['totalFareAllPax']:.2f} + "
            f"AC {info['flt1']} ${ret_summary['totalFareAllPax']:.2f} = ${total}"
        )

    return total if total >= MIN_VALID_PRICE else None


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
