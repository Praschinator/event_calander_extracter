import datetime as dt
import json
import logging
import os
import re
from urllib.parse import urljoin

import pandas as pd
import requests
from bs4 import BeautifulSoup


BASE_URL = "https://www.aiterhofen.de/veranstaltungen/"
MONTH_MAP = {
    "jan": 1, "januar": 1,
    "feb": 2, "februar": 2,
    "mär": 3, "maerz": 3, "märz": 3, "mar": 3, "mär": 3,
    "apr": 4, "april": 4,
    "mai": 5,
    "jun": 6, "juni": 6,
    "jul": 7, "juli": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "okt": 10, "oktober": 10,
    "nov": 11, "november": 11,
    "dez": 12, "dezember": 12,
}


def parse_german_date(text: str, default_year: int | None = None):
    """Parse common German date formats and return (date, time)."""
    text = re.sub(r"\s+", " ", text or "").strip()

    time_match = re.search(r"(?:um\s*)?(\d{1,2}[.:]\d{2})\s*(?:Uhr)?", text, re.I)
    time_str = time_match.group(1).replace(".", ":") if time_match else None

    iso_match = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if iso_match:
        year, month, day = map(int, iso_match.groups())
        try:
            return dt.date(year, month, day), time_str
        except ValueError:
            return None, None

    numeric_match = re.search(r"(?:^|[^\d])(\d{1,2})[.](\d{1,2})[.](\d{4})", text)
    if numeric_match:
        day, month, year = map(int, numeric_match.groups())
        try:
            return dt.date(year, month, day), time_str
        except ValueError:
            return None, None

    named_match = re.search(
        r"(\d{1,2})\.\s*([A-Za-zäöüÄÖÜ]+)\s+(\d{4})",
        text,
    )
    if named_match:
        day = int(named_match.group(1))
        month_name = named_match.group(2).lower()
        year = int(named_match.group(3))
        month = MONTH_MAP.get(month_name)
        if month:
            try:
                return dt.date(year, month, day), time_str
            except ValueError:
                return None, None

    day_month_match = re.search(
        r"(\d{1,2})\.\s*([A-Za-zäöüÄÖÜ]+)",
        text,
    )
    month_match = re.search(r"(?:Jan|Feb|Mär|März|Mar|Apr|Mai|Jun|Jul|Aug|Sep|Sept|Okt|Nov|Dez)[.]?\s+(\d{4})", text, re.I)
    if day_month_match:
        day = int(day_month_match.group(1))
        month_name = day_month_match.group(2).lower()
        month = MONTH_MAP.get(month_name)
        year = int(month_match.group(1)) if month_match else (default_year or dt.date.today().year)
        if month:
            try:
                return dt.date(year, month, day), time_str
            except ValueError:
                pass

    return None, None


def normalize_url(href: str | None) -> str | None:
    if not href:
        return None
    href = href.strip()
    if href.startswith("#"):
        return None
    return urljoin(BASE_URL, href)


def extract_location_text(text: str) -> str | None:
    text = re.sub(r"\s+", " ", text or "").strip()
    match = re.search(r"(?:Ort|Veranstaltungsort)\s*:\s*(.+?)(?=\s*(?:Kontakt|Beginn|Eintritt|Weitere|$))", text, re.I)
    if match:
        location = match.group(1).strip(" |,\t")
        return location or None

    for line in text.split("\n"):
        line = line.strip()
        if re.match(r"^(Ort|Veranstaltungsort)\b", line, re.I):
            location = re.sub(r"^(Ort|Veranstaltungsort)\s*:?\s*", "", line, flags=re.I).strip(" |,")
            if location:
                return location
    return None


def fetch_location(session: requests.Session, event_url: str | None) -> str | None:
    if not event_url:
        return None
    try:
        response = session.get(event_url, timeout=15)
        response.raise_for_status()
        soup = BeautifulSoup(response.content, "html.parser")

        # JSON-LD is the most stable source when municipalities publish it.
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or script.get_text())
            except (json.JSONDecodeError, TypeError):
                continue
            items = data if isinstance(data, list) else [data]
            for item in items:
                if isinstance(item, dict) and item.get("@type") == "Event":
                    place = item.get("location")
                    if isinstance(place, dict):
                        address = place.get("address")
                        if isinstance(address, dict):
                            address = " ".join(str(address.get(key, "")) for key in ("streetAddress", "postalCode", "addressLocality") if address.get(key))
                        place_name = place.get("name")
                        location = ", ".join(part for part in (place_name, address if isinstance(address, str) else None) if part)
                    elif isinstance(place, str):
                        location = place
                    else:
                        location = None
                    if location:
                        return location

        location = extract_location_text(soup.get_text("\n", strip=True))
        if location:
            return location

        for heading in soup.find_all(["h2", "h3", "h4", "strong"]):
            heading_text = heading.get_text(" ", strip=True)
            if re.search(r"Veranstaltungsort|Ort", heading_text, re.I):
                container = heading.parent
                if container:
                    return extract_location_text(container.get_text("\n", strip=True))
    except requests.RequestException:
        return None
    return None


def event_card_from_link(link):
    node = link
    for selector in (lambda n: n.find_parent("article"), lambda n: n.find_parent("li"), lambda n: n.find_parent("div", class_=re.compile(r"event|veranstalt", re.I))):
        candidate = selector(node)
        if candidate:
            return candidate
    return link.parent


def parse_listing_card(card, base_url: str, session: requests.Session, year_hint: int):
    for script in card.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or script.get_text())
        except (json.JSONDecodeError, TypeError):
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "Event":
                title = item.get("name")
                event_url = normalize_url(item.get("url"))
                date_text = item.get("startDate") or ""
                event_date, event_time = parse_german_date(date_text, year_hint)
                location = item.get("location")
                if isinstance(location, dict):
                    location = location.get("name") or (location.get("address") if isinstance(location.get("address"), str) else None)
                if event_date and title:
                    return {"date": event_date, "time": event_time, "title": title, "url": event_url, "location": location or fetch_location(session, event_url)}

    link = card.find("a", href=True)
    if not link:
        return None
    event_url = normalize_url(link["href"])
    if not event_url or event_url.rstrip("/") == BASE_URL.rstrip("/"):
        return None

    title_element = card.select_one(".event-horizontal-title")
    title = title_element.get_text(" ", strip=True) if title_element else link.get_text(" ", strip=True)
    if not title or title.casefold() == "mehr lesen":
        logging.warning("Could not find an event title for %s", event_url)
        return None
    text = card.get_text(" ", strip=True)
    event_date, event_time = parse_german_date(text, year_hint)

    location = extract_location_text(text)
    if not location:
        for label in card.select(".place, .location, [class*='ort'], [class*='place']"):
            location = re.sub(r"^(Ort|Veranstaltungsort)\s*:?\s*", "", label.get_text(" ", strip=True), flags=re.I).strip(" |,") or None
            if location:
                break

    if not event_date:
        time_attr = card.find(["time"])
        if time_attr and time_attr.get("datetime"):
            event_date, event_time = parse_german_date(time_attr["datetime"], year_hint)

    if not event_date:
        return None

    if not location:
        location = fetch_location(session, event_url)

    return {"date": event_date, "time": event_time, "title": title, "url": event_url, "location": location}


def fetch_events():
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (compatible; EventCalendarExtractor/2.0)",
        "Accept-Language": "de-DE,de;q=0.9",
    })

    events = []
    seen = set()
    page = 1

    while page <= 15:
        url = BASE_URL if page == 1 else f"{BASE_URL}?pno={page}"
        try:
            response = session.get(url, timeout=15)
            response.raise_for_status()
        except requests.RequestException:
            break

        soup = BeautifulSoup(response.content, "html.parser")
        cards = []

        old_container = soup.select_one("div.em-events-list-grouped")
        if old_container:
            cards = [node for node in old_container.select("div.events-date")]

        if not cards:
            for script in soup.find_all("script", type="application/ld+json"):
                try:
                    data = json.loads(script.string or script.get_text())
                except (json.JSONDecodeError, TypeError):
                    continue
                items = data if isinstance(data, list) else [data]
                if any(isinstance(item, dict) and item.get("@type") == "Event" for item in items):
                    cards.append(script)

        if not cards:
            card_links = []
            for link in soup.find_all("a", href=True):
                href = normalize_url(link["href"])
                title = link.get_text(" ", strip=True)
                if (href and "/veranstaltungen/" in href and title
                        and href.rstrip("/") != BASE_URL.rstrip("/")):
                    card = event_card_from_link(link)
                    if card not in card_links:
                        card_links.append(card)
            cards = card_links

        if not cards:
            break

        for card in cards:
            event = parse_listing_card(card, BASE_URL, session, dt.date.today().year)
            if event:
                key = (str(event["date"]), event["title"])
                if key not in seen:
                    seen.add(key)
                    events.append(event)

        next_link = soup.select_one(".em-pagination .next.page-numbers, nav.pagination a.next, a[rel='next']")
        if not next_link:
            numbered_next = soup.select_one(".pagination .next, .page-numbers .next")
            if not numbered_next:
                break
            next_link = numbered_next

        href = normalize_url(next_link.get("href"))
        if not href:
            break
        page += 1

    return pd.DataFrame(events, columns=["date", "time", "title", "url", "location"])


def load_existing_df():
    file_path = os.path.join(os.path.dirname(__file__), "events_aiterhofen.csv")
    if os.path.exists(file_path):
        return pd.read_csv(file_path)
    return pd.DataFrame()


def get_new_events(df_events, df_original):
    if df_original.empty:
        return df_events

    def title_keys(df):
        titles = df["title"].astype(str).str.replace(r"\s*[-–—]\s*", " - ", regex=True)
        return df["date"].astype(str) + "||" + titles

    def url_keys(df):
        return df["date"].astype(str) + "||" + df["url"].fillna("").astype(str)

    known_titles = title_keys(df_original)
    known_urls = url_keys(df_original[df_original["url"].notna() & df_original["url"].ne("")])
    is_known = title_keys(df_events).isin(known_titles) | (
        df_events["url"].notna() & df_events["url"].ne("") & url_keys(df_events).isin(known_urls)
    )
    return df_events[~is_known].copy()


def order_events_by_date(df):
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"])
    return df.sort_values(by=["date", "time"]).reset_index(drop=True)


def save_new_events(df):
    file_path = os.path.join(os.path.dirname(__file__), "events_aiterhofen.csv")
    df = df[["date", "time", "title", "url", "location"]]
    if not os.path.exists(file_path):
        order_events_by_date(df).to_csv(file_path, index=False)
        return

    df_original = load_existing_df()
    df_combined = pd.concat([df_original, df]).reset_index(drop=True)
    df_combined = df_combined.drop_duplicates(subset=["date", "title"], keep="last")
    order_events_by_date(df_combined).to_csv(file_path, index=False)


def main():
    df_events = fetch_events()
    df_original = load_existing_df()
    df_diff = get_new_events(df_events, df_original)
    save_new_events(df_diff)


if __name__ == "__main__":
    main()
