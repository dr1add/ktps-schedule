
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin

import requests
import pdfplumber
from bs4 import BeautifulSoup

SITE = (
    "https://ktps24.ru/life/call-schedule/"
    "raspisanie-korpus-a/"
)

GROUP = "МСР51/52"
OUTPUT = Path("schedule.json")

HEADERS = {
    "User-Agent": "Mozilla/5.0 KTPS-Personal-Schedule/1.0"
}


def log(message):
    print("[KTPS]", message, flush=True)


def get_page():
    response = requests.get(
        SITE, headers=HEADERS, timeout=40
    )
    response.raise_for_status()
    return response.text


def extract_date(text):
    match = re.search(
        r"(\d{2})[.\-_](\d{2})[.\-_](20\d{2})",
        text
    )

    if not match:
        return None

    day, month, year = match.groups()

    try:
        return datetime(
            int(year), int(month), int(day)
        ).strftime("%Y-%m-%d")
    except ValueError:
        return None


def find_pdfs(html):
    soup = BeautifulSoup(html, "html.parser")
    documents = {}

    for link in soup.find_all("a", href=True):
        href = link["href"].strip()

        if ".pdf" not in href.lower():
            continue

        url = urljoin(SITE, href)

        parent_text = " ".join(
            link.parent.stripped_strings
        )

        date = (
            extract_date(parent_text)
            or extract_date(url)
        )

        if not date:
            continue

        documents[url] = {
            "date": date,
            "url": url
        }

    result = list(documents.values())
    result.sort(key=lambda x: x["date"], reverse=True)

    return result


def normalize(text):
    return re.sub(
        r"[\s\u00a0]+", "", text
    ).upper().replace("Ё", "Е")


def is_target_group(text):
    return normalize(text) == normalize(GROUP)


def find_group_row(pdf):
    for page_number, page in enumerate(pdf.pages, start=1):
        words = page.extract_words(
            x_tolerance=2,
            y_tolerance=3,
            keep_blank_chars=False
        )

        group_words = [
            word for word in words
            if is_target_group(word["text"])
        ]

        if not group_words:
            continue

        group_word = group_words[0]

        center_y = (
            group_word["top"] + group_word["bottom"]
        ) / 2

        row_words = [
            word for word in words
            if abs(
                (word["top"] + word["bottom"]) / 2
                - center_y
            ) <= 13
        ]

        row_words.sort(key=lambda x: x["x0"])

        return {
            "page": page_number,
            "words": row_words,
            "group_position": {
                "x": group_word["x0"],
                "y": center_y
            }
        }

    return None


def parse_row(row):
    words = row["words"]

    text = " ".join(
        word["text"] for word in words
    )

    normalized_text = text.lower().replace("ё", "е")

    if "производственная практика" in normalized_text:
        practice_type = "Производственная практика"
        kind = "practice"

    elif "учебная практика" in normalized_text:
        practice_type = "Учебная практика"
        kind = "practice"

    else:
        practice_type = None
        kind = "lessons"

    room_match = re.search(
        r"\bк\.?\s*(\d{2,4}[а-я]?)\b",
        text,
        re.IGNORECASE
    )

    room = room_match.group(1) if room_match else None

    result = {
        "type": kind,
        "group": GROUP,
        "raw_text": text,
        "page": row["page"],
        "words": [
            {
                "text": word["text"],
                "x": round(word["x0"], 2),
                "y": round(word["top"], 2)
            }
            for word in words
        ]
    }

    if kind == "practice":
        result["subject"] = practice_type
        result["room"] = room

        if practice_type == "Учебная практика":
            result["start_options"] = [
                "08:15",
                "12:20"
            ]

    return result


def main():
    log("Открываю страницу расписания")

    html = get_page()

    documents = find_pdfs(html)

    if not documents:
        raise RuntimeError(
            "На странице не найдены PDF с датами"
        )

    log(f"Найдено PDF: {len(documents)}")

    target = documents[0]

    log(
        "Выбран документ на "
        + target["date"]
    )

    response = requests.get(
        target["url"],
        headers=HEADERS,
        timeout=60
    )
    response.raise_for_status()

    if not response.content.startswith(b"%PDF"):
        raise RuntimeError(
            "Ссылка не вернула настоящий PDF"
        )

    with pdfplumber.open(
        __import__("io").BytesIO(response.content)
    ) as pdf:

        log(
            f"PDF загружен, страниц: {len(pdf.pages)}"
        )

        row = find_group_row(pdf)

        if row is None:
            raise RuntimeError(
                f"Группа {GROUP} не найдена в PDF"
            )

        data = parse_row(row)

    result = {
        "success": True,
        "group": GROUP,
        "date": target["date"],
        "source_url": target["url"],
        "updated_at": datetime.utcnow().isoformat() + "Z",
        "schedule": data
    }

    OUTPUT.write_text(
        json.dumps(
            result,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    log("Группа найдена!")
    log("Тип: " + data["type"])
    log("Строка: " + data["raw_text"])
    log("Кабинет: " + str(data.get("room")))
    log("schedule.json сохранён")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        log("ОШИБКА: " + str(error))
        sys.exit(1)
