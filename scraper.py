#!/usr/bin/env python3
"""
IDENHQ Product Table Harvester + Auto-Submit (Playwright, Python)

Usage:
  python scraper.py --repo-url "https://github.com/you/idenhq-playwright" [--email ...] [--password ...] [--headful] [--slow 200]

This script:
 - Reuses session if storage_state exists, else logs in and saves session.
 - Navigates: Tools -> Data -> Inventory -> Products.
 - Scrapes table or card-based product lists, handling pagination or infinite scroll.
 - Exports results to JSON and submits repo URL on the Submit Script page.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Pattern

from playwright.sync_api import (
    Playwright,
    TimeoutError as PWTimeoutError,
    sync_playwright,
    expect,
)

# ----------------------------- Configuration ----------------------------- #
@dataclass
class Config:
    base_url: str = "https://hiring.idenhq.com"
    login_path: str = "/login"
    submit_path: str = "/instructions"
    storage_state: Path = Path("storage_state.json")
    output_json: Path = Path("products.json")
    headless: bool = True
    slow_mo_ms: int = 0
    nav_timeout_ms: int = 30000
    action_timeout_ms: int = 15000
    repo_url: str = ""
    email: Optional[str] = "s.nisarga@campusuvce.in"
    password: Optional[str] = "3pM035bD"

    tools_tab: str = "Tools"
    data_tab: str = "Data"
    inventory_button: str = "Inventory"
    products_tab: str = "Products"


# ------------------------------ Utilities -------------------------------- #
def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def save_screenshot(page, path: Path) -> None:
    try:
        page.screenshot(path=str(path))
        logging.info(f"Saved screenshot: {path}")
    except Exception as e:
        logging.warning(f"Failed to save screenshot {path}: {e}")


def with_retry(fn, *, retries: int = 2, delay_sec: float = 0.6):
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            return fn()
        except Exception as e:
            last_err = e
            logging.warning(f"Attempt {attempt+1} failed: {e}")
            time.sleep(delay_sec)
    if last_err:
        raise last_err


def save_json_incremental(rows: List[Dict[str, Any]], path: Path) -> None:
    """Save rows to JSON; if file exists, replace content (idempotent save)."""
    try:
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=2))
        logging.info(f"Saved {len(rows)} rows to {path}")
    except Exception as e:
        logging.error(f"Failed to write {path}: {e}")


# ------------------------------ Core Flow -------------------------------- #
def new_context(playwright: Playwright, cfg: Config):
    browser = playwright.chromium.launch(headless=cfg.headless, slow_mo=cfg.slow_mo_ms)

    # Try to reuse session if storage_state exists
    context = None
    if cfg.storage_state.exists():
        logging.info("Using existing session from storage_state.json …")
        try:
            context = browser.new_context(storage_state=str(cfg.storage_state))
        except Exception as e:
            logging.warning(f"Could not use existing storage state: {e}. Creating fresh context …")

    if context is None:
        context = browser.new_context()

    # Be forgiving with timeouts
    context.set_default_navigation_timeout(cfg.nav_timeout_ms)
    context.set_default_timeout(cfg.action_timeout_ms)

    return browser, context


def ensure_logged_in(page, cfg: Config) -> None:
    """
    Ensures we are authenticated. If not, performs login and saves storage state.
    Uses selectors you confirmed: input#email and input#password. Attempts a few fallbacks.
    """
    base = cfg.base_url.rstrip("/")
    submit_url = f"{base}{cfg.submit_path}"
    login_url = f"{base}{cfg.login_path}"

    def is_logged_in() -> bool:
        try:
            # If logout button visible, likely logged in
            logout_btn = page.locator("text=Logout, text=Sign out, button[aria-label=logout]")
            if logout_btn.count() and logout_btn.first.is_visible(timeout=2000):
                return True
        except Exception:
            pass
        try:
            # if no email input visible on page, assume logged in
            if not page.locator("input#email").is_visible(timeout=2000):
                return True
        except Exception:
            pass
        return False

    # Test session by visiting submit page (requires auth)
    try:
        page.goto(submit_url, wait_until="domcontentloaded")
    except Exception:
        # still proceed to login attempt below
        pass

    if is_logged_in():
        logging.info("Session appears authenticated.")
        return

    logging.info("No valid session; navigating to login …")
    page.goto(login_url, wait_until="domcontentloaded")

    # Credentials
    email = cfg.email or os.getenv("IDEN_EMAIL")
    password = cfg.password or os.getenv("IDEN_PASSWORD")
    if not email or not password:
        raise RuntimeError("Credentials not provided. Set IDEN_EMAIL / IDEN_PASSWORD or use --email/--password.")

    # Fill email (we know input#email exists on the page you inspected)
    filled_email = False
    email_selectors = ["input#email", "input[type=email]", "input[placeholder*='@']", "input[name*=email i]"]
    for sel in email_selectors:
        try:
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible(timeout=2000):
                loc.first.fill(email, timeout=10000)
                filled_email = True
                logging.info(f"Filled email using selector: {sel}")
                break
        except Exception:
            continue
    if not filled_email:
        # brute force: fill first visible input
        try:
            inputs = page.locator("input").all()
            if inputs and len(inputs) >= 1:
                inputs[0].fill(email)
                filled_email = True
                logging.info("Filled email using first input fallback.")
        except Exception:
            pass
    if not filled_email:
        save_screenshot(page, Path("error_login_missing_email.png"))
        raise RuntimeError("Could not find the email field on the login page.")

    # Fill password
    filled_pwd = False
    pwd_selectors = ["input#password", "input[type=password]", "input[name*=password i]", "input[placeholder*='Password' i]"]
    for sel in pwd_selectors:
        try:
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible(timeout=2000):
                loc.first.fill(password, timeout=10000)
                filled_pwd = True
                logging.info(f"Filled password using selector: {sel}")
                break
        except Exception:
            continue
    if not filled_pwd:
        # fallback: if there was more than one input, use second input as password
        try:
            inputs = page.locator("input").all()
            if inputs and len(inputs) >= 2:
                inputs[1].fill(password)
                filled_pwd = True
                logging.info("Filled password using second input fallback.")
        except Exception:
            pass
    if not filled_pwd:
        save_screenshot(page, Path("error_login_missing_password.png"))
        raise RuntimeError("Could not find the password field on the login page.")

    # Click submit button. You said the button text is "Sign in" — try that first, then common alternatives.
    logged_in = False
    button_candidates = ["Sign in", "Sign In", "Sign & in", "Login", "Log in", "Submit"]
    for name in button_candidates:
        try:
            btn = page.get_by_role("button", name=name)
            if btn.count() and btn.first.is_visible():
                btn.first.click()
                logging.info(f"Clicked login button: {name}")
                # Wait for page to navigate or for login form to disappear
                try:
                    page.wait_for_url(lambda url: "login" not in url and "signin" not in url, timeout=15000)
                except PWTimeoutError:
                    pass
                # Wait a moment for UI to update
                time.sleep(1.0)
                if is_logged_in():
                    logged_in = True
                    break
        except Exception:
            continue

    if not logged_in:
        # fallback: press Enter
        try:
            page.keyboard.press("Enter")
            try:
                page.wait_for_url(lambda url: "login" not in url, timeout=15000)
            except PWTimeoutError:
                pass
            time.sleep(1.0)
            if is_logged_in():
                logged_in = True
        except Exception:
            pass

    if not logged_in:
        save_screenshot(page, Path("error_login.png"))
        raise RuntimeError("Login failed. Check credentials or button selector.")

    # Save session storage state
    try:
        page.context.storage_state(path=str(cfg.storage_state))
        logging.info(f"Saved session to {cfg.storage_state}")
    except Exception as e:
        logging.warning(f"Failed to save session state: {e}")


def navigate_to_products(page, cfg: Config) -> None:
    """Navigate via the hidden path: Tools → Data → Inventory → Products."""
    base = cfg.base_url.rstrip("/")
    # Start from dashboard/home or a safe page
    page.goto(base, wait_until="domcontentloaded")

    # Click Tools tab
    logging.info("Opening Tools tab …")
    with_retry(lambda: page.get_by_role("tab", name=cfg.tools_tab).click())

    # Then Data (nested tabset)
    logging.info("Opening Data tab …")
    with_retry(lambda: page.get_by_role("tab", name=cfg.data_tab).click())

    # Click Inventory button
    logging.info("Clicking Inventory …")
    with_retry(lambda: page.get_by_role("button", name=cfg.inventory_button).click())

    # Finally select Products tab
    logging.info("Opening Products tab …")
    with_retry(lambda: page.get_by_role("tab", name=cfg.products_tab).click())

    # Wait for the data table or products container
    logging.info("Waiting for products table or grid …")
    try:
        table_role = page.get_by_role("grid").first
        expect(table_role).to_be_visible(timeout=10000)
    except Exception:
        # fallback to a regular table
        try:
            table_el = page.locator("table").first
            expect(table_el).to_be_visible(timeout=15000)
        except Exception:
            # not fatal here; downstream will try card-based scraping
            logging.info("No obvious table detected; will try card/grid scraping fallback.")


def _extract_table_headers(table_locator) -> List[str]:
    headers: List[str] = []
    try:
        ths = table_locator.get_by_role("columnheader")
        if ths.count() > 0:
            headers = [ths.nth(i).inner_text().strip() for i in range(ths.count())]
            if any(h for h in headers):
                return headers
    except Exception:
        pass

    ths = table_locator.locator("thead th")
    count = ths.count()
    if count == 0:
        ths = table_locator.locator("tr:first-child th, tr:first-child td")
        count = ths.count()
    headers = [ths.nth(i).inner_text().strip() for i in range(count)]
    return headers


def _extract_table_rows(table_locator, headers: List[str]) -> List[Dict[str, Any]]:
    """
    Extract table rows into dictionaries keyed by headers.
    Fixed: does NOT access private attributes on Playwright Locator.
    """
    rows_data: List[Dict[str, Any]] = []

    # Prefer ARIA row → gridcell
    rows = []
    try:
        rows = table_locator.get_by_role("row").all()
    except Exception:
        pass

    if not rows or len(rows) <= 1:
        # Fallback to <tbody> rows
        rows = table_locator.locator("tbody tr").all()

    # Determine if first row is header (contains <th> or columnheader role)
    start_idx = 0
    if rows:
        try:
            # if first row has any th, treat it as header row
            if rows[0].locator("th").count() > 0:
                start_idx = 1
            else:
                # or if contains columnheader role
                if rows[0].get_by_role("columnheader").count() > 0:
                    start_idx = 1
        except Exception:
            pass

    for r in rows[start_idx:]:
        # Prefer gridcell role
        cells = []
        try:
            cells = r.get_by_role("gridcell").all()
        except Exception:
            pass
        if not cells:
            cells = r.locator("td").all()

        values = [c.inner_text().strip() for c in cells] if cells else []
        # pad or trim to headers
        if headers:
            if len(values) < len(headers):
                values += [""] * (len(headers) - len(values))
            values = values[: len(headers)]
            row_dict = dict(zip(headers, values))
        else:
            row_dict = {f"col_{i}": v for i, v in enumerate(values)}
        if row_dict:
            rows_data.append(row_dict)

    return rows_data


def scrape_all_products(page, cfg: Config) -> List[Dict[str, Any]]:
    """
    Scrape the entire products table, handling both pagination via Next and infinite scroll / card lists.
    Returns list of dictionaries.
    """
    all_rows: List[Dict[str, Any]] = []

    # Try to identify a table/grid
    table = None
    try:
        table = page.get_by_role("grid").first
        if not table or not table.is_visible():
            table = page.locator("table").first
            expect(table).to_be_visible(timeout=8000)
    except Exception:
        # table not found; will try card-based scraping
        table = None

    if table:
        headers = _extract_table_headers(table)
        logging.info(f"Detected columns: {headers}")

        seen = 0

        def harvest_current_view():
            nonlocal seen
            rows = _extract_table_rows(table, headers)
            # determine new rows from seen
            new_rows = rows[seen:]
            if new_rows:
                all_rows.extend(new_rows)
                seen += len(new_rows)
                logging.info(f"Harvested {len(new_rows)} rows (total {len(all_rows)}) …")

        harvest_current_view()

        # Pagination: try Next buttons (use regex to match varied 'Next' labels)
        next_button_patterns: List[Pattern] = [re.compile(r"next", re.I)]
        paginated = False
        while True:
            btn = None
            try:
                # prefer role=button with regex name
                btn = page.get_by_role("button", name=re.compile(r"next", re.I))
                if not (btn and btn.count()):
                    btn = page.get_by_role("link", name=re.compile(r"next", re.I))
                if not (btn and btn.count()):
                    # fallback to aria-label contains Next
                    cand = page.locator("button[aria-label*='Next'], button[aria-label*='next']")
                    if cand.count():
                        btn = cand.first
                if btn and btn.count() and btn.first.is_visible() and btn.first.is_enabled():
                    # if aria-disabled attribute present, skip
                    aria_disabled = None
                    try:
                        aria_disabled = btn.first.get_attribute("aria-disabled")
                    except Exception:
                        aria_disabled = None
                    if aria_disabled and aria_disabled.lower() in ("true", "1"):
                        break
                    paginated = True
                    with_retry(lambda: btn.first.click())
                    # wait for table to change
                    page.wait_for_timeout(400)
                    harvest_current_view()
                    continue
            except Exception:
                pass
            break

        if paginated:
            return all_rows

        # If not paginated, try infinite scroll inside table container
        logging.info("Trying infinite scroll strategy for table …")
        try:
            container = table.locator("xpath=ancestor-or-self::*[contains(@style,'overflow') or contains(@class,'scroll')][1]")
            if not container or container.count() == 0:
                container = page.locator("[data-testid*='table' i], [class*='Table' i]").first
        except Exception:
            container = None

        last_len = len(all_rows)
        stagnant_rounds = 0
        for _ in range(50):
            try:
                if container and container.count():
                    container.evaluate("el => el.scrollTo(0, el.scrollHeight)")
                else:
                    page.mouse.wheel(0, 20000)
            except Exception:
                try:
                    page.mouse.wheel(0, 20000)
                except Exception:
                    pass
            page.wait_for_timeout(500)
            harvest_current_view()
            if len(all_rows) == last_len:
                stagnant_rounds += 1
                if stagnant_rounds >= 3:
                    break
            else:
                stagnant_rounds = 0
                last_len = len(all_rows)

        return all_rows

    # Fallback: card/grid scraping (non-table product presentation)
    logging.info("No table found — attempting card/grid scraping fallback …")
    seen_texts = set()
    last_count = 0
    for _ in range(120):  # safety cap
        # common card selectors
        card_selectors = [".card", ".product-card", ".MuiCard-root", "[data-testid*='product']", ".item"]
        found_any = False
        for sel in card_selectors:
            try:
                cards = page.locator(sel)
                if cards.count() == 0:
                    continue
                found_any = True
                for i in range(cards.count()):
                    try:
                        card = cards.nth(i)
                        text = card.inner_text().strip()
                        if not text:
                            continue
                        if text not in seen_texts:
                            seen_texts.add(text)
                            all_rows.append({"data": text})
                    except Exception:
                        continue
            except Exception:
                continue

        # attempt to load more
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(700)
        if len(all_rows) == last_count:
            # try clicking "Load more" or "Next" if present
            try:
                load_more = page.get_by_role("button", name=re.compile(r"load more|show more|next", re.I))
                if load_more.count() and load_more.first.is_visible():
                    load_more.first.click()
                    page.wait_for_timeout(600)
            except Exception:
                pass
            # if still no growth, break
            if len(all_rows) == last_count:
                break
        else:
            last_count = len(all_rows)
    return all_rows


def export_json(rows: List[Dict[str, Any]], path: Path) -> None:
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2))
    logging.info(f"Exported {len(rows)} rows to {path}")


def submit_repo_url(page, cfg: Config) -> None:
    base = cfg.base_url.rstrip("/")
    submit_url = f"{base}{cfg.submit_path}"
    logging.info("Navigating to Submit Script page …")
    page.goto(submit_url, wait_until="domcontentloaded")

    # Click nested Submit Script nav link if present
    try:
        nav = page.get_by_role("link", name=re.compile(r"submit script", re.I))
        if nav.count() and nav.first.is_visible():
            nav.first.click()
            page.wait_for_timeout(500)
    except Exception:
        pass

    # Find the input and submit
    input_candidates = [
        lambda: page.get_by_label("GitHub Repository URL"),
        lambda: page.get_by_placeholder("https://github.com/"),
        lambda: page.locator("input[type=url]").first,
        lambda: page.locator("input[name*=repo i]").first,
        lambda: page.locator("input#repo"),
    ]

    filled = False
    for c in input_candidates:
        try:
            loc = c()
            if loc and loc.count() and loc.first.is_visible(timeout=3000):
                loc.first.fill(cfg.repo_url)
                filled = True
                logging.info("Filled repository URL on submit page.")
                break
        except Exception:
            continue

    if not filled:
        logging.warning("Could not find repo input on Submit page — skipping submission.")
        return

    # Click submit button
    for name in ["Submit", "Send", "Save", "Submit Script"]:
        try:
            btn = page.get_by_role("button", name=name)
            if btn.count() and btn.first.is_visible():
                btn.first.click()
                logging.info("Clicked submit button.")
                break
        except Exception:
            continue

    # Wait for possible success toast
    try:
        expect(page.get_by_text("Thank", exact=False)).to_be_visible(timeout=8000)
    except Exception:
        logging.info("Submission may have completed (no explicit success message detected).")


# ------------------------------- Main Entrypoint -------------------------- #
def parse_args() -> Config:
    ap = argparse.ArgumentParser(description="IDENHQ Product harvester + submitter")
    ap.add_argument("--repo-url", required=True, help="GitHub repository URL to submit")
    ap.add_argument("--email", help="Login email (overrides IDEN_EMAIL)", default=None)
    ap.add_argument("--password", help="Login password (overrides IDEN_PASSWORD)", default=None)
    ap.add_argument("--headful", action="store_true", help="Run headed (browser visible)")
    ap.add_argument("--slow", type=int, default=0, help="Slow motion in ms for debugging (e.g., 200)")
    ap.add_argument("--storage", default="storage_state.json", help="Path to storage state JSON")
    ap.add_argument("--out", default="products.json", help="Output JSON path")
    ap.add_argument("--base-url", default="https://hiring.idenhq.com", help="Base URL (override if needed)")
    ap.add_argument("--submit-path", default="/instructions", help="Submit Script page path (override if needed)")
    args = ap.parse_args()

    cfg = Config()
    cfg.repo_url = args.repo_url
    if args.email:
        cfg.email = args.email
    if args.password:
        cfg.password = args.password
    cfg.headless = not args.headful
    cfg.slow_mo_ms = args.slow
    cfg.storage_state = Path(args.storage)
    cfg.output_json = Path(args.out)
    cfg.base_url = args.base_url
    cfg.submit_path = args.submit_path
    return cfg


def main() -> int:
    setup_logging()
    cfg = parse_args()

    with sync_playwright() as p:
        browser, context = new_context(p, cfg)
        page = context.new_page()

        # Attempt login / session
        try:
            ensure_logged_in(page, cfg)
        except Exception as e:
            save_screenshot(page, Path("error_login.png"))
            logging.exception("Login phase failed")
            context.close()
            browser.close()
            return 2

        # Navigate to products
        try:
            navigate_to_products(page, cfg)
        except Exception as e:
            save_screenshot(page, Path("error_nav.png"))
            logging.exception("Navigation to products failed")
            context.close()
            browser.close()
            return 3

        # Scrape
        try:
            rows = scrape_all_products(page, cfg)
            export_json(rows, cfg.output_json)
        except Exception as e:
            save_screenshot(page, Path("error_scrape.png"))
            logging.exception("Scraping failed")
            context.close()
            browser.close()
            return 4

        # Submit repo (non-fatal)
        try:
            if cfg.repo_url:
                submit_repo_url(page, cfg)
        except Exception:
            save_screenshot(page, Path("error_submit.png"))
            logging.exception("Submission step encountered an issue (continuing)")

        # Save session at end
        try:
            context.storage_state(path=str(cfg.storage_state))
            logging.info(f"Updated session saved to {cfg.storage_state}")
        except Exception:
            pass

        context.close()
        browser.close()

    logging.info("All done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
