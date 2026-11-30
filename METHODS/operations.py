"""
High-level operations for the IARE bot.

This module contains user-facing command handlers and helper functions for:
- Authentication and session management
- Fetching and formatting data from the Samvidha portal (attendance, biometric,
  PAT, GPA, CIE, profile, payment)
- User reports and admin/maintainer utilities
- One-way synchronization between Postgres and local SQLite caches

Most functions are designed to be called by Pyrogram handlers and follow a
consistent pattern:
1) Ensure a session exists (attempt auto-login if needed)
2) Fetch and parse remote HTML endpoints
3) Format responses in either updated or traditional UI based on user settings
4) Route users back to appropriate inline buttons
"""

from DATABASE import tdatabase,pgdatabase,user_settings,managers_handler
from Buttons import buttons
from bs4 import BeautifulSoup 
import json,uuid,os,pyqrcode,random,re,shlex
from METHODS.portal_client import (
    perform_async_login,
    async_fetch_page,
    async_logout_portal,
    invalidate_user_cache,
    get_soup,
    get_http_client,
    is_password_change_required,
)


async def handle_password_change_if_required(bot, chat_id: int, html: str) -> bool:
    """If Samvidha forces a password change, notify the user in their preferred UI and return True."""
    if not is_password_change_required(html):
        return False
    msg = await format_for_user_ui(
        chat_id,
        "PASSWORD CHANGE REQUIRED",
        "Samvidha requires you to change your password on the official portal first.\n"
        "After updating it on Samvidha, run /login with your new password.",
    )
    try:
        await bot.send_message(chat_id, msg)
    except Exception:
        pass
    return True
from pytz import timezone
from datetime import datetime, timedelta
import io,shutil,logging


login_message_updated_ui = f"""
```NO USER FOUND
⫸ How To Login:

/login rollnumber password

⫸ Example:

/login 22951A0000 iare_unoffical_bot
```
"""
    
login_message_traditional_ui = f"""
NO USER FOUND

⫸ How To Login:

/login rollnumber password

⫸ Example:

/login 22951A0000 iare_unoffical_bot"""



async def format_for_user_ui(chat_id: int, title: str, body: str) -> str:
    """Format a message block in Updated UI (codeblock) or Traditional UI (bold heading)."""
    ui_mode = None
    try:
        ui_mode = await user_settings.fetch_ui_bool(chat_id)
    except Exception:
        pass
    if ui_mode and ui_mode[0] == 1:
        return f"**{title}**\n\n{body}"
    return f"```{title}\n{body}\n```"


async def safe_delete_message(message) -> bool:
    """Attempt to delete a Telegram message without failing on 403 MESSAGE_DELETE_FORBIDDEN."""
    if not message:
        return False
    try:
        await message.delete()
        return True
    except Exception as exc:
        logging.debug("Could not delete message %s: %s", getattr(message, "id", "?"), exc)
        return False

async def get_indian_time():
    """Return current datetime in Asia/Kolkata timezone."""
    return datetime.now(timezone('Asia/Kolkata'))
async def get_random_greeting(bot,message):
    """Reply with a time/day-aware greeting and login prompt.

    Selects a greeting using local Indian time and weekday/weekend, replies to
    the user, and shows login instructions if no session/credential is found;
    otherwise renders the main user buttons.

    Args:
        bot: Pyrogram client.
        message: Incoming message object.
    """
    chat_id = message.chat.id
    indian_time = await get_indian_time()
    current_hour = indian_time.hour
    current_weekday = indian_time.weekday()
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id)
        ui_mode = (0,)
    # List of greetings based on the time of day
    morning_greetings = ["Good morning!", "Hello, early bird!", "Rise and shine!", "Morning!"]
    afternoon_greetings = ["Good afternoon!", "Hello there!", "Afternoon vibes!", "Hey!"]
    evening_greetings = ["Good evening!", "Hello, night owl!", "Evening time!", "Hi there!"]

    # List of greetings based on the day of the week
    weekday_greetings = ["Have a productive day!", "Stay focused and have a great day!", "Wishing you a wonderful day!", "Make the most of your day!"]
    weekend_greetings = ["Enjoy your weekend!", "Relax and have a great weekend!", "Wishing you a fantastic weekend!", "Make the most of your weekend!"]

    # Get a random greeting based on the time of day
    if 5 <= current_hour < 12:  # Morning (5 AM to 11:59 AM)
        greeting = random.choice(morning_greetings)
    elif 12 <= current_hour < 18:  # Afternoon (12 PM to 5:59 PM)
        greeting = random.choice(afternoon_greetings)
    else:  # Evening (6 PM to 4:59 AM)
        greeting = random.choice(evening_greetings)

    # Add a weekday-specific greeting if it's a weekday, otherwise, add a weekend-specific greeting
    if 0 <= current_weekday < 5:  # Monday to Friday
        greeting += " " + random.choice(weekday_greetings)
    else:  # Saturday and Sunday
        greeting += " " + random.choice(weekend_greetings)

    # Send the greeting to the user
    await message.reply(greeting)

    # Check if User Logged-In else,return LOGIN_MESSAGE
    login_message = login_message_traditional_ui if (ui_mode and ui_mode[0] == 1) else login_message_updated_ui
    if not await tdatabase.load_user_session(chat_id) and await pgdatabase.check_chat_id_in_pgb(chat_id) is False:
        await bot.send_message(chat_id,login_message)
    else:
        await buttons.start_user_buttons(bot,message)


async def is_user_logged_in(bot,message):
    """Return True if a user session exists for the chat."""
    chat_id = message.chat.id
    if await tdatabase.load_user_session(chat_id):
        return True
async def perform_login(username, password):
    """Log into Samvidha with credentials and return session payload asynchronously.

    Establishes an async session, extracts cookies/tokens, posts credentials, and verifies
    the student dashboard title to confirm success.
    """
    return await perform_async_login(username, password)


def parse_login_credentials(text: str):
    """Parse /login command text into (username, password).

    Supports:
      - /login 22951A0501 password
      - /login 22951A0501 "password with spaces"
      - /login 22951A0501 'password with spaces'
      - /login 22951A0501 password with spaces (unquoted fallback)
    """
    if not text:
        return None, None

    raw_text = text.strip()
    if raw_text.startswith("/login"):
        raw_text = raw_text[len("/login"):].strip()
    elif raw_text.startswith("login"):
        raw_text = raw_text[len("login"):].strip()

    if not raw_text:
        return None, None

    # First attempt: shlex with posix=False to preserve backslashes literally while parsing quotes
    try:
        tokens = shlex.split(raw_text, posix=False)
        cleaned_tokens = []
        for tok in tokens:
            tok = tok.strip()
            if (tok.startswith('"') and tok.endswith('"')) or (tok.startswith("'") and tok.endswith("'")):
                if len(tok) >= 2:
                    tok = tok[1:-1]
            cleaned_tokens.append(tok)
        tokens = cleaned_tokens
    except ValueError:
        # Fallback to standard whitespace splitting if quotation marks are unbalanced
        tokens = raw_text.split()

    if not tokens:
        return None, None

    username = tokens[0].strip().strip('"\'')
    if len(tokens) == 2:
        password = tokens[1]
    elif len(tokens) > 2:
        password = " ".join(tokens[1:])
    else:
        password = None

    if password:
        if (password.startswith('"') and password.endswith('"')) or (password.startswith("'") and password.endswith("'")):
            if len(password) >= 2:
                password = password[1:-1]
        elif password.startswith('"') and '"' not in password[1:]:
            password = password[1:]
        elif password.startswith("'") and "'" not in password[1:]:
            password = password[1:]

    return username, password


async def login(bot,message):
    """Handle `/login <username> <password>` and persist session.

    Validates usage, prevents banned users, logs in via `perform_login`, stores
    session and username locally, and optionally offers to save credentials to
    Postgres. Finally shows the user buttons.

    Supports passwords with spaces wrapped in double or single quotes:
    e.g. `/login 22951A0000 "my password with spaces"`

    Args:
        bot: Pyrogram client.
        message: User message containing credentials.
    """
    chat_id = message.chat.id
    username, password = parse_login_credentials(message.text)

    if not username or not password:
        invalid_command_message = f"""
```INVALID COMMAND USAGE
⫸ How To Login:

/login rollnumber password

⫸ Example:

/login 22951A0000 iare_unoffical_bot

⫸ Note for passwords with spaces:
Wrap your password in quotes:
/login 22951A0000 "my password with spaces"
```
"""
        await message.reply(invalid_command_message)
        return

    if await tdatabase.get_bool_banned_username(username) is True: # Checks whether the username is in banned users or not.
        return # Returns Nothing
    if await tdatabase.load_user_session(chat_id): # Tries to get the cookies from the database.If found, it displays that you are already logged in.
        await message.reply("You are already logged in.")
        await buttons.start_user_buttons(bot,message)
        await safe_delete_message(message)
        return

    session_data = await perform_login(username, password)
    # Initializes settings for the user
    await user_settings.set_user_default_settings(chat_id)
    if session_data:
        await tdatabase.store_user_session(chat_id, json.dumps(session_data), username)
        await tdatabase.store_username(username)
        deleted = await safe_delete_message(message)
        if not deleted and isinstance(chat_id, int) and chat_id < 0:
            await bot.send_message(
                chat_id,
                "⚠️ Could not delete your login message (missing Delete Messages permission in this group). Please delete it manually to keep your password private."
            )
        await bot.send_message(chat_id,text="Login successful!")
        if await pgdatabase.check_chat_id_in_pgb(chat_id) is False:

            await message.reply_text("If you want to save your credentials Click on \"Yes\".",reply_markup =await buttons.start_save_credentials_buttons(username[:10],password))           
        else:
            await bot.send_message(chat_id,text="Your login information has already been registered.")
        await buttons.start_user_buttons(bot,message)
        
    else:
        await bot.send_message(chat_id,text="Invalid username or password.")

async def auto_login_by_database(bot,message,chat_id):
    """Attempt automatic login using saved local credentials.

    Uses locally stored username/password for the chat, handles banned-user
    cleanup, and stores session on success.

    Args:
        bot: Pyrogram client.
        message: Optional context message (for notifications).
        chat_id: Telegram chat id.

    Returns:
        bool: True if auto-login succeeded; False otherwise.
    """
    # username,password = await pgdatabase.retrieve_credentials_from_database(chat_id) This Can be used if you want to take credentials from cloud database.
    username,password = await tdatabase.fetch_credentials_from_database(chat_id) # This can be used to Fetch credentials from the Local database.
    # Initializes settings for the user if the settings are not present
    await user_settings.set_user_default_settings(chat_id)
    if username != None:
        username = username[:10]
        if await tdatabase.get_bool_banned_username(username) is True: # Checks whether the username is in banned users or not.
            banned_username_chat_ids = await tdatabase.get_chat_ids_of_the_banned_username(username)
            for cid in banned_username_chat_ids:
                await tdatabase.delete_user_credentials(cid)
                try:
                    await pgdatabase.remove_saved_credentials_silent(cid)
                except Exception:
                    pass
            await tdatabase.delete_user_credentials(chat_id)
            try:
                await pgdatabase.remove_saved_credentials_silent(chat_id)
            except Exception:
                pass
            return False
        session_data = await perform_login(username, password)
        if session_data:
            await tdatabase.store_user_session(chat_id, json.dumps(session_data), username)  # Implement store_user_session function
            await tdatabase.store_username(username)
            try:
                await bot.send_message(chat_id,text="Login successful!")
            except Exception:
                pass
            return True
        else:
            if await tdatabase.check_chat_id_in_database(chat_id) is True:
                try:
                    await bot.send_message(chat_id,text="Unable to login using saved credentials, please try updating your password")
                except Exception:
                    pass
            return False
    else:
        return False

async def logout(bot,message):
    """Log out from Samvidha and clear local session for the chat."""
    chat_id = message.chat.id
    session_data = await tdatabase.load_user_session(chat_id)
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id)
        ui_mode = (0,)
    if not session_data or 'cookies' not in session_data:
        await tdatabase.delete_user_session(chat_id)
        if ui_mode[0] == 0:
            await bot.send_message(chat_id,text=login_message_updated_ui)
        elif ui_mode[0] == 1:
            await bot.send_message(chat_id,text=login_message_traditional_ui)
        return

    cookies = session_data.get('cookies', {})
    await async_logout_portal(cookies)
    invalidate_user_cache(chat_id)
    await tdatabase.delete_user_session(chat_id)
    try:
        from METHODS import labs_handler
        await labs_handler.remove_pdf_file(bot, chat_id)
        await tdatabase.delete_lab_upload_data(chat_id)
        await tdatabase.delete_pdf_status_info(chat_id)
        await tdatabase.delete_title_status_info(chat_id)
    except Exception:
        pass
    await message.reply("Logout successful.")

async def logout_user_and_remove(bot,message):
    """Force logout and remove local session regardless of current state."""
    chat_id = message.chat.id
    session_data = await tdatabase.load_user_session(chat_id)

    if not session_data or 'cookies' not in session_data:
        await tdatabase.delete_user_session(chat_id)
        await bot.send_message(chat_id,text="You are already logged out.")
        return

    cookies = session_data.get('cookies', {})
    await async_logout_portal(cookies)
    invalidate_user_cache(chat_id)
    await tdatabase.delete_user_session(chat_id)
    try:
        from METHODS import labs_handler
        await labs_handler.remove_pdf_file(bot, chat_id)
        await tdatabase.delete_lab_upload_data(chat_id)
        await tdatabase.delete_pdf_status_info(chat_id)
        await tdatabase.delete_title_status_info(chat_id)
    except Exception:
        pass
    await message.reply("Logout successful.")

async def logout_user_if_logged_out(bot,chat_id):
    """Clean local session if remote indicates user is logged out."""
    session_data = await tdatabase.load_user_session(chat_id)
    await tdatabase.delete_user_session(chat_id)
    if not session_data or 'cookies' not in session_data:
        return

    await bot.send_message(chat_id, text="Your session has been logged out due to inactivity.")

async def silent_logout_user_if_logged_out(bot,chat_id):
    """Silently clear local session when remote logout is detected."""
    session_data = await tdatabase.load_user_session(chat_id)
    await tdatabase.delete_user_session(chat_id)
    if not session_data or 'cookies' not in session_data:
        return

async def _ensure_session_data(bot, message, chat_id, ui_mode):
    """Return active session_data for chat_id, attempting auto-login if missing."""
    session_data = await tdatabase.load_user_session(chat_id)
    if not session_data:
        auto_login_status = await auto_login_by_database(bot, message, chat_id)
        chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
        if auto_login_status is False and chat_id_in_local_database is False:
            if ui_mode[0] == 0:
                await bot.send_message(chat_id, text=login_message_updated_ui)
            elif ui_mode[0] == 1:
                await bot.send_message(chat_id, text=login_message_traditional_ui)
            return None
        session_data = await tdatabase.load_user_session(chat_id)
        if not session_data:
            return None
    return session_data


async def attendance(bot,message):
    """Fetch and display per-subject attendance with overall average.

    Ensures a valid session (attempts auto-login), retrieves the attendance
    page, parses the target table, and sends per-course details plus an overall
    average. UI formatting depends on the user's settings.

    Args:
        bot: Pyrogram client.
        message: Incoming message from the user.
    """
    chat_id = message.chat.id
    # chat_id_in_pgdatabase = await pgdatabase.check_chat_id_in_pgb(chat_id)
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id)
        ui_mode = (0,) 
    session_data = await _ensure_session_data(bot, message, chat_id, ui_mode)
    if not session_data:
        return

    # Access the attendance page and retrieve the content
    attendance_url = 'https://samvidha.iare.ac.in/home?action=stud_att_STD'
    cookies = session_data.get('cookies', {})
    attendance_text = await async_fetch_page(attendance_url, cookies, chat_id=chat_id, cache_action="attendance")

    if not attendance_text:
        await bot.send_message(chat_id, "Unable to reach the Samvidha portal. Please try again shortly.")
        await buttons.start_user_buttons(bot, message)
        return
    if await handle_password_change_if_required(bot, chat_id, attendance_text):
        return

    chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
    if '<title>Samvidha - Campus Management Portal - IARE</title>' in attendance_text:
        invalidate_user_cache(chat_id)
        if chat_id_in_local_database:
            await silent_logout_user_if_logged_out(bot,chat_id)
            await attendance(bot,message)
        else:
            await logout_user_if_logged_out(bot,chat_id)
        return

    data = get_soup(attendance_text)
    table_all = data.find_all('table', class_='table table-striped table-bordered table-hover table-head-fixed responsive')
    if len(table_all) > 1:
        req_table = table_all[1]
        table_data = []
        rows = req_table.tbody.find_all('tr')

        for row in rows:
            cells = row.find_all('td')
            row_data = [cell.get_text(strip=True) for cell in cells]
            table_data.append(row_data)
        sum_attendance = 0
        count_att = 0
        all_attendance_indexes_dictionary = await user_settings.get_attendance_index_values()
        if all_attendance_indexes_dictionary:
            course_name_index = all_attendance_indexes_dictionary['course_name']
            conducted_classes_index = all_attendance_indexes_dictionary['conducted_classes']
            attended_classes_index = all_attendance_indexes_dictionary['attended_classes']
            attendance_percentage_index = all_attendance_indexes_dictionary['attendance_percentage']
            attendance_status_index = all_attendance_indexes_dictionary['status']
        else:
            course_name_index = 2
            conducted_classes_index = 5
            attended_classes_index = 6
            attendance_percentage_index = 7
            attendance_status_index = 8

        cards = []
        for row in table_data[0:]:
            course_name = row[course_name_index]
            conducted = row[conducted_classes_index]
            attended = row[attended_classes_index]
            attendance_percentage = row[attendance_percentage_index]
            attendance_status = row[attendance_status_index]
            if course_name and attendance_percentage:
                if ui_mode[0] == 0:
                    cards.append(f"```{course_name}\n● Conducted    -  {conducted}\n● Attended     -  {attended}\n● Attendance % -  {attendance_percentage}%\n● Status       -  {attendance_status}\n```")
                else:
                    cards.append(f"**{course_name}**\n● Conducted: {conducted} | Attended: {attended}\n● Attendance: {attendance_percentage}% ({attendance_status})\n")
                if int(conducted) > 0:
                    sum_attendance += float(attendance_percentage)
                    count_att += 1

        aver_attendance = round(sum_attendance/count_att, 2) if count_att > 0 else 0.0
        header = "```ATTENDANCE\n@iare_unofficial_bot\n```\n" if ui_mode[0] == 0 else "**ATTENDANCE SUMMARY**\n\n"
        footer = f"\n**Overall Attendance is {aver_attendance}%**"

        # Consolidate all courses into batched message to prevent FloodWait rate limits
        full_msg = header + "\n".join(cards) + footer
        if len(full_msg) <= 4000:
            await bot.send_message(chat_id, full_msg)
        else:
            await bot.send_message(chat_id, header)
            chunk = ""
            for c in cards:
                if len(chunk) + len(c) > 3500:
                    await bot.send_message(chat_id, chunk)
                    chunk = c + "\n"
                else:
                    chunk += c + "\n"
            if chunk:
                await bot.send_message(chat_id, chunk)
            await bot.send_message(chat_id, footer)

    else:
        await bot.send_message(chat_id,"Attendance data not found.")
    await buttons.start_user_buttons(bot,message)

async def biometric(bot, message):
    """Show biometric presence summary and 6-hour-gap analysis.

    Computes totals for present/absent days, biometric percentage, estimated
    leaves at the configured threshold, and a secondary metric based on a
    six-hour in/out gap heuristic.
    """
    chat_id = message.chat.id
    # chat_id_in_pgdatabase = await pgdatabase.check_chat_id_in_pgb(chat_id)
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id)
        ui_mode = (0,)
    session_data = await _ensure_session_data(bot, message, chat_id, ui_mode)
    if not session_data:
        return

    biometric_url = 'https://samvidha.iare.ac.in/home?action=std_bio'
    cookies = session_data.get('cookies', {})
    response_text = await async_fetch_page(biometric_url, cookies, chat_id=chat_id, cache_action="biometric")

    if not response_text:
        await bot.send_message(chat_id, "Unable to reach Samvidha portal. Please try again shortly.")
        await buttons.start_user_buttons(bot, message)
        return
    if await handle_password_change_if_required(bot, chat_id, response_text):
        return

    chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
    # Check if the response contains the expected title
    if '<title>Samvidha - Campus Management Portal - IARE</title>' in response_text:
        invalidate_user_cache(chat_id)
        if chat_id_in_local_database:
            await silent_logout_user_if_logged_out(bot, chat_id)
            await biometric(bot, message)
        else:
            await logout_user_if_logged_out(bot, chat_id)
        return

    # Parse the HTML content using fast lxml parser
    Biometric_html = get_soup(response_text)

    # Find the table
    biometric_table = Biometric_html.find('table', class_='table')

    if not biometric_table:
        await message.reply("Biometric data not found.")
        return

    # Dictionary to store attendance data for each student
    attendance_data = {
        'Total Days Present': 0,
        'Total Days Absent': 0,
        'Total Days': 0
    }

    # Find all rows in the table body except the last one
    biometric_rows = biometric_table.find('tbody').find_all('tr')[:-1]
    biometric_index_values = await user_settings.get_biometric_index_values()
    if biometric_index_values:
        intime_index = biometric_index_values['intime']
        outtime_index = biometric_index_values['outtime']
        status_index = biometric_index_values['status']
    else:
        intime_index = 4
        outtime_index = 5
        status_index = 6
    for row in biometric_rows:
        # Extract data from each row
        cells = row.find_all('td')
        status = cells[status_index].text.strip()
        if status.lower() == 'present':
            attendance_data['Total Days Present'] += 1
        else:
            attendance_data['Total Days Absent'] += 1

    attendance_data['Total Days'] = attendance_data['Total Days Present'] + attendance_data['Total Days Absent']
    # Calculate the biometric percentage
    biometric_percentage = (attendance_data['Total Days Present'] / attendance_data['Total Days']) * 100 if attendance_data['Total Days'] != 0 else 0
    biometric_percentage = round(biometric_percentage, 3)

    # Calculate the biometric percentage with six hours gap
    six_percentage,days_six_hours = await six_hours_biometric(biometric_rows, attendance_data['Total Days'],intime_index,outtime_index)
    leaves_biometric,leave_status = await biometric_leaves(chat_id,present_days=attendance_data['Total Days Present'],total_days=attendance_data['Total Days'])
    six_hour_leaves,six_hour_leave_status = await biometric_leaves(chat_id,present_days=days_six_hours,total_days=attendance_data['Total Days'])
    biometric_threshold = await user_settings.fetch_biometric_threshold(chat_id) or (75,)
    if leave_status is True:
        leaves_biometric_msg = f"● Leaves available       -  {leaves_biometric}"
    elif leave_status is False:
        leaves_biometric_msg = f"● Days to Attend         -  {leaves_biometric}"
    if six_hour_leave_status is True:
        six_hour_leave_msg = f"● Leaves available (6h)  -  {six_hour_leaves}"
    elif six_hour_leave_status is False:
        six_hour_leave_msg = f"● Days to Attend         -  {six_hour_leaves}" 
    biometric_msg_updated = f"""
    ```BIOMETRIC
⫷

● Total Days             -  {attendance_data['Total Days']}
                    
● Days Present           -  {attendance_data['Total Days Present']}  
                
● Days Absent            -  {attendance_data['Total Days Absent']}

----

● Biometric Threshold    -  {biometric_threshold[0]}

----

⫸ Regular Biometric

● Biometric %            -  {biometric_percentage}

{leaves_biometric_msg}

----

⫸ 6Hr Gap Biometric

● Biometric % (6h gap)   -  {six_percentage}

{six_hour_leave_msg}

⫸

@iare_unofficial_bot```
    """
    biometric_msg_traditional = f"""
**BIOMETRIC**

⫷

● Total Days             -  {attendance_data['Total Days']}
                    
● Days Present           -  {attendance_data['Total Days Present']}  
                
● Days Absent            -  {attendance_data['Total Days Absent']}


● Biometric Threshold    -  {biometric_threshold[0]}


⫸ Regular Biometric

● Biometric %            -  {biometric_percentage}

{leaves_biometric_msg}


⫸ 6Hr Gap Biometric

● Biometric % (6h gap)   -  {six_percentage}

{six_hour_leave_msg}

⫸

@iare_unofficial_bot
"""
    if ui_mode[0] == 0:
        await bot.send_message(chat_id, biometric_msg_updated)
    else:
        await bot.send_message(chat_id, biometric_msg_traditional)
    
    
    await buttons.start_user_buttons(bot,message)


async def six_hours_biometric(biometric_rows, totaldays, intime_index,outtime_index):
    """Calculate percent of days with at least 6 hours between in/out times.

    Args:
        biometric_rows: Parsed table rows from the biometric page.
        totaldays: Total number of days included in the table.
        intime_index: Column index for in-time.
        outtime_index: Column index for out-time.

    Returns:
        tuple[float,int]: (percentage_with_6h_gap, days_with_6h_gap)
    """
    intimes, outtimes = [], []
    time_gap_more_than_six_hours = 0
    for row in biometric_rows:
        cell = row.find_all('td')
        intime = cell[intime_index].text.strip()
        outtime = cell[outtime_index].text.strip()
        if intime and outtime and ':' in intime and ':' in outtime:
            intimes.append(intime)
            outtimes.append(outtime)
            intime_hour, intime_minute = intime.split(':')
            outtime_hour, outtime_minute = outtime.split(':')
            time_difference = (int(outtime_hour) - int(intime_hour)) * 60 + (int(outtime_minute) - int(intime_minute))
            if time_difference >= 360:
                time_gap_more_than_six_hours += 1
    # Calculate the biometric percentage with six hours gap
    six_percentage = (time_gap_more_than_six_hours / totaldays) * 100 if totaldays != 0 else 0
    six_percentage = round(six_percentage, 3)
    return six_percentage,time_gap_more_than_six_hours

async def biometric_leaves(chat_id,present_days,total_days):
    """Compute leaves available or days needed to reach biometric threshold.

    Returns a count with a status flag: True when leaves are available (above
    threshold), False when additional days must be attended.

    Args:
        chat_id: Telegram chat id for user settings lookup.
        present_days: Number of days marked present.
        total_days: Total number of days considered.

    Returns:
        tuple[int,bool]: (count, is_leave_available)
    """
    if total_days <= 0:
        return 0, True

    biometric_threshold = await user_settings.fetch_biometric_threshold(chat_id)
    if biometric_threshold is None:
        await user_settings.set_user_default_settings(chat_id)
        biometric_threshold = (75,)

    thresh = float(biometric_threshold[0])
    biometric_percentage = (present_days / total_days) * 100
    if biometric_percentage > thresh:
        no_of_leaves = 0
        while (present_days / (total_days + no_of_leaves)) * 100 >= thresh:
            no_of_leaves += 1
            if no_of_leaves >= 365:
                break
        no_of_leaves -= 1  # Subtract 1 to account for the last iteration
        return max(0, no_of_leaves), True
    elif biometric_percentage < thresh:
        days_need_attend = 0
        target_threshold = min(thresh, 99.0)
        while ((present_days + days_need_attend) / (total_days + days_need_attend)) * 100 < target_threshold:
            days_need_attend += 1
            if days_need_attend >= 365:
                break
        return days_need_attend, False
    else:
        return 0, True

async def bunk(bot,message):
    """Advise how many classes can be bunked or must be attended.

    For each subject, evaluates current percentage against user-defined
    threshold and calculates the safe bunk count or required attendance to
    recover to threshold.
    """
    chat_id = message.chat.id
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id)
        ui_mode = (0,)
    # chat_id_in_pgdatabase = await pgdatabase.check_chat_id_in_pgb(chat_id)
    session_data = await _ensure_session_data(bot, message, chat_id, ui_mode)
    if not session_data:
        return

    attendance_url = 'https://samvidha.iare.ac.in/home?action=stud_att_STD'
    cookies = session_data.get('cookies', {})
    attendance_text = await async_fetch_page(attendance_url, cookies, chat_id=chat_id, cache_action="attendance")

    if not attendance_text:
        await bot.send_message(chat_id, "Unable to reach Samvidha portal. Please try again shortly.")
        await buttons.start_user_buttons(bot, message)
        return
    if await handle_password_change_if_required(bot, chat_id, attendance_text):
        return

    chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
    if '<title>Samvidha - Campus Management Portal - IARE</title>' in attendance_text:
        invalidate_user_cache(chat_id)
        if chat_id_in_local_database:
            await silent_logout_user_if_logged_out(bot,chat_id)
            await bunk(bot,message)
        else:
            await logout_user_if_logged_out(bot,chat_id)
        return

    data = get_soup(attendance_text)
    table_all = data.find_all('table', class_='table table-striped table-bordered table-hover table-head-fixed responsive')
    if len(table_all) > 1:
        req_table = table_all[1]
        table_data = []
        rows = req_table.tbody.find_all('tr')
        
        attendance_threshold = await user_settings.fetch_attendance_threshold(chat_id)
        threshold_val = attendance_threshold[0] if attendance_threshold else 75

        for row in rows:
            cells = row.find_all('td')
            row_data = [cell.get_text(strip=True) for cell in cells]
            table_data.append(row_data)

        all_attendance_indexes_dictionary = await user_settings.get_attendance_index_values()
        if all_attendance_indexes_dictionary:
            course_name_index = all_attendance_indexes_dictionary['course_name']
            conducted_classes_index = all_attendance_indexes_dictionary['conducted_classes']
            attended_classes_index = all_attendance_indexes_dictionary['attended_classes']
            attendance_percentage_index = all_attendance_indexes_dictionary['attendance_percentage']
        else:
            course_name_index = 2
            conducted_classes_index = 5
            attended_classes_index = 6
            attendance_percentage_index = 7

        bunk_cards = []
        for row in table_data[0:]:
            course_name = row[course_name_index]
            attendance_percentage = row[attendance_percentage_index]
            if course_name and attendance_percentage:
                attendance_present = float(attendance_percentage)
                conducted_classes = int(row[conducted_classes_index])
                attended_classes = int(row[attended_classes_index])
                
                if conducted_classes <= 0:
                    if ui_mode[0] == 0:
                        bunk_cards.append(f"```{course_name}\n● Attendance : {attendance_percentage}%\n● Status     : No Classes Conducted Yet\n```")
                    else:
                        bunk_cards.append(f"**{course_name}**\n● Attendance: {attendance_percentage}% | No Classes Conducted Yet\n")
                    continue

                if attendance_present >= threshold_val:
                    classes_bunked = 0
                    while (attended_classes / (conducted_classes + classes_bunked)) * 100 >= threshold_val:
                        classes_bunked += 1
                        if classes_bunked >= 365:
                            break
                    classes_bunked -= 1
                    classes_bunked = max(0, classes_bunked)
                    if ui_mode[0] == 0:
                        bunk_cards.append(f"```{course_name}\n● Attendance : {attendance_percentage}%\n● Can Bunk   : {classes_bunked} classes\n```")
                    else:
                        bunk_cards.append(f"**{course_name}**\n● Attendance: {attendance_percentage}% | Can bunk: {classes_bunked} classes\n")
                else:
                    classes_needattend = 0
                    target_threshold = min(float(threshold_val), 99.0)
                    while ((attended_classes + classes_needattend) / (conducted_classes + classes_needattend)) * 100 < target_threshold:
                        classes_needattend += 1
                        if classes_needattend >= 365:
                            break
                    if ui_mode[0] == 0:
                        bunk_cards.append(f"```{course_name}\n● Attendance : {attendance_percentage}% (Below {threshold_val}%)\n● Need Attend: {classes_needattend} classes to recover\n● Status     : No Bunk Allowed\n```")
                    else:
                        bunk_cards.append(f"**{course_name}**\n● Attendance: {attendance_percentage}% (Below {threshold_val}%)\n● Need to attend {classes_needattend} classes | No Bunk\n")

        header = f"```BUNK ANALYSIS\n@iare_unofficial_bot\n● Threshold: {threshold_val}%\n```\n" if ui_mode[0] == 0 else f"**BUNK ANALYSIS (Threshold: {threshold_val}%)**\n\n"
        full_msg = header + "\n".join(bunk_cards)
        if len(full_msg) <= 4000:
            await bot.send_message(chat_id, full_msg)
        else:
            await bot.send_message(chat_id, header)
            chunk = ""
            for card in bunk_cards:
                if len(chunk) + len(card) > 3500:
                    await bot.send_message(chat_id, chunk)
                    chunk = card + "\n"
                else:
                    chunk += card + "\n"
            if chunk:
                await bot.send_message(chat_id, chunk)
    else:
        await message.reply("Data not found.")
    await buttons.start_user_buttons(bot,message)
async def generate_unique_id():
    """
    Generate a unique identifier using UUID version 4.

    Returns:
        str: A string representation of the UUID.
    """
    return str(uuid.uuid4())

# CHECKS IF REGISTERED FOR PAT

async def check_pat_student(bot,message):
    """Return True if PAT attendance page is accessible for the student."""
    chat_id = message.chat.id
    session_data = await tdatabase.load_user_session(chat_id)
    # chat_id_in_pgdatabase = await pgdatabase.check_chat_id_in_pgb(chat_id)
    if not session_data:
        auto_login_status = await auto_login_by_database(bot,message,chat_id)
        chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
        if auto_login_status is False and chat_id_in_local_database is False:
            # if chat_id_in_local_database is False:
            return
    session_data = await tdatabase.load_user_session(chat_id)
    pat_attendance_url = "https://samvidha.iare.ac.in/home?action=Attendance_std"
    pat_html = await async_fetch_page(pat_attendance_url, session_data.get('cookies') if session_data else None)
    data = BeautifulSoup(pat_html, 'html.parser')
    td_tags = re.findall(r'<td\s*[^>]*>.*?</td>', str(data), flags=re.DOTALL)

    # Count the number of <td> tags found
    num_td_tags = len(td_tags)
    # print("Number of <td> tags:", num_td_tags)

    if(num_td_tags > 2):
        return True
    else:
        return False

# PAT ATTENDENCE IF REGISTERED

async def pat_attendance(bot,message):
    """Display PAT attendance per course and overall average."""
    chat_id = message.chat.id
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id)
        ui_mode = (0,)
    # chat_id_in_pgdatabase = await pgdatabase.check_chat_id_in_pgb(chat_id) Use this if you want to check in cloud database
    session_data = await _ensure_session_data(bot, message, chat_id, ui_mode)
    if not session_data:
        return
    pat_attendance_url = "https://samvidha.iare.ac.in/home?action=Attendance_std"
    cookies = session_data.get('cookies', {})
    pat_attendance_response_text = await async_fetch_page(pat_attendance_url, cookies, chat_id=chat_id, cache_action="pat_attendance")

    if not pat_attendance_response_text:
        await bot.send_message(chat_id, "Unable to reach Samvidha portal. Please try again shortly.")
        await buttons.start_user_buttons(bot, message)
        return
    if await handle_password_change_if_required(bot, chat_id, pat_attendance_response_text):
        return

    chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
    if '<title>Samvidha - Campus Management Portal - IARE</title>' in pat_attendance_response_text:
        invalidate_user_cache(chat_id)
        if chat_id_in_local_database:
            await silent_logout_user_if_logged_out(bot,chat_id)
            await pat_attendance(bot,message)
        else:
            await logout_user_if_logged_out(bot,chat_id)
        return

    data = get_soup(pat_attendance_response_text)
    tables = data.find_all('table')
    all_pat_attendance_indexes = await user_settings.get_pat_attendance_index_values()
    if all_pat_attendance_indexes:
        course_name_index = all_pat_attendance_indexes['course_name']
        conducted_classes_index = all_pat_attendance_indexes['conducted_classes']
        attended_classes_index = all_pat_attendance_indexes['attended_classes']
        attendance_percentage_index = all_pat_attendance_indexes['attendance_percentage']
        attendance_status_index = all_pat_attendance_indexes['status']
    else:
        course_name_index = 2
        conducted_classes_index = 3
        attended_classes_index = 4
        attendance_percentage_index = 5
        attendance_status_index = 6
    sum_of_attendance = 0
    count_of_attendance = 0
    cards = []
    for table in tables:
        rows = table.find_all('tr')

        for row in rows:
            columns = row.find_all('td')
            if len(columns) >= 7:
                course_name = columns[course_name_index].text.strip()
                conducted_classes = columns[conducted_classes_index].text.strip()
                attended_classes = columns[attended_classes_index].text.strip()  
                attendance_percentage = columns[attendance_percentage_index].text.strip()
                att_status = columns[attendance_status_index].text.strip()

                if ui_mode[0] == 0:
                    cards.append(f"```{course_name}\n● Conducted    -  {conducted_classes}\n● Attended     -  {attended_classes}\n● Attendance % -  {attendance_percentage}%\n● Status       -  {att_status}\n```")
                else:
                    cards.append(f"**{course_name}**\n● Conducted: {conducted_classes} | Attended: {attended_classes}\n● Attendance: {attendance_percentage}% ({att_status})\n")

                if int(conducted_classes) > 0:
                    sum_of_attendance += float(attendance_percentage)
                    count_of_attendance += 1

    aver_attendance = round(sum_of_attendance/count_of_attendance, 2) if count_of_attendance > 0 else 0.0
    header = "```PAT ATTENDANCE\n@iare_unofficial_bot\n```\n" if ui_mode[0] == 0 else "**PAT ATTENDANCE SUMMARY**\n\n"
    footer = f"\n**Overall PAT Attendance is {aver_attendance}%**"

    full_msg = header + "\n".join(cards) + footer
    if len(full_msg) <= 4000:
        await bot.send_message(chat_id, full_msg)
    else:
        await bot.send_message(chat_id, header)
        chunk = ""
        for c in cards:
            if len(chunk) + len(c) > 3500:
                await bot.send_message(chat_id, chunk)
                chunk = c + "\n"
            else:
                chunk += c + "\n"
        if chunk:
            await bot.send_message(chat_id, chunk)
        await bot.send_message(chat_id, footer)

    await buttons.start_user_buttons(bot,message)

async def gpa(bot,message):
    """Return a formatted message with SGPA by semester and overall CGPA."""
    chat_id = message.chat.id
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id)
        ui_mode = (0,)
    # chat_id_in_pgdatabase = await pgdatabase.check_chat_id_in_pgb(chat_id) Use this if you want to check in cloud database
    session_data = await _ensure_session_data(bot, message, chat_id, ui_mode)
    if not session_data:
        return
    gpa_url = "https://samvidha.iare.ac.in/home?action=credit_register"
    cookies = session_data.get('cookies', {})
    gpa_response_text = await async_fetch_page(gpa_url, cookies, chat_id=chat_id, cache_action="gpa")
    if not gpa_response_text:
        await bot.send_message(chat_id, "Unable to reach Samvidha portal. Please try again shortly.")
        await buttons.start_user_buttons(bot, message)
        return
    if await handle_password_change_if_required(bot, chat_id, gpa_response_text):
        return
    chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
    if '<title>Samvidha - Campus Management Portal - IARE</title>' in gpa_response_text:
        invalidate_user_cache(chat_id)
        if chat_id_in_local_database:
            await silent_logout_user_if_logged_out(bot,chat_id)
            return await gpa(bot,message)
        else:
            await logout_user_if_logged_out(bot,chat_id)
        return
    try:
        sgpa_pattern = r'Semester Grade Point Average \(SGPA\) : (\d{1,2}(?:\.\d{1,2})?)'
        cgpa_pattern = r'Cumulative Grade Point Average \(CGPA\) : (\d{1,2}(?:\.\d{1,2})?)'
        sgpa_values = re.findall(sgpa_pattern,gpa_response_text)
        sgpa_values = [float(x) for x in sgpa_values]
        cgpa_values = re.findall(cgpa_pattern,gpa_response_text)
        if len(cgpa_values) == 0:
            cgpa = 0.00
        else:
            cgpa = cgpa_values[-1]
        gpa_message_updated_ui = """
```GPA
⫸ SGPA 

"""
        gpa_message_traditional_ui = """
**GPA**
⫸ SGPA
"""
        if ui_mode[0] == 0:
            gpa_message = gpa_message_updated_ui
        elif ui_mode[0] == 1:
            gpa_message = gpa_message_traditional_ui
        for i,sgpa in enumerate(sgpa_values,start = 1):
            # print(i,sgpa)
            sgpa_message = f'Semester {i} : {sgpa} \n \n'
            gpa_message += sgpa_message 
            

        cgpa_updated_ui_message = f"""⫸ CGPA : {cgpa}  
```
"""
        cgpa_message_traditional_ui = f"""
⫸ CGPA : {cgpa} 
"""
        if ui_mode[0] == 0:
            cgpa_message = cgpa_updated_ui_message
        elif ui_mode[0] == 1:
            cgpa_message = cgpa_message_traditional_ui
        gpa_message += cgpa_message
        return gpa_message
    except Exception as e:
        await bot.send_message(chat_id,f"Error Retrieving GPA : {e}")
        return False

async def get_certificates(bot,message,profile_pic : bool,aadhar_card : bool,dob_certificate : bool,income_certificate : bool,ssc_memo : bool,inter_memo : bool):
    """Fetch and send a requested student document image from S3.

    Uses the logged-in user's roll number to build the path to profile or
    document images (Aadhar, DOB, Income, SSC, Inter memo) and sends the image
    back to the chat if available.
    """
    chat_id = message.chat.id
    session_data = await tdatabase.load_user_session(chat_id)
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id)
        ui_mode = (0,)
    # chat_id_in_pgdatabase = await pgdatabase.check_chat_id_in_pgb(chat_id) Use this if you want to check in cloud database
    if not session_data:
        auto_login_by_database_status = await auto_login_by_database(bot,message,chat_id)
        chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
        if auto_login_by_database_status is False and chat_id_in_local_database is False:
            if ui_mode[0] == 0:
                await bot.send_message(chat_id,text=login_message_updated_ui)
            elif ui_mode[0] == 1:
                await bot.send_message(chat_id,text=login_message_traditional_ui)
            return
    getuname = await tdatabase.load_username(chat_id)
    username = getuname[2].upper()
    img_url = f"https://iare-data.s3.ap-south-1.amazonaws.com/uploads/STUDENTS/"
    if profile_pic is True:
        img_url = img_url + f"{username}/{username}.jpg"
    elif aadhar_card is True:
        img_url = img_url + f"{username}/DOCS/{username}_Aadhar.jpg"
    elif dob_certificate is True:
        img_url = img_url + f"{username}/DOCS/{username}_Caste.jpg"
    elif income_certificate is True:
        img_url = img_url + f"{username}/DOCS/{username}_Income.jpg"
    elif ssc_memo is True:
        img_url = img_url + f"{username}/DOCS/{username}_SSC.jpg"
    elif inter_memo is True:
        img_url = img_url + f"{username}//DOCS/{username}_MARKSMEMO.jpg"
    try:
        client = get_http_client()
        response = await client.get(img_url)
        response.raise_for_status()
        # Create an in-memory file-like object
        image_bytes = io.BytesIO(response.content)
        image_bytes.name = f'{username}.jpg'
        
        # Send the image
        await bot.send_photo(message.chat.id, photo=image_bytes)
        # Ensure the BytesIO object is closed
        image_bytes.close()
    except Exception as e:
        if ui_mode[0] == 0:
            await message.reply_text("""```Failed to fetch image
Document not available```""")
        elif ui_mode[0] == 1:
            await message.reply_text("""**Failed to fetch image**\n
Document not available""")

    await buttons.start_certificates_buttons(message)

async def profile_details(bot,message):
    """Fetch, parse, and render key profile details in sections."""
    chat_id = message.chat.id
    session_data = await tdatabase.load_user_session(chat_id)
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id)
        ui_mode = (0,)
    # chat_id_in_pgdatabase = await pgdatabase.check_chat_id_in_pgb(chat_id) Use this if you want to check in cloud database
    if not session_data:
        auto_login_by_database_status = await auto_login_by_database(bot,message,chat_id)
        chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
        if auto_login_by_database_status is False and chat_id_in_local_database is False:
            if ui_mode[0] == 0:
                await bot.send_message(chat_id,text=login_message_updated_ui)
            elif ui_mode[0] == 1:
                await bot.send_message(chat_id,text=login_message_traditional_ui)
            return
    session_data = await tdatabase.load_user_session(chat_id)
    profile_url = "https://samvidha.iare.ac.in/home?action=profile"
    profile_html = await async_fetch_page(profile_url, session_data.get('cookies') if session_data else None)
    if await handle_password_change_if_required(bot, chat_id, profile_html):
        return None
    chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
    if '<title>Samvidha - Campus Management Portal - IARE</title>' in profile_html:
        if chat_id_in_local_database:
            await silent_logout_user_if_logged_out(bot,chat_id)
            await profile_details(bot,message)
        else:
            await logout_user_if_logged_out(bot,chat_id)
        return
    soup = BeautifulSoup(profile_html,'html.parser')
    data = {}
    for dt in soup.find_all('dt'):
        key = dt.get_text(strip=True)
        dd = dt.find_next_sibling('dd')
        if dd:
            value = dd.get_text(strip=True)
            data[key] = value


    for  strong in soup.find_all('strong'):
        key = strong.get_text(strip=True)
        p = strong.find_next_sibling('p')
        if p:
            value = p.get_text(strip=True)
            data[key] = value



    sections = [
        ["Name", "Roll Number", "JNTUH AEBAS", "ABC ID"],
        ["Branch", "Year/Sem", "Section", "Admission No", "EAMCET RANK", "Date of Joining"],
        ["AAdhar Number", "Date of Birth"],
        ["Student Phone", "Student Email-id", "Domain Email-id"],
        ["Parent Phone", "Parent Email-id"]
    ]
    if ui_mode[0] == 0:
        profile_details_message = """
```Profile Details
"""
    elif ui_mode[0] ==1:
        profile_details_message = """
**Profile Details**\n
"""


    for section in sections:
        profile_details_message += "\n---\n"
        for key in section:
            value = data.get(key, "N/A")
            details_message = (f"\n {key}: {value} \n")
            profile_details_message += details_message 
    if ui_mode[0] == 0:
        profile_details_message += '\n---\n```'
    elif ui_mode[0] == 1:
        profile_details_message += '\n---\n'
    return profile_details_message

async def payment_details(bot,message):
    """Return tuition fee payment status message for the current user.

    WARNING: Do NOT add or generate any payment links here.
    This function is only for displaying payment status, not for handling or initiating payments.

    IMPORTANT: Never display or store any payment URLs or links in this function.
    Payment links may expire or change. If an outdated link is shown and a user pays, it could result in financial loss.
    Always instruct users to pay only through the official Samvidha portal, not via any links from this bot.
    """
    chat_id = message.chat.id
    session_data = await tdatabase.load_user_session(chat_id)
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id)
        ui_mode = (0,)
    # chat_id_in_pgdatabase = await pgdatabase.check_chat_id_in_pgb(chat_id) Use this if you want to check in cloud database
    if not session_data:
        auto_login_by_database_status = await auto_login_by_database(bot,message,chat_id)
        chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
        if auto_login_by_database_status is False and chat_id_in_local_database is False:
            if ui_mode[0] == 0:
                await bot.send_message(chat_id,text=login_message_updated_ui)
            elif ui_mode[0] == 1:
                await bot.send_message(chat_id,text=login_message_traditional_ui)
            return
    session_data = await tdatabase.load_user_session(chat_id)
    profile_url = "https://samvidha.iare.ac.in/home?action=fee_payment"
    payment_html = await async_fetch_page(profile_url, session_data.get('cookies') if session_data else None)
    if await handle_password_change_if_required(bot, chat_id, payment_html):
        return None
    chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
    if '<title>Samvidha - Campus Management Portal - IARE</title>' in payment_html:
        if chat_id_in_local_database:
            await silent_logout_user_if_logged_out(bot,chat_id)
            await payment_details(bot,message)
        else:
            await logout_user_if_logged_out(bot,chat_id)
        return
    try:
        soup = BeautifulSoup(payment_html,'html.parser')
        rows = soup.table.thead.find_all('tr')
        fee_row = rows[1].find_all('td')
        rollno = fee_row[1].text[12:-1]
        track_id = fee_row[2].text
        payment_date = fee_row[3].text
        amount = fee_row[4].text
        status = "Not Paid"
        if track_id != "":
            status = "Paid"
        if status == "Paid":
            payment_message_updated_ui = f"""
```Tution Fee
RollNo: {rollno}
Amount: {amount}
Status: Paid 
Payment Date: {payment_date}
Track ID: {track_id}
```
"""
            payment_message_traditional_ui = f"""
**TUITION FEE**
            
RollNo: {rollno}\n
Amount: {amount}\n
Status: Paid \n
Payment Date: {payment_date}\n
Track ID: {track_id}
"""
        else:
            payment_message_updated_ui = f"""
```TUITION FEE
RollNo: {rollno}
Amount : {amount}
Status: Not Paid

Pay As Soon As Possible 
To Avoid Penalty...
```
"""
            payment_message_traditional_ui = f"""
**TUITION FEE**

RollNo: {rollno}\n
Amount : {amount}\n
Status: Not Paid\n

Pay As Soon As Possible 
To Avoid Penalty...
"""
        if ui_mode[0] == 0:
            return payment_message_updated_ui
        elif ui_mode[0] == 1:
            return payment_message_traditional_ui
    except Exception as e:
        if ui_mode[0] == 0:
            return f"""
```TUITION FEE
Error : {e}
```"""
        elif ui_mode[0] == 1:
            return f"**PAYMENT DETAILS**\n\nError : {e}"
 
async def get_sem_count(bot,chat_id,_retry: bool = True):
    """Determine how many semesters are present in the CIE page tables."""
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id)
        ui_mode = (0,)
    session_data = await _ensure_session_data(bot, "", chat_id, ui_mode)
    if not session_data:
        return None
    cie_marks_url = "https://samvidha.iare.ac.in/home?action=cie_marks_ug"
    cie_marks_html = await async_fetch_page(cie_marks_url, session_data.get('cookies', {}))
    if not cie_marks_html or await handle_password_change_if_required(bot, chat_id, cie_marks_html):
        return None
    chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
    if '<title>Samvidha - Campus Management Portal - IARE</title>' in cie_marks_html:
        if chat_id_in_local_database and _retry:
            await silent_logout_user_if_logged_out(bot,chat_id)
            return await get_sem_count(bot,chat_id,_retry=False)
        else:
            await logout_user_if_logged_out(bot,chat_id)
        return None
    try:
        soup = BeautifulSoup(cie_marks_html, 'html.parser')
        # Find all tables and reverse the list to get the semesters in ascending order i.e semester 1 to 8 
        tables = soup.find_all('table')
        # Count the number of semesters available
        semester_count = len(tables) - 1
        return semester_count
    except Exception:
        return None

async def cie_marks(bot,message,sem_no):
    """Show CIE-1 and CIE-2 marks per subject and totals for a semester.

    Args:
        bot: Pyrogram client.
        message: User message providing chat context.
        sem_no: Zero-based index when counting semesters from oldest to newest
            after reversing the table order.
    """
    chat_id = message.chat.id
    session_data = await tdatabase.load_user_session(chat_id)
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id)
        ui_mode = (0,)
    # chat_id_in_pgdatabase = await pgdatabase.check_chat_id_in_pgb(chat_id) Use this if you want to check in cloud database
    if not session_data:
        auto_login_by_database_status = await auto_login_by_database(bot,"",chat_id)
        chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
        if auto_login_by_database_status is False and chat_id_in_local_database is False:
            if ui_mode[0] == 0:
                await bot.send_message(chat_id,text=login_message_updated_ui)
            elif ui_mode[0] == 1:
                await bot.send_message(chat_id,text=login_message_traditional_ui)
            return
    session_data = await tdatabase.load_user_session(chat_id)
    cie_marks_url = "https://samvidha.iare.ac.in/home?action=cie_marks_ug"
    cie_marks_html = await async_fetch_page(cie_marks_url, session_data.get('cookies') if session_data else None)
    if await handle_password_change_if_required(bot, chat_id, cie_marks_html):
        return
    chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
    if '<title>Samvidha - Campus Management Portal - IARE</title>' in cie_marks_html:
        if chat_id_in_local_database:
            await silent_logout_user_if_logged_out(bot,chat_id)
            await cie_marks(bot,chat_id,sem_no)
        else:
            await logout_user_if_logged_out(bot,chat_id)
        return
    try:
        soup = BeautifulSoup(cie_marks_html, 'html.parser')
        # Find all tables and reverse the list to get the semesters in ascending order i.e semester 1 to 8 
        tables = soup.find_all('table')
        reversed_tables = tables[::-1] 
        # Select the required semester table 
        cie_table = reversed_tables[sem_no].find_all('tr')
        # Initialize a list to store the relevant data
        subject_marks_data = []
        # Iterate over each row in the selected semester table
        for row in cie_table:
            cells = row.find_all('td')
            row_data = [cell.get_text(strip=True) for cell in cells]
            # Break if 'Laboratory Marks (Practical)' is found -> to get only subject marks
            if any(item.startswith('Laboratory Marks (Practical)') for item in row_data):
                break
            # Append row data if it's not empty -> to get only subject marks
            if row_data:
                subject_marks_data.append(row_data)
        # Initialize dictionaries and total mark variables
        cie1_marks_dict = {}
        cie2_marks_dict = {}
        total_cie1_marks = 0
        total_cie2_marks = 0
        # Process each row data
        for marks_row in subject_marks_data:
            subject_name = marks_row[2]
            cie1_marks = marks_row[3]
            cie2_marks = marks_row[5]
            cie1_marks_dict[subject_name] = cie1_marks
            cie2_marks_dict[subject_name] = cie2_marks
            excluded_marks = ['','-', '0', '0.0'] 
            if cie1_marks not in excluded_marks:
                total_cie1_marks += float(cie1_marks)
            if cie2_marks not in excluded_marks:
                total_cie2_marks += float(cie2_marks)
        # Default total marks as each subject has a maximum of 10 marks
        default_total_marks = float(len(cie1_marks_dict) * 10)
        cie1_marks_message_updated = f"""
```CIE  Marks
""" 
        cie1_marks_message_traditional = f"""
**CIE Marks**
"""
        if ui_mode[0] == 0:
            cie1_marks_message = cie1_marks_message_updated
        elif ui_mode[0] == 1:
            cie1_marks_message = cie1_marks_message_traditional
        for subject_name, marks in cie1_marks_dict.items():
            cie1_marks_message += f"{subject_name}\n⫸ {marks}\n\n"
            
        cie1_marks_message += "----\n"
        cie1_marks_message += f"Total Marks - {total_cie1_marks} / {default_total_marks} \n"
        if ui_mode[0] == 0:
            cie1_marks_message += "\n```"
        elif ui_mode[0] == 1:
            cie1_marks_message +="\n"
        await bot.send_message(chat_id,cie1_marks_message)

            # Print CIE-2 marks message as markdown
        cie2_marks_message_updated = f"""
```CIE 2 Marks
""" 
        cie2_marks_message_traditional = f"""
**CIE 2 Marks**
"""
        if ui_mode[0] == 0:
            cie2_marks_message = cie2_marks_message_updated
        elif ui_mode[0] == 1:
            cie2_marks_message = cie2_marks_message_traditional
        
        for subject_name, marks in cie2_marks_dict.items():
            cie2_marks_message += f"{subject_name}\n⫸ {marks}\n\n"
            
        cie2_marks_message += "----\n"
        cie2_marks_message += f"Total Marks - {total_cie2_marks} / {default_total_marks} \n"
        if ui_mode[0] == 0:
            cie2_marks_message += "\n```"
        elif ui_mode[0] == 1:
            cie2_marks_message += "\n"
        await bot.send_message(chat_id,cie2_marks_message)
        total_cie_marks = total_cie1_marks + total_cie2_marks
        await bot.send_message(chat_id,f"Total CIE Marks: {total_cie_marks} / {default_total_marks * 2}")
        await buttons.start_student_profile_buttons(message)
    except Exception as e:
        await bot.send_message(chat_id,f"Error retrieving cie marks : {e}")
        await buttons.start_student_profile_buttons(message)


async def report(bot,message):
    """Store a user report and forward it to admins/maintainers.

    Validates session, extracts the free-form report text, persists it locally
    and in Postgres, and forwards to all admins/maintainers when available.
    """
    chat_id = message.from_user.id
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id)
        ui_mode = (0,)
    session_data = await tdatabase.load_user_session(chat_id)
    if not session_data:
        auto_login_status = await auto_login_by_database(bot,message,chat_id)
        chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)#check Chat id in the database
        if auto_login_status is False and chat_id_in_local_database is False:
            # LOGIN MESSAGE
            if ui_mode[0] == 0:
                await bot.send_message(chat_id,text=login_message_updated_ui)
            elif ui_mode[0] == 1:
                await bot.send_message(chat_id,text=login_message_traditional_ui)
            return
        else:
            session_data = await tdatabase.load_user_session(chat_id)

    user_report = " ".join(message.text.split()[1:])
    if not user_report:
        if ui_mode and ui_mode[0] == 1:
            no_report_message = """**EMPTY MESSAGE**
⫸ **ERROR : MESSAGE CANNOT BE EMPTY**

⫸ **How to use command:**

● `/report We are encountering issues with the attendance feature.`
"""
        else:
            no_report_message = f"""
```EMPTY MESSAGE
⫸ ERROR : MESSAGE CANNOT BE EMPTY

⫸ How to use command:

●  /report We are encountering issues with the attendance feature.
It seems that attendance records are not updating correctly after submitting.
```
"""
        await message.reply(no_report_message)
        return
    getuname = await tdatabase.load_username(chat_id)

    username = getuname[2]

    user_unique_id = await generate_unique_id()
    indian_time = await get_indian_time()
    formatted_date = indian_time.strftime("%Y-%m-%d %H:%M:%S")

    await tdatabase.store_reports(user_unique_id,username,user_report,chat_id,None,None,0,submitted_date=formatted_date)
    await pgdatabase.store_reports(user_unique_id,username,user_report,chat_id,None,None,False,submitted_date=formatted_date)
    forwarded_body = f"From: @{username} (ID: {user_unique_id})\nDate (IST): {formatted_date}\n\n{user_report}"
    all_admin_chat_ids = await managers_handler.fetch_admin_chat_ids() or []
    all_maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids() or []
    recipient_ids = list(dict.fromkeys(all_admin_chat_ids + all_maintainer_chat_ids))
    if recipient_ids:
        sent_count = 0
        for manager_chat_id in recipient_ids:
            try:
                mgr_text = await format_for_user_ui(manager_chat_id, "NEW USER REPORT", forwarded_body)
                await bot.send_message(manager_chat_id, text=mgr_text)
                sent_count += 1
            except Exception as exc:
                logging.warning("Could not forward report %s to manager %s: %s", user_unique_id, manager_chat_id, exc)
        if sent_count > 0:
            confirm_text = await format_for_user_ui(
                chat_id,
                "REPORT SUBMITTED",
                f"Report ID: {user_unique_id}\nThank you for your report! Your message has been forwarded to the developer.",
            )
            await bot.send_message(chat_id, confirm_text)
        else:
            stored_text = await format_for_user_ui(
                chat_id,
                "REPORT STORED",
                f"Report ID: {user_unique_id}\nAlthough an error occurred while forwarding, your request has been successfully stored in the database.",
            )
            await bot.send_message(chat_id, stored_text)
    else:
        stored_text = await format_for_user_ui(
            chat_id,
            "REPORT STORED",
            f"Report ID: {user_unique_id}\nAlthough an error occurred while sending, your request has been successfully stored in the database.",
        )
        await bot.send_message(chat_id, stored_text)
async def reply_to_user(bot,message):
    """Reply to a stored user report by quoting the report message.

    Only admins or authorized maintainers can reply. Extracts report ID from
    the quoted message, sends the reply to the user, and marks the report as
    replied in both databases.
    """
    chat_id = message.chat.id
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids() # Fetch all admin chat ids
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()# Fetch all maintainer chat ids
    if chat_id not in admin_chat_ids and chat_id not in maintainer_chat_ids:
        return
    access_data = await managers_handler.get_access_data(chat_id)
    if chat_id in maintainer_chat_ids and access_data[4] != 1:
        await bot.send_message(chat_id,"Access denied. You don't have permission to use this command.")
        return

    maintainer_name = await managers_handler.fetch_name(chat_id)
    if not message.reply_to_message:
        await message.reply("Please reply to a user's report to send a reply.")
        return
    
    reply_text = message.reply_to_message.text
    unique_id_keyword = "ID: "
    if unique_id_keyword not in reply_text:
        await message.reply("The replied message does not contain the unique ID.")
        return


    unique_id_start_index = reply_text.find(unique_id_keyword) + len(unique_id_keyword)
    unique_id_end_index = reply_text.find(")", unique_id_start_index)
    report_id = reply_text[unique_id_start_index:unique_id_end_index].strip()
    pending_reports = await tdatabase.load_reports(report_id)

    if report_id not in pending_reports:
        await message.reply("Invalid or unknown unique ID.")
        return

    user_chat_id = pending_reports[3]

    developer_reply = message.text.split("/reply", 1)[1].strip()
    reply_body = f"Report ID: {report_id}\n\n{developer_reply}\n\nThis is a reply from the bot developer."
    reply_message = await format_for_user_ui(user_chat_id, "REPORT REPLY", reply_body)

    developer_chat_id = message.chat.id
    try:

        await bot.send_message(chat_id=user_chat_id, text=reply_message)

        sent_confirm = await format_for_user_ui(developer_chat_id, "REPLY SENT", f"Message sent successfully for Report ID: {report_id}.")
        await bot.send_message(chat_id=developer_chat_id, text=sent_confirm)

        indian_time = await get_indian_time()
        formatted_date = indian_time.strftime("%Y-%m-%d %H:%M:%S")

        await tdatabase.store_reports(report_id,None,None,None,developer_reply,maintainer_name,1,replied_date=formatted_date)
        await pgdatabase.store_reports(report_id,None,None,None,developer_reply,maintainer_name,True,replied_date=formatted_date)
    except Exception as e:
        error_message = await format_for_user_ui(developer_chat_id, "REPLY ERROR", f"An error occurred while sending the message to the user: {e}")
        await bot.send_message(chat_id=developer_chat_id, text=error_message)

async def show_reports(bot,message):
    """List all pending reports to admins/maintainers with proper access."""
    chat_id = message.chat.id
    reports = await tdatabase.load_allreports()
    # if message.chat.id != BOT_DEVELOPER_CHAT_ID and message.chat.id != BOT_MAINTAINER_CHAT_ID:
    #     return
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids() # Fetch all admin chat ids
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()# Fetch all maintainer chat ids
    if chat_id not in admin_chat_ids and chat_id not in maintainer_chat_ids:
        return
    access_data = await managers_handler.get_access_data(chat_id)
    if chat_id in maintainer_chat_ids and access_data[3] != 1:
        await bot.send_message(chat_id,"Access denied. You don't have permission to use this command.")
        return
    if len(reports) == 0:
        empty_msg = await format_for_user_ui(chat_id, "PENDING REPORTS", "There are no pending reports.")
        await bot.send_message(chat_id, text=empty_msg)
        return
    for report in reports:
        unique_id = report[0]
        user_id = report[1]
        message_text = report[2]
        report_chat_id = report[3]
        submitted_date = report[4] if len(report) > 4 and report[4] else None
        date_header = f"\nSubmitted (IST): {submitted_date}" if submitted_date else ""
        report_body = f"From: @{user_id} (ID: {unique_id}){date_header}\n\n{message_text}"
        report_message = await format_for_user_ui(chat_id, "PENDING REPORT", report_body)
        await bot.send_message(chat_id, text=report_message)

async def show_replied_reports(bot,message):
    """List previously replied reports with maintainer name and message."""
    chat_id = message.chat.id
    reports = await tdatabase.load_all_replied_reports()
    # if message.chat.id != BOT_DEVELOPER_CHAT_ID and message.chat.id != BOT_MAINTAINER_CHAT_ID:
    #     return
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids() # Fetch all admin chat ids
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()# Fetch all maintainer chat ids
    if chat_id not in admin_chat_ids and chat_id not in maintainer_chat_ids:
        return
    access_data = await managers_handler.get_access_data(chat_id)
    if chat_id in maintainer_chat_ids and access_data[3] != 1:
        await bot.send_message(chat_id,"Access denied. You don't have permission to use this command.")
        return
    if len(reports) == 0:
        empty_msg = await format_for_user_ui(chat_id, "REPLIED REPORTS", "There are no replied reports.")
        await bot.send_message(chat_id, text=empty_msg)
        return
    for report in reports:
        unique_id = report[0]
        user_id = report[1]
        message_text = report[2]
        report_chat_id = report[3]
        replied_message = report[4]
        replied_maintainer = report[5]
        reply_status = report[6]
        submitted_date = report[7] if len(report) > 7 and report[7] else None
        replied_date = report[8] if len(report) > 8 and report[8] else None

        clean_replied_msg = replied_message.split("This is a reply from the bot developer.")[0].strip() if replied_message else ""
        dates_info = ""
        if submitted_date:
            dates_info += f"\nSubmitted (IST): {submitted_date}"
        if replied_date:
            dates_info += f"\nReplied (IST): {replied_date}"

        report_body = f"From: @{user_id} (ID: {unique_id}){dates_info}\n\n{message_text}\n\nReplied By: {replied_maintainer}\nReplied Message: {clean_replied_msg}"
        report_message = await format_for_user_ui(chat_id, "REPLIED REPORT", report_body)
        await bot.send_message(chat_id, text=report_message)

async def list_users(bot,chat_id):
    """Generate a QR code containing all active usernames (past 24h) and send it."""
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids() # Fetch all admin chat ids
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()# Fetch all maintainer chat ids
    if chat_id not in admin_chat_ids and chat_id not in maintainer_chat_ids:
        return
    access_data = await managers_handler.get_access_data(chat_id)
    if chat_id in maintainer_chat_ids and access_data[0] != 1:
        await bot.send_message(chat_id,"Access denied. You don't have permission to use this command.")
        return
    usernames = await tdatabase.fetch_usernames_total_users_db(only_active_24h=True)
    if not usernames:
        await bot.send_message(chat_id, "No active users recorded in the past 24 hours.")
        return
    users_list = ";".join(usernames)
    qr_code = pyqrcode.create(users_list)
    qr_image_path = "list_users_qr.png"
    qr_code.png(qr_image_path, scale=5)
    await bot.send_photo(
        chat_id, 
        photo=open(qr_image_path, 'rb'),
        caption=f"📋 **Daily Active Users**: {len(usernames)} user(s) in the past 24 hours."
    )
    os.remove(qr_image_path)


async def get_logs(bot, chat_id):
    """Send the current error log file to authorized users, if present."""
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids()  # Fetch all admin chat ids
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()  # Fetch all maintainer chat ids
    if chat_id not in admin_chat_ids and chat_id not in maintainer_chat_ids:
        return
    access_data = await managers_handler.get_access_data(chat_id)
    if chat_id in maintainer_chat_ids and access_data[9] != 1:
        await bot.send_message(chat_id, "Access denied. You don't have permission to use this command.")
        return
    
    data_dir = os.environ.get("DATA_DIR", "").strip() or "."
    log_file_name = os.path.join(data_dir, "bot_errors.log")
    temp_log_file_name = os.path.join(data_dir, "temp_bot_errors.log")
    
    if log_file_name in os.listdir():
        try:
            # Copy the log file to a temporary file
            shutil.copy(log_file_name, temp_log_file_name)
            
            # Send the temporary log file
            await bot.send_document(chat_id, temp_log_file_name)
            
            # Remove the temporary log file after sending
            os.remove(temp_log_file_name)
        except Exception as e:
            await bot.send_message(chat_id, f"Error: {e}")
    else:
        await bot.send_message(chat_id, "No log file found.")

async def total_users(bot,message):
    """Display user activity statistics (past 24h, today, and all-time)."""
    chat_id = message.chat.id
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids() # Fetch all admin chat ids
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()# Fetch all maintainer chat ids
    if chat_id not in admin_chat_ids and chat_id not in maintainer_chat_ids:
        return
    access_data = await managers_handler.get_access_data(chat_id)
    if chat_id in maintainer_chat_ids and access_data[0] != 1:
        await bot.send_message(chat_id,"Access denied. You don't have permission to use this command.")
        return
    total_count_24h = await tdatabase.fetch_number_of_total_users_db(only_active_24h=True)
    total_count_today = await tdatabase.fetch_daily_active_users_today()
    total_count_all = await tdatabase.fetch_number_of_total_users_db(only_active_24h=False)

    msg_text = (
        "📊 **User Activity Statistics**:\n\n"
        f"• **Active Users (Past 24 Hours)**: {total_count_24h}\n"
        f"• **Active Users Today (IST)**: {total_count_today}\n"
        f"• **All-Time Recorded Users**: {total_count_all}"
    )
    await bot.send_message(message.chat.id, msg_text)

async def clean_pending_reports(bot,message):
    """Clear all pending reports from both Postgres and local storage."""
    chat_id = message.chat.id
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids() # Fetch all admin chat ids
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()# Fetch all maintainer chat ids
    if chat_id not in admin_chat_ids and chat_id not in maintainer_chat_ids:
        return
    access_data = await managers_handler.get_access_data(chat_id)
    if chat_id in maintainer_chat_ids and access_data[5] != 1:
        await bot.send_message(chat_id,"Access denied. You don't have permission to use this command.")
        return
    await pgdatabase.clear_pending_reports()
    await tdatabase.clear_reports()
    await bot.send_message(chat_id,"Emptied the reports successfully")


async def perform_sync_credentials(bot):
    """Sync credentials from Postgres to local SQLite storage."""
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids()
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()
    try:
        credentials = await pgdatabase.get_all_credentials()
        if credentials is False:
            if admin_chat_ids:
                for chat_id in admin_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from credentials database")
            if maintainer_chat_ids:
                for chat_id in maintainer_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from credentials database")
            if not admin_chat_ids and not maintainer_chat_ids:
                print("Error retrieving data from credentials database")
            return
        if credentials is not None:
            for row in credentials:
                chat_id,username,password = row[0],row[1],row[2]
                await tdatabase.store_credentials_in_database(chat_id,username,password)
        else:
            print("There is no data present in the credential's database to sync with the local database.")
    except Exception as e:
        if admin_chat_ids:
            for chat_id in admin_chat_ids:
                await bot.send_message(chat_id,f"Error storing credentials to database : {e}")
        if maintainer_chat_ids:
            for chat_id in maintainer_chat_ids:
                await bot.send_message(chat_id,f"Error storing credentials to database : {e}")
        if not admin_chat_ids and not maintainer_chat_ids:
            print(f"Error storing credentials to database : {e}")

async def perform_sync_reports(bot):
    """Sync user reports from Postgres to local SQLite storage."""
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids()
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()
    try:
        reports = await pgdatabase.get_all_reports()
        if reports is False:
            if admin_chat_ids:
                for chat_id in admin_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from reports database")
            if maintainer_chat_ids:
                for chat_id in maintainer_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from reports database")
            if not admin_chat_ids and not maintainer_chat_ids:
                print("Error retrieving data from reports database")
            return
        if reports is not None:
            for row in reports:
                unique_id = row[0]
                user_id = row[1]
                message = row[2]
                chat_id = row[3]
                replied_message = row[4]
                replied_maintainer = row[5]
                reply_status = row[6]
                submitted_date = row[7] if len(row) > 7 else None
                replied_date = row[8] if len(row) > 8 else None
                await tdatabase.store_reports(unique_id,user_id,message,chat_id,replied_message,replied_maintainer,reply_status,submitted_date,replied_date)
        else:
            print("There is no data present in the report's database to sync with the local database.")
    except Exception as e:
        if admin_chat_ids:
            for chat_id in admin_chat_ids:
                await bot.send_message(chat_id,f"Error storing reports to local database : {e}")
        if maintainer_chat_ids:
            for chat_id in maintainer_chat_ids:
                await bot.send_message(chat_id,f"Error storing reports to local database : {e}")
        if not admin_chat_ids and not maintainer_chat_ids:
            print(f"Error storing reports to local database : {e}")

async def perform_sync_banned_users(bot):
    """Sync banned usernames list from Postgres to local SQLite."""
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids()
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()
    try:
        banned_users = await pgdatabase.get_all_banned_usernames()
        if banned_users is False:
            if admin_chat_ids:
                for chat_id in admin_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from banned users database")
            if maintainer_chat_ids:
                for chat_id in maintainer_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from banned users database")
            if not admin_chat_ids and not maintainer_chat_ids:
                print("Error retrieving data from banned users database")
            return
        if banned_users is not None:
            for row in banned_users: # Each row contains data like this <Record username='223235464'>
                banned_username = row[0] # Extracting username from the record
                await tdatabase.store_banned_username(banned_username.lower())
        else:
            print("There is no data present in the bannned user's database to sync with the local database.")
    except Exception as e:
        if admin_chat_ids:
            for chat_id in admin_chat_ids:
                await bot.send_message(chat_id,f"Error storing banned users to local database : {e}")
        if maintainer_chat_ids:
            for chat_id in maintainer_chat_ids:
                await bot.send_message(chat_id,f"Error storing banned users to local database : {e}")
        if not admin_chat_ids and not maintainer_chat_ids:
            print(f"Error storing banned users to local database : {e}")

async def perform_sync_user_settings(bot):
    """Sync user settings from Postgres to local SQLite (type-converted)."""
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids()
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()
    try:
        all_user_settings = await pgdatabase.get_all_user_settings()
        if all_user_settings is False:
            if admin_chat_ids:
                for chat_id in admin_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from user settings database")
            if maintainer_chat_ids:
                for chat_id in maintainer_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from user settings database")
            if not admin_chat_ids and not maintainer_chat_ids:
                print("Error retrieving data from user settings database")
            return
        if all_user_settings is not None:
            for row in all_user_settings:
                chat_id, attendance_threshold,biometric_threshold,traditional_ui,extract_title = row
                traditional_ui_sqlite = await tdatabase.pg_bool_to_sqlite_bool(traditional_ui)
                extract_title_sqlite = await tdatabase.pg_bool_to_sqlite_bool(extract_title)
                await user_settings.store_user_settings(chat_id, attendance_threshold,biometric_threshold,traditional_ui_sqlite,extract_title_sqlite)
        else:
            print("There is no data present in the user setting's database to sync with the local database.")
    except Exception as e :
        if admin_chat_ids:
            for chat_id in admin_chat_ids:
                await bot.send_message(chat_id,f"Error storing user settings to local database : {e}")
        if maintainer_chat_ids:
            for chat_id in maintainer_chat_ids:
                await bot.send_message(chat_id,f"Error storing user settings to local database : {e}")
        if not admin_chat_ids and not maintainer_chat_ids:
            print(f"Error storing user settings to local database : {e}")

async def perform_sync_bot_manager_data(bot):
    """Sync manager/admin roles and access flags from Postgres to SQLite."""
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids()
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()
    try:
        bot_managers_data = await pgdatabase.get_bot_managers_data()
        if bot_managers_data is False:
            if admin_chat_ids:
                for chat_id in admin_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from bot manager database")
            if maintainer_chat_ids:
                for chat_id in maintainer_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from bot manager database")
            if not admin_chat_ids and not maintainer_chat_ids:
                print("Error retrieving data from bot manager database")
            return
        if bot_managers_data is not None and bot_managers_data is not False:
            for row in bot_managers_data:
                chat_id,admin,maintainer,name,control_access,access_users,announcement,configure,show_reports_,reply_reports,clear_reports,ban_username,unban_username,manage_maintainer,logs = row
                admin_sqlite = await tdatabase.pg_bool_to_sqlite_bool(admin)
                maintainer_sqlite = await tdatabase.pg_bool_to_sqlite_bool(maintainer)
                access_users_sqlite = await tdatabase.pg_bool_to_sqlite_bool(access_users)
                announcement_sqlite = await tdatabase.pg_bool_to_sqlite_bool(announcement)
                configure_sqlite = await tdatabase.pg_bool_to_sqlite_bool(configure)
                show_reports_sqlite = await tdatabase.pg_bool_to_sqlite_bool(show_reports_)
                reply_reports_sqlite = await tdatabase.pg_bool_to_sqlite_bool(reply_reports)
                clear_reports_sqlite = await tdatabase.pg_bool_to_sqlite_bool(clear_reports)
                ban_username_sqlite = await tdatabase.pg_bool_to_sqlite_bool(ban_username)
                unban_username_sqlite = await tdatabase.pg_bool_to_sqlite_bool(unban_username)
                manage_maintainer_sqlite = await tdatabase.pg_bool_to_sqlite_bool(manage_maintainer)
                logs_sqlite = await tdatabase.pg_bool_to_sqlite_bool(logs)

                await managers_handler.store_bot_managers_data_in_database(
                                chat_id = chat_id,
                                admin=admin_sqlite,
                                maintainer= maintainer_sqlite,
                                name= name,
                                control_access= control_access,
                                access_users=access_users_sqlite,
                                announcement= announcement_sqlite,
                                configure= configure_sqlite,
                                show_reports= show_reports_sqlite,
                                reply_reports=reply_reports_sqlite,
                                clear_reports=clear_reports_sqlite,
                                ban_username= ban_username_sqlite,
                                unban_username= unban_username_sqlite,
                                manage_maintainers=manage_maintainer_sqlite,
                                logs= logs_sqlite
                            )
        else:
            print("There is no data present in the bot manager's database to sync with the local database.")
    except Exception as e:
        if admin_chat_ids:
            for chat_id in admin_chat_ids:
                await bot.send_message(chat_id,f"Error storing bot managers data to local database : {e}")
        if maintainer_chat_ids:
            for chat_id in maintainer_chat_ids:
                await bot.send_message(chat_id,f"Error storing bot managers data to local database : {e}")
        if not admin_chat_ids and not maintainer_chat_ids:
            print(f"Error storing bot managers data to local database : {e}")

async def perform_sync_index_data(bot):
    """Sync HTML parsing index values from Postgres to local storage."""
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids()
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()
    try:
        all_indexes = await pgdatabase.get_all_index_values()
        if all_indexes is False:
            if admin_chat_ids:
                for chat_id in admin_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from index database")
            if maintainer_chat_ids:
                for chat_id in maintainer_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from index database")
            if not admin_chat_ids and not maintainer_chat_ids:
                print("Error retrieving data from index database")
            return
        if all_indexes is not None:
            for row in all_indexes:
                name,indexes_dictionary = row
                await user_settings.store_index_values_to_restore(name,json.loads(indexes_dictionary))
        else:
            print("There is no data present in the index's database to sync with the local database.")
    except Exception as e :
        if admin_chat_ids:
            for chat_id in admin_chat_ids:
                await bot.send_message(chat_id,f"Error storing index to local database : {e}")
        if maintainer_chat_ids:
            for chat_id in maintainer_chat_ids:
                await bot.send_message(chat_id,f"Error storing index to local database : {e}")
        if not admin_chat_ids and not maintainer_chat_ids:
            print(f"Error storing index to local database : {e}")

async def perform_sync_cgpa_tracker(bot):
    """Sync CGPA tracker state from Postgres to local storage."""
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids()
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()
    try:
        all_tracker_details = await pgdatabase.get_all_cgpa_trackers()
        if all_tracker_details is False:
            if admin_chat_ids:
                for chat_id in admin_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from cgpa_tracker database")
            if maintainer_chat_ids:
                for chat_id in maintainer_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from cgpa_trackers database")
            if not admin_chat_ids and not maintainer_chat_ids:
                print("Error retrieving data from cgpa_tracker database")
            return
        if all_tracker_details is not None:
            for row in all_tracker_details:
                chat_id,status,current_cgpa = row
                status_sqlite = await tdatabase.pg_bool_to_sqlite_bool(status)
                await managers_handler.store_cgpa_tracker_details(chat_id,status_sqlite,current_cgpa)
        else:
            print("There is no data present in the cgpa_tracker database to sync with the local database.")
    except Exception as e :
        if admin_chat_ids:
            for chat_id in admin_chat_ids:
                await bot.send_message(chat_id,f"Error storing cgpa_tracker data to local database : {e}")
        if maintainer_chat_ids:
            for chat_id in maintainer_chat_ids:
                await bot.send_message(chat_id,f"Error storing cgpa_tracker data to local database : {e}")
        if not admin_chat_ids and not maintainer_chat_ids:
            print(f"Error storing cgpa_tracker data to local database : {e}")

async def perform_sync_cie_tracker(bot):
    """Sync CIE tracker state from Postgres to local storage."""
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids()
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()
    try:
        all_tracker_details = await pgdatabase.get_all_cie_tracker_data()
        if all_tracker_details is False:
            if admin_chat_ids:
                for chat_id in admin_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from cie_tracker database")
            if maintainer_chat_ids:
                for chat_id in maintainer_chat_ids:
                    await bot.send_message(chat_id,"Error retrieving data from cie_trackers database")
            if not admin_chat_ids and not maintainer_chat_ids:
                print("Error retrieving data from cie_tracker database")
            return
        if all_tracker_details is not None:
            for row in all_tracker_details:
                chat_id,status,current_cie_marks = row
                status_sqlite = await tdatabase.pg_bool_to_sqlite_bool(status)
                await managers_handler.store_cie_tracker_details(chat_id,status_sqlite,current_cie_marks)
        else:
            print("There is no data present in the cie_tracker database to sync with the local database.")
    except Exception as e :
        if admin_chat_ids:
            for chat_id in admin_chat_ids:
                await bot.send_message(chat_id,f"Error storing cie_tracker data to local database : {e}")
        if maintainer_chat_ids:
            for chat_id in maintainer_chat_ids:
                await bot.send_message(chat_id,f"Error storing cie_tracker data to local database : {e}")
        if not admin_chat_ids and not maintainer_chat_ids:
            print(f"Error storing cie_tracker data to local database : {e}")

_ACTIVE_UPDATE_ANNOUNCEMENT = None
_SEEN_UPDATE_CHAT_IDS = set()


def parse_schedule_time_ist(raw_time: str) -> str:
    """Parse an IST schedule timestamp into normalized 'YYYY-MM-DD HH:MM:SS' format.

    Accepts 'YYYY-MM-DD HH:MM', 'YYYY-MM-DD HH:MM:SS', 'YYYY-MM-DDTHH:MM',
    or 'HH:MM' (today in Asia/Kolkata, or tomorrow if HH:MM has already passed).
    """
    text = str(raw_time or "").strip()
    if not text:
        raise ValueError("Scheduled time cannot be empty.")

    ist = timezone("Asia/Kolkata")
    now_ist = datetime.now(ist)

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue

    for time_fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t_obj = datetime.strptime(text, time_fmt).time()
            candidate = now_ist.replace(hour=t_obj.hour, minute=t_obj.minute, second=t_obj.second, microsecond=0)
            if candidate <= now_ist:
                candidate = candidate + timedelta(days=1)
            return candidate.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue

    raise ValueError("Invalid time format. Use 'YYYY-MM-DD HH:MM' or 'HH:MM' (IST).")


async def refresh_active_update_cache():
    """Refresh the in-memory active post-update announcement and seen set from SQLite."""
    global _ACTIVE_UPDATE_ANNOUNCEMENT, _SEEN_UPDATE_CHAT_IDS
    try:
        active = await tdatabase.fetch_active_update_announcement()
        if not active:
            _ACTIVE_UPDATE_ANNOUNCEMENT = None
            _SEEN_UPDATE_CHAT_IDS = set()
            return None
        if not _ACTIVE_UPDATE_ANNOUNCEMENT or _ACTIVE_UPDATE_ANNOUNCEMENT.get("update_id") != active["update_id"]:
            _SEEN_UPDATE_CHAT_IDS = await tdatabase.fetch_seen_chat_ids(active["update_id"])
        _ACTIVE_UPDATE_ANNOUNCEMENT = active
        return active
    except Exception as exc:
        logging.debug("Could not refresh active update announcement cache: %s", exc)
        return _ACTIVE_UPDATE_ANNOUNCEMENT


async def maybe_send_update_announcement(bot, chat_id: int) -> bool:
    """Deliver the active post-update announcement once to ``chat_id`` after bot usage."""
    if not isinstance(chat_id, int) or chat_id <= 0:
        return False

    active = _ACTIVE_UPDATE_ANNOUNCEMENT
    if active is None:
        return False

    update_id = active.get("update_id")
    if not update_id or chat_id in _SEEN_UPDATE_CHAT_IDS:
        return False

    try:
        if await tdatabase.has_seen_update_announcement(update_id, chat_id):
            _SEEN_UPDATE_CHAT_IDS.add(chat_id)
            return False

        ui_mode = await user_settings.fetch_ui_bool(chat_id)
        raw_text = active["announcement_text"]
        if ui_mode and ui_mode[0] == 1:
            formatted = f"**WHAT'S NEW**\n\n{raw_text}"
        else:
            formatted = f"```WHAT'S NEW\n{raw_text}\n```"

        await bot.send_message(chat_id, formatted)
        _SEEN_UPDATE_CHAT_IDS.add(chat_id)
        await tdatabase.mark_update_announcement_seen(update_id, chat_id)
        try:
            await pgdatabase.mark_update_announcement_seen(update_id, chat_id)
        except Exception:
            pass
        return True
    except Exception as exc:
        logging.debug("Could not deliver post-update announcement to %s: %s", chat_id, exc)
        return False


async def perform_sync_announcements(bot):
    """Sync scheduled and post-update announcements from Postgres into local SQLite."""
    try:
        sched_rows = await pgdatabase.get_all_scheduled_announcements()
        if sched_rows:
            for row in sched_rows:
                await tdatabase.store_scheduled_announcement(
                    schedule_id=row[0],
                    announcement_text=row[1],
                    target=row[2],
                    recipient_chat_id=row[3],
                    username_pattern=row[4],
                    scheduled_at=row[5],
                    status=row[6],
                    created_by=row[7],
                    created_at=row[8],
                    updated_at=row[9],
                    sent_at=row[10],
                    result_summary=row[11],
                )
        upd_rows = await pgdatabase.get_all_update_announcements()
        if upd_rows:
            for row in upd_rows:
                await tdatabase.set_update_announcement(
                    update_id=row[0],
                    announcement_text=row[1],
                    active=bool(row[2]),
                    created_by=row[3],
                    created_at=row[4],
                )
        seen_rows = await pgdatabase.get_update_announcement_seen_rows()
        if seen_rows:
            for row in seen_rows:
                await tdatabase.mark_update_announcement_seen(row[0], row[1], seen_at=row[2])
    except Exception as exc:
        logging.debug("Skipping announcement sync from Postgres: %s", exc)
    await refresh_active_update_cache()


async def sync_databases(bot):
    """
    Run a one-way sync from Postgres into local SQLite for all categories.

    Args:
        bot: Pyrogram client used for optional admin/maintainer status reports.
    """
    await perform_sync_index_data(bot)
    await perform_sync_bot_manager_data(bot)
    await perform_sync_credentials(bot)
    await perform_sync_user_settings(bot)
    await perform_sync_banned_users(bot)
    await perform_sync_cgpa_tracker(bot)
    await perform_sync_cie_tracker(bot)
    await perform_sync_reports(bot)
    await perform_sync_announcements(bot)
    await perform_sync_issue_tracker(bot)


async def perform_sync_issue_tracker(bot=None):
    """Sync tracked issues and digest metadata from PostgreSQL to SQLite at startup."""
    try:
        rows = await pgdatabase.list_tracked_issues(status="all", limit=200)
        for item in rows or []:
            await tdatabase.upsert_tracked_issue(
                item["issue_id"],
                item["title"],
                error_signature=item.get("error_signature"),
                severity=item.get("severity") or "medium",
                status=item.get("status") or "open",
                proposed_fix=item.get("proposed_fix"),
                admin_suggestion=item.get("admin_suggestion"),
                commit_hash=item.get("commit_hash"),
            )
            if item.get("included_in_digest"):
                await tdatabase.mark_issues_digested([item["issue_id"]])
        pg_digest = await pgdatabase.get_bot_metadata("last_digest_date")
        if pg_digest:
            await tdatabase.set_bot_metadata("last_digest_date", pg_digest)
    except Exception as exc:
        logging.warning("Error syncing issue_tracker from PostgreSQL: %s", exc)

async def help_command(bot,message):
    """Show comprehensive, anti-forwarding protected interactive user guide."""
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else chat_id
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids()
    maintainer_chat_ids = await managers_handler.fetch_maintainer_chat_ids()
    is_manager = bool((user_id in admin_chat_ids) or (user_id in maintainer_chat_ids) or (chat_id in admin_chat_ids) or (chat_id in maintainer_chat_ids))

    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id)
        ui_mode = (0,)
    is_traditional = bool(ui_mode and ui_mode[0] == 1)

    kb = buttons.get_guide_keyboard(is_manager)
    guide_text = buttons.get_guide_text("main", traditional_ui=is_traditional)
    await bot.send_message(
        chat_id,
        text=guide_text,
        reply_markup=kb,
        protect_content=True
    )

async def reset_user_sessions_database(bot,message):
    """Admin-only: clear the local sessions table (force re-login for all)."""
    admin_chat_ids = await managers_handler.fetch_admin_chat_ids()
    chat_id = message.chat.id
    if chat_id in admin_chat_ids:
        await tdatabase.clear_sessions_table()
        await message.reply("Reset done")
