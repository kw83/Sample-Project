#!/usr/bin/env python3
"""
Clear all contacts and contact lists from a SurveyMonkey address book via API v3.

Safety features:
  - Runs in DRY-RUN mode by default (no data is deleted unless --execute is passed).
  - Prompts for interactive confirmation before deleting (unless --yes is passed).
  - Supports exporting a JSON backup (--backup) before deleting anything.
  - Fetches contacts across all statuses (active, optout, bounced) so none are missed.
  - Respects SurveyMonkey per-minute and per-day rate limit headers with automatic retries.

Requirements:
  pip install requests

Required SurveyMonkey App Scopes:
  - View Contacts
  - Create/Modify Contacts

Usage examples:
  # 1. Set your OAuth access token (PowerShell):
  $env:SURVEYMONKEY_ACCESS_TOKEN = "your_access_token_here"

  # 2. Dry run (lists counts without deleting anything):
  python clear_surveymonkey_contacts.py

  # 3. Backup and permanently delete all contacts & contact lists:
  python clear_surveymonkey_contacts.py --backup address_book_backup.json --execute

  # 4. Use EU or Canada data center:
  python clear_surveymonkey_contacts.py --region eu --execute
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

REGION_BASE_URLS = {
    "us": "https://api.surveymonkey.com/v3",
    "eu": "https://api.eu.surveymonkey.com/v3",
    "ca": "https://api.surveymonkey.ca/v3",
}

DEFAULT_CONTACT_STATUSES = ("active", "optout", "bounced")
ENV_PATH = Path(__file__).resolve().parent / ".env"


def load_dotenv(path: Path = ENV_PATH) -> None:
    """Load key=value pairs from a local .env file without overriding existing env vars."""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


class SurveyMonkeyAPIError(Exception):
    """Raised when the SurveyMonkey API returns an unrecoverable error."""


class DailyRateLimitExceeded(SurveyMonkeyAPIError):
    """Raised when the app's daily SurveyMonkey API quota is exhausted."""


class SurveyMonkeyClient:
    """Minimal SurveyMonkey API v3 client with pagination and rate-limit handling."""

    def __init__(
        self,
        access_token: str,
        base_url: str = REGION_BASE_URLS["us"],
        timeout: float = 30.0,
        per_page: int = 100,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.per_page = per_page
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
        )

    def _build_url(self, endpoint_or_url: str) -> str:
        if endpoint_or_url.startswith(("http://", "https://")):
            return endpoint_or_url
        return f"{self.base_url}/{endpoint_or_url.lstrip('/')}"

    @staticmethod
    def _parse_int_header(headers: Mapping[str, str], name: str) -> int | None:
        raw = headers.get(name)
        if raw is None:
            return None
        try:
            return int(float(raw))
        except ValueError:
            return None

    def _throttle_if_needed(self, headers: Mapping[str, str]) -> None:
        """Pause proactively when per-minute quota is nearly depleted."""
        minute_remaining = self._parse_int_header(headers, "X-Ratelimit-App-Global-Minute-Remaining")
        if minute_remaining is not None and minute_remaining <= 1:
            reset_seconds = self._parse_int_header(headers, "X-Ratelimit-App-Global-Minute-Reset")
            wait_seconds = max((reset_seconds or 5) + 1, 1)
            print(f"[rate-limit] Per-minute quota nearly reached; pausing {wait_seconds}s...")
            time.sleep(wait_seconds)

    def _request(
        self,
        method: str,
        endpoint_or_url: str,
        params: dict[str, Any] | None = None,
        max_retries: int = 5,
    ) -> requests.Response:
        url = self._build_url(endpoint_or_url)

        for attempt in range(1, max_retries + 1):
            try:
                response = self.session.request(
                    method=method,
                    url=url,
                    params=params,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                if attempt == max_retries:
                    raise SurveyMonkeyAPIError(f"Network error during {method} {url}: {exc}") from exc
                wait_seconds = min(2 ** attempt, 30)
                print(f"[retry {attempt}/{max_retries}] Network error ({exc}); waiting {wait_seconds}s...")
                time.sleep(wait_seconds)
                continue

            if response.status_code == 429:
                day_remaining = self._parse_int_header(response.headers, "X-Ratelimit-App-Global-Day-Remaining")
                if day_remaining is not None and day_remaining <= 0:
                    day_reset = self._parse_int_header(response.headers, "X-Ratelimit-App-Global-Day-Reset")
                    reset_hint = f" Resets in ~{day_reset}s." if day_reset is not None else ""
                    raise DailyRateLimitExceeded(
                        "Daily SurveyMonkey API rate limit reached."
                        f"{reset_hint} Re-run this script after the quota resets to finish deleting remaining records."
                    )

                retry_after = (
                    self._parse_int_header(response.headers, "Retry-After")
                    or self._parse_int_header(response.headers, "X-Ratelimit-App-Global-Minute-Reset")
                    or min(2 ** attempt * 2, 60)
                )
                wait_seconds = max(retry_after + 1, 2)
                if attempt == max_retries:
                    raise SurveyMonkeyAPIError(
                        f"Rate limited (429) on {method} {url} after {max_retries} attempts."
                    )
                print(f"[rate-limit] HTTP 429 on {method} {url}; retrying in {wait_seconds}s...")
                time.sleep(wait_seconds)
                continue

            if response.status_code in (500, 502, 503, 504):
                if attempt == max_retries:
                    raise SurveyMonkeyAPIError(
                        f"Server error HTTP {response.status_code} on {method} {url}: {response.text}"
                    )
                wait_seconds = min(2 ** attempt, 30)
                print(f"[retry {attempt}/{max_retries}] HTTP {response.status_code}; waiting {wait_seconds}s...")
                time.sleep(wait_seconds)
                continue

            if response.status_code in (401, 403):
                raise SurveyMonkeyAPIError(
                    f"Authentication/permission error (HTTP {response.status_code}) on {method} {url}.\n"
                    "Check that:\n"
                    "  1. Your access token is valid.\n"
                    "  2. Your SurveyMonkey app has 'View Contacts' and 'Create/Modify Contacts' scopes.\n"
                    "  3. You selected the right data center (--region us|eu|ca).\n"
                    f"API response: {response.text}"
                )

            self._throttle_if_needed(response.headers)
            return response

        raise SurveyMonkeyAPIError(f"Failed request {method} {url} after {max_retries} attempts.")

    def _paginate(self, endpoint: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Fetch every page from a SurveyMonkey list endpoint."""
        items: list[dict[str, Any]] = []
        next_url: str | None = endpoint
        query_params: dict[str, Any] | None = {"per_page": self.per_page, **(params or {})}

        while next_url:
            response = self._request("GET", next_url, params=query_params)
            if not response.ok:
                raise SurveyMonkeyAPIError(
                    f"Failed to list {next_url} (HTTP {response.status_code}): {response.text}"
                )
            payload = response.json()
            page_items = payload.get("data", [])
            items.extend(page_items)

            next_url = payload.get("links", {}).get("next")
            # links.next already includes query parameters
            query_params = None

        return items

    def get_all_contact_lists(self) -> list[dict[str, Any]]:
        """Retrieve all contact lists in the address book."""
        return self._paginate("/contact_lists")

    def get_all_contacts(
        self,
        statuses: Iterable[str] = DEFAULT_CONTACT_STATUSES,
    ) -> list[dict[str, Any]]:
        """
        Retrieve all contacts across the specified statuses, deduplicated by ID.

        SurveyMonkey's GET /v3/contacts/bulk defaults to status=active and only accepts
        one status per request, so we query each status individually.
        """
        contacts_by_id: dict[str, dict[str, Any]] = {}

        for status in statuses:
            print(f"Fetching contacts with status='{status}'...")
            batch = self._paginate("/contacts/bulk", params={"status": status})

            for contact in batch:
                contact_id = str(contact["id"])
                if contact_id not in contacts_by_id:
                    contact_copy = dict(contact)
                    contact_copy.setdefault("_fetched_status", status)
                    contacts_by_id[contact_id] = contact_copy

        return list(contacts_by_id.values())

    def delete_contact_list(self, contact_list_id: str) -> bool:
        """Delete a single contact list by ID. Returns True if deleted or already absent."""
        response = self._request("DELETE", f"/contact_lists/{contact_list_id}")
        if response.status_code in (200, 204, 404):
            return True
        raise SurveyMonkeyAPIError(
            f"Failed to delete contact list {contact_list_id} (HTTP {response.status_code}): {response.text}"
        )

    def delete_contact(self, contact_id: str) -> bool:
        """Delete a single contact by ID. Returns True if deleted or already absent."""
        response = self._request("DELETE", f"/contacts/{contact_id}")
        if response.status_code in (200, 204, 404):
            return True
        raise SurveyMonkeyAPIError(
            f"Failed to delete contact {contact_id} (HTTP {response.status_code}): {response.text}"
        )


def save_backup(
    backup_path: Path,
    contacts: list[dict[str, Any]],
    contact_lists: list[dict[str, Any]],
) -> None:
    """Write fetched contacts and contact lists to a JSON backup file."""
    backup_data = {
        "exported_at_utc": datetime.now(timezone.utc).isoformat(),
        "contact_list_count": len(contact_lists),
        "contact_count": len(contacts),
        "contact_lists": contact_lists,
        "contacts": contacts,
    }
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path.write_text(json.dumps(backup_data, indent=2), encoding="utf-8")
    print(f"Backup saved to: {backup_path.resolve()}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Clear all contacts and contact lists from a SurveyMonkey address book."
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("SURVEYMONKEY_ACCESS_TOKEN"),
        help="SurveyMonkey OAuth access token (default: SURVEYMONKEY_ACCESS_TOKEN env var).",
    )
    parser.add_argument(
        "--region",
        choices=sorted(REGION_BASE_URLS.keys()),
        default="us",
        help="SurveyMonkey data center region (default: us).",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Optional custom API v3 base URL (overrides --region).",
    )
    parser.add_argument(
        "--statuses",
        nargs="+",
        default=list(DEFAULT_CONTACT_STATUSES),
        help="Contact statuses to query (default: active optout bounced).",
    )
    parser.add_argument(
        "--keep-lists",
        action="store_true",
        help="Delete individual contacts only; keep contact list containers.",
    )
    parser.add_argument(
        "--backup",
        type=Path,
        default=None,
        help="Optional path to save a JSON backup of contacts and lists before deletion.",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually delete records. Without this flag, runs in safe dry-run mode.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip interactive confirmation prompt (only applies with --execute).",
    )
    return parser.parse_args()


def main() -> int:
    load_dotenv()
    args = parse_args()

    if not args.token:
        print(
            "Error: No SurveyMonkey access token provided.\n"
            "Set the SURVEYMONKEY_ACCESS_TOKEN environment variable or pass --token <TOKEN>.",
            file=sys.stderr,
        )
        return 1

    base_url = args.base_url or REGION_BASE_URLS[args.region]
    client = SurveyMonkeyClient(access_token=args.token, base_url=base_url)

    print(f"Connecting to SurveyMonkey API ({base_url})...")

    try:
        contact_lists = [] if args.keep_lists else client.get_all_contact_lists()
        contacts = client.get_all_contacts(statuses=args.statuses)
    except SurveyMonkeyAPIError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print("\n--- Address Book Summary ---")
    print(f"Contact lists found: {len(contact_lists)}" + (" (skipped via --keep-lists)" if args.keep_lists else ""))
    print(f"Contacts found:      {len(contacts)}")

    if args.backup:
        save_backup(args.backup, contacts=contacts, contact_lists=contact_lists)

    if not contact_lists and not contacts:
        print("\nAddress book is already empty. Nothing to delete.")
        return 0

    if not args.execute:
        print("\n[DRY RUN] No records were deleted.")
        print("Re-run with --execute to permanently delete the records listed above.")
        return 0

    if not args.yes:
        print(
            "\nWARNING: This will PERMANENTLY delete "
            f"{len(contacts)} contact(s) and {len(contact_lists)} contact list(s) "
            "from your SurveyMonkey account."
        )
        confirmation = input("Type DELETE to confirm: ").strip()
        if confirmation != "DELETE":
            print("Aborted. No records were deleted.")
            return 0

    deleted_lists = 0
    failed_lists: list[tuple[str, str]] = []
    deleted_contacts = 0
    failed_contacts: list[tuple[str, str]] = []

    try:
        # 1. Delete contact lists
        if contact_lists:
            print(f"\nDeleting {len(contact_lists)} contact list(s)...")
            for idx, contact_list in enumerate(contact_lists, start=1):
                list_id = str(contact_list["id"])
                list_name = contact_list.get("name", "<unnamed>")
                try:
                    client.delete_contact_list(list_id)
                    deleted_lists += 1
                    print(f"  [{idx}/{len(contact_lists)}] Deleted list: {list_name} (ID: {list_id})")
                except DailyRateLimitExceeded:
                    raise
                except SurveyMonkeyAPIError as exc:
                    failed_lists.append((list_id, str(exc)))
                    print(f"  [{idx}/{len(contact_lists)}] FAILED list {list_id}: {exc}", file=sys.stderr)

        # 2. Delete individual contacts
        if contacts:
            print(f"\nDeleting {len(contacts)} contact(s)...")
            for idx, contact in enumerate(contacts, start=1):
                contact_id = str(contact["id"])
                contact_label = contact.get("email") or contact.get("phone_number") or contact_id
                try:
                    client.delete_contact(contact_id)
                    deleted_contacts += 1
                    if idx % 25 == 0 or idx == len(contacts):
                        print(f"  [{idx}/{len(contacts)}] Deleted {deleted_contacts} contact(s)...")
                except DailyRateLimitExceeded:
                    raise
                except SurveyMonkeyAPIError as exc:
                    failed_contacts.append((contact_id, str(exc)))
                    print(
                        f"  [{idx}/{len(contacts)}] FAILED contact {contact_label} (ID: {contact_id}): {exc}",
                        file=sys.stderr,
                    )

    except DailyRateLimitExceeded as exc:
        print(f"\nPaused: {exc}", file=sys.stderr)
        print(f"Progress so far: {deleted_lists}/{len(contact_lists)} lists deleted, "
              f"{deleted_contacts}/{len(contacts)} contacts deleted.")
        return 2

    print("\n--- Deletion Complete ---")
    print(f"Contact lists deleted: {deleted_lists}/{len(contact_lists)}")
    print(f"Contacts deleted:      {deleted_contacts}/{len(contacts)}")

    if failed_lists or failed_contacts:
        print(f"Failures: {len(failed_lists)} list(s), {len(failed_contacts)} contact(s).", file=sys.stderr)
        return 1

    print(
        "\nNote: SurveyMonkey API v3 does not support deleting custom contact field definitions "
        "(column headers). If you have custom contact fields you also want removed, delete them "
        "in the SurveyMonkey UI under Contacts -> Custom Fields."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
