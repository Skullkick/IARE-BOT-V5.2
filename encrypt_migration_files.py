"""
Encrypt ONLY the 'password' column/field in IARE BOT MIGRATION files.

- CSV:  Encrypts the 'password' column; all other columns stay as-is.
- JSON: Encrypts the 'password' field; all other fields stay as-is.
- SQL:  Encrypts password values inside INSERT INTO user_credentials rows;
        all other tables and DDL stay as-is.
- Files without a password column are copied unchanged.
"""

import os
import sys
import csv
import json
import re
import io

# ---------------------------------------------------------------------------
# 1. Load encryption key from .env
# ---------------------------------------------------------------------------
from dotenv import load_dotenv

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(SCRIPT_DIR, ".env"))

from cryptography.fernet import Fernet

def get_fernet() -> Fernet:
    raw_key = os.environ.get("ENCRYPTION_KEY")
    if raw_key:
        try:
            return Fernet(raw_key.strip().encode())
        except Exception as e:
            print(f"[ERROR] Invalid ENCRYPTION_KEY: {e}")
            sys.exit(1)
    print("[ERROR] ENCRYPTION_KEY not found in .env or environment.")
    sys.exit(1)

fernet = get_fernet()

def encrypt(plain: str) -> str:
    """Encrypt a plaintext string into a Fernet token string."""
    if not plain:
        return plain
    return fernet.encrypt(plain.encode("utf-8")).decode("utf-8")

# ---------------------------------------------------------------------------
# 2. Paths
# ---------------------------------------------------------------------------
SOURCE_DIR = os.path.join(SCRIPT_DIR, "IARE BOT MIGRATION")
DEST_DIR   = os.path.join(SCRIPT_DIR, "Encrypted_Data")

DRY_RUN = "--dry-run" in sys.argv

# ---------------------------------------------------------------------------
# 3. Processors for each file type
# ---------------------------------------------------------------------------

def process_csv(src: str, dst: str) -> int:
    """Encrypt only the 'password' column in a CSV file. Returns count of encrypted values."""
    with open(src, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        if not fieldnames or "password" not in fieldnames:
            # No password column — copy as-is
            copy_file(src, dst)
            return 0

        rows = list(reader)

    count = 0
    for row in rows:
        pw = row.get("password", "")
        if pw:
            row["password"] = encrypt(pw)
            count += 1

    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    return count


def process_json(src: str, dst: str) -> int:
    """Encrypt only the 'password' field in a JSON array of objects. Returns count."""
    with open(src, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, list) or not data or "password" not in data[0]:
        copy_file(src, dst)
        return 0

    count = 0
    for obj in data:
        pw = obj.get("password", "")
        if pw:
            obj["password"] = encrypt(pw)
            count += 1

    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    return count


def process_sql(src: str, dst: str) -> int:
    """Encrypt password values in INSERT INTO user_credentials rows. Returns count."""
    with open(src, "r", encoding="utf-8") as f:
        content = f.read()

    # Match value tuples inside INSERT INTO user_credentials blocks.
    # Column order: chat_id, username, password, pat_student, ...
    # Each row looks like: (1539289535, '23951A058B', 'vijayalaxmixxxxx', FALSE, 75, 75, FALSE, TRUE, NULL, NULL)
    #
    # We match the password (3rd value, a quoted string) in each row tuple.
    # Pattern: (chat_id, 'username', 'PASSWORD', ...)
    pattern = re.compile(
        r"""(\(\s*\d+\s*,\s*'[^']*'\s*,\s*')"""   # up to and including the opening quote of password
        r"""([^']*)"""                               # the password value itself
        r"""('\s*,)""",                              # closing quote + comma after password
        re.DOTALL
    )

    count = 0
    in_credentials_block = False
    result_lines = []

    for line in content.splitlines(keepends=True):
        # Detect when we enter/leave the user_credentials INSERT block
        if 'INSERT INTO "public"."user_credentials"' in line or \
           "INSERT INTO user_credentials" in line:
            in_credentials_block = True

        # If we hit another INSERT or a section comment for a different table, leave the block
        if in_credentials_block and line.startswith("-- Data for table") and "user_credentials" not in line:
            in_credentials_block = False

        if in_credentials_block:
            def replace_pw(match):
                nonlocal count
                prefix = match.group(1)
                password = match.group(2)
                suffix = match.group(3)
                if password:
                    count += 1
                    return prefix + encrypt(password) + suffix
                return match.group(0)

            line = pattern.sub(replace_pw, line)

        result_lines.append(line)

    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "w", encoding="utf-8") as f:
        f.writelines(result_lines)

    return count


def copy_file(src: str, dst: str):
    """Copy a file unchanged."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(src, "rb") as f_in:
        data = f_in.read()
    with open(dst, "wb") as f_out:
        f_out.write(data)


# ---------------------------------------------------------------------------
# 4. Main: walk source, process each file
# ---------------------------------------------------------------------------
def main():
    if not os.path.isdir(SOURCE_DIR):
        print(f"[ERROR] Source directory not found: {SOURCE_DIR}")
        sys.exit(1)

    files = []
    for root, _dirs, filenames in os.walk(SOURCE_DIR):
        for fname in filenames:
            src = os.path.join(root, fname)
            rel = os.path.relpath(src, SOURCE_DIR)
            dst = os.path.join(DEST_DIR, rel)
            files.append((src, dst, rel, fname))

    if not files:
        print("[WARNING] No files found.")
        return

    mode = "DRY RUN" if DRY_RUN else "PROCESSING"
    print(f"\n{'='*65}")
    print(f"  {mode} — {len(files)} files")
    print(f"  Only the 'password' column/field will be encrypted.")
    print(f"  Source : {SOURCE_DIR}")
    print(f"  Dest   : {DEST_DIR}")
    print(f"{'='*65}\n")

    total_passwords = 0

    for src, dst, rel, fname in files:
        ext = os.path.splitext(fname)[1].lower()

        if DRY_RUN:
            has_pw = "password" in open(src, "r", encoding="utf-8", errors="ignore").readline()
            tag = "🔐 has password column" if has_pw else "📄 no password — copy as-is"
            print(f"  [DRY] {rel}  ({tag})")
            continue

        if ext == ".csv":
            count = process_csv(src, dst)
        elif ext == ".json":
            count = process_json(src, dst)
        elif ext == ".sql":
            count = process_sql(src, dst)
        else:
            copy_file(src, dst)
            count = 0

        total_passwords += count
        if count > 0:
            print(f"  🔐 {rel}  — {count:,} passwords encrypted")
        else:
            print(f"  📄 {rel}  — copied unchanged (no password column)")

    print(f"\n{'='*65}")
    if not DRY_RUN:
        print(f"  Done: {len(files)} files processed, {total_passwords:,} passwords encrypted")
    else:
        print(f"  Dry run complete: {len(files)} files would be processed")
    print(f"{'='*65}\n")

    # -------------------------------------------------------------------
    # 5. Verification: decrypt a password from the output CSV and compare
    # -------------------------------------------------------------------
    if not DRY_RUN and total_passwords > 0:
        print("  🔍 Verification — checking encrypted CSV round-trip...\n")
        src_csv = os.path.join(SOURCE_DIR, "IARE BOT MIGRATION", "backup", "csv", "user_credentials.csv")
        dst_csv = os.path.join(DEST_DIR, "IARE BOT MIGRATION", "backup", "csv", "user_credentials.csv")
        if os.path.exists(src_csv) and os.path.exists(dst_csv):
            with open(src_csv, "r", encoding="utf-8") as f:
                original_rows = list(csv.DictReader(f))
            with open(dst_csv, "r", encoding="utf-8") as f:
                encrypted_rows = list(csv.DictReader(f))

            # Check first row
            orig_pw = original_rows[0]["password"]
            enc_pw  = encrypted_rows[0]["password"]
            dec_pw  = fernet.decrypt(enc_pw.encode()).decode()

            print(f"  Original password  : {orig_pw[:4]}{'*' * (len(orig_pw)-4)}")
            print(f"  Encrypted token    : {enc_pw[:30]}...")
            print(f"  Decrypted back     : {dec_pw[:4]}{'*' * (len(dec_pw)-4)}")

            if dec_pw == orig_pw:
                print(f"\n  ✅ VERIFIED: Password decrypts back to the original correctly!")
            else:
                print(f"\n  ❌ MISMATCH: Decrypted value doesn't match original!")

            # Verify non-password columns are unchanged
            orig_user = original_rows[0]["username"]
            enc_user  = encrypted_rows[0]["username"]
            if orig_user == enc_user:
                print(f"  ✅ VERIFIED: Non-password columns (e.g. username='{orig_user}') unchanged.")
            else:
                print(f"  ❌ MISMATCH: Username changed from '{orig_user}' to '{enc_user}'!")
        print()


if __name__ == "__main__":
    main()
