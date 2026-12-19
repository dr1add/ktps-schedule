import hashlib
import io
import json
import re
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit
from zoneinfo import ZoneInfo

import pdfplumber
import requests
from bs4 import BeautifulSoup

SITE = "https://ktps24.ru/life/call-schedule/raspisanie-korpus-a/"
GROUP = "МСР51/52"
OUTPUT = Path("schedule.json")
TZ = ZoneInfo("Asia/Krasnoyarsk")
HEADERS = {
    "User-Agent": "KTPS-Personal-Schedule/5.0",
    "Cache-Control": "no-cache"
}

VERSION = hashlib.sha256(
    Path(__file__).read_bytes()
).hexdigest()[:16]

WEEKDAY = {
    1: ("08:30", "09:15"),
    2: ("09:20", "10:05"),
    3: ("10:15", "11:00"),
    4: ("11:05", "11:50"),
    5: ("12:20", "13:05"),
    6: ("13:10", "13:55"),
    7: ("14:05", "14:50"),
    8: ("14:55", "15:40"),
    9: ("15:50", "16:35"),
    10: ("16:40", "17:25")
}

SATURDAY = {
    1: ("08:15", "09:15"),
    2: ("09:25", "10:25"),
    3: ("10:35", "11:35"),
    4: ("11:45", "12:45")
}

DAYS = [
    "Понедельник", "Вторник",
    "Среда", "Четверг", "Пятница",
    "Суббота", "Воскресенье"
]


def clean(value):
    return re.sub(
        r"\s+", " ", str(value or "")
    ).strip()


def norm(value):
    return re.sub(
        r"\s+", "", clean(value)
    ).upper().replace("Ё", "Е")


def unique(values):
    result = []
    seen = set()

    for value in values:
        value = clean(value)

        if value and norm(value) not in seen:
            seen.add(norm(value))
            result.append(value)

    return result


def get_date(value):
    value = unquote(str(value or ""))

    m = re.search(
        r"(?<!\d)(\d{2})[._-](\d{2})[._-](20\d{2})(?!\d)",
        value
    )

    if not m:
        return None

    try:
        d, m, y = map(int, m.groups())
        return date(y, m, d).isoformat()
    except ValueError:
        return None


def documents():
    r = requests.get(
        SITE,
        headers=HEADERS,
        timeout=(5, 18)
    )
    r.raise_for_status()

    soup = BeautifulSoup(r.text, "html.parser")
    result = {}

    for link in soup.find_all("a", href=True):
        href = link["href"].strip()

        if ".pdf" not in href.lower():
            continue

        url = urljoin(SITE, href)
        parts = urlsplit(url)

        if parts.scheme != "https":
            continue

        if parts.hostname not in (
            "ktps24.ru", "www.ktps24.ru"
        ):
            continue

        day = (
            get_date(link.get_text(" "))
            or get_date(url)
            or get_date(link.parent.get_text(" "))
        )

        if day:
            result.setdefault(day, url)

    return result


def header(value):
    text = clean(value).lower()

    m = re.search(
        r"(?<!\d)(\d{1,2})\s*"
        r"(?:[/\-–—]\s*(\d{1,2}))?"
        r"\s*(урок|лента|пара)",
        text
    )

    if not m:
        return None

    first = int(m[1])
    last = int(m[2] or first)

    if last < first or last - first > 1:
        return None

    return first, last, m[3]


def find_group(pdf):
    fallback = None

    for page_num, page in enumerate(pdf.pages, 1):
        try:
            tables = page.find_tables()
        except Exception:
            continue

        for table in tables:
            rows = table.extract()

            for i, row in enumerate(rows):
                if not row:
                    continue

                if not any(
                    norm(x) == norm(GROUP)
                    for x in row if x
                ):
                    continue

                for j in range(i - 1, -1, -1):
                    if any(
                        header(x)
                        for x in (rows[j] or [])
                        if x
                    ):
                        return page_num, table, rows, j, i

                if fallback is None:
                    fallback = page_num, table, rows, None, i

    return fallback


def subject_info(raw):
    text = clean(raw)

    remote = bool(re.search(
        r"\bдистанционно\b", text, re.I
    ))

    text = re.sub(
        r"\bдистанционно\b",
        "",
        text,
        flags=re.I
    )

    room = None

    patterns = [
        (
            r"\b(?:каб(?:инет)?|к)\.?\s*(\d{2,4}[а-я]?)\b",
            lambda m: "каб. " + m[1]
        ),
        (
            r"\bспортзал\b",
            lambda m: "Спортзал"
        ),
        (
            r"\bактовый\s+зал\b",
            lambda m: "Актовый зал"
        )
    ]

    for pattern, formatter in patterns:
        m = re.search(pattern, text, re.I)

        if m:
            room = formatter(m)

            text = clean(
                text[:m.start()] + " " + text[m.end():]
            ).strip(" ,;—-")

            break

    return clean(text) or clean(raw), room, remote


def notice(raw, page, day, url):
    result = {
        "type": "notice",
        "group": GROUP,
        "raw_text": raw,
        "page": page,
        "date": day,
        "source_url": url
    }

    campus = re.search(
        r"\bкорпус(?:е|а)?\s*[«]?([а-яa-z0-9])\b",
        raw,
        re.I
    )

    _, room, _ = subject_info(raw)

    if campus or room:
        result["room"] = " · ".join(filter(None, [
            "Корпус " + campus[1].upper()
            if campus else None,
            room
        ]))

    start = re.search(
        r"(?<![.\d])([01]?\d|2[0-3])[:.]([0-5]\d)(?![.\d])",
        raw
    )

    if start:
        result["start_options"] = [
            f"{int(start[1]):02}:{start[2]}"
        ]

    return result


def parse_pdf(content, day, url):
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        found = find_group(pdf)

        if not found:
            for number, page in enumerate(pdf.pages, 1):
                for line in (page.extract_text() or "").splitlines():
                    m = re.match(
                        r"^\s*МСР\s*51\s*/\s*52(?!\d)\s+(.+)$",
                        line,
                        re.I
                    )

                    if m:
                        return notice(
                            clean(m[1]),
                            number,
                            day,
                            url
                        )

            raise RuntimeError("Группа не найдена")

        page, table, rows, hi, gi = found

        group_row = rows[gi]

        texts = [
            clean(x)
            for x in group_row
            if clean(x) and norm(x) != norm(GROUP)
        ]

        raw = " | ".join(texts)

        if hi is None:
            if not raw:
                raise RuntimeError("Пустая строка группы")

            return notice(raw, page, day, url)

        special = re.search(
            r"\b(?:библиотек\w*|корпус\w*|сбор|мероприятие|"
            r"экскурсия|экзамен|отмена|консультация)\b"
            r"|(?<![.\d])(?:[01]?\d|2[0-3])[:.][0-5]\d(?![.\d])",
            raw,
            re.I
        )

        if special:
            return notice(raw, page, day, url)

        if len(unique(texts)) == 1 and re.search(
            r"(учебная|производственная)\s+практика",
            raw,
            re.I
        ):
            _, room, _ = subject_info(raw)

            study = "учебная практика" in raw.lower()

            result = {
                "type": "practice",
                "group": GROUP,
                "date": day,
                "subject": (
                    "Учебная практика"
                    if study
                    else "Производственная практика"
                ),
                "room": room,
                "raw_text": raw,
                "page": page,
                "source_url": url
            }

            if study:
                result["start_options"] = [
                    "08:15", "12:20"
                ]
                result["active_until"] = "12:20"

            return result

        headers = []
        assigned = defaultdict(list)

        header_cells = table.rows[hi].cells
        group_cells = table.rows[gi].cells

        for i, value in enumerate(rows[hi]):
            spec = header(value)

            if not spec or i >= len(header_cells):
                continue

            box = header_cells[i]

            if box:
                center = (box[0] + box[2]) / 2
                headers.append((*spec, center))

        for i, value in enumerate(group_row):
            if not value or i >= len(group_cells):
                continue

            box = group_cells[i]

            if not box:
                continue

            for first, last, kind, center in headers:
                if box[0] - 1.5 <= center <= box[2] + 1.5:
                    for n in range(first, last + 1):
                        assigned[n].append(clean(value))

        mapped = {
            norm(v)
            for values in assigned.values()
            for v in values
        }

        if raw and (
            any(norm(v) not in mapped for v in texts)
            or any(
                not room and not remote
                for _, room, remote
                in map(subject_info, texts)
            )
            or (len(assigned) > 2 and len(texts) == 1)
        ):
            return notice(raw, page, day, url)

        weekday = date.fromisoformat(day).weekday()
        saturday = weekday == 5

        lessons = []
        remote_items = []
        pairs = defaultdict(list)

        if saturday:
            for first, last, kind, center in headers:
                for n in range(first, last + 1):
                    pair = n if kind == "лента" else (n + 1) // 2

                    pairs[pair].extend(
                        assigned.get(n, [])
                    )

            for pair in sorted(pairs):
                values = unique(pairs[pair])

                if not values:
                    continue

                text = " / ".join(values)
                subject, room, remote = subject_info(text)

                if remote:
                    remote_items.append({
                        "pair_number": pair,
                        "subject": subject,
                        "mode": "remote",
                        "raw_text": text
                    })
                    continue

                if pair not in SATURDAY:
                    return notice(raw, page, day, url)

                start, end = SATURDAY[pair]

                lessons.append({
                    "pair_number": pair,
                    "start": start,
                    "end": end,
                    "subject": subject,
                    "room": room,
                    "mode": "in_person",
                    "raw_text": text,
                    "parts": [],
                    "mini_break": None
                })

        else:
            for number in sorted(assigned):
                values = unique(assigned[number])

                if not values:
                    continue

                text = " / ".join(values)
                subject, room, remote = subject_info(text)
                pair = (number + 1) // 2

                if remote:
                    remote_items.append({
                        "pair_number": pair,
                        "lesson_number": number,
                        "subject": subject,
                        "mode": "remote",
                        "raw_text": text
                    })
                    continue

                if number not in WEEKDAY:
                    return notice(raw, page, day, url)

                start, end = WEEKDAY[number]

                pairs[pair].append({
                    "lesson_number": number,
                    "start": start,
                    "end": end,
                    "subject": subject,
                    "room": room,
                    "mode": "in_person",
                    "raw_text": text
                })

            for pair in sorted(pairs):
                parts = pairs[pair]

                if not parts:
                    continue

                mini = None

                if len(parts) == 2:
                    mini = {
                        "start": parts[0]["end"],
                        "end": parts[1]["start"]
                    }

                rooms = unique(
                    p["room"] for p in parts
                )

                lessons.append({
                    "pair_number": pair,
                    "start": parts[0]["start"],
                    "end": parts[-1]["end"],
                    "subject": " / ".join(unique(
                        p["subject"] for p in parts
                    )),
                    "room": " / ".join(rooms) or None,
                    "mode": "in_person",
                    "parts": parts,
                    "raw_text": " | ".join(
                        p["raw_text"] for p in parts
                    ),
                    "mini_break": mini
                })

        remote_items = list({
            (x["pair_number"], norm(x["subject"])): x
            for x in remote_items
        }.values())

        events = [
            "Линейка",
            "Политинформация",
            "Время мастера",
            "Время мастера",
            "Время мастера"
        ]

        morning = None

        if weekday < 5:
            morning = {
                "title": events[weekday],
                "start": "08:15",
                "end": "08:30"
            }

        return {
            "type": "lessons" if lessons else "no_lessons",
            "group": GROUP,
            "date": day,
            "weekday": DAYS[weekday],
            "raw_text": raw,
            "lessons": lessons,
            "remote_items": remote_items,
            "remote_count": len(remote_items),
            "in_person_pair_count": len(lessons),
            "morning_event": morning,
            "lunch": None if saturday else {
                "start": "11:50",
                "end": "12:20"
            },
            "page": page,
            "source_url": url
        }


def update_document(day, url, old, today):
    headers = HEADERS.copy()

    if (
        old
        and old.get("source_url") == url
        and old.get("parser") == VERSION
    ):
        if day < today:
            return old

        if old.get("etag"):
            headers["If-None-Match"] = old["etag"]

        elif old.get("modified"):
            headers["If-Modified-Since"] = old["modified"]

    r = requests.get(
        url,
        headers=headers,
        timeout=(5, 18)
    )

    if r.status_code == 304 and old:
        return old

    r.raise_for_status()

    if not r.content.startswith(b"%PDF"):
        raise RuntimeError("Некорректный PDF")

    return {
        "date": day,
        "source_url": url,
        "schedule": parse_pdf(r.content, day, url),
        "parser": VERSION,
        "etag": r.headers.get("ETag"),
        "modified": r.headers.get("Last-Modified")
    }


def main():
    today = datetime.now(TZ).date().isoformat()
    docs = documents()

    if not docs:
        raise RuntimeError("PDF не найдены")

    previous = {}

    if OUTPUT.exists():
        try:
            previous = json.loads(
                OUTPUT.read_text(encoding="utf-8")
            )
        except ValueError:
            pass

    old_days = previous.get("days", {})
    days = {}
    errors = []

    for day in sorted(docs, key=lambda x: (x < today, x)):
        old = old_days.get(day)

        try:
            days[day] = update_document(
                day, docs[day], old, today
            )

            print("OK", day)

        except Exception as error:
            print("Ошибка", day, error)

            errors.append(
                f"{day}: не удалось обновить PDF"
            )

            if old and old.get("schedule"):
                days[day] = old

    if len(errors) == len(docs):
        raise RuntimeError("Сохранено старое расписание")

    if today not in days and today in old_days:
        days[today] = old_days[today]

    dates = sorted(days)

    selected = next(
        (d for d in dates if d > today),
        dates[-1]
    )

    result = {
        "success": True,
        "group": GROUP,
        "date": selected,
        "source_url": days[selected]["source_url"],
        "updated_at": previous.get("updated_at"),
        "timezone": "Asia/Krasnoyarsk",
        "available_dates": dates,
        "days": {d: days[d] for d in dates},
        "schedule": days[selected]["schedule"],
        "parse_errors": sorted(errors)
    }

    if result == previous:
        print("Изменений нет")
        return

    result["updated_at"] = datetime.now(TZ).isoformat()

    temp = OUTPUT.with_suffix(".tmp")

    temp.write_text(
        json.dumps(
            result,
            ensure_ascii=False,
            indent=2
        ) + "\n",
        encoding="utf-8"
    )

    temp.replace(OUTPUT)

    print("Расписание обновлено")


if __name__ == "__main__":
    main()
