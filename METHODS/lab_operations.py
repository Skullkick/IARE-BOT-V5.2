"""
Lab record operations: discover labs, parse experiment lists, prepare upload
metadata, and submit PDFs to Samvidha.

This module works with user sessions from `tdatabase`, respects user UI
preferences from `user_settings`, coordinates with `labs_handler` for PDF file
handling (size checks, renaming, cleanup), and can leverage `pdf_compressor`
when uploads exceed size thresholds. All functions are async to integrate with
the bot's event loop, and no business logic is changed by these docstrings.
"""

from bs4 import BeautifulSoup
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from METHODS.portal_client import async_fetch_page, get_http_client
from DATABASE import user_settings,tdatabase
from METHODS import operations,labs_handler,pdf_compressor
from Buttons import buttons
import os, re
import logging

logger = logging.getLogger(__name__)

async def fetch_available_labs(bot,message,_retry:bool=True):
    """Return available labs for the logged-in user as a dict of name→code.

    Scrapes the lab record page, extracts the select options excluding the
    placeholder, and returns a mapping like {"Subject Name": "SUB123"}.
    """
    chat_id = message.chat.id
    # chat_id_in_pgdatabase = await pgdatabase.check_chat_id_in_pgb(chat_id)
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id) 
        ui_mode = (0,)
    session_data = await tdatabase.load_user_session(chat_id)
    if not session_data:
        auto_login_status = await operations.auto_login_by_database(bot,"message",chat_id)
        chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)#check Chat id in the database
        if auto_login_status is False and chat_id_in_local_database is False:
            # Login message if no user found in database based on chat_id
            if ui_mode[0] == 0:
                await bot.send_message(chat_id,text=operations.login_message_updated_ui)
            elif ui_mode[0] == 1:
                await bot.send_message(chat_id,text=operations.login_message_traditional_ui)
            return None
    session_data = await tdatabase.load_user_session(chat_id)

    # Access the Lab record page and retrieve the content
    lab_record_url = 'https://samvidha.iare.ac.in/home?action=labrecord_std'
    html_content = await async_fetch_page(lab_record_url, session_data.get('cookies') if session_data else None)
    if html_content is None:
        await bot.send_message(chat_id, "Error retrieving the available lab data.")
        return None
    if await operations.handle_password_change_if_required(bot, chat_id, html_content):
        return None
    chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
    if '<title>Samvidha - Campus Management Portal - IARE</title>' in html_content:
        if chat_id_in_local_database and _retry:
            await operations.silent_logout_user_if_logged_out(bot,chat_id)
            return await fetch_available_labs(bot,message,_retry=False)
        else:
            await operations.logout_user_if_logged_out(bot,chat_id)
        return None
    try:           
# Step 2: Parse HTML with BeautifulSoup
        soup = BeautifulSoup(html_content, "html.parser")
        
        # Step 3: Locate the <select> element
        select_element = soup.find('select', id='ddlsub_code')
        
        if not select_element:
            page_title = soup.title.get_text(strip=True) if soup.title else "N/A"
            content_node = (
                soup.select_one(".content-wrapper, .main-content, main, #main, .card-body")
                or soup.body
                or soup
            )
            page_snippet = content_node.get_text(" ", strip=True)[:600]
            snippet_lower = page_snippet.lower()
            if "last submission date over" in snippet_lower:
                logger.info(
                    "Lab submission deadline over for chat_id %s (title=%r)",
                    chat_id,
                    page_title,
                )
                return {"_notice": "Last Submission Date Over. Contact Dean Academics / HOD."}
            if "fee type" in snippet_lower and ("pay now" in snippet_lower or "track id" in snippet_lower):
                logger.info(
                    "Samvidha redirected to pending Fee Payment page in fetch_available_labs for chat_id %s (title=%r)",
                    chat_id,
                    page_title,
                )
                return {
                    "_notice": (
                        "Pending fee payment detected on your Samvidha account. "
                        "Please clear your pending fees on the Samvidha portal to access Lab Records."
                    )
                }
            try:
                data_dir = os.environ.get("DATA_DIR", "").strip() or "."
                os.makedirs(data_dir, exist_ok=True)
                debug_path = os.path.join(data_dir, f"debug_ddlsub_code_{chat_id}.html")
                with open(debug_path, "w", encoding="utf-8") as dbg_f:
                    dbg_f.write(html_content)
            except Exception:
                debug_path = "N/A"
            logger.error(
                "Missing ddlsub_code in fetch_available_labs for chat_id %s (title=%r, html=%s, body=%r)",
                chat_id,
                page_title,
                debug_path,
                page_snippet,
            )
            return None
        
        # Step 4: Extract lab details from <option> elements
        lab_details = {}
        for option in select_element.find_all('option'):
            lab_text = option.text.strip()
            if lab_text and lab_text != "Select Lab":  # Exclude the placeholder "Select Lab"
                parts = lab_text.split(" - ")
                if len(parts) >= 2:
                    sub_code = parts[0].strip()
                    sub_name = parts[1].strip()
                    lab_details[sub_name] = sub_code
                elif parts and parts[0].strip():
                    sub_name = parts[0].strip()
                    sub_code = option.get('value', '').strip() or sub_name
                    lab_details[sub_name] = sub_code

        return lab_details
    
    except Exception as e:
        logger.error("Error in fetch_available_labs for chat_id %s: %s", chat_id, e)
        return None
    
async def get_week_details(experiment_names,submitted_lab_records,all_weeks_numbers_bool:bool,submitted_weeks_bool:bool,not_submitted_weeks_bool:bool,can_delete_weeks_bool:bool):
    """Compute week lists from experiments HTML and submitted record data.

    Returns one of: all week numbers, submitted weeks, not-submitted weeks
    (excluding exempted), or deletable weeks based on boolean flags.
    """
    if not experiment_names or not submitted_lab_records:
        return []

    soup = BeautifulSoup(experiment_names, 'html.parser')
    rows = soup.find_all('tr')[1:]
    all_week_numbers = []

    for row in rows:
        week_text = row.find_all('td')[0].get_text(strip=True)
        week_number = re.findall(r'\d+', week_text)
        if week_number:
            all_week_numbers.append(int(week_number[0]))

# Extract the list of submitted weeks
    submitted_data = submitted_lab_records[0] 
    # print(submitted_data)
    submitted_weeks = []

    for week_no, entries in submitted_data.items():
        for entry in entries:
            # if entry['delete'] == 0:  # Check if the 'delete' flag is 0
            submitted_weeks.append(int(week_no))  # Add the week number to the list as an integer
    # Sort the weeks for better readability
    submitted_weeks = sorted(submitted_weeks)
    can_upload_list = [week for week in all_week_numbers if week not in submitted_weeks]
    can_upload_list_updated = [week for week in can_upload_list if week not in submitted_lab_records[1]]
    if all_weeks_numbers_bool is True:
        return all_week_numbers
    if submitted_weeks_bool is True:
        return submitted_weeks
    if not_submitted_weeks_bool is True:
        return can_upload_list_updated
    if can_delete_weeks_bool is True:
        return submitted_lab_records[1]
    
async def get_marks_by_week(submitted_lab_records, week_no):
    """Return marks for a given week if present and not exempted.

    Expects `submitted_lab_records` to be a tuple of (records_by_week, exempted).
    """
    records, exempted_weeks = submitted_lab_records
    week_key = str(week_no)
    if week_key in records and week_no not in exempted_weeks:
        week_records = records[week_key]
        # Assuming there's only one record per week
        if week_records:
            return week_records[0]['mark']
    return None

async def fetch_submitted_lab_records(bot,chat_id,user_details,sub_code):
    """Fetch submitted lab records for a subject and group them by week.

    Returns a tuple: (records_by_week: dict[str, list], weeks_with_delete: list[int]).
    """
    if not isinstance(user_details, dict):
        return None
    url = 'https://samvidha.iare.ac.in/pages/student/lab_records/ajax/day2day.php'
    headers = {
        'accept': 'application/json, text/javascript, */*; q=0.01',
        'accept-language': 'en-GB,en;q=0.5',
        'content-type': 'application/x-www-form-urlencoded; charset=UTF-8',
        'origin': 'https://samvidha.iare.ac.in',
        'referer': 'https://samvidha.iare.ac.in/home?action=labrecord_std',
        'sec-ch-ua': '"Not/A)Brand";v="8", "Chromium";v="126", "Brave";v="126"',
        'sec-ch-ua-mobile': '?0',
        'sec-ch-ua-platform': '"macOS"',
        'sec-fetch-dest': 'empty',
        'sec-fetch-mode': 'cors',
        'sec-fetch-site': 'same-origin',
        'sec-gpc': '1',
        'user-agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
        'x-requested-with': 'XMLHttpRequest',
    }
    data = {
        'rollno':user_details['roll_no'],
        'ay': user_details['ay'],
        'sub_code': sub_code,
        'action': 'day2day_lab',
    }
    # chat_id_in_pgdatabase = await pgdatabase.check_chat_id_in_pgb(chat_id)
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id) 
        ui_mode = (0,)
    session_data = await tdatabase.load_user_session(chat_id)
    if not session_data:
        auto_login_status = await operations.auto_login_by_database(bot,"message",chat_id)
        chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
        if auto_login_status is False and chat_id_in_local_database is False:
            # Login message if no user found in database based on chat_id
            if ui_mode[0] == 0:
                await bot.send_message(chat_id,text=operations.login_message_updated_ui)
            elif ui_mode[0] == 1:
                await bot.send_message(chat_id,text=operations.login_message_traditional_ui)
            return
    session_data = await tdatabase.load_user_session(chat_id)
    
    client = get_http_client()
    response = await client.post(url, headers=headers, cookies=session_data.get('cookies') if session_data else None, data=data)
    
    # Check if the response is successful
    if response.status_code != 200:
        await bot.send_message(chat_id,f"Failed to fetch lab records: {response.status_code}")
        return
    
    # Parse the JSON data
    json_data = response.json()
    
    # Initialize a dictionary to store records grouped by week number
    data_by_week = {}

    # Process the data to group by week_no
    for record in (json_data.get('data') or []):
        week_no = record['week_no']
        if week_no not in data_by_week:
            data_by_week[week_no] = []
        data_by_week[week_no].append(record)
    
    weeks_with_delete = [int(entry['week_no']) for key in data_by_week for entry in data_by_week[key] if entry['delete'] == 1]

    # return weeks_with_delete
    return data_by_week,weeks_with_delete

async def get_view_pdf_url(sub_code,user_details,week_no):
    """Build and return the public S3 URL for a stored lab PDF for a week."""
    if not isinstance(user_details, dict):
        return None
    roll_no = user_details['roll_no'].upper()
    current_sem = user_details['current_sem'].upper()
    url = f'https://iare-data.s3.ap-south-1.amazonaws.com/uploads/STUDENTS/{roll_no}/LAB/SEM{current_sem}/{sub_code}/{roll_no}_week{week_no}.pdf'
    return url

async def delete_lab_record(bot,chat_id,sub_code, user_details, week_number):
    """Delete a previously submitted lab record for a given week.

    Issues the day2day_lab_delete action and returns the JSON response.
    """
    if not isinstance(user_details, dict):
        return {"status": "error", "msg": "Could not retrieve user lab details. Please /login and try again."}
    url = 'https://samvidha.iare.ac.in/pages/student/lab_records/ajax/day2day'
    headers = {
        'accept': '*/*',
        'accept-language': 'en-GB,en;q=0.5',
        'content-type': 'application/x-www-form-urlencoded; charset=UTF-8',
        'origin': 'https://samvidha.iare.ac.in',
        'referer': 'https://samvidha.iare.ac.in/home?action=labrecord_std',
        'sec-ch-ua': '"Not/A)Brand";v="8", "Chromium";v="126", "Brave";v="126"',
        'sec-ch-ua-mobile': '?0',
        'sec-ch-ua-platform': '"macOS"',
        'sec-fetch-dest': 'empty',
        'sec-fetch-mode': 'cors',
        'sec-fetch-site': 'same-origin',
        'user-agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
        'x-requested-with': 'XMLHttpRequest',
    }
    data = {
        'rollno': user_details['roll_no'],
        'ay': user_details['ay'],
        'sub_code': sub_code,
        'week_no': week_number,
        'sem': user_details['current_sem'],
        'action': 'day2day_lab_delete',
    }
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id) 
        ui_mode = (0,)
    session_data = await tdatabase.load_user_session(chat_id)
    if not session_data:
        auto_login_status = await operations.auto_login_by_database(bot,"message",chat_id)
        chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
        if auto_login_status is False and chat_id_in_local_database is False:
            # Login message if no user found in database based on chat_id
            if ui_mode[0] == 0:
                await bot.send_message(chat_id,text=operations.login_message_updated_ui)
            elif ui_mode[0] == 1:
                await bot.send_message(chat_id,text=operations.login_message_traditional_ui)
            return
    session_data = await tdatabase.load_user_session(chat_id)
    
    client = get_http_client()
    response = await client.post(url, headers=headers, data=data, cookies=session_data.get('cookies') if session_data else None)
    return response.json()

async def get_subject_name(subject_code,lab_details):
    """Return subject name for a given subject code from lab_details dict.

    lab_details should be a mapping of {subject_name: subject_code}.
    """
    if not isinstance(lab_details, dict):
        return str(subject_code)
    return next((subject_name for subject_name, value in lab_details.items() if value == subject_code), str(subject_code))

async def user_lab_data(bot,chat_id,_retry:bool=True):
    """Extract and return user upload metadata from the lab record page.

    Returns a dict with keys: ay, roll_no, current_sem, lab_batch_no, dept_id, sec.
    """
    # chat_id_in_pgdatabase = await pgdatabase.check_chat_id_in_pgb(chat_id)
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id) 
        ui_mode = (0,) 
    session_data = await tdatabase.load_user_session(chat_id)
    if not session_data:
        auto_login_status = await operations.auto_login_by_database(bot,"message",chat_id)
        chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)#check Chat id in the database
        if auto_login_status is False and chat_id_in_local_database is False:
            # Login message if no user found in database based on chat_id
            if ui_mode[0] == 0:
                await bot.send_message(chat_id,text=operations.login_message_updated_ui)
            elif ui_mode[0] == 1:
                await bot.send_message(chat_id,text=operations.login_message_traditional_ui)
            return None
    session_data = await tdatabase.load_user_session(chat_id)
    url = 'https://samvidha.iare.ac.in/home?action=labrecord_std'
    html_content = await async_fetch_page(url, session_data.get('cookies') if session_data else None)
    if html_content is None:
        return None
    if await operations.handle_password_change_if_required(bot, chat_id, html_content):
        return None
    soup = BeautifulSoup(html_content, 'html.parser')
    chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
    if '<title>Samvidha - Campus Management Portal - IARE</title>' in html_content:
        if chat_id_in_local_database and _retry:
            await operations.silent_logout_user_if_logged_out(bot,chat_id)
            return await user_lab_data(bot,chat_id,_retry=False)
        else:
            await operations.logout_user_if_logged_out(bot,chat_id)
        return None
    try:
        academic_year = soup.find('input', id='ay')['value'].strip()
    except TypeError:
        academic_year = 'Not Found'

    try:
        roll_no = soup.find('input', id='rollno')['value'].strip()
    except TypeError:
        roll_no = 'Not Found'

    try:
        semester = soup.find('input', id='current_sem')['value'].strip()
    except TypeError:
        semester = 'Not Found'

    try:
        lab_batch_no = soup.find('input', id='lab_batch_no')['value'].strip()
    except TypeError:
        lab_batch_no = 'Not Found'
    
    try:
        dept_id = soup.find('input',id= 'dept_id')['value'].strip()
    except TypeError:
        dept_id = 'Not Found'

    try:
        sec = soup.find('input',id='sec')['value'].strip()
    except TypeError:
        sec = 'Not Found'

    user_details = {
        'ay': academic_year,
        'roll_no': roll_no,
        'current_sem': semester,
        'lab_batch_no': lab_batch_no,
        'dept_id':dept_id,
        'sec':sec,
    }
    return user_details

async def fetch_experiment_names_html(bot,chat_id,user_details, sub_code)->str:
    """Return HTML snippet listing experiment names for a given subject code."""
    if not isinstance(user_details, dict):
        return None
    url = 'https://samvidha.iare.ac.in/pages/student/lab_records/ajax/day2day.php'
    headers = {
        'accept': '*/*',
        'accept-language': 'en-GB,en;q=0.5',
        'content-type': 'application/x-www-form-urlencoded; charset=UTF-8',
        'origin': 'https://samvidha.iare.ac.in',
        'referer': 'https://samvidha.iare.ac.in/home?action=labrecord_std',
        'sec-ch-ua': '"Not/A)Brand";v="8", "Chromium";v="126", "Brave";v="126"',
        'sec-ch-ua-mobile': '?0',
        'sec-ch-ua-platform': '"macOS"',
        'sec-fetch-dest': 'empty',
        'sec-fetch-mode': 'cors',
        'sec-fetch-site': 'same-origin',
        'user-agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
        'x-requested-with': 'XMLHttpRequest',
    }
    data = {
        'ay': user_details['ay'],
        'sub_code': sub_code,
        'action': 'get_exp_list',
    }
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id) 
        ui_mode = (0,)
    session_data = await tdatabase.load_user_session(chat_id)
    if not session_data:
        auto_login_status = await operations.auto_login_by_database(bot,"message",chat_id)
        chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)#check Chat id in the database
        if auto_login_status is False and chat_id_in_local_database is False:
            # Login message if no user found in database based on chat_id
            if ui_mode[0] == 0:
                await bot.send_message(chat_id,text=operations.login_message_updated_ui)
            elif ui_mode[0] == 1:
                await bot.send_message(chat_id,text=operations.login_message_traditional_ui)
            return None
    session_data = await tdatabase.load_user_session(chat_id)
    if not session_data:
        return None
    client = get_http_client()
    response = await client.post(url, headers=headers, data=data, cookies=session_data.get('cookies') if session_data else None)
    return response.text

async def get_experiment_title(experiment_names_html, week_no):
    """Extract and return the experiment title for a specific week from HTML.

    Returns None if the table structure is missing or the week is not found.
    """
    soup = BeautifulSoup(experiment_names_html, 'html.parser')
    table = soup.find('table', class_='table')

    if not table:
        return None
    try:
        rows = table.find_all('tr')
        for row in rows[1:]:  # Start from index 1 to skip header row
            cells = row.find_all('td')
            week_number = cells[0].get_text().strip()
            if week_number == f"Week-{week_no}":
                experiment_title = cells[2].get_text().strip() 

        return experiment_title
    except Exception:
        return None

async def get_upload_details(week_no, exp_title, file_name, file_path):
    """Build a dict of upload parameters for the lab record submission."""
    upload_details = {
        'week_no': week_no,
        'exp_title': exp_title,
        'file_name': file_name,
        'file_path': file_path
    }
    return upload_details

async def upload_pdf(bot,message,sub_code,user_details,upload_details):
    """Upload a lab PDF to Samvidha using multipart form submission.

    Returns the server JSON response.
    """
    if not isinstance(user_details, dict):
        return {"status": "error", "msg": "Could not retrieve student lab details from Samvidha. Please /login and try again."}
    url = 'https://samvidha.iare.ac.in/pages/student/lab_records/ajax/day2day'
    headers = {
        'accept': '*/*',
        'accept-language': 'en-GB,en;q=0.5',
        'origin': 'https://samvidha.iare.ac.in',
        'referer': 'https://samvidha.iare.ac.in/home?action=labrecord_std',
        'sec-ch-ua': '"Not/A)Brand";v="8", "Chromium";v="126", "Brave";v="126"',
        'sec-ch-ua-mobile': '?0',
        'sec-ch-ua-platform': '"macOS"',
        'sec-fetch-dest': 'empty',
        'sec-fetch-mode': 'cors',
        'sec-fetch-site': 'same-origin',
        'user-agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
        'x-requested-with': 'XMLHttpRequest',
    }
    with open(upload_details['file_path'], 'rb') as f:
        pdf_content = f.read()

    files = {
        'prog_doc': (upload_details['file_name'], pdf_content, 'application/pdf'),
    }
    data = {
        'ay': user_details['ay'],
        'rollno': user_details['roll_no'],
        'current_sem': user_details['current_sem'],
        'dept_id': user_details['dept_id'],
        'sec': user_details['sec'],
        'sub_code': sub_code,
        'lab_batch_no': user_details['lab_batch_no'],
        'week_no': upload_details['week_no'],
        'exp_title': upload_details['exp_title'],
        'action': 'upload_lab_record_student',
    }
    chat_id = message.chat.id
    ui_mode = await user_settings.fetch_ui_bool(chat_id)
    if ui_mode is None:
        await user_settings.set_user_default_settings(chat_id) 
        ui_mode = (0,) 
    session_data = await tdatabase.load_user_session(chat_id)
    if not session_data:
        auto_login_status = await operations.auto_login_by_database(bot,"message",chat_id)
        chat_id_in_local_database = await tdatabase.check_chat_id_in_database(chat_id)
        if auto_login_status is False and chat_id_in_local_database is False:
            if ui_mode[0] == 0:
                await bot.send_message(chat_id,text=operations.login_message_updated_ui)
            elif ui_mode[0] == 1:
                await bot.send_message(chat_id,text=operations.login_message_traditional_ui)
            return {"status": "error", "msg": "User session unavailable. Please /login and try again."}
    session_data = await tdatabase.load_user_session(chat_id)
    if not session_data:
        return {"status": "error", "msg": "User session unavailable. Please /login and try again."}
    client = get_http_client()
    response = await client.post(url, headers=headers, data=data, files=files, cookies=session_data.get('cookies') if session_data else None)
    return response.json()


async def upload_lab_record(bot,message,title,subject_code,week_no,bypass_confirmation=False):
    """Orchestrate lab record upload: compress if needed, gather metadata, submit.

    Coordinates size checks and compression, constructs upload details, submits
    the PDF, and reports success/failure to the user. Cleans up local files and
    temporary indices regardless of outcome.
    """
    # chat_id of the user based on the message sent by the user
    chat_id = message.chat.id
    message_sent_when_started = await bot.send_message(chat_id,"Initiated retrieval of necessary data for uploading.")
    pdf_folder = "pdfs"
    check_present, check_compress = await labs_handler.check_recieved_pdf_file(bot, chat_id)
    if not check_compress and await labs_handler.check_pdf_size_above_1mb(chat_id) is True:
        message_of_pdf_operation_start = await bot.edit_message_text(chat_id,message_sent_when_started.id,"PDF Above 1 MB Trying to Compress")
        if pdf_compressor.use_pdf_compress_scrape is True and await labs_handler.get_pdf_size(bot,chat_id) > 5:
            pdf_compression = await pdf_compressor.compress_pdf_scrape(bot,message)
            compress_pdf_status,status_message = pdf_compression
            if compress_pdf_status is False:
                await bot.send_message(chat_id,status_message)
            else:
                message_of_pdf_operation = await bot.edit_message_text(chat_id,message_of_pdf_operation_start.id,"Compressed PDF Successfully.")

        else:
            if await pdf_compressor.compress_pdf(bot,chat_id) is True:
                message_of_pdf_operation = await bot.edit_message_text(chat_id,message_of_pdf_operation_start.id,"Compressed Pdf Successfully.")
                check,size = await labs_handler.check_pdf_size_after_compression(chat_id)
                if check is True:
                    failed_message = f"""
● ERROR : Unable to reduce the PDF file size to less than 1MB.

● PDF Size : {size}"""
                    await bot.send_message(chat_id,failed_message)
                    await labs_handler.remove_pdf_file(bot, chat_id)
                    await tdatabase.delete_indexes_and_title_info(chat_id)
                    await tdatabase.delete_pdf_status_info(chat_id)
                    pdf_compressor.clear_compression_metrics(chat_id)
                    await buttons.start_user_buttons(bot, message)
                    return

                # If aggressive compression was applied and not yet confirmed by user, prompt with preview & buttons
                if not bypass_confirmation:
                    metrics = pdf_compressor.get_compression_metrics(chat_id)
                    if metrics and metrics.get("is_high_compression"):
                        compressed_file_path = os.path.abspath(f"pdfs/C-{chat_id}-comp.pdf")
                        if os.path.exists(compressed_file_path):
                            try:
                                await bot.send_document(
                                    chat_id,
                                    document=compressed_file_path,
                                    caption="📄 **Preview of Compressed Lab Record**"
                                )
                            except Exception:
                                pass

                        initial_mb = metrics.get("initial_size", 0) / (1024 * 1024)
                        final_kb = metrics.get("final_size", 0) / 1024
                        grayscale_note = "• Converted to grayscale to maximize compression.\n" if metrics.get("grayscale") else ""

                        prompt_text = (
                            f"⚠️ **High Compression Notice**\n\n"
                            f"Your document required aggressive compression to meet Samvidha's 1MB limit:\n"
                            f"• **Original Size:** {initial_mb:.2f} MB\n"
                            f"• **Compressed Size:** {final_kb:.1f} KB\n"
                            f"{grayscale_note}\n"
                            f"Please inspect the document preview above.\n"
                            f"How would you like to proceed?"
                        )

                        confirmation_buttons = InlineKeyboardMarkup([
                            [
                                InlineKeyboardButton("Confirm", callback_data="confirm_lab_upload"),
                                InlineKeyboardButton("Resend", callback_data="resend_lab_pdf")
                            ],
                            [
                                InlineKeyboardButton("Cancel", callback_data="cancel_complete_lab_operation")
                            ]
                        ])

                        await bot.send_message(chat_id, prompt_text, reply_markup=confirmation_buttons)
                        return
    else:
        message_of_pdf_operation = message_sent_when_started
    extracted_user_details = await user_lab_data(bot,chat_id)
    labs_data = await fetch_available_labs(bot,message)
    if not isinstance(extracted_user_details, dict) or not isinstance(labs_data, dict):
        await labs_handler.remove_pdf_file(bot, chat_id)
        await tdatabase.delete_indexes_and_title_info(chat_id)
        await tdatabase.delete_pdf_status_info(chat_id)
        pdf_compressor.clear_compression_metrics(chat_id)
        await bot.edit_message_text(
            chat_id,
            message_of_pdf_operation.id,
            "Unable to retrieve your lab profile from Samvidha right now. Please try /login again and re-upload your PDF.",
        )
        await buttons.start_user_buttons(bot, message)
        return
    selected_subject_name = await get_subject_name(subject_code,labs_data)
    # Folder name containg pdfs
    pdf_folder = "pdfs"
    # Check Whether the pdf is present or not, If the pdf is present gets the compression status
    check_present , check_compress = await labs_handler.check_recieved_pdf_file(bot,chat_id)
    if not check_present:
        await bot.send_message(chat_id, "No PDF file found for upload. Please send your experiment PDF again.")
        await buttons.start_user_buttons(bot, message)
        return

    if check_compress is True:
        pdf_folder = os.path.join(pdf_folder,f"C-{chat_id}-comp.pdf")
    else:
        pdf_folder = os.path.join(pdf_folder,f"C-{chat_id}.pdf")
    pdf_file_path = os.path.abspath(pdf_folder)
    pdf_size = await labs_handler.get_pdf_size(bot,chat_id)

    renamed_pdf_name, updated_pdf_file_path = None, None
    try:
        renamed_pdf_name, updated_pdf_file_path = await labs_handler.rename_to_upload_pdf(pdf_file_path, chat_id, week_no)
        message_text_before_uploading = f"""
```UPLOAD INITIATED
⫸ STATUS : UPLOADING

⫸ UPLOAD DETAILS :

TITLE : {title} 

SUBJECT : {selected_subject_name}

WEEK : {f"Week - {week_no}"}

PDF SIZE : {pdf_size}MB
```
"""
        message_before_start_upload = await bot.edit_message_text(chat_id, message_of_pdf_operation.id, message_text_before_uploading)
        try:
            upload_details = await get_upload_details(week_no, title, file_name=renamed_pdf_name, file_path=updated_pdf_file_path)
            lab_record_upload_json = await upload_pdf(bot, message, subject_code, extracted_user_details, upload_details=upload_details)
            if not isinstance(lab_record_upload_json, dict):
                lab_record_upload_json = {"status": "error", "msg": "Invalid or empty response from Samvidha."}
        except Exception as e:
            logger.error("Exception during upload_pdf for chat_id %s: %s", chat_id, e)
            lab_record_upload_json = {"status": "error", "msg": f"Upload failed: {e}"}

        if lab_record_upload_json.get('status') == "error":
            UNSUCCESSFULL_UPLOAD_MESSAGE = f"""
    ```UPLOAD FAILED
⫸ STATUS : FAILED

⫸ ERROR : {lab_record_upload_json.get('msg', 'Upload error')}

⫸ UPLOAD DETAILS :

● TITLE : {title} 

● SUBJECT : {selected_subject_name}

● WEEK : {f"Week - {week_no}"}

    ```
    """
            await tdatabase.delete_indexes_and_title_info(chat_id)
            await bot.edit_message_text(chat_id, message_before_start_upload.id, UNSUCCESSFULL_UPLOAD_MESSAGE)
        else:
            SUCCESSFULL_UPLOAD_MESSAGE = f"""
    ```UPLOAD SUCCESS
⫸ STATUS : {lab_record_upload_json.get('status', 'SUCCESS').upper()}

⫸ STATUS MESSAGE : {lab_record_upload_json.get('msg', 'Success')}

⫸ Upload details :

● TITLE : {title}

● SUBJECT : {selected_subject_name}

● WEEK : {f"Week - {week_no}"}

● PDF SIZE : {pdf_size}MB
    ``` 
    """
            await tdatabase.delete_indexes_and_title_info(chat_id)
            await bot.edit_message_text(chat_id, message_before_start_upload.id, SUCCESSFULL_UPLOAD_MESSAGE)
    finally:
        # Guarantee removal of all PDF files: renamed file, raw file, compressed file
        if updated_pdf_file_path and os.path.exists(updated_pdf_file_path):
            try:
                os.remove(updated_pdf_file_path)
            except Exception:
                pass
        await labs_handler.remove_pdf_file(bot, chat_id)
        await tdatabase.delete_pdf_status_info(chat_id)
        pdf_compressor.clear_compression_metrics(chat_id)

    await buttons.start_user_buttons(bot, message)

