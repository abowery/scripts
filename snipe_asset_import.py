#!/usr/bin/env python3

import csv
import os
import sys
import time
import random
import requests
from requests.exceptions import ReadTimeout, Timeout

# This script is for importing assets into Snipe-IT, this script processes a CSV of assets. 
# An API token needs to be added.
# If the first column is empty the script will add 'UNKNOWN_X' where X is a number.
# If there is partial information already in Snipe, then the script will add the missing data.
# The CSV needs to have the following headers: 'Asset Tag, Serial, Model, Category, Status, Checked Out To, Location'

SNIPEIT_URL = os.getenv("SNIPEIT_URL", "http://127.0.0.1").rstrip("/")
SNIPEIT_TOKEN = os.getenv("SNIPEIT_TOKEN", "ADD_SNIPEIT_API_TOKEN_HERE")

# Used when the CSV Status column is empty.
DEFAULT_STATUS = os.getenv("SNIPEIT_DEFAULT_STATUS", "Deployed")

# Delay between requests to reduce rate-limit errors.
REQUEST_DELAY = float(os.getenv("SNIPEIT_REQUEST_DELAY", "1.0"))
MAX_RETRIES = int(os.getenv("SNIPEIT_MAX_RETRIES", "5"))

if len(sys.argv) < 2:
    print("ERROR: Missing CSV file path.")
    print("Usage: python snipe_asset_import.py assets.csv")
    sys.exit(1)

CSV_FILE = sys.argv[1]

HEADERS = {
    "Authorization": f"Bearer {SNIPEIT_TOKEN}",
    "Accept": "application/json",
    "Content-Type": "application/json",
}


def log(message):
    print(message, flush=True)


def api(method, endpoint, **kwargs):
    url = f"{SNIPEIT_URL}/api/v1{endpoint}"

    for attempt in range(1, MAX_RETRIES + 1):
        log(f"API {method} {endpoint} (attempt {attempt}/{MAX_RETRIES})")

        try:
            response = requests.request(
                method,
                url,
                headers=HEADERS,
                timeout=60,
                **kwargs,
            )
        except ReadTimeout:
            log(f"WARNING: Read timeout from {endpoint}")
            if attempt == MAX_RETRIES:
                raise
            sleep_for = REQUEST_DELAY * attempt
            log(f"Retrying in {sleep_for:.1f} seconds...")
            time.sleep(sleep_for)
            continue
        except Timeout:
            log(f"WARNING: Timeout from {endpoint}")
            if attempt == MAX_RETRIES:
                raise
            sleep_for = REQUEST_DELAY * attempt
            log(f"Retrying in {sleep_for:.1f} seconds...")
            time.sleep(sleep_for)
            continue

        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                try:
                    sleep_for = float(retry_after)
                except ValueError:
                    sleep_for = REQUEST_DELAY * attempt
            else:
                sleep_for = REQUEST_DELAY * attempt

            sleep_for += random.uniform(0, 0.5)
            log(f"WARNING: Too many requests. Retrying in {sleep_for:.1f} seconds...")
            if attempt == MAX_RETRIES:
                log(f"ERROR: Giving up after {MAX_RETRIES} attempts on {endpoint}")
                response.raise_for_status()
            time.sleep(sleep_for)
            continue

        try:
            data = response.json()
        except ValueError:
            log(f"ERROR: Non-JSON response from Snipe-IT: {response.text}")
            raise

        if not response.ok:
            log(f"ERROR: HTTP {response.status_code} from {endpoint}")
            log(f"Response: {data}")
            raise RuntimeError(f"{method} {endpoint} failed")

        if isinstance(data, dict) and data.get("status") == "error":
            log(f"ERROR: Snipe-IT API error from {endpoint}")
            log(f"Response: {data}")
            raise RuntimeError(f"{method} {endpoint} returned API error")

        if REQUEST_DELAY > 0:
            time.sleep(REQUEST_DELAY)

        return data

    raise RuntimeError(f"{method} {endpoint} failed after {MAX_RETRIES} retries")


def rows(data):
    return data.get("rows", [])


def clean(row, column):
    return row.get(column, "").strip()


def get_nested_id(value):
    if isinstance(value, dict):
        return value.get("id")
    return value


def is_missing(value):
    return value is None or value == "" or value == {} or value == []


def find_by_name(endpoint, name, extra_params=None):
    if not name:
        log(f"SKIP: Empty name supplied for {endpoint}")
        return None

    params = {
        "search": name,
        "limit": 50,
    }

    if extra_params:
        params.update(extra_params)

    log(f"Looking for '{name}' in {endpoint}")

    results = rows(api("GET", endpoint, params=params))

    log(f"Found {len(results)} possible match(es) for '{name}' in {endpoint}")

    for item in results:
        item_name = str(item.get("name", ""))

        if item_name.lower() == name.lower():
            log(f"Matched '{name}' in {endpoint} with ID {item['id']}")
            return item

    log(f"No exact match for '{name}' in {endpoint}")
    return None


def created_id(response):
    payload = response.get("payload", response)
    item_id = payload.get("id")

    if not item_id:
        log(f"ERROR: Could not find ID in create response: {response}")
        raise RuntimeError("Create response did not include an ID")

    return item_id


def get_or_create(endpoint, name, payload):
    found = find_by_name(endpoint, name)

    if found:
        return found["id"]

    log(f"Creating '{name}' in {endpoint}")

    created = api("POST", endpoint, json=payload)
    item_id = created_id(created)

    log(f"Created '{name}' in {endpoint} with ID {item_id}")

    return item_id


def get_category_id(name):
    return get_or_create(
        "/categories",
        name,
        {
            "name": name,
            "category_type": "asset",
        },
    )


def get_status_id(name):
    return get_or_create(
        "/statuslabels",
        name,
        {
            "name": name,
            "type": "deployable",
        },
    )


def get_location_id(name):
    if not name:
        log("No location provided")
        return None

    return get_or_create(
        "/locations",
        name,
        {
            "name": name,
        },
    )


def get_model_id(name, category_id):
    found = find_by_name("/models", name, {"category_id": category_id})

    if found:
        return found["id"]

    log(f"Creating model '{name}' in category ID {category_id}")

    created = api(
        "POST",
        "/models",
        json={
            "name": name,
            "category_id": category_id,
        },
    )

    item_id = created_id(created)

    log(f"Created model '{name}' with ID {item_id}")

    return item_id


def find_user_id(value):
    if not value:
        log("No Checked Out To value provided")
        return None

    log(f"Looking for user '{value}'")

    searches = [
        ("email", {"email": value}),
        ("username", {"username": value}),
        ("general search", {"search": value}),
    ]

    for search_name, params in searches:
        log(f"Trying user lookup by {search_name}: {value}")

        result = rows(api("GET", "/users", params={**params, "limit": 10}))

        log(f"User lookup by {search_name} returned {len(result)} result(s)")

        if result:
            user = result[0]
            log(f"Matched user '{value}' to ID {user['id']}")
            return user["id"]

    log(f"WARNING: No Snipe-IT user found for '{value}'")
    return None


def find_asset_by_tag(asset_tag):
    if not asset_tag:
        return None

    log(f"Checking whether asset tag '{asset_tag}' already exists")

    result = api(
        "GET",
        "/hardware",
        params={
            "search": asset_tag,
            "limit": 50,
        },
    )

    for asset in rows(result):
        existing_tag = str(asset.get("asset_tag", "")).strip()

        if existing_tag.lower() == asset_tag.lower():
            log(f"Asset tag '{asset_tag}' already exists with ID {asset['id']}")
            return asset

    log(f"Asset tag '{asset_tag}' does not already exist")
    return None


def find_asset_by_serial(serial):
    if not serial:
        return None

    log(f"Checking whether serial '{serial}' already exists")

    result = api(
        "GET",
        "/hardware",
        params={
            "search": serial,
            "limit": 50,
        },
    )

    for asset in rows(result):
        existing_serial = str(asset.get("serial", "")).strip()

        if existing_serial.lower() == serial.lower():
            log(f"Serial '{serial}' already exists with asset ID {asset['id']}")
            return asset

    log(f"Serial '{serial}' does not already exist")
    return None


def build_missing_field_update(existing_asset, csv_payload):
    update_payload = {}

    if csv_payload.get("asset_tag") and is_missing(existing_asset.get("asset_tag")):
        update_payload["asset_tag"] = csv_payload["asset_tag"]
        log(f"Will add missing asset tag: {csv_payload['asset_tag']}")
    elif csv_payload.get("asset_tag"):
        log("Asset tag already exists in Snipe-IT; not overwriting")

    if csv_payload.get("serial") and is_missing(existing_asset.get("serial")):
        update_payload["serial"] = csv_payload["serial"]
        log(f"Will add missing serial: {csv_payload['serial']}")
    elif csv_payload.get("serial"):
        log("Serial already exists in Snipe-IT; not overwriting")

    existing_model_id = get_nested_id(existing_asset.get("model"))
    if csv_payload.get("model_id") and is_missing(existing_model_id):
        update_payload["model_id"] = csv_payload["model_id"]
        log(f"Will add missing model ID: {csv_payload['model_id']}")
    elif csv_payload.get("model_id"):
        log("Model already exists in Snipe-IT; not overwriting")

    existing_status_id = get_nested_id(existing_asset.get("status_label"))
    if csv_payload.get("status_id") and is_missing(existing_status_id):
        update_payload["status_id"] = csv_payload["status_id"]
        log(f"Will add missing status ID: {csv_payload['status_id']}")
    elif csv_payload.get("status_id"):
        log("Status already exists in Snipe-IT; not overwriting")

    existing_location_id = get_nested_id(existing_asset.get("location"))
    if csv_payload.get("location_id") and is_missing(existing_location_id):
        update_payload["location_id"] = csv_payload["location_id"]
        log(f"Will add missing location ID: {csv_payload['location_id']}")
    elif csv_payload.get("location_id"):
        log("Location already exists in Snipe-IT; not overwriting")

    existing_assigned_to = existing_asset.get("assigned_to")
    if csv_payload.get("assigned_user") and is_missing(existing_assigned_to):
        update_payload["assigned_user"] = csv_payload["assigned_user"]
        log(f"Will check out asset to user ID: {csv_payload['assigned_user']}")
    elif csv_payload.get("assigned_user"):
        log("Asset is already assigned in Snipe-IT; not overwriting assignment")

    return update_payload


def create_asset_with_timeout_check(asset_tag, serial, payload):
    try:
        result = api("POST", "/hardware", json=payload)
        log(f"Snipe-IT create response: {result}")
        log("SUCCESS: Imported new asset")
        return True

    except ReadTimeout:
        log(
            "WARNING: Timed out waiting for Snipe-IT after creating asset. "
            "Checking whether the asset was created..."
        )

        created_asset = None

        if asset_tag:
            created_asset = find_asset_by_tag(asset_tag)

        if not created_asset and serial:
            created_asset = find_asset_by_serial(serial)

        if created_asset:
            log("SUCCESS: Asset exists in Snipe-IT after timeout")
            return True

        raise


def update_asset_with_timeout_check(asset_id, asset_tag, serial, update_payload):
    try:
        result = api(
            "PATCH",
            f"/hardware/{asset_id}",
            json=update_payload,
        )
        log(f"Snipe-IT update response: {result}")
        log("SUCCESS: Added missing fields to asset")
        return True

    except ReadTimeout:
        log(
            "WARNING: Timed out waiting for Snipe-IT after updating asset. "
            "Checking whether the asset still exists..."
        )

        updated_asset = None

        if asset_tag:
            updated_asset = find_asset_by_tag(asset_tag)

        if not updated_asset and serial:
            updated_asset = find_asset_by_serial(serial)

        if updated_asset:
            log("SUCCESS: Asset exists in Snipe-IT after timeout")
            return True

        raise


log("Starting Snipe-IT CSV import")
log(f"Snipe-IT URL: {SNIPEIT_URL}")
log(f"CSV file: {CSV_FILE}")
log(f"Default status for blank rows: {DEFAULT_STATUS}")

created_count = 0
updated_count = 0
unchanged_count = 0
failed_count = 0
unknown_counter = 1

try:
    with open(CSV_FILE, newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)

        log(f"CSV columns found: {reader.fieldnames}")

        required_columns = [
            "Asset Tag",
            "Serial",
            "Model",
            "Category",
            "Status",
            "Checked Out To",
            "Location",
        ]

        missing_columns = [
            column for column in required_columns
            if column not in reader.fieldnames
        ]

        if missing_columns:
            log(f"ERROR: Missing CSV columns: {missing_columns}")
            sys.exit(1)

        for row_number, row in enumerate(reader, start=2):
            log("")
            log("=" * 60)
            log(f"Processing CSV row {row_number}")
            log("=" * 60)

            try:
                asset_tag = clean(row, "Asset Tag")
                serial = clean(row, "Serial")
                model = clean(row, "Model")
                category = clean(row, "Category")
                status = clean(row, "Status")
                checked_out_to = clean(row, "Checked Out To")
                location = clean(row, "Location")

                if not status:
                    log(
                        f"WARNING: Status is blank on row {row_number}; "
                        f"using default status '{DEFAULT_STATUS}'"
                    )
                    status = DEFAULT_STATUS

                if not asset_tag:
                    asset_tag = f"UNKNOWN_{unknown_counter}"
                    unknown_counter += 1
                    log(
                        f"WARNING: Asset Tag is blank on row {row_number}; "
                        f"using generated value '{asset_tag}'"
                    )

                log(f"Asset Tag: {asset_tag}")
                log(f"Serial: {serial}")
                log(f"Model: {model}")
                log(f"Category: {category}")
                log(f"Status: {status}")
                log(f"Checked Out To: {checked_out_to}")
                log(f"Location: {location}")

                if not model:
                    raise RuntimeError("Model is blank")
                if not category:
                    raise RuntimeError("Category is blank")

                category_id = get_category_id(category)
                log(f"Using category ID: {category_id}")

                model_id = get_model_id(model, category_id)
                log(f"Using model ID: {model_id}")

                status_id = get_status_id(status)
                log(f"Using status ID: {status_id}")

                location_id = get_location_id(location)
                log(f"Using location ID: {location_id}")

                user_id = find_user_id(checked_out_to)
                log(f"Using assigned user ID: {user_id}")

                payload = {
                    "serial": serial,
                    "model_id": model_id,
                    "status_id": status_id,
                    "location_id": location_id,
                }

                if asset_tag:
                    payload["asset_tag"] = asset_tag
                    log(f"Asset tag entered into payload: {asset_tag}")

                if user_id:
                    payload["assigned_user"] = user_id
                else:
                    log("WARNING: Asset will not be checked out to a user")

                existing_asset = None

                if asset_tag and not asset_tag.startswith("UNKNOWN_"):
                    existing_asset = find_asset_by_tag(asset_tag)

                if not existing_asset and serial:
                    if asset_tag and not asset_tag.startswith("UNKNOWN_"):
                        log(
                            f"No asset found by asset tag '{asset_tag}'. "
                            f"Checking by serial '{serial}' instead."
                        )
                    else:
                        log(
                            f"No usable asset tag provided. "
                            f"Checking by serial '{serial}' instead."
                        )

                    existing_asset = find_asset_by_serial(serial)

                if existing_asset:
                    existing_asset_tag = existing_asset.get("asset_tag", "")
                    log(f"Existing asset found: {existing_asset_tag}")

                    update_payload = build_missing_field_update(
                        existing_asset,
                        payload,
                    )

                    if update_payload:
                        asset_id = existing_asset["id"]

                        log(f"Updating existing asset ID {asset_id}")
                        log(f"Update payload: {update_payload}")

                        update_asset_with_timeout_check(
                            asset_id,
                            asset_tag,
                            serial,
                            update_payload,
                        )

                        updated_count += 1
                    else:
                        log("No missing fields to add for asset")
                        unchanged_count += 1

                else:
                    log(f"Creating new asset with payload: {payload}")

                    create_asset_with_timeout_check(
                        asset_tag,
                        serial,
                        payload,
                    )

                    created_count += 1

            except Exception as error:
                failed_count += 1
                log(f"FAILED row {row_number}: {error}")

except FileNotFoundError:
    log(f"ERROR: CSV file not found: {CSV_FILE}")
    sys.exit(1)

log("")
log("=" * 60)
log("Import finished")
log(f"Created:   {created_count}")
log(f"Updated:   {updated_count}")
log(f"Unchanged: {unchanged_count}")
log(f"Failed:    {failed_count}")
log("=" * 60)
