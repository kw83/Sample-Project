#!/usr/bin/env python3
"""
Clear all contacts and contact lists from a SurveyMonkey address book via API v3.

Safety features:
  - Runs in DRY-RUN mode by default (no data is deleted unless --execute is passed).
  - Prompts for interactive confirmation before deleting (unless --yes is passed).
  - Operates in batches of 1,000 records at a time by default (--batch-size) instead of
    fetching the entire address book up front.
  - Supports exporting per-batch JSON backups (--backup) right before each batch is deleted.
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

  # 3. Backup and permanently delete all contacts & contact lists in batches of 1,000:
  python clear_surveymonkey_contacts.py --backup address_book_backup.json --execute

  # 4. Process only a single batch of 1,000 records:
  python clear_surveymonkey_contacts.py --batch-size 1000 --max-batches 1 --execute

  # 5. Use EU or Canada data center:
  python clear_surveymonkey_contacts.py --region eu --execute
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from collections.abc import Iterable, Iterator, Mapping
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
DEFAULT_BATCH_SIZE = 1000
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
        for batch in self._iter_batches(endpoint, batch_size=self.per_page, params=params):
            items.extend(batch)
        return items

    def _iter_batches(
        self,
        endpoint: str,
        batch_size: int = DEFAULT_BATCH_SIZE,
        params: dict[str, Any] | None = None,
    ) -> Iterator[list[dict[str, Any]]]:
        """Yield consecutive batches of up to `batch_size` items across all pages (non-mutating)."""
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")

        buffer: list[dict[str, Any]] = []
        next_url: str | None = endpoint
        request_per_page = min(self.per_page, batch_size)
        query_params: dict[str, Any] | None = {"per_page": request_per_page, **(params or {})}

        while next_url:
            response = self._request("GET", next_url, params=query_params)
            if not response.ok:
                raise SurveyMonkeyAPIError(
                    f"Failed to list {next_url} (HTTP {response.status_code}): {response.text}"
                )
            payload = response.json()
            page_items = payload.get("data", [])
            if not page_items:
                break

            for item in page_items:
                buffer.append(item)
                if len(buffer) >= batch_size:
                    yield buffer
                    buffer = []

            next_url = payload.get("links", {}).get("next")
            # links.next already includes query parameters
            query_params = None

        if buffer:
            yield buffer

    def _fetch_batch(
        self,
        endpoint: str,
        batch_size: int = DEFAULT_BATCH_SIZE,
        params: dict[str, Any] | None = None,
        exclude_ids: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """
        Fetch up to `batch_size` items starting from page 1, skipping any IDs in `exclude_ids`.

        Returns `(items, exhausted)` where `exhausted` is True when the endpoint has no
        remaining unfetched pages/items beyond what was returned.
        """
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")

        items: list[dict[str, Any]] = []
        seen_ids: set[str] = set(exclude_ids or ())
        next_url: str | None = endpoint
        request_per_page = self.per_page if exclude_ids else min(self.per_page, batch_size)
        query_params: dict[str, Any] | None = {
            "page": 1,
            "per_page": request_per_page,
            **(params or {}),
        }
        exhausted = False

        while next_url and len(items) < batch_size:
            response = self._request("GET", next_url, params=query_params)
            if not response.ok:
                raise SurveyMonkeyAPIError(
                    f"Failed to list {next_url} (HTTP {response.status_code}): {response.text}"
                )
            payload = response.json()
            page_items = payload.get("data", [])
            payload_next_url = payload.get("links", {}).get("next")

            if not page_items:
                exhausted = True
                break

            for idx, item in enumerate(page_items):
                item_id = str(item["id"])
                if item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                items.append(item)
                if len(items) >= batch_size:
                    if idx == len(page_items) - 1 and not payload_next_url:
                        exhausted = True
                    break
            else:
                if not payload_next_url:
                    exhausted = True

            next_url = payload_next_url
            # links.next already includes query parameters
            query_params = None

        return items, exhausted

    def get_contact_list_count(self) -> int:
        """Return the total number of contact lists reported by the API."""
        response = self._request("GET", "/contact_lists", params={"page": 1, "per_page": 1})
        if not response.ok:
            raise SurveyMonkeyAPIError(
                f"Failed to count contact lists (HTTP {response.status_code}): {response.text}"
            )
        payload = response.json()
        return int(payload.get("total", len(payload.get("data", []))))

    def get_contact_count(self, status: str) -> int:
        """Return the total number of contacts for a given status reported by the API."""
        response = self._request(
            "GET",
            "/contacts/bulk",
            params={"status": status, "page": 1, "per_page": 1},
        )
        if not response.ok:
            raise SurveyMonkeyAPIError(
                f"Failed to count contacts with status='{status}' "
                f"(HTTP {response.status_code}): {response.text}"
            )
        payload = response.json()
        return int(payload.get("total", len(payload.get("data", []))))

    def get_contact_lists_batch(
        self,
        batch_size: int = DEFAULT_BATCH_SIZE,
        exclude_ids: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Fetch up to `batch_size` contact lists starting from page 1."""
        return self._fetch_batch("/contact_lists", batch_size=batch_size, exclude_ids=exclude_ids)

    def get_contacts_batch(
        self,
        statuses: Iterable[str] = DEFAULT_CONTACT_STATUSES,
        batch_size: int = DEFAULT_BATCH_SIZE,
        exclude_ids: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """
        Fetch up to `batch_size` contacts starting from page 1 across the given statuses,
        deduplicated by ID and skipping any IDs in `exclude_ids`.

        SurveyMonkey's GET /v3/contacts/bulk defaults to status=active and only accepts
        one status per request, so we query each status individually.

        Returns `(contacts, remaining_statuses)` where `remaining_statuses` omits any
        status whose final page has been completely consumed.
        """
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")

        batch: list[dict[str, Any]] = []
        seen_ids: set[str] = set(exclude_ids or ())
        status_list = list(statuses)
        remaining_statuses: list[str] = []

        for idx, status in enumerate(status_list):
            needed = batch_size - len(batch)
            if needed <= 0:
                remaining_statuses.extend(status_list[idx:])
                break

            status_items, exhausted = self._fetch_batch(
                "/contacts/bulk",
                batch_size=needed,
                params={"status": status},
                exclude_ids=seen_ids,
            )
            for contact in status_items:
                contact_id = str(contact["id"])
                seen_ids.add(contact_id)
                contact_copy = dict(contact)
                contact_copy.setdefault("_fetched_status", status)
                batch.append(contact_copy)

            if not exhausted:
                remaining_statuses.append(status)

        return batch, remaining_statuses

    def iter_contact_list_batches(
        self,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> Iterator[list[dict[str, Any]]]:
        """Yield all contact lists in non-mutating batches of up to `batch_size`."""
        yield from self._iter_batches("/contact_lists", batch_size=batch_size)

    def iter_contact_batches(
        self,
        statuses: Iterable[str] = DEFAULT_CONTACT_STATUSES,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> Iterator[list[dict[str, Any]]]:
        """Yield deduplicated contacts across statuses in non-mutating batches of up to `batch_size`."""
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")

        seen_ids: set[str] = set()
        buffer: list[dict[str, Any]] = []

        for status in statuses:
            print(f"Fetching contacts with status='{status}'...")
            for page_batch in self._iter_batches(
                "/contacts/bulk",
                batch_size=batch_size,
                params={"status": status},
            ):
                for contact in page_batch:
                    contact_id = str(contact["id"])
                    if contact_id in seen_ids:
                        continue
                    seen_ids.add(contact_id)
                    contact_copy = dict(contact)
                    contact_copy.setdefault("_fetched_status", status)
                    buffer.append(contact_copy)
                    if len(buffer) >= batch_size:
                        yield buffer
                        buffer = []

        if buffer:
            yield buffer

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
        contacts: list[dict[str, Any]] = []
        for batch in self.iter_contact_batches(statuses=statuses, batch_size=DEFAULT_BATCH_SIZE):
            contacts.extend(batch)
        return contacts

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


def build_batch_backup_path(base_path: Path, kind: str, batch_number: int) -> Path:
    """Build a per-batch backup file path such as 'backup_contacts_batch_001.json'."""
    suffix = base_path.suffix or ".json"
    stem = base_path.stem if base_path.suffix else base_path.name
    return base_path.with_name(f"{stem}_{kind}_batch_{batch_number:03d}{suffix}")


def save_backup(
    backup_path: Path,
    contacts: list[dict[str, Any]],
    contact_lists: list[dict[str, Any]],
    batch_number: int | None = None,
) -> None:
    """Write fetched contacts and contact lists to a JSON backup file."""
    backup_data: dict[str, Any] = {
        "exported_at_utc": datetime.now(timezone.utc).isoformat(),
        "contact_list_count": len(contact_lists),
        "contact_count": len(contacts),
        "contact_lists": contact_lists,
        "contacts": contacts,
    }
    if batch_number is not None:
        backup_data["batch_number"] = batch_number
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path.write_text(json.dumps(backup_data, indent=2), encoding="utf-8")
    print(f"Backup saved to: {backup_path.resolve()}")


def positive_int(value: str) -> int:
    """Argparse type validator for strictly positive integers."""
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Expected a positive integer, got: {value!r}") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError(f"Expected a positive integer (>= 1), got: {parsed}")
    return parsed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Clear all contacts and contact lists from a SurveyMonkey address book in batches."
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
        "--batch-size",
        type=positive_int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Number of records to fetch and process per batch (default: {DEFAULT_BATCH_SIZE}).",
    )
    parser.add_argument(
        "--max-batches",
        type=positive_int,
        default=None,
        help="Optional maximum number of batches to process in this run (default: unlimited).",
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
        help="Optional base path to save per-batch JSON backups of contacts and lists before deletion.",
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
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = parse_args(argv)

    if not args.token:
        print(
            "Error: No SurveyMonkey access token provided.\n"
            "Set the SURVEYMONKEY_ACCESS_TOKEN environment variable or pass --token <TOKEN>.",
            file=sys.stderr,
        )
        return 1

    statuses = list(dict.fromkeys(args.statuses))
    base_url = args.base_url or REGION_BASE_URLS[args.region]
    client = SurveyMonkeyClient(access_token=args.token, base_url=base_url)

    print(f"Connecting to SurveyMonkey API ({base_url})...")

    try:
        total_lists = 0 if args.keep_lists else client.get_contact_list_count()
        contact_counts_by_status = {
            status: client.get_contact_count(status) for status in statuses
        }
        total_contacts = sum(contact_counts_by_status.values())
    except DailyRateLimitExceeded as exc:
        print(f"Paused: {exc}", file=sys.stderr)
        return 2
    except SurveyMonkeyAPIError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    estimated_list_batches = math.ceil(total_lists / args.batch_size) if total_lists else 0
    estimated_contact_batches = math.ceil(total_contacts / args.batch_size) if total_contacts else 0
    status_breakdown = ", ".join(f"{s}: {c}" for s, c in contact_counts_by_status.items())

    print("\n--- Address Book Summary ---")
    print(f"Contact lists found: {total_lists}" + (" (skipped via --keep-lists)" if args.keep_lists else ""))
    print(f"Contacts found:      {total_contacts} ({status_breakdown})")
    print(
        f"Batch size:          {args.batch_size} "
        f"(estimated batches: {estimated_list_batches} list, {estimated_contact_batches} contact)"
    )
    if args.max_batches is not None:
        print(f"Max batches per run: {args.max_batches}")

    if total_lists == 0 and total_contacts == 0:
        if args.backup:
            save_backup(args.backup, contacts=[], contact_lists=[])
        print("\nAddress book is already empty. Nothing to delete.")
        return 0

    if not args.execute:
        if args.backup:
            total_backup_batches = 0
            stopped_at_max = False
            try:
                if not args.keep_lists and total_lists > 0:
                    for batch_num, list_batch in enumerate(
                        client.iter_contact_list_batches(batch_size=args.batch_size),
                        start=1,
                    ):
                        if args.max_batches is not None and total_backup_batches >= args.max_batches:
                            stopped_at_max = True
                            break
                        backup_file = build_batch_backup_path(args.backup, "lists", batch_num)
                        save_backup(backup_file, contacts=[], contact_lists=list_batch, batch_number=batch_num)
                        total_backup_batches += 1

                if not stopped_at_max and total_contacts > 0:
                    non_empty_statuses = [s for s in statuses if contact_counts_by_status[s] > 0]
                    for batch_num, contact_batch in enumerate(
                        client.iter_contact_batches(statuses=non_empty_statuses, batch_size=args.batch_size),
                        start=1,
                    ):
                        if args.max_batches is not None and total_backup_batches >= args.max_batches:
                            stopped_at_max = True
                            break
                        backup_file = build_batch_backup_path(args.backup, "contacts", batch_num)
                        save_backup(backup_file, contacts=contact_batch, contact_lists=[], batch_number=batch_num)
                        total_backup_batches += 1
            except DailyRateLimitExceeded as exc:
                print(f"\nPaused during backup: {exc}", file=sys.stderr)
                return 2
            except SurveyMonkeyAPIError as exc:
                print(f"\nError during backup: {exc}", file=sys.stderr)
                return 1

        print("\n[DRY RUN] No records were deleted.")
        print(
            f"Re-run with --execute to permanently delete the records listed above "
            f"in batches of {args.batch_size}."
        )
        return 0

    if not args.yes:
        batch_limit_note = (
            f" (up to {args.max_batches} batch(es) in this run)" if args.max_batches is not None else ""
        )
        print(
            "\nWARNING: This will PERMANENTLY delete "
            f"{total_contacts} contact(s) and {total_lists} contact list(s) "
            f"from your SurveyMonkey account in batches of {args.batch_size}{batch_limit_note}."
        )
        confirmation = input("Type DELETE to confirm: ").strip()
        if confirmation != "DELETE":
            print("Aborted. No records were deleted.")
            return 0

    deleted_lists = 0
    failed_lists: list[tuple[str, str]] = []
    failed_list_ids: set[str] = set()
    list_batches_processed = 0

    deleted_contacts = 0
    failed_contacts: list[tuple[str, str]] = []
    failed_contact_ids: set[str] = set()
    contact_batches_processed = 0

    total_batches_processed = 0
    hit_max_batches = False

    try:
        # 1. Fetch and delete contact lists in batches
        if not args.keep_lists and total_lists > 0:
            lists_exhausted = False
            while not lists_exhausted:
                if args.max_batches is not None and total_batches_processed >= args.max_batches:
                    hit_max_batches = True
                    break

                list_batch, lists_exhausted = client.get_contact_lists_batch(
                    batch_size=args.batch_size,
                    exclude_ids=failed_list_ids,
                )
                if not list_batch:
                    break

                list_batches_processed += 1
                total_batches_processed += 1
                print(
                    f"\n=== Contact Lists: Batch {list_batches_processed} "
                    f"({len(list_batch)} list(s)) ==="
                )

                if args.backup:
                    backup_file = build_batch_backup_path(args.backup, "lists", list_batches_processed)
                    save_backup(
                        backup_file,
                        contacts=[],
                        contact_lists=list_batch,
                        batch_number=list_batches_processed,
                    )

                for idx, contact_list in enumerate(list_batch, start=1):
                    list_id = str(contact_list["id"])
                    list_name = contact_list.get("name", "<unnamed>")
                    try:
                        client.delete_contact_list(list_id)
                        deleted_lists += 1
                        print(f"  [{idx}/{len(list_batch)}] Deleted list: {list_name} (ID: {list_id})")
                    except DailyRateLimitExceeded:
                        raise
                    except SurveyMonkeyAPIError as exc:
                        failed_list_ids.add(list_id)
                        failed_lists.append((list_id, str(exc)))
                        print(f"  [{idx}/{len(list_batch)}] FAILED list {list_id}: {exc}", file=sys.stderr)

        # 2. Fetch and delete individual contacts in batches
        remaining_statuses = [s for s in statuses if contact_counts_by_status[s] > 0]
        while remaining_statuses and not hit_max_batches:
            if args.max_batches is not None and total_batches_processed >= args.max_batches:
                hit_max_batches = True
                break

            contact_batch, remaining_statuses = client.get_contacts_batch(
                statuses=remaining_statuses,
                batch_size=args.batch_size,
                exclude_ids=failed_contact_ids,
            )
            if not contact_batch:
                break

            contact_batches_processed += 1
            total_batches_processed += 1
            print(
                f"\n=== Contacts: Batch {contact_batches_processed} "
                f"({len(contact_batch)} contact(s)) ==="
            )

            if args.backup:
                backup_file = build_batch_backup_path(args.backup, "contacts", contact_batches_processed)
                save_backup(
                    backup_file,
                    contacts=contact_batch,
                    contact_lists=[],
                    batch_number=contact_batches_processed,
                )

            batch_deleted = 0
            for idx, contact in enumerate(contact_batch, start=1):
                contact_id = str(contact["id"])
                contact_label = contact.get("email") or contact.get("phone_number") or contact_id
                try:
                    client.delete_contact(contact_id)
                    deleted_contacts += 1
                    batch_deleted += 1
                    if idx % 25 == 0 or idx == len(contact_batch):
                        print(
                            f"  [{idx}/{len(contact_batch)}] Batch {contact_batches_processed}: "
                            f"deleted {batch_deleted}/{len(contact_batch)} "
                            f"(total deleted: {deleted_contacts})..."
                        )
                except DailyRateLimitExceeded:
                    raise
                except SurveyMonkeyAPIError as exc:
                    failed_contact_ids.add(contact_id)
                    failed_contacts.append((contact_id, str(exc)))
                    print(
                        f"  [{idx}/{len(contact_batch)}] FAILED contact {contact_label} "
                        f"(ID: {contact_id}): {exc}",
                        file=sys.stderr,
                    )

    except DailyRateLimitExceeded as exc:
        print(f"\nPaused: {exc}", file=sys.stderr)
        print(
            f"Progress so far ({total_batches_processed} batch(es)): "
            f"{deleted_lists} list(s) deleted, {deleted_contacts} contact(s) deleted."
        )
        return 2
    except SurveyMonkeyAPIError as exc:
        print(f"\nError: {exc}", file=sys.stderr)
        print(
            f"Progress so far ({total_batches_processed} batch(es)): "
            f"{deleted_lists} list(s) deleted, {deleted_contacts} contact(s) deleted.",
            file=sys.stderr,
        )
        return 1

    print("\n--- Deletion Complete ---" if not hit_max_batches else "\n--- Batch Limit Reached ---")
    print(f"Contact lists deleted: {deleted_lists} (batches: {list_batches_processed})")
    print(f"Contacts deleted:      {deleted_contacts} (batches: {contact_batches_processed})")

    if hit_max_batches:
        print(
            f"\nStopped after reaching --max-batches={args.max_batches}. "
            "Re-run this script to process remaining records."
        )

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

