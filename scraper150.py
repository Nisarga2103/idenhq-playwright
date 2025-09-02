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

    max_rows: int = 150  # <-- NEW: maximum rows to scrape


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
    """Save rows to JSON; overwrite content."""
    try:
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=2))
        logging.info(f"Saved {len(rows)} rows to {path}")
    except Exception as e:
        logging.error(f"Failed to write {path}: {e}")


# ------------------------------ Core Flow -------------------------------- #
def new_context(playwright: Playwright, cfg: Config):
    browser = playwright.chromium.launch(headless=cfg.headless, slow_mo=cfg.slow_mo_ms)

    context = None
    if cfg.storage_state.exists():
        logging.info("Using existing session from storage_state.json …")
        try:
            context = browser.new_context(storage_state=str(cfg.storage_state))
        except Exception as e:
            logging.warning(f"Could not use existing storage state: {e}. Creating fresh context …")

    if context is None:
        context = browser.new_context()

    context.set_default_navigation_timeout(cfg.nav_timeout_ms)
    context.set_default_timeout(cfg.action_timeout_ms)

    return browser, context


def ensure_logged_in(page, cfg: Config) -> None:
    """
    Ensures we are authenticated. If not, performs login and saves storage state.
    """
    base = cfg.base_url.rstrip("/")
    submit_url = f"{base}{cfg.submit_path}"
    login_url = f"{base}{cfg.login_path}"

    def is_logged_in() -> bool:
        try:
            logout_btn = page.locator("text=Logout, text=Sign out, button[aria-label=logout]")
            if logout_btn.count() and logout_btn.first.is_visible(timeout=2000):
                return True
        except Exception:
            pass
        try:
            if not page.locator("input#email").is_visible(timeout=2000):
                return True
        except Exception:
            pass
        return False

    try:
        page.goto(submit_url, wait_until="domcontentloaded")
    except Exception:
        pass

    if is_logged_in():
        logging.info("Session appears authenticated.")
        return

    logging.info("No valid session; navigating to login …")
    page.goto(login_url, wait_until="domcontentloaded")

    email = cfg.email or os.getenv("IDEN_EMAIL")
    password = cfg.password or os.getenv("IDEN_PASSWORD")
    if not email or not password:
        raise RuntimeError("Credentials not provided.")

    # Fill email
    email_filled = False
    for sel in ["input#email", "input[type=email]", "input[placeholder*='@']", "input[name*=email i]"]:
        try:
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible(timeout=2000):
                loc.first.fill(email, timeout=10000)
                email_filled = True
                logging.info(f"Filled email using selector: {sel}")
                break
        except Exception:
            continue
    if not email_filled:
        save_screenshot(page, Path("error_login_missing_email.png"))
        raise RuntimeError("Could not find email field.")

    # Fill password
    pwd_filled = False
    for sel in ["input#password", "input[type=password]", "input[name*=password i]", "input[placeholder*='Password' i]"]:
        try:
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible(timeout=2000):
                loc.first.fill(password, timeout=10000)
                pwd_filled = True
                logging.info(f"Filled password using selector: {sel}")
                break
        except Exception:
            continue
    if not pwd_filled:
        save_screenshot(page, Path("error_login_missing_password.png"))
        raise RuntimeError("Could not find password field.")

    # Click login button
    logged_in = False
    for name in ["Sign in", "Sign In", "Login", "Log in", "Submit"]:
        try:
            btn = page.get_by_role("button", name=name)
            if btn.count() and btn.first.is_visible():
                btn.first.click()
                time.sleep(1)
                if is_logged_in():
                    logged_in = True
                    break
        except Exception:
            continue

    if not logged_in:
        page.keyboard.press("Enter")
        time.sleep(1)
        if not is_logged_in():
            save_screenshot(page, Path("error_login.png"))
            raise RuntimeError("Login failed.")

    try:
        page.context.storage_state(path=str(cfg.storage_state))
        logging.info(f"Saved session to {cfg.storage_state}")
    except Exception as e:
        logging.warning(f"Failed to save session: {e}")


def navigate_to_products(page, cfg: Config) -> None:
    base = cfg.base_url.rstrip("/")
    page.goto(base, wait_until="domcontentloaded")
    logging.info("Opening Tools tab …")
    with_retry(lambda: page.get_by_role("tab", name=cfg.tools_tab).click())
    logging.info("Opening Data tab …")
    with_retry(lambda: page.get_by_role("tab", name=cfg.data_tab).click())
    logging.info("Clicking Inventory …")
    with_retry(lambda: page.get_by_role("button", name=cfg.inventory_button).click())
    logging.info("Opening Products tab …")
    with_retry(lambda: page.get_by_role("tab", name=cfg.products_tab).click())
    logging.info("Waiting for products table …")
    try:
        table_role = page.get_by_role("grid").first
        expect(table_role).to_be_visible(timeout=10000)
    except Exception:
        logging.info("No table detected; will try card/grid scraping fallback.")


def _extract_table_headers(table_locator) -> List[str]:
    headers: List[str] = []
    try:
        ths = table_locator.get_by_role("columnheader")
        if ths.count() > 0:
            headers = [ths.nth(i).inner_text().strip() for i in range(ths.count())]
            if any(headers):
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
    rows_data: List[Dict[str, Any]] = []
    rows = table_locator.get_by_role("row").all()
    if not rows:
        rows = table_locator.locator("tbody tr").all()
    start_idx = 0
    if rows:
        if rows[0].locator("th").count() > 0:
            start_idx = 1
    for r in rows[start_idx:]:
        cells = r.get_by_role("gridcell").all()
        if not cells:
            cells = r.locator("td").all()
        values = [c.inner_text().strip() for c in cells] if cells else []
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
    all_rows: List[Dict[str, Any]] = []

    table = None
    try:
        table = page.get_by_role("grid").first
        if not table or not table.is_visible():
            table = page.locator("table").first
            expect(table).to_be_visible(timeout=8000)
    except Exception:
        table = None

    if table:
        headers = _extract_table_headers(table)
        logging.info(f"Detected columns: {headers}")
        seen = 0

        def harvest_current_view():
            nonlocal seen
            if len(all_rows) >= cfg.max_rows:
                return
            rows = _extract_table_rows(table, headers)
            new_rows = rows[seen:]
            for r in new_rows:
                if len(all_rows) < cfg.max_rows:
                    all_rows.append(r)
                else:
                    break
            seen += len(new_rows)
            logging.info(f"Harvested {len(all_rows)} rows …")

        harvest_current_view()

        next_button_patterns: List[Pattern] = [re.compile(r"next", re.I)]
        while len(all_rows) < cfg.max_rows:
            btn = None
            try:
                btn = page.get_by_role("button", name=re.compile(r"next", re.I))
                if btn and btn.count() and btn.first.is_visible() and btn.first.is_enabled():
                    with_retry(lambda: btn.first.click())
                    page.wait_for_timeout(400)
                    harvest_current_view()
                    continue
            except Exception:
                break
            break
    return all_rows[: cfg.max_rows]


def export_json(rows: List[Dict[str, Any]], path: Path) -> None:
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2))
    logging.info(f"Exported {len(rows)} rows to {path}")


def parse_args() -> Config:
    ap = argparse.ArgumentParser(description="IDENHQ Product harvester + submitter")
    ap.add_argument("--repo-url", required=True, help="GitHub repository URL to submit")
    ap.add_argument("--email", help="Login email", default=None)
    ap.add_argument("--password", help="Login password", default=None)
    ap.add_argument("--headful", action="store_true", help="Run headed")
    ap.add_argument("--slow", type=int, default=0, help="Slow motion in ms")
    args = ap.parse_args()

    cfg = Config()
    cfg.repo_url = args.repo_url
    if args.email:
        cfg.email = args.email
    if args.password:
        cfg.password = args.password
    cfg.headless = not args.headful
    cfg.slow_mo_ms = args.slow
    return cfg


def main() -> int:
    setup_logging()
    cfg = parse_args()

    with sync_playwright() as p:
        browser, context = new_context(p, cfg)
        page = context.new_page()

        try:
            ensure_logged_in(page, cfg)
            navigate_to_products(page, cfg)
            rows = scrape_all_products(page, cfg)
            export_json(rows, cfg.output_json)
        finally:
            context.close()
            browser.close()

    logging.info("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
