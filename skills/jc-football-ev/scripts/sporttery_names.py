"""Poster identities are content-based; historical ticket ids remain opaque keys."""

import re


SERIES_TITLES = {
    "single": "单关",
    "two_three": "战鹰",
    "combo_2": "2.0",
    "combo_3": "3.0",
    "three_four": "高进球",
    # The sixth fixed strategy. Without it 半全场 is not a canonical identity, so
    # the same ticket could be re-titled freely between uploads.
    "htft": "半全场",
}


def series_identity(note):
    series = note.get("series_id", "")
    canonical = SERIES_TITLES.get(series)
    supplied = note.get("series_title")
    title = canonical if supplied is None else supplied.strip() if isinstance(supplied, str) else None
    confirmed = bool(series and title and (not canonical or title == canonical)
                     and (canonical or title not in SERIES_TITLES.values()))
    if title and re.fullmatch(r"图\s*\d+", title):
        confirmed = False
    if not confirmed:
        title = "待确认标题"
    detail = re.sub(r"^图\s*\d+\s*[:：]?\s*", "", note.get("label", "")).strip()
    if detail.startswith(title + "：") or detail == title:
        label = detail
    else:
        label = title + ("：" + detail if detail else "")
    return dict(series_id=series, series_title=title, label=label,
                identity_confirmed=confirmed)


def display_order(row):
    series = row.get("series_id")
    known = list(SERIES_TITLES)
    return (known.index(series) if series in known else len(known),
            row.get("series_title", ""), row["ticket_id"])
