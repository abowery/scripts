import requests
import pyodbc
import time
import re
import html
from datetime import datetime

# This script is for daily syncing users into the Snipe-IT asset management system, it interacts with a database to get new users and then updates Snipe-IT, it also 
# checks whether some users have been removed from the database, if so it deactivates them and set the end date to the current date

API_KEY = "API_KEY"

BASE_URL = "http://127.0.0.1/api/v1"

DB_USER = "DATABASE_USER"
DB_PASS = "DATABASE_PASSWORD"

HEADERS = {
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type": "application/json",
    "Accept": "application/json"
}

# The end_date field name
END_DATE_COL = "end_date"


def get_db_connection():

    conn_str = (
       "DRIVER=FreeTDS;"
       "SERVER=SERVER_NAME;"
       "PORT=1433;"
       "DATABASE=DATABASE_NAME;"
       f"UID={DB_USER};"
       f"PWD={DB_PASS};"
       #"TDS_Version=7.4;"
       #"Trusted_Connection=no;"
    )
    return pyodbc.connect(conn_str)


def get_table_data(cursor, table_name):
    """Fetches user records from the specified SQL table."""
    cursor.execute(f"SELECT firstname, lastname, sso_username, INSTITUTION_EMAIL, barcode7, div_desc, rout_name FROM {table_name}")
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def sanitize(val):
    """Deep cleans strings and converts HTML entities back to plain text."""
    if val is None or str(val).lower() in ['none', 'null']:
        return ""

    # 1. Convert string and strip whitespace
    val = str(val).strip()

    # 2. Convert HTML entities like '&amp;' back to '&' and '&#039;' back to "'"
    val = html.unescape(val)

    # 3. Remove actual HTML tags like <p> or <br>
    val = re.sub(r'<[^>]+>', '', val)

    # 4. Replace non-breaking spaces (\xa0) with standard spaces
    val = val.replace('\xa0', ' ')

    return val.strip()


def has_changed(new_val, existing_val, field_name, username):
    """Compares sanitized values and logs exactly what is different."""
    # Sanitize BOTH values to ensure they are on equal footing
    n = sanitize(new_val)
    e = sanitize(existing_val)

    if n.lower() != e.lower():
        print(f"    [DEBUG] {username} {field_name} Mismatch: SQL:[{n}] vs Snipe:[{e}]")
        return True
    return False


def sync_snipe_users():
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        print("Fetching data from SQL...")
        current_people = get_table_data(cursor, "Person")
        previous_people = get_table_data(cursor, "Person_previous_day")

        # Create a set of lowercase SSOs for today to identify leavers
        current_ssos_set = {str(p.get('sso_username') or "").strip().lower() for p in current_people}

        print(f"SQL: Today={len(current_people)} records, Yesterday={len(previous_people)} records.")


        # --- 1. FETCH ALL SNIPE USERS ---
        # We use &full=true so Snipe-IT returns custom fields in the initial list.
        # Without this, pre-checks on end_date will fail as the field will appear empty.
        snipe_users_dict = {}
        offset, limit = 0, 500
        while True:
            url = f"{BASE_URL}/users?limit={limit}&offset={offset}&sort=id&full=true"
            resp = requests.get(url, headers=HEADERS)
            data = resp.json()
            rows = data.get('rows', [])
            if not rows: break
            for u in rows:
                uname = str(u.get('username') or "").strip().lower()
                if uname: snipe_users_dict[uname] = u
            offset += limit
            if offset >= data.get('total', 0): break

        print(f"Mapped {len(snipe_users_dict)} users from Snipe-IT.")


        # --- 2. PROCESS CURRENT USERS (Active) ---
        for person in current_people:
            try:
                sso = str(person.get('sso_username') or "").strip()
                if not sso: continue

                raw_email = person.get('INSTITUTION_EMAIL')
                email = str(raw_email).strip() if raw_email else f"{sso}@INSTITUTION"
                snipe_username = f"{sso}@INSTITUTION"
                lookup_key = snipe_username.lower()

                payload = {
                    "first_name": sanitize(person.get('firstname')) or "Unknown",
                    "last_name": sanitize(person.get('lastname')) or "User",
                    "username": snipe_username,
                    "email": email,
                    "employee_num": sanitize(person.get('barcode7')),
                    "notes": f"{sanitize(person.get('div_desc'))} - {sanitize(person.get('rout_name'))}".strip(" - "),
                    "activated": True
                }

                # Check if user exists in Snipe-IT (via email-username or raw SSO)
                existing = snipe_users_dict.get(lookup_key) or snipe_users_dict.get(sso.lower())

                if existing:
                    user_id = existing['id']
                    # Check for changes in core fields
                    fields_to_check = ["first_name", "last_name", "email", "employee_num", "notes"]
                    if any([has_changed(payload[f], existing.get(f if f != "employee_num" else "employee_num"), f, snipe_username) for f in fields_to_check]):
                        print(f"[UPDATE] {snipe_username}")
                        requests.patch(f"{BASE_URL}/users/{user_id}", headers=HEADERS, json=payload)
                        time.sleep(0.5)
                else:
                    # Create new user if not found
                    res = requests.post(f"{BASE_URL}/users", headers=HEADERS, json={**payload, "password": "PASSWORD_HERE", "password_confirmation": "PASSWORD_HERE"})
                    if res.status_code == 200:
                        print(f"[CREATE] {snipe_username}")
                    time.sleep(0.5)
            except Exception as e:
                print(f"[ERROR] Processing active user {sso}: {e}")


        # --- 3. PROCESS LEAVERS (Simplified) ---
        print("\n--- CHECKING FOR LEAVERS ---")
        today = datetime.now().strftime("%Y-%m-%d")
        counts = {"deactivated": 0, "skipped": 0}

        for old_person in previous_people:
            sso = str(old_person.get('sso_username') or "").strip().lower()

            # Skip if user is still present in today's SQL
            if not sso or sso in current_ssos_set:
                continue

            target = snipe_users_dict.get(f"{sso}@INSTITUTION") or snipe_users_dict.get(sso)

            if target:
                # CHECK: Only deactivate if they are currently active
                is_active = target.get('activated') in [True, 1, "1", "true"]

                if is_active:
                    payload = {"activated": False, END_DATE_COL: today}
                    res = requests.patch(f"{BASE_URL}/users/{target['id']}", headers=HEADERS, json=payload)

                    if res.status_code == 200:
                        print(f"[DEACTIVATED] {target['username']}")
                        counts["deactivated"] += 1
                        # Update local cache to handle duplicates in SQL gracefully
                        target['activated'] = False
                    else:
                        print(f"[ERROR] Failed to update leaver {sso}: {res.text}")
                    time.sleep(0.1)
                else:
                    counts["skipped"] += 1

        print(f"\n--- SYNC SUMMARY ---")
        print(f"Newly Deactivated: {counts['deactivated']}")
        print(f"Already Inactive:  {counts['skipped']}")



    except Exception as e:
        print(f"Critical Error: {e}")
    finally:
        if conn: conn.close()

if __name__ == "__main__":
    sync_snipe_users()
