
import io
import json
import re
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from urllib.parse import unquote, urljoin
from zoneinfo import ZoneInfo

import pdfplumber
import requests
from bs4 import BeautifulSoup


SITE = (
    "https://ktps24.ru/life/call-schedule/"
    "raspisanie-korpus-a/"
)
GROUP = "МСР51/52"
OUTPUT = Path("schedule.json")
TIMEZONE = ZoneInfo("Asia/Krasnoyarsk")

HEADERS = {
    "User-Agent": "Mozilla/5.0 KTPS-Personal-Schedule/2.0"
}

WEEKDAY_SLOTS = {
    1: ("08:30", "09:15"),
    2: ("09:20", "10:05"),
    3: ("10:15", "11:00"),
    4: ("11:05", "11:50"),
    5: ("12:20", "13:05"),
    6: ("13:10", "13:55"),
    7: ("14:05", "14:50"),
    8: ("14:55", "15:40"),
    9: ("15:50", "16:35"),
    10: ("16:40", "17:25"),
}

SATURDAY_SLOTS = {
    1: ("08:15", "09:15"),
    2: ("09:25", "10:25"),
    3: ("10:35", "11:35"),
    4: ("11:45", "12:45"),
}

WEEKDAYS_RU = (
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
)


def log(message):
    print("[KTPS]", message, flush=True)


def normalize(value):
    return re.sub(
        r"[\s\u00a0]+",
        "",
        str(value or "")
    ).upper().replace("Ё", "Е")


def clean_text(value):
    return re.sub(
        r"\s+",
        " ",
        str(value or "").replace("\xa0", " ")
    ).strip()


def extract_date(value):
    value = unquote(str(value or ""))

    match = re.search(
        r"(?<!\d)(\d{2})[._-](\d{2})[._-](20\d{2})(?!\d)",
        value
    )

    if not match:
        return None

    day, month, year = match.groups()

    try:
        return date(
            int(year),
            int(month),
            int(day)
        ).isoformat()
    except ValueError:
        return None


def get_page():
    response = requests.get(
        SITE,
        headers=HEADERS,
        timeout=40
    )
    response.raise_for_status()
    return response.text


def find_pdfs(html):
    soup = BeautifulSoup(html, "html.parser")
    documents = {}

    for link in soup.find_all("a", href=True):
        href = link["href"].strip()

        if ".pdf" not in href.lower():
            continue

        url = urljoin(SITE, href)
        label = " ".join(link.parent.stripped_strings)

        document_date = (
            extract_date(label)
            or extract_date(url)
        )

        if not document_date:
            continue

        documents.setdefault(
            document_date,
            {
                "date": document_date,
                "url": url
            }
        )

    result = list(documents.values())
    result.sort(key=lambda item: item["date"])

    return result


def parse_header(value):
    text = clean_text(value).lower()

    match = re.search(
        r"(?<!\d)(\d{1,2})"
        r"(?:\s*/\s*(\d{1,2}))?"
        r"\s*(урок|лента|пара)",
        text
    )

    if not match:
        return None

    first = int(match.group(1))
    last = int(match.group(2) or first)
    kind = "лента" if match.group(3) == "лента" else "урок"

    return {
        "first": first,
        "last": last,
        "kind": kind
    }


def find_group_table(pdf):
    for page_number, page in enumerate(pdf.pages, start=1):
        try:
            tables = page.find_tables()
        except Exception:
            tables = []

        for table in tables:
            rows = table.extract()

            for group_row_index, row in enumerate(rows):
                if not row:
                    continue

                group_found = any(
                    normalize(cell) == normalize(GROUP)
                    for cell in row
                    if cell
                )

                if not group_found:
                    continue

                header_row_index = None

                for index in range(group_row_index - 1, -1, -1):
                    candidate = rows[index] or []

                    if any(parse_header(cell) for cell in candidate):
                        header_row_index = index
                        break

                if header_row_index is None:
                    continue

                return {
                    "page_number": page_number,
                    "table": table,
                    "rows": rows,
                    "group_row_index": group_row_index,
                    "header_row_index": header_row_index,
                }

    return None


def extract_subject_and_room(raw_text):
    text = clean_text(raw_text)
    room = None

    room_patterns = [
        (
            r"\b(?:каб(?:инет)?|к)\.?\s*(\d{2,4}[а-я]?)\s*$",
            lambda m: "каб. " + m.group(1)
        ),
        (
            r"\b(спортзал)\s*$",
            lambda m: "спортзал"
        ),
        (
            r"\b(актовый\s+зал)\s*$",
            lambda m: "актовый зал"
        ),
        (
            r"\b(дистанционно)\s*$",
            lambda m: "дистанционно"
        ),
    ]

    for pattern, formatter in room_patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)

        if match:
            room = formatter(match)
            text = text[:match.start()].strip(" ,;—-")
            break

    return text or clean_text(raw_text), room


def unique_texts(values):
    result = []
    seen = set()

    for value in values:
        value = clean_text(value)
        key = normalize(value)

        if value and key not in seen:
            seen.add(key)
            result.append(value)

    return result


def get_group_cells(
    header_row,
    header_cells,
    group_row,
    group_cells
):
    headers = []

    for column_index, value in enumerate(header_row):
        if column_index == 0 or not value:
            continue

        spec = parse_header(value)

        if not spec:
            continue

        bbox = (
            header_cells[column_index]
            if column_index < len(header_cells)
            else None
        )

        if not bbox:
            continue

        headers.append({
            **spec,
            "column": column_index,
            "center_x": (bbox[0] + bbox[2]) / 2,
        })

    assigned = defaultdict(list)

    for column_index, value in enumerate(group_row):
        if column_index == 0 or not value:
            continue

        bbox = (
            group_cells[column_index]
            if column_index < len(group_cells)
            else None
        )

        if not bbox:
            continue

        x0, _, x1, _ = bbox
        text = clean_text(value)

        for header in headers:
            if x0 - 1 <= header["center_x"] <= x1 + 1:
                for lesson_number in range(
                    header["first"],
                    header["last"] + 1
                ):
                    assigned[lesson_number].append(text)

    for lesson_number in list(assigned):
        assigned[lesson_number] = unique_texts(
            assigned[lesson_number]
        )

    return headers, assigned


def make_practice_schedule(raw_text, page_number):
    lower = raw_text.lower().replace("ё", "е")

    if "учебная практика" in lower:
        subject = "Учебная практика"
        start_options = ["08:15", "12:20"]
    else:
        subject = "Производственная практика"
        start_options = []

    _, room = extract_subject_and_room(
        raw_text.replace(GROUP, "")
    )

    result = {
        "type": "practice",
        "group": GROUP,
        "subject": subject,
        "room": room,
        "raw_text": clean_text(raw_text),
        "page": page_number,
    }

    if start_options:
        result["start_options"] = start_options
        result["active_until"] = "12:20"

    return result


def parse_schedule_pdf(pdf_bytes, document_date, source_url):
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        found = find_group_table(pdf)

        if found is None:
            raise RuntimeError(
                f"Группа {GROUP} не найдена в таблице"
            )

        page_number = found["page_number"]
        table = found["table"]
        rows = found["rows"]
        group_row_index = found["group_row_index"]
        header_row_index = found["header_row_index"]

        header_row = rows[header_row_index]
        group_row = rows[group_row_index]

        header_cells = table.rows[header_row_index].cells
        group_cells = table.rows[group_row_index].cells

        headers, assigned = get_group_cells(
            header_row,
            header_cells,
            group_row,
            group_cells
        )

        raw_row_text = " ".join(
            clean_text(value)
            for value in group_row
            if value
        )

        if re.search(
            r"\b(?:учебная|производственная)\s+практика\b",
            raw_row_text,
            flags=re.IGNORECASE
        ):
            return make_practice_schedule(
                raw_row_text,
                page_number
            )

        parsed_date = date.fromisoformat(document_date)
        is_saturday = parsed_date.weekday() == 5

        lessons = []

        if is_saturday:
            for header in headers:
                if header["kind"] != "лента":
                    continue

                number = header["first"]
                values = assigned.get(number, [])

                if not values:
                    continue

                raw_text = " / ".join(values)
                subject, room = extract_subject_and_room(raw_text)

                start_time, end_time = SATURDAY_SLOTS.get(
                    number,
                    (None, None)
                )

                lessons.append({
                    "pair_number": number,
                    "unit_type": "лента",
                    "lesson_numbers": [number],
                    "start": start_time,
                    "end": end_time,
                    "subject": subject,
                    "room": room,
                    "raw_text": raw_text,
                    "parts": [{
                        "lesson_number": number,
                        "start": start_time,
                        "end": end_time,
                        "subject": subject,
                        "room": room,
                    }],
                    "mini_break": None,
                })

        else:
            max_lesson = max(
                [
                    header["last"]
                    for header in headers
                    if header["kind"] == "урок"
                ] or [8]
            )

            max_pair = (max_lesson + 1) // 2

            for pair_number in range(1, max_pair + 1):
                lesson_numbers = (
                    pair_number * 2 - 1,
                    pair_number * 2
                )

                parts = []

                for lesson_number in lesson_numbers:
                    values = assigned.get(lesson_number, [])

                    if not values:
                        continue

                    raw_text = " / ".join(values)
                    subject, room = extract_subject_and_room(raw_text)

                    start_time, end_time = WEEKDAY_SLOTS.get(
                        lesson_number,
                        (None, None)
                    )

                    parts.append({
                        "lesson_number": lesson_number,
                        "start": start_time,
                        "end": end_time,
                        "subject": subject,
                        "room": room,
                        "raw_text": raw_text,
                    })

                if not parts:
                    continue

                subjects = unique_texts(
                    part["subject"] for part in parts
                )

                rooms = unique_texts(
                    part["room"] for part in parts
                    if part["room"]
                )

                mini_break = None

                if len(parts) == 2:
                    mini_break = {
                        "start": parts[0]["end"],
                        "end": parts[1]["start"],
                        "duration_minutes": 5,
                    }

                lessons.append({
                    "pair_number": pair_number,
                    "unit_type": "pair",
                    "lesson_numbers": [
                        part["lesson_number"]
                        for part in parts
                    ],
                    "start": parts[0]["start"],
                    "end": parts[-1]["end"],
                    "subject": " / ".join(subjects),
                    "room": " / ".join(rooms) if rooms else None,
                    "raw_text": " | ".join(
                        part["raw_text"] for part in parts
                    ),
                    "parts": parts,
                    "mini_break": mini_break,
                })

        weekday = WEEKDAYS_RU[parsed_date.weekday()]

        result = {
            "type": "lessons" if lessons else "no_lessons",
            "group": GROUP,
            "weekday": weekday,
            "lessons": lessons,
            "page": page_number,
            "source_url": source_url,
        }

        if parsed_date.weekday() == 0:
            result["morning_event"] = {
                "title": "Линейка",
                "start": "08:15",
                "end": "08:30",
            }

        elif parsed_date.weekday() == 1:
            result["morning_event"] = {
                "title": "Политинформация",
                "start": "08:15",
                "end": "08:30",
            }

        elif 2 <= parsed_date.weekday() <= 4:
            result["morning_event"] = {
                "title": "Время мастера",
                "start": "08:15",
                "end": "08:30",
            }

        return result


def download_document(document):
    response = requests.get(
        document["url"],
        headers=HEADERS,
        timeout=60
    )

    response.raise_for_status()

    if not response.content.startswith(b"%PDF"):
        raise RuntimeError(
            "Ссылка не вернула PDF: " + document["url"]
        )

    return response.content


def choose_main_date(days, now):
    available = sorted(days.keys())
    today = now.date().isoformat()

    if now.hour >= 17:
        future = [
            value for value in available
            if value > today
        ]

        if future:
            return future[0]

    if today in days:
        return today

    future = [
        value for value in available
        if value > today
    ]

    if future:
        return future[0]

    return available[-1] if available else None


def main():
    now = datetime.now(TIMEZONE)

    log("Открываю страницу расписания")

    html = get_page()
    documents = find_pdfs(html)

    if not documents:
        raise RuntimeError(
            "На странице не найдены PDF с датами"
        )

    log(f"Найдено PDF: {len(documents)}")

    days = {}
    errors = []

    for document in documents:
        document_date = document["date"]

        log(f"Обрабатываю расписание на {document_date}")

        try:
            pdf_bytes = download_document(document)

            with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
                page_count = len(pdf.pages)

            schedule = parse_schedule_pdf(
                pdf_bytes,
                document_date,
                document["url"]
            )

            parsed_day = date.fromisoformat(document_date)

            schedule["date"] = document_date
            schedule["weekday"] = WEEKDAYS_RU[
                parsed_day.weekday()
            ]
            schedule["source_url"] = document["url"]

            days[document_date] = {
                "date": document_date,
                "source_url": document["url"],
                "schedule": schedule,
            }

            if schedule["type"] == "practice":
                log(
                    f"{document_date}: практика, "
                    f"кабинет {schedule.get('room')}"
                )
            else:
                log(
                    f"{document_date}: найдено пар "
                    f"{len(schedule.get('lessons', []))}"
                )

            log(f"PDF обработан, страниц: {page_count}")

        except Exception as error:
            message = f"{document_date}: {error}"
            errors.append(message)
            log("Не удалось обработать PDF: " + message)

    if not days:
        raise RuntimeError(
            "Не удалось разобрать ни одного расписания. "
            + " | ".join(errors)
        )

    selected_date = choose_main_date(days, now)
    selected = days[selected_date]

    result = {
        "success": True,
        "group": GROUP,
        "date": selected_date,
        "source_url": selected["source_url"],
        "updated_at": now.isoformat(),
        "timezone": "Asia/Krasnoyarsk",
        "available_dates": sorted(days.keys()),
        "days": days,
        "schedule": selected["schedule"],
        "parse_errors": errors,
    }

    OUTPUT.write_text(
        json.dumps(
            result,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    log(f"Успешно обработано дней: {len(days)}")
    log(f"Основная дата JSON: {selected_date}")
    log("schedule.json сохранён")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        log("ОШИБКА: " + str(error))
        sys.exit(1)
