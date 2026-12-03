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
