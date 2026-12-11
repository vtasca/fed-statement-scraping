import re
from datetime import date

import pandas as pd
import requests
from bs4 import BeautifulSoup
from dateutil import parser

BASE_URL = "https://www.federalreserve.gov"
MONETARY_POLICY_URL = "/monetarypolicy/fomccalendars.htm"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/100.0.4896.127 Safari/537.36"
}


def tag_has_statement(tag):
    return tag.name == "div" and "Statement:" in tag.text


def tag_has_minutes(tag):
    return tag.name == "div" and "Minutes:" in tag.text


def format_date(date):
    return date.strftime("%Y-%m-%d")


def read_most_recent_date(file_path):
    with open(file_path, "r", encoding="utf-8") as f:
        most_recent_date_string = f.read()
        most_recent_date = parser.parse(most_recent_date_string)
        return most_recent_date


def write_most_recent_date(file_path, date):
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(date)


def decode_page(response):
    """The page's text, decoded as the Fed wrote it.

    The Fed's server doesn't name a charset, so `requests` falls back to
    ISO-8859-1 and turns every curly quote, dash and narrow space of the UTF-8
    pages into mojibake ("â\\x80\\x99" for "’"). Decode the bytes as UTF-8, and
    any page that isn't as Windows-1252, the legacy encoding whose curly quotes
    and fractions ISO-8859-1 has no characters for.

    Some minutes from 2000-2007 hold U+FFFD ("�") where a fraction or
    apostrophe was: the Fed's own pages carry it, so it is kept as published.
    """
    try:
        return response.content.decode("utf-8")
    except UnicodeDecodeError:
        return response.content.decode("cp1252", errors="replace")


def fetch_page(url, headers):
    response = requests.get(url, headers=headers, timeout=30)
    if response.ok:
        return decode_page(response)
    return None


def parse_communication_page(html_content, doc_type):
    doc = BeautifulSoup(html_content, features="html5lib")
    if doc_type == "Statement":
        comm_text = doc.find("div", id="article").find_all("div")[2].text.strip()
    else:
        comm_text = doc.find("div", id="article").text.strip()
    return comm_text


def parse_fomc_page(html_content):
    doc = BeautifulSoup(html_content, features="html5lib")
    panels = doc.find_all("div", {"class": "panel panel-default"})
    return panels


def extract_year_from_panel(panel):
    panel_title = panel.find("div", {"class": "panel-heading"}).text
    numbers_in_title = re.findall(r"\d+", panel_title)
    year = numbers_in_title[-1]
    return year


def assemble_meeting_timestamp(row, year):
    # Assemble the year, month and date into a meeting timestamp
    month_text = row.find("div", {"class": "fomc-meeting__month"}).text
    if "/" in month_text:
        month = month_text.split("/")[-1]
    else:
        month = month_text
    date_text = row.find("div", {"class": "fomc-meeting__date"}).text
    numbers_in_date = re.findall(r"\d+", date_text)
    date = numbers_in_date[-1]
    meeting_timestamp = parser.parse(" ".join([year, month, date]))
    return meeting_timestamp


def scrape_communications(panels, most_recent_date):
    new_comms = []
    for panel in panels:
        year = extract_year_from_panel(panel)
        for row in panel.select('div[class*="row fomc-meeting"]'):
            meeting_timestamp = assemble_meeting_timestamp(row, year)
            process_meeting_row(row, meeting_timestamp, most_recent_date, new_comms)
    return new_comms


def process_meeting_row(row, meeting_timestamp, most_recent_date, new_comms):
    statement_div = row.find(tag_has_statement)
    if statement_div and meeting_timestamp > most_recent_date:
        all_statement_links = statement_div.find_all("a")
        html_statement_link = next(
            (link for link in all_statement_links if link.text == "HTML"), None
        )
        if html_statement_link:
            statement_url = BASE_URL + html_statement_link.get("href")
            statement_page = fetch_page(statement_url, HEADERS)
            if statement_page:
                communication = parse_communication_page(statement_page, "Statement")
                new_comms.append(
                    {
                        "Date": format_date(meeting_timestamp),
                        "Release Date": format_date(meeting_timestamp),
                        "Type": "Statement",
                        "Text": communication,
                    }
                )

    minutes_div = row.find(tag_has_minutes)
    if minutes_div:
        all_minutes_links = minutes_div.find_all("a")
        html_minute_link = next(
            (link for link in all_minutes_links if link.text == "HTML"), None
        )
        if html_minute_link:
            minute_url = BASE_URL + html_minute_link.get("href")
            # Since meetings are released after the meeting, let's get their release date
            minutes_texts = [x.strip() for x in minutes_div.text.split("\n")]
            minutes_date_text = next(
                (x for x in minutes_texts if x.startswith("(Released")), None
            )
            if not minutes_date_text:
                return
            minutes_date = minutes_date_text.split("(Released")[-1].replace(")", "")
            minutes_timestamp = parser.parse(minutes_date)

            if minutes_timestamp > most_recent_date:
                minute_page = fetch_page(minute_url, HEADERS)
                if minute_page:
                    communication = parse_communication_page(minute_page, "Minute")
                    new_comms.append(
                        {
                            "Date": format_date(meeting_timestamp),
                            "Release Date": format_date(minutes_timestamp),
                            "Type": "Minute",
                            "Text": communication,
                        }
                    )


def scrape_meeting_dates(panels, today=None):
    # Only upcoming meetings are recorded as "Scheduled Meeting"; past calendar
    # entries without content (e.g. notation votes) are left out so a scheduled
    # row always means an upcoming meeting.
    today_str = format_date(today or date.today())
    meeting_dates = []
    for panel in panels:
        year = extract_year_from_panel(panel)
        for row in panel.select('div[class*="row fomc-meeting"]'):
            meeting_timestamp = assemble_meeting_timestamp(row, year)
            meeting_date = format_date(meeting_timestamp)
            if meeting_date >= today_str:
                meeting_dates.append(meeting_date)
    return meeting_dates


def merge_communications(new_comms, communications, meeting_dates):
    """Reconcile newly scraped communications and scheduled meeting dates with
    the existing dataset.

    Scheduled meetings are added as their own row type, and a "Scheduled Meeting"
    row is dropped once a Statement or Minute exists for the same date. Returns
    the reconciled DataFrame; performs no I/O.
    """
    columns = ["Date", "Release Date", "Type", "Text"]
    new_comms_df = pd.DataFrame(new_comms, columns=columns)
    scheduled_df = pd.DataFrame(
        [
            {"Date": date, "Release Date": date, "Type": "Scheduled Meeting", "Text": ""}
            for date in meeting_dates
        ],
        columns=columns,
    )

    combined = (
        pd.concat([new_comms_df, communications, scheduled_df])
        .assign(Date=lambda df: pd.to_datetime(df["Date"]))
        .assign(
            ReleaseDate=lambda df: pd.to_datetime(df["Release Date"], format="mixed")
        )
        .drop(columns=["Release Date"])
        .rename(columns={"ReleaseDate": "Release Date"})
    )

    # A scheduled meeting is superseded once real content exists for that date
    real_dates = combined.loc[combined["Type"].isin(["Statement", "Minute"]), "Date"]
    superseded = (combined["Type"] == "Scheduled Meeting") & combined["Date"].isin(
        real_dates
    )

    # The sort before the dedup must be stable so a freshly scraped row, first
    # in the concat, wins over the stored one. The sort after it fixes the
    # order of a statement and minutes that share a date: pandas' default sort
    # isn't stable, and swapped them at random, so every run rewrote the file.
    return (
        combined[~superseded]
        .sort_values("Date", ascending=False, kind="stable")
        .drop_duplicates(subset=["Date", "Type"], keep="first")
        .sort_values(["Date", "Type"], ascending=[False, True])
        .reset_index(drop=True)[columns]
    )


def update_communications(new_comms, meeting_dates):
    communications = pd.read_csv("communications.csv")
    reconciled = merge_communications(new_comms, communications, meeting_dates)
    reconciled.to_csv("communications.csv", index=False)

    # Only advance the watermark when actual communications were scraped;
    # scheduled meetings alone should not move it.
    new_comms_df = pd.DataFrame(new_comms)
    if not new_comms_df.empty:
        write_most_recent_date(
            "most-recent-communication-date.txt", new_comms_df["Release Date"].max()
        )


def main():
    most_recent_date = read_most_recent_date("most-recent-communication-date.txt")
    html_content = fetch_page(BASE_URL + MONETARY_POLICY_URL, HEADERS)
    if html_content:
        panels = parse_fomc_page(html_content)
        new_comms = scrape_communications(panels, most_recent_date)
        meeting_dates = scrape_meeting_dates(panels)
        update_communications(new_comms, meeting_dates)


if __name__ == "__main__":
    main()
