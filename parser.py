ыimport io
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

SITE = "https://ktps24.ru/life/call-schedule/raspisanie-korpus-a/"
GROUP = "МСР51/52"
OUTPUT = Path("schedule.json")
TIMEZONE = ZoneInfo("Asia/Krasnoyarsk")
HEADERS = {"User-Agent": "Mozilla/5.0 KTPS-Personal-Schedule/3.0"}

# Будни: десять отдельных уроков, объединённых в пары по два урока.
WEEKDAY_LESSON_TIMES = {
    1: ("08:30", "09:15"), 2: ("09:20", "10:05"),
    3: ("10:15", "11:00"), 4: ("11:05", "11:50"),
    5: ("12:20", "13:05"), 6: ("13:10", "13:55"),
    7: ("14:05", "14:50"), 8: ("14:55", "15:40"),
    9: ("15:50", "16:35"), 10: ("16:40", "17:25"),
}
# Суббота: одна пара длится 60 минут, без мини-перерыва внутри пары.
SATURDAY_PAIR_TIMES = {
    1: ("08:15", "09:15"), 2: ("09:25", "10:25"),
    3: ("10:35", "11:35"), 4: ("11:45", "12:45"),
}
WEEKDAYS_RU = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")


def log(message):
    print("[KTPS] " + str(message), flush=True)


def clean_text(value):
    return re.sub(r"\s+", " ", str(value or "").replace("\xa0", " ")).strip()


def normalize(value):
    return re.sub(r"[\s\u00a0]+", "", clean_text(value)).upper().replace("Ё", "Е")


def extract_date(value):
    value = unquote(str(value or ""))
    match = re.search(r"(?<!\d)(\d{2})[._-](\d{2})[._-](20\d{2})(?!\d)", value)
    if not match:
        return None
    day, month, year = match.groups()
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return None


def get_page():
    response = requests.get(SITE, headers=HEADERS, timeout=40)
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
        doc_date = extract_date(label) or extract_date(url)
        if doc_date:
            documents.setdefault(doc_date, {"date": doc_date, "url": url})
    return sorted(documents.values(), key=lambda item: item["date"])


def parse_header(value):
    """Понимает 1 урок, 7/8 урок, 1-2 урок и 1–2 урок."""
    text = clean_text(value).lower().replace("ё", "е")
    match = re.search(
        r"(?<!\d)(\d{1,2})\s*(?:[/\-–—]\s*(\d{1,2}))?\s*(урок|лента|пара)",
        text,
    )
    if not match:
        return None
    first = int(match.group(1))
    last = int(match.group(2) or first)
    if last < first or last - first > 1:
        return None
    return {"first": first, "last": last, "kind": match.group(3)}


def find_group_table(pdf):
    for page_number, page in enumerate(pdf.pages, start=1):
        try:
            tables = page.find_tables()
        except Exception:
            tables = []
        for table in tables:
            rows = table.extract()
            for row_index, row in enumerate(rows):
                if not row:
                    continue
                if not any(normalize(cell) == normalize(GROUP) for cell in row if cell):
                    continue
                header_index = None
                for candidate_index in range(row_index - 1, -1, -1):
                    candidate = rows[candidate_index] or []
                    if any(parse_header(cell) for cell in candidate if cell):
                        header_index = candidate_index
                        break
                if header_index is not None:
                    return page_number, table, rows, header_index, row_index
    return None


def extract_subject_and_mode(raw):
    text = clean_text(raw)
    is_remote = bool(re.search(r"\bдистанционно\b", text, re.IGNORECASE))
    text = re.sub(r"\bдистанционно\b", "", text, flags=re.IGNORECASE)
    text = clean_text(text).strip(" ,;—-\n")
    room = None
    patterns = [
        (r"\b(?:каб(?:инет)?|к)\.?\s*(\d{2,4}[а-я]?)\b", lambda m: "каб. " + m.group(1)),
        (r"\bспортзал\b", lambda m: "спортзал"),
        (r"\bактовый\s+зал\b", lambda m: "актовый зал"),
    ]
    for pattern, formatter in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            room = formatter(match)
            text = clean_text(text[:match.start()] + " " + text[match.end():]).strip(" ,;—-")
            break
    return text or clean_text(raw), room, is_remote


def unique(values):
    result, seen = [], set()
    for value in values:
        value = clean_text(value)
        key = normalize(value)
        if value and key not in seen:
            seen.add(key)
            result.append(value)
    return result


def read_header_columns(header_row, header_cells):
    columns = []
    for index, value in enumerate(header_row or []):
        spec = parse_header(value)
        if not spec or index >= len(header_cells):
            continue
        bbox = header_cells[index]
        if not bbox:
            continue
        columns.append({**spec, "index": index, "center_x": (bbox[0] + bbox[2]) / 2})
    return columns


def assign_cells_to_lessons(header_row, header_cells, group_row, group_cells):
    headers = read_header_columns(header_row, header_cells)
    assigned = defaultdict(list)
    for cell_index, value in enumerate(group_row or []):
        if not value or cell_index >= len(group_cells):
            continue
        bbox = group_cells[cell_index]
        if not bbox:
            continue
        x0, _, x1, _ = bbox
        text = clean_text(value)
        for header in headers:
            # Учитываем объединённые ячейки: центр заголовка должен попасть в ячейку группы.
            if x0 - 1.5 <= header["center_x"] <= x1 + 1.5:
                for number in range(header["first"], header["last"] + 1):
                    assigned[number].append(text)
    return headers, {number: unique(values) for number, values in assigned.items()}


def make_practice(raw_text, page_number, doc_date, source_url):
    lower = raw_text.lower().replace("ё", "е")
    subject = "Учебная практика" if "учебная практика" in lower else "Производственная практика"
    _, room, _ = extract_subject_and_mode(raw_text.replace(GROUP, ""))
    result = {
        "type": "practice", "group": GROUP, "subject": subject,
        "room": room, "raw_text": clean_text(raw_text), "page": page_number,
        "date": doc_date, "source_url": source_url,
    }
    if subject == "Учебная практика":
        result["start_options"] = ["08:15", "12:20"]
        result["active_until"] = "12:20"
    return result


def parse_schedule_pdf(pdf_bytes, doc_date, source_url):
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        found = find_group_table(pdf)
        if not found:
            raise RuntimeError(f"Не найдена строка {GROUP} или заголовки уроков")
        page_number, table, rows, header_index, group_index = found
        header_row, group_row = rows[header_index], rows[group_index]
        header_cells = table.rows[header_index].cells
        group_cells = table.rows[group_index].cells
        headers, assigned = assign_cells_to_lessons(header_row, header_cells, group_row, group_cells)
        raw_row = " ".join(clean_text(v) for v in group_row if v)
        if re.search(r"\b(?:учебная|производственная)\s+практика\b", raw_row, re.IGNORECASE):
            return make_practice(raw_row, page_number, doc_date, source_url)

        day = date.fromisoformat(doc_date)
        saturday = day.weekday() == 5
        lessons = []
        remote_items = []

        if saturday:
            # В субботу расписание может быть размечено как 1-2, 3-4... урока
            # либо как отдельные 1, 2, 3, 4...; в обоих случаях это часовые пары.
            pair_values = defaultdict(list)
            for header in headers:
                for number in range(header["first"], header["last"] + 1):
                    # В субботнем расписании «лента» уже означает одну часовую пару.
                    # Если таблица размечена обычными уроками, объединяем 1–2, 3–4 и т.д.
                    pair_number = number if header["kind"] == "лента" else (number + 1) // 2
                    pair_values[pair_number].extend(assigned.get(number, []))
            for pair_number in sorted(pair_values):
                raw_values = unique(pair_values[pair_number])
                if not raw_values:
                    continue
                raw = " / ".join(raw_values)
                subject, room, remote = extract_subject_and_mode(raw)
                start, end = SATURDAY_PAIR_TIMES.get(pair_number, (None, None))
                if remote:
                    remote_items.append({
                        "pair_number": pair_number, "subject": subject,
                        "mode": "remote", "raw_text": raw,
                    })
                    continue
                lessons.append({
                    "pair_number": pair_number,
                    "unit_type": "pair",
                    "lesson_numbers": [pair_number * 2 - 1, pair_number * 2],
                    "start": None if remote else start,
                    "end": None if remote else end,
                    "subject": subject,
                    "room": None if remote else room,
                    "mode": "remote" if remote else "in_person",
                    "raw_text": raw,
                    "parts": [{"subject": subject, "room": None if remote else room, "mode": "remote" if remote else "in_person"}],
                    "mini_break": None,
                })
        else:
            max_number = max((h["last"] for h in headers), default=8)
            for pair_number in range(1, (max_number + 1) // 2 + 1):
                numbers = (pair_number * 2 - 1, pair_number * 2)
                parts = []
                for number in numbers:
                    vals = assigned.get(number, [])
                    if not vals:
                        continue
                    raw = " / ".join(vals)
                    subject, room, remote = extract_subject_and_mode(raw)
                    start, end = WEEKDAY_LESSON_TIMES.get(number, (None, None))
                    parts.append({
                        "lesson_number": number,
                        "start": None if remote else start,
                        "end": None if remote else end,
                        "subject": subject,
                        "room": None if remote else room,
                        "mode": "remote" if remote else "in_person",
                        "raw_text": raw,
                    })
                if not parts:
                    continue
                # Дистанционные уроки выводим отдельно: они не создают очную пару
                # и не должны сдвигать нумерацию/таймер следующих занятий.
                in_person_parts = [p for p in parts if p["mode"] != "remote"]
                for p in parts:
                    if p["mode"] == "remote":
                        remote_items.append({
                            "lesson_number": p["lesson_number"],
                            "pair_number": pair_number,
                            "subject": p["subject"],
                            "mode": "remote",
                            "raw_text": p["raw_text"],
                        })
                if not in_person_parts:
                    continue
                subjects = unique(p["subject"] for p in in_person_parts)
                rooms = unique(p["room"] for p in in_person_parts if p["room"])
                start = in_person_parts[0]["start"]
                end = in_person_parts[-1]["end"]
                mini_break = None
                if len(in_person_parts) == 2:
                    mini_break = {
                        "start": WEEKDAY_LESSON_TIMES[numbers[0]][1],
                        "end": WEEKDAY_LESSON_TIMES[numbers[1]][0],
                        "duration_minutes": 5,
                    }
                lessons.append({
                    "pair_number": pair_number,
                    "unit_type": "pair",
                    "lesson_numbers": [p["lesson_number"] for p in in_person_parts],
                    "start": start,
                    "end": end,
                    "subject": " / ".join(subjects),
                    "room": " / ".join(rooms) if rooms else None,
                    "mode": "in_person",
                    "raw_text": " | ".join(p["raw_text"] for p in in_person_parts),
                    "parts": in_person_parts,
                    "mini_break": mini_break,
                })

        morning_event = None
        if day.weekday() == 0:
            morning_event = {"title": "Линейка", "start": "08:15", "end": "08:30"}
        elif day.weekday() == 1:
            morning_event = {"title": "Политинформация", "start": "08:15", "end": "08:30"}
        elif day.weekday() in (2, 3, 4):
            morning_event = {"title": "Время мастера", "start": "08:15", "end": "08:30"}

        # Одна дистанционная дисциплина, растянутая на два урока пары,
        # показывается одним пунктом, а не дублируется дважды.
        deduped_remote = []
        seen_remote = set()
        for item in remote_items:
            key = (item.get("pair_number"), normalize(item.get("subject")))
            if key not in seen_remote:
                seen_remote.add(key)
                deduped_remote.append(item)
        remote_items = deduped_remote

        return {
            "type": "lessons" if lessons else "no_lessons",
            "group": GROUP,
            "date": doc_date,
            "weekday": WEEKDAYS_RU[day.weekday()],
            "lessons": lessons,
            "remote_items": remote_items,
            "remote_count": len(remote_items),
            "in_person_pair_count": len(lessons),
            "morning_event": morning_event,
            "lunch": None if saturday else {"start": "11:50", "end": "12:20", "duration_minutes": 30},
            "page": page_number,
            "source_url": source_url,
        }


def download_document(document):
    response = requests.get(document["url"], headers=HEADERS, timeout=60)
    response.raise_for_status()
    if not response.content.startswith(b"%PDF"):
        raise RuntimeError("Ссылка не вернула PDF: " + document["url"])
    return response.content


def choose_main_date(days, now):
    dates = sorted(days)
    today = now.date().isoformat()
    if now.hour >= 17:
        future = [d for d in dates if d > today]
        if future:
            return future[0]
    if today in days:
        return today
    future = [d for d in dates if d > today]
    return future[0] if future else (dates[-1] if dates else None)


def main():
    now = datetime.now(TIMEZONE)
    log("Открываю страницу расписания")
    documents = find_pdfs(get_page())
    if not documents:
        raise RuntimeError("На странице не найдены PDF с датами")
    log(f"Найдено PDF: {len(documents)}")
    days, errors = {}, []
    for document in documents:
        doc_date = document["date"]
        log(f"Обрабатываю расписание на {doc_date}")
        try:
            pdf_bytes = download_document(document)
            schedule = parse_schedule_pdf(pdf_bytes, doc_date, document["url"])
            days[doc_date] = {"date": doc_date, "source_url": document["url"], "schedule": schedule}
            if schedule["type"] == "practice":
                log(f"{doc_date}: практика, кабинет {schedule.get('room')}")
            else:
                remote_count = schedule.get("remote_count", 0)
                pair_count = schedule.get("in_person_pair_count", len(schedule.get("lessons", [])))
                log(f"{doc_date}: очных пар {pair_count}, дистанционных занятий {remote_count}")
        except Exception as error:
            message = f"{doc_date}: {error}"
            errors.append(message)
            log("Ошибка обработки: " + message)
    if not days:
        raise RuntimeError("Не удалось обработать ни одного PDF: " + " | ".join(errors))
    selected_date = choose_main_date(days, now)
    result = {
        "success": True,
        "group": GROUP,
        "date": selected_date,
        "source_url": days[selected_date]["source_url"],
        "updated_at": now.isoformat(),
        "timezone": "Asia/Krasnoyarsk",
        "available_dates": sorted(days),
        "days": days,
        "schedule": days[selected_date]["schedule"],
        "parse_errors": errors,
    }
    OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"Успешно обработано дней: {len(days)}")
    log(f"Основная дата JSON: {selected_date}")
    log("schedule.json сохранён")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        log("ОШИБКА: " + str(error))
        sys.exit(1)
