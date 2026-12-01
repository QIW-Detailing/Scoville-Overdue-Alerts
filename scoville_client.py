from __future__ import annotations

import html
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from html.parser import HTMLParser
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter

import db

TRACKED_MILESTONES = [
    {"key": "fm", "label": "Field Measurements", "short": "Field Dims (FM)", "notify_ps": True},
    {"key": "dwg_complete", "label": "DWG Complete", "short": "DWG Complete", "notify_ps": False},
    {"key": "engineer_calcs", "label": "Engineer Calcs", "short": "Engineer Calcs", "notify_ps": False},
    {"key": "approval_submittal", "label": "Approval Submittal", "short": "Approval Submittal", "notify_ps": False},
    {"key": "release_to_shop", "label": "Release to Shop", "short": "Release to Shop", "notify_ps": False},
    {"key": "ps_request", "label": "PS Request", "short": "PS Request", "notify_ps": True},
]

DETAILING_CALENDAR_KEYS = ("fm", "dwg_complete", "engineer_calcs", "approval_submittal", "release_to_shop")
MILESTONE_BY_KEY = {m["key"]: m for m in TRACKED_MILESTONES}
ZERO_VALUE_PLACEHOLDER_IDS = {"17188", "17187", "17352"}


class _ScovilleTableParser(HTMLParser):
    """Parses Scoville server-rendered HTML tables (with or without explicit <thead>/<tbody>)."""

    def __init__(self) -> None:
        super().__init__()
        self.in_table = False
        self.in_thead = False
        self.in_tbody = False
        self.in_th = False
        self.in_tr = False
        self.in_td = False

        self.headers: list[str] = []
        self._cur_th: list[str] = []

        self.rows: list[dict] = []
        self._cur_tr_attrs: dict[str, str] = {}
        self._cur_cells: list[dict] = []
        self._cur_cell: dict | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()

        if t == "table":
            self.in_table = True
        elif t == "thead":
            self.in_thead = True
        elif t == "tbody":
            self.in_tbody = True
        elif t == "th" and (self.in_thead or (self.in_table and not self.rows)):
            self.in_th = True
            self._cur_th = []
        elif t == "tr" and (self.in_tbody or (self.in_table and not self.in_thead)):
            self.in_tr = True
            self._cur_tr_attrs = attr_map
            self._cur_cells = []
        elif t == "td" and self.in_tr:
            self.in_td = True
            self._cur_cell = {
                "class": attr_map.get("class", ""),
                "style": attr_map.get("style", ""),
                "text_parts": [],
                "has_check": False,
                "has_calendar": False,
                "has_exclamation": False,
                "href": "",
            }
        elif self.in_th and t in ("div", "br", "p"):
            self._cur_th.append(" ")
        elif self.in_td and self._cur_cell is not None:
            if t in ("div", "br", "p"):
                self._cur_cell["text_parts"].append("\n")
            elif t == "a" and not self._cur_cell["href"]:
                self._cur_cell["href"] = attr_map.get("href", "")
            elif t == "i":
                cls = attr_map.get("class", "").lower()
                if "check" in cls:
                    self._cur_cell["has_check"] = True
                if "fa-calendar" in cls or "calendar" in cls:
                    self._cur_cell["has_calendar"] = True
                if "exclamation" in cls:
                    self._cur_cell["has_exclamation"] = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "table":
            self.in_table = False
        elif t == "thead":
            self.in_thead = False
        elif t == "tbody":
            self.in_tbody = False
        elif t == "th" and self.in_th:
            self.in_th = False
            txt = re.sub(r"\s+", " ", "".join(self._cur_th)).strip()
            self.headers.append(txt)
        elif t == "td" and self.in_td:
            self.in_td = False
            if self._cur_cell is not None:
                raw_text = "".join(self._cur_cell["text_parts"])
                lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw_text.splitlines()]
                lines = [ln for ln in lines if ln]
                self._cur_cell["lines"] = lines
                self._cur_cell["text"] = " ".join(lines).strip()
                del self._cur_cell["text_parts"]
                self._cur_cells.append(self._cur_cell)
                self._cur_cell = None
        elif t == "tr" and self.in_tr:
            self.in_tr = False
            if self._cur_cells:
                self.rows.append(
                    {
                        "tr_class": self._cur_tr_attrs.get("class", ""),
                        "tr_style": self._cur_tr_attrs.get("style", ""),
                        "cells": self._cur_cells,
                    }
                )
            self._cur_cells = []

    def handle_data(self, data: str) -> None:
        if self.in_th:
            self._cur_th.append(data)
        elif self.in_td and self._cur_cell is not None:
            self._cur_cell["text_parts"].append(data)


class _EditPageParser(HTMLParser):
    """Extracts <input> values, checkbox states, and DPM/PS labels from /item/<QKEY>/edit."""

    def __init__(self) -> None:
        super().__init__()
        self.inputs_by_name: dict[str, dict] = {}
        self.inputs_by_id: dict[str, dict] = {}
        self.dpm_name: str = ""
        self.ps_name: str = ""
        self._in_cat_td = False
        self._in_data_td = False
        self._cur_td_text: list[str] = []
        self._last_cat_label: str = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "td":
            cls = attr_map.get("class", "")
            if "edittablecategory" in cls.lower():
                self._in_cat_td = True
                self._cur_td_text = []
            elif "edittabledata" in cls.lower():
                self._in_data_td = True
                self._cur_td_text = []
            return
        if t != "input":
            return
        attr_keys = {k.lower() for k, _ in attrs}
        info = {
            "type": attr_map.get("type", "").lower(),
            "value": attr_map.get("value", "").strip(),
            "checked": "checked" in attr_keys,
        }
        name = attr_map.get("name", "").strip()
        el_id = attr_map.get("id", "").strip()
        if name:
            self.inputs_by_name[name] = info
        if el_id:
            self.inputs_by_id[el_id] = info

    def handle_data(self, data: str) -> None:
        if self._in_cat_td or self._in_data_td:
            self._cur_td_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "td":
            return
        if self._in_cat_td:
            self._in_cat_td = False
            self._last_cat_label = re.sub(r"\s+", " ", "".join(self._cur_td_text)).strip().lower()
        elif self._in_data_td:
            self._in_data_td = False
            val = re.sub(r"\s+", " ", "".join(self._cur_td_text)).strip()
            if self._last_cat_label.startswith("dpm") and val and not self.dpm_name:
                self.dpm_name = val
            elif self._last_cat_label.startswith("ps") and val and not self.ps_name:
                self.ps_name = val
            self._last_cat_label = ""


class _ForecastValuesParser(HTMLParser):
    """
    Extracts <option> items from the first `Scope Items & Values` <select>
    (`#categoryScopeItem1` / `name="updated[forecastID]"`) on `/item/<QKEY>/forecastValues`.
    """

    def __init__(self) -> None:
        super().__init__()
        self._in_target_select = False
        self._captured_first_select = False
        self._in_option = False
        self._cur_opt_attrs: dict[str, str] = {}
        self._cur_opt_text: list[str] = []
        self.options: list[dict] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "select":
            if self._in_target_select:
                # Stop immediately if a second <select> starts without closing the first
                self._in_target_select = False
            elif not self._captured_first_select:
                el_id = attr_map.get("id", "")
                name = attr_map.get("name", "")
                cls = attr_map.get("class", "")
                if (
                    el_id == "categoryScopeItem1"
                    or name == "updated[forecastID]"
                    or "categoryscopeitem" in cls.lower()
                ):
                    self._in_target_select = True
                    self._captured_first_select = True
        elif t == "option" and self._in_target_select:
            self._in_option = True
            self._cur_opt_attrs = attr_map
            self._cur_opt_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "option" and self._in_option:
            self._in_option = False
            txt = re.sub(r"\s+", " ", "".join(self._cur_opt_text)).strip()
            self.options.append(
                {
                    "value": self._cur_opt_attrs.get("value", "").strip(),
                    "itemjob": self._cur_opt_attrs.get("itemjob", "").strip(),
                    "revenue": self._cur_opt_attrs.get("revenue", "").strip(),
                    "text": txt,
                }
            )
        elif t == "select" and self._in_target_select:
            self._in_target_select = False

    def handle_data(self, data: str) -> None:
        if self._in_option:
            self._cur_opt_text.append(data)


def _extract_real_scope_options(html_text: str) -> tuple[bool, list[str]]:
    """
    Returns (is_valid_forecast_page, real_scopes) from `/item/<QKEY>/forecastValues`,
    filtering out blank and the 3 default placeholder options:
      - Unbillable (No Value) [$1]
      - Unwritten CO [$2]
      - Unapproved CO [$3]
    """
    p = _ForecastValuesParser()
    p.feed(html_text)
    if not p._captured_first_select or len(p.options) < 3:
        return False, []

    real_scopes: list[str] = []
    seen_vals: set[str] = set()
    for opt in p.options:
        val = opt["value"]
        txt = opt["text"]
        low = txt.lower()
        if not val or not txt or val in seen_vals:
            continue
        seen_vals.add(val)
        if (
            val in ZERO_VALUE_PLACEHOLDER_IDS
            or opt["itemjob"] == "10000"
            or "unbillable (no value)" in low
            or "unwritten co" in low
            or "unapproved co" in low
        ):
            continue
        real_scopes.append(txt)
    return True, real_scopes


def _is_zero_dollar_value(raw_val: str) -> bool:
    """True ONLY when value represents $0 / $0.00 (ignores $1, $2 CO, $3 CO, >$0)."""
    cleaned = (raw_val or "").replace("$", "").replace(",", "").strip()
    return bool(re.fullmatch(r"0+(\.0+)?", cleaned))


def normalize_job_lot_key(job_number: str, lot_number: str) -> str:
    j = (job_number or "").strip()
    raw_lot = (lot_number or "").strip().upper().lstrip("#")
    m = re.fullmatch(r"([A-Z]{1,3})0*(\d{1,4})", raw_lot)
    if m:
        prefix, digits = m.group(1), m.group(2)
        num_val = int(digits)
        canon_lot = f"{prefix}{num_val:03d}" if num_val < 1000 else f"{prefix}{num_val}"
    else:
        canon_lot = raw_lot
    return f"{j}:{canon_lot}"


def _parse_wip_datetime(raw_date: str, raw_time: str) -> tuple[str | None, str | None, str]:
    """Returns (iso_date, iso_datetime, display_datetime) from /viewShopWIP Received Date + Time."""
    iso_d = parse_scoville_date(raw_date)
    if not iso_d:
        return None, None, "—"
    d_obj = datetime.strptime(iso_d, "%Y-%m-%d")
    tm = re.search(r"(\d{1,2}):(\d{2})\s*([AaPp][Mm])?", (raw_time or "").strip())
    if tm:
        hr = int(tm.group(1))
        mn = int(tm.group(2))
        ampm = (tm.group(3) or "").lower()
        if ampm == "pm" and hr < 12:
            hr += 12
        elif ampm == "am" and hr == 12:
            hr = 0
        dt_full = d_obj.replace(hour=min(23, hr), minute=min(59, mn), second=0)
        h12 = dt_full.hour % 12 or 12
        ap_str = "AM" if dt_full.hour < 12 else "PM"
        disp = f"{dt_full.strftime('%m/%d/%Y')} {h12}:{dt_full.minute:02d} {ap_str}"
        return iso_d, dt_full.strftime("%Y-%m-%dT%H:%M:%S"), disp
    return iso_d, f"{iso_d}T08:00:00", d_obj.strftime("%m/%d/%Y")


def _norm_match_text(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _parse_dpm_dashboard_recent(html_text: str) -> list[dict]:
    """
    Parses `/dpmdashboard` -> `Recently Released` blocks, e.g.:
      <div>JPI - Torrington Wilmer</div>
      <div>02 Stairs</div>
      <div>Bldg 4 Type C Stair 1,2</div>
      <div>S1 / F202 / $12,000.00</div>
      <div><b>Akash</b> - Tue 12/1 @ 1:42 PM</div>
      <br>
    """
    if not html_text or "Recently Released" not in html_text:
        return []
    after_hdr = html_text.split("Recently Released", 1)[1]
    # Stop before Upcoming Releases or closing column
    stop_m = re.search(r"Upcoming Releases|<!--\s*<div[^>]+upcomingReleases", after_hdr, flags=re.IGNORECASE)
    section = after_hdr[: stop_m.start()] if stop_m else after_hdr[:5000]

    today = date.today()
    entries: list[dict] = []
    for chunk in re.split(r"<br\s*/?>", section, flags=re.IGNORECASE):
        raw_divs = re.findall(r"<div[^>]*>(.*?)</div>", chunk, flags=re.DOTALL | re.IGNORECASE)
        lines = [
            re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", d))).strip()
            for d in raw_divs
        ]
        lines = [ln for ln in lines if ln]
        if len(lines) < 5:
            continue
        job_site, category, sub_cat, seq_lot_val, who_when = (
            lines[0],
            lines[1],
            lines[2],
            lines[3],
            lines[4],
        )
        sl_parts = [p.strip() for p in seq_lot_val.split("/")]
        if len(sl_parts) < 2:
            continue
        seq_str = sl_parts[0].upper()
        lot_str = sl_parts[1].upper().lstrip("#")
        if not re.fullmatch(r"[A-Z]{1,3}\d{1,4}", lot_str):
            continue

        tm = re.match(
            r"^(.+?)\s*-\s*(?:[A-Za-z]{3}\s+)?(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\s*@\s*(\d{1,2}):(\d{2})\s*([AaPp][Mm])",
            who_when,
        )
        if not tm:
            continue
        dpm_name = tm.group(1).strip()
        mo, dy = int(tm.group(2)), int(tm.group(3))
        yr_raw = tm.group(4)
        if yr_raw:
            yr = int(yr_raw) + 2000 if len(yr_raw) == 2 else int(yr_raw)
        else:
            yr = today.year - 1 if (mo == 12 and today.month == 1) else today.year
        hr, mn = int(tm.group(5)), int(tm.group(6))
        ampm = tm.group(7).lower()
        if ampm == "pm" and hr < 12:
            hr += 12
        elif ampm == "am" and hr == 12:
            hr = 0

        try:
            dt_obj = datetime(yr, mo, dy, hr, mn, 0)
        except ValueError:
            continue

        h12 = dt_obj.hour % 12 or 12
        ap_str = "AM" if dt_obj.hour < 12 else "PM"
        entries.append(
            {
                "job_site": job_site,
                "category": category,
                "sub_category": sub_cat,
                "sequence": seq_str,
                "lot_number": lot_str,
                "dpm": dpm_name,
                "released_date": dt_obj.strftime("%Y-%m-%d"),
                "released_at": dt_obj.strftime("%Y-%m-%dT%H:%M:%S"),
                "released_display": f"{dt_obj.strftime('%m/%d/%Y')} {h12}:{dt_obj.minute:02d} {ap_str}",
            }
        )
    return entries


def parse_scoville_date(raw: str) -> str | None:
    txt = (raw or "").strip()
    if not txt:
        return None
    m = re.search(r"\b(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})\b", txt)
    if not m:
        return None
    token = m.group(1)
    for fmt in ("%m/%d/%y", "%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(token, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def format_display_date(iso_date: str | None) -> str:
    if not iso_date:
        return "—"
    try:
        return datetime.strptime(iso_date, "%Y-%m-%d").strftime("%m/%d/%Y")
    except ValueError:
        return iso_date


def _parse_milestone_cell(cell: dict | None) -> dict:
    if not cell:
        return {"status": "unscheduled", "date": None, "display": "Unscheduled"}
    if cell.get("has_check"):
        return {"status": "completed", "date": None, "display": "Completed"}
    iso_dt = parse_scoville_date(cell.get("text", ""))
    if iso_dt:
        return {
            "status": "scheduled",
            "date": iso_dt,
            "display": format_display_date(iso_dt),
        }
    return {"status": "unscheduled", "date": None, "display": "Unscheduled"}


def _extract_edit_details(
    html_text: str, tekla_linked: bool = False
) -> tuple[dict[str, dict] | None, bool, str, str]:
    p = _EditPageParser()
    p.feed(html_text)
    if not p.inputs_by_name and not p.inputs_by_id:
        return None, False, "", ""

    is_linked = tekla_linked or (
        "CKBXdwgComplete" not in p.inputs_by_name and "dwgComplete" not in p.inputs_by_id
    )

    def build_field(date_name: str, chk_name: str | None, chk_id: str | None, date_id: str | None = None) -> dict:
        if chk_name or chk_id:
            chk = (p.inputs_by_name.get(chk_name) if chk_name else None) or (
                p.inputs_by_id.get(chk_id) if chk_id else None
            )
            if chk and chk.get("checked"):
                return {"status": "completed", "date": None, "display": "Completed"}
        dt_inp = p.inputs_by_name.get(date_name) or (p.inputs_by_id.get(date_id) if date_id else None)
        raw_val = dt_inp.get("value", "") if dt_inp else ""
        iso_dt = parse_scoville_date(raw_val)
        if iso_dt:
            return {
                "status": "scheduled",
                "date": iso_dt,
                "display": format_display_date(iso_dt),
            }
        return {"status": "unscheduled", "date": None, "display": "Unscheduled"}

    ps_req = (
        {"status": "completed", "date": None, "display": "Linked to Tekla"}
        if is_linked
        else build_field("updated[psRequestedDeliveryDate]", None, None, date_id="psReqDateCheck")
    )

    milestones = {
        "fm": build_field("updated[fmDate]", "CKBXneedFM", "needFM"),
        "dwg_complete": build_field("updated[dwgCompleteDate]", "CKBXdwgComplete", "dwgComplete"),
        "engineer_calcs": build_field("updated[dpmReviewDate]", "CKBXdpmReview", "dpmReview"),
        "approval_submittal": build_field("updated[approvalSubmittalDate]", "CKBXapprovalSubmittal", "approvalSubmittal"),
        "release_to_shop": build_field("updated[releaseDate]", None, None, date_id="releaseDateCheck"),
        "ps_request": ps_req,
    }
    return milestones, is_linked, p.dpm_name, p.ps_name


def _extract_edit_milestones(html_text: str, tekla_linked: bool = False) -> dict[str, dict] | None:
    ms, _, _, _ = _extract_edit_details(html_text, tekla_linked=tekla_linked)
    return ms


def _clean_cat_sub(cell: dict | None) -> tuple[str, str]:
    if not cell:
        return "", ""
    lines = cell.get("lines", [])
    cat = ""
    sub = ""
    if len(lines) >= 2:
        cat = re.sub(r"^Cat\s*-\s*", "", lines[0], flags=re.IGNORECASE).strip()
        sub = re.sub(r"^Sub\s*-\s*", "", lines[1], flags=re.IGNORECASE).strip()
    elif len(lines) == 1:
        cat = re.sub(r"^Cat\s*-\s*", "", lines[0], flags=re.IGNORECASE).strip()
    return cat, sub


def fetch_scoville_data(
    base_url: str,
    email: str,
    password: str,
    timeout: int = 25,
    bom_since_date: str = "2026-11-25T09:41:00",
) -> dict:
    """
    Logs into Scoville and scrapes:
      1) Unreleased detailing schedule + 6 date milestones (skipping Tekla-linked items for PS Request)
      2) ALL $0 items across BOTH released & unreleased (`/noValue` + `/admin/all`), checking
         `/item/<QKEY>/forecastValues` in parallel and catching ONLY $0 items that have real
         job scope values beyond the 3 default placeholders ($1/$2/$3).
    Read-only: never modifies Scoville items.
    """
    base = base_url.rstrip("/")
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=20, pool_maxsize=20)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers.update(
        {
            "User-Agent": "ScovilleOverdueMonitor/1.2 (QIWorks Detailing)",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
    )

    login_url = f"{base}/login"
    resp_login = session.post(
        login_url,
        data={"email": email, "password": password},
        allow_redirects=True,
        timeout=timeout,
    )
    resp_login.raise_for_status()

    is_my_view = False
    outlook_url = f"{base}/any_due_date/weeks/500"
    resp = session.get(outlook_url, allow_redirects=True, timeout=timeout)
    resp.raise_for_status()

    if "/login" in resp.url.lower() and "loginform" in resp.text.lower():
        raise RuntimeError(
            "Scoville login failed — redirected back to /login. Please verify Scoville email & password in Settings."
        )

    if "/accessdenied" in resp.url.lower() or "not authorized" in resp.text.lower():
        # Non-admin DPM/PS account: fall back automatically to /my/ routes!
        is_my_view = True
        resp = session.get(f"{base}/my/any_due_date/weeks/500", allow_redirects=True, timeout=timeout)
        resp.raise_for_status()
        if "/login" in resp.url.lower() and "loginform" in resp.text.lower():
            raise RuntimeError(
                "Scoville login failed — redirected back to /login. Please verify Scoville email & password in Settings."
            )

    parser = _ScovilleTableParser()
    parser.feed(resp.text)
    header_idx: dict[str, int] = {h.lower(): idx for idx, h in enumerate(parser.headers)}

    def col(cells: list[dict], name: str, default_idx: int) -> dict | None:
        idx = header_idx.get(name.lower(), default_idx)
        return cells[idx] if 0 <= idx < len(cells) else None

    items_by_qkey: dict[str, dict] = {}
    ps_req_needs_edit_lookup: set[str] = set()
    on_hold_qkeys: set[str] = set()

    for row in parser.rows:
        cells = row["cells"]
        if len(cells) < 12:
            continue
        qkey_cell = col(cells, "qkey", 1)
        qkey = (qkey_cell["text"] if qkey_cell else "").strip()
        if not qkey or not qkey.isdigit():
            continue

        tr_class = row.get("tr_class", "")
        on_hold = "onhold" in tr_class.lower()
        if on_hold:
            on_hold_qkeys.add(qkey)

        priority_cell = col(cells, "priority", 0)
        priority = (priority_cell["text"] if priority_cell else "").strip()

        job_num_cell = col(cells, "job #", 2)
        job_site_cell = col(cells, "job site", 3)
        cat_sub_cell = col(cells, "category subcategory", 4)
        seq_cell = col(cells, "seq", 5)

        rel_cell = col(cells, "release to shop date", 6)
        fm_cell = col(cells, "fm", 7)
        dwg_cell = col(cells, "dwg complete", 8)
        calc_cell = col(cells, "engineer calcs", 9)
        subm_cell = col(cells, "approval submittal", 10)

        ps_name = ""
        dpm_name = ""
        for c in cells:
            classes = f" {c.get('class', '')} "
            if " PS " in classes and not ps_name:
                ps_name = c.get("text", "").strip()
            elif " DPM " in classes and not dpm_name:
                dpm_name = c.get("text", "").strip()
        if not ps_name:
            ps_c = col(cells, "ps", 12)
            ps_name = (ps_c["text"] if ps_c else "").strip()
        if not dpm_name:
            dpm_c = col(cells, "dpm", 13)
            dpm_name = (dpm_c["text"] if dpm_c else "").strip()

        val_cell = col(cells, "value", 14)
        cat, sub = _clean_cat_sub(cat_sub_cell)

        edit_path = f"/item/{qkey}/edit"
        if qkey_cell and qkey_cell.get("href"):
            edit_path = qkey_cell["href"]

        items_by_qkey[qkey] = {
            "qkey": qkey,
            "priority": priority,
            "on_hold": on_hold,
            "lot_number": "",
            "tekla_linked": False,
            "job_number": (job_num_cell["text"] if job_num_cell else "").strip(),
            "job_site": (job_site_cell["text"] if job_site_cell else "").strip(),
            "category": cat,
            "sub_category": sub,
            "sequence": (seq_cell["text"] if seq_cell else "").strip(),
            "dpm": dpm_name or "Unassigned",
            "ps": ps_name or "Unassigned",
            "value": (val_cell["text"] if val_cell else "").strip(),
            "edit_url": urljoin(f"{base}/", edit_path.lstrip("/")),
            "milestones": {
                "fm": _parse_milestone_cell(fm_cell),
                "dwg_complete": _parse_milestone_cell(dwg_cell),
                "engineer_calcs": _parse_milestone_cell(calc_cell),
                "approval_submittal": _parse_milestone_cell(subm_cell),
                "release_to_shop": _parse_milestone_cell(rel_cell),
                "ps_request": {"status": "unscheduled", "date": None, "display": "Unscheduled"},
            },
        }

    # Pass 2: /release_to_shop/all (or /my/release_to_shop/all for non-admin users)
    # Populates `PS Request Date` AND fills in DPM/PS names (`PS/DPM` = "<DPM> / <PS>") on /my/ views!
    try:
        rts_path = "/my/release_to_shop/all" if is_my_view else "/release_to_shop/all"
        all_resp = session.get(f"{base}{rts_path}", allow_redirects=True, timeout=timeout)
        if not is_my_view and ("/accessdenied" in all_resp.url.lower() or "not authorized" in all_resp.text.lower()):
            is_my_view = True
            all_resp = session.get(f"{base}/my/release_to_shop/all", allow_redirects=True, timeout=timeout)

        if all_resp.ok and "/login" not in all_resp.url.lower() and "/accessdenied" not in all_resp.url.lower():
            p2 = _ScovilleTableParser()
            p2.feed(all_resp.text)
            h2 = {h.lower(): idx for idx, h in enumerate(p2.headers)}
            ps_req_idx = h2.get("ps request date", 15)
            psdpm_idx = h2.get("ps/dpm")

            for row in p2.rows:
                cells = row["cells"]
                if len(cells) < 14:
                    continue
                qkey = cells[1]["text"].strip()
                if not qkey.isdigit():
                    continue
                on_hold = "onhold" in row.get("tr_class", "").lower()
                if on_hold:
                    on_hold_qkeys.add(qkey)

                # Extract DPM & PS either from separate columns (admin) or combined `PS/DPM` ("DPM / PS" on /my/)
                row_dpm = ""
                row_ps = ""
                if psdpm_idx is not None and 0 <= psdpm_idx < len(cells):
                    psdpm_txt = cells[psdpm_idx]["text"].strip()
                    if "/" in psdpm_txt:
                        d_part, p_part = psdpm_txt.split("/", 1)
                        row_dpm = d_part.strip()
                        row_ps = p_part.strip()
                    elif psdpm_txt:
                        row_dpm = psdpm_txt
                else:
                    row_ps = cells[10]["text"].strip() if len(cells) > 10 else ""
                    row_dpm = cells[11]["text"].strip() if len(cells) > 11 else ""

                ps_req_cell = cells[ps_req_idx] if 0 <= ps_req_idx < len(cells) else None
                if qkey not in items_by_qkey:
                    items_by_qkey[qkey] = {
                        "qkey": qkey,
                        "priority": cells[0]["text"].strip(),
                        "on_hold": on_hold,
                        "lot_number": "",
                        "tekla_linked": False,
                        "job_number": cells[2]["text"].strip(),
                        "job_site": cells[3]["text"].strip(),
                        "category": cells[4]["text"].strip(),
                        "sub_category": cells[5]["text"].strip(),
                        "sequence": cells[6]["text"].strip(),
                        "dpm": row_dpm or "Unassigned",
                        "ps": row_ps or "Unassigned",
                        "value": cells[12]["text"].strip() if len(cells) > 12 else "",
                        "edit_url": f"{base}/item/{qkey}/edit",
                        "milestones": {
                            "fm": _parse_milestone_cell(cells[8] if len(cells) > 8 else None),
                            "dwg_complete": {"status": "unscheduled", "date": None, "display": "Unscheduled"},
                            "engineer_calcs": {"status": "unscheduled", "date": None, "display": "Unscheduled"},
                            "approval_submittal": {"status": "unscheduled", "date": None, "display": "Unscheduled"},
                            "release_to_shop": _parse_milestone_cell(cells[7] if len(cells) > 7 else None),
                            "ps_request": {"status": "unscheduled", "date": None, "display": "Unscheduled"},
                        },
                    }
                else:
                    if row_dpm and items_by_qkey[qkey]["dpm"] == "Unassigned":
                        items_by_qkey[qkey]["dpm"] = row_dpm
                    if row_ps and items_by_qkey[qkey]["ps"] == "Unassigned":
                        items_by_qkey[qkey]["ps"] = row_ps

                if ps_req_cell:
                    if ps_req_cell.get("has_exclamation"):
                        ps_req_needs_edit_lookup.add(qkey)
                    else:
                        items_by_qkey[qkey]["milestones"]["ps_request"] = _parse_milestone_cell(ps_req_cell)
    except Exception:
        pass

    # Pass 3: /noValue + /admin/all — check `Lot #` (Tekla link) AND gather ALL $0 items
    # across BOTH released and unreleased!
    zero_candidates: dict[str, dict] = {}

    try:
        noval_resp = session.get(f"{base}/noValue", allow_redirects=True, timeout=timeout)
        if noval_resp.ok and "/login" not in noval_resp.url.lower() and "/accessdenied" not in noval_resp.url.lower():
            pnv = _ScovilleTableParser()
            pnv.feed(noval_resp.text)
            hnv = {h.lower(): idx for idx, h in enumerate(pnv.headers)}
            q_i = hnv.get("qkey", 1)
            val_i = hnv.get("value", 12)
            for row in pnv.rows:
                cells = row["cells"]
                if len(cells) <= max(q_i, val_i):
                    continue
                qkey = cells[q_i]["text"].strip()
                if not qkey.isdigit():
                    continue
                on_hold = "onhold" in row.get("tr_class", "").lower()
                if on_hold:
                    on_hold_qkeys.add(qkey)
                val_txt = cells[val_i]["text"].strip()
                if _is_zero_dollar_value(val_txt):
                    ps_name = cells[hnv.get("ps", 10)]["text"].strip() if len(cells) > 10 else ""
                    dpm_name = cells[hnv.get("dpm", 11)]["text"].strip() if len(cells) > 11 else ""
                    zero_candidates[qkey] = {
                        "qkey": qkey,
                        "on_hold": qkey in on_hold_qkeys,
                        "released": False,
                        "lot_number": "",
                        "job_number": cells[hnv.get("job #", 2)]["text"].strip(),
                        "job_site": cells[hnv.get("job site", 3)]["text"].strip(),
                        "category": cells[hnv.get("category", 4)]["text"].strip(),
                        "sub_category": cells[hnv.get("sub category", 5)]["text"].strip(),
                        "sequence": cells[hnv.get("seq", 6)]["text"].strip(),
                        "dpm": dpm_name or "Unassigned",
                        "ps": ps_name or "Unassigned",
                        "value": val_txt or "$0",
                        "edit_url": f"{base}/item/{qkey}/edit",
                        "forecast_url": f"{base}/item/{qkey}/forecastValues",
                    }
    except Exception:
        pass

    # Also capture any $0 items present directly in items_by_qkey (especially for /my/ scoped accounts)
    for qk, it in items_by_qkey.items():
        if _is_zero_dollar_value(it.get("value", "")) and qk not in zero_candidates:
            zero_candidates[qk] = {
                "qkey": qk,
                "on_hold": bool(it.get("on_hold")),
                "released": False,
                "lot_number": "",
                "job_number": it.get("job_number", ""),
                "job_site": it.get("job_site", ""),
                "category": it.get("category", ""),
                "sub_category": it.get("sub_category", ""),
                "sequence": it.get("sequence", ""),
                "dpm": it.get("dpm", "Unassigned"),
                "ps": it.get("ps", "Unassigned"),
                "value": it.get("value") or "$0",
                "edit_url": f"{base}/item/{qk}/edit",
                "forecast_url": f"{base}/item/{qk}/forecastValues",
            }

    admin_meta_by_qkey: dict[str, dict] = {}

    if not is_my_view:
        try:
            adm_resp = session.get(f"{base}/admin/all", allow_redirects=True, timeout=timeout)
            if adm_resp.ok and "/login" not in adm_resp.url.lower() and "/accessdenied" not in adm_resp.url.lower():
                p3 = _ScovilleTableParser()
                p3.feed(adm_resp.text)
                h3 = {h.lower(): idx for idx, h in enumerate(p3.headers)}
                q_idx = h3.get("qkey", 0)
                lot_idx = h3.get("lot #", 6)
                val_idx = h3.get("value", 14)
                ps_idx = h3.get("ps", 12)
                dpm_idx = h3.get("dpm", 13)
                cat_idx = h3.get("category", 3)

                for row in p3.rows:
                    cells = row["cells"]
                    if len(cells) <= max(lot_idx, q_idx, val_idx):
                        continue
                    qkey = cells[q_idx]["text"].strip()
                    if not qkey.isdigit():
                        continue
                    on_hold = "onhold" in row.get("tr_class", "").lower()
                    if on_hold:
                        on_hold_qkeys.add(qkey)

                    lot_num = cells[lot_idx]["text"].strip()
                    val_txt = cells[val_idx]["text"].strip()
                    adm_dpm = (cells[dpm_idx]["text"].strip() if dpm_idx < len(cells) else "") or "Unassigned"
                    adm_ps = (cells[ps_idx]["text"].strip() if ps_idx < len(cells) else "") or "Unassigned"
                    adm_cat = cells[cat_idx]["text"].strip() if cat_idx < len(cells) else ""

                    admin_meta_by_qkey[qkey] = {
                        "dpm": adm_dpm,
                        "ps": adm_ps,
                        "category": adm_cat,
                        "on_hold": on_hold,
                        "lot_number": lot_num,
                    }

                    if qkey in items_by_qkey and lot_num:
                        items_by_qkey[qkey]["lot_number"] = lot_num
                        items_by_qkey[qkey]["tekla_linked"] = True

                    if qkey in zero_candidates:
                        zero_candidates[qkey]["lot_number"] = lot_num
                        zero_candidates[qkey]["released"] = bool(lot_num)
                        zero_candidates[qkey]["on_hold"] = qkey in on_hold_qkeys
                    elif not zero_candidates and _is_zero_dollar_value(val_txt):
                        zero_candidates[qkey] = {
                            "qkey": qkey,
                            "on_hold": qkey in on_hold_qkeys,
                            "released": bool(lot_num),
                            "lot_number": lot_num,
                            "job_number": cells[h3.get("job #", 1)]["text"].strip(),
                            "job_site": cells[h3.get("job site", 2)]["text"].strip(),
                            "category": adm_cat,
                            "sub_category": cells[h3.get("sub category", 4)]["text"].strip(),
                            "sequence": cells[h3.get("seq", 5)]["text"].strip(),
                            "dpm": adm_dpm,
                            "ps": adm_ps,
                            "value": val_txt or "$0",
                            "edit_url": f"{base}/item/{qkey}/edit",
                            "forecast_url": f"{base}/item/{qkey}/forecastValues",
                        }
        except Exception:
            pass

    # Scan /dpmdashboard ("Recently Released") + /viewShopWIP (accessible to both admin and non-admin!)
    # Note: When an item is released in Tekla/Scoville BEFORE BOM processes the email, /viewShopWIP has
    # `Received Date = ''` and `Time = 'NR'` ("Not Received"), while `/dpmdashboard` holds the exact release time!
    dpm_recent_entries: list[dict] = []
    try:
        dpm_resp = session.get(f"{base}/dpmdashboard", allow_redirects=True, timeout=timeout)
        if dpm_resp.ok and "/login" not in dpm_resp.url.lower():
            dpm_recent_entries = _parse_dpm_dashboard_recent(dpm_resp.text)
    except Exception:
        pass

    dpm_by_site_lot_seq: dict[tuple[str, str, str], dict] = {}
    dpm_by_sub_lot_seq: dict[tuple[str, str, str], dict] = {}
    for de in dpm_recent_entries:
        lot_c = normalize_job_lot_key("00000", de["lot_number"]).split(":", 1)[1]
        dpm_by_site_lot_seq[(_norm_match_text(de["job_site"]), lot_c, de["sequence"])] = de
        dpm_by_sub_lot_seq[(_norm_match_text(de["sub_category"]), lot_c, de["sequence"])] = de

    saved_rel_times = db.get_tekla_release_times()

    tekla_recent_by_qkey: dict[str, dict] = {}
    since_cutoff = (bom_since_date or "2026-11-25T09:41:00").strip()
    try:
        wip_resp = session.get(f"{base}/viewShopWIP", allow_redirects=True, timeout=timeout)
        if wip_resp.ok and "/login" not in wip_resp.url.lower() and "/accessdenied" not in wip_resp.url.lower():
            pwip = _ScovilleTableParser()
            pwip.feed(wip_resp.text)
            hwip = {h.lower(): idx for idx, h in enumerate(pwip.headers)}
            wj_idx = hwip.get("job #", 0)
            wsite_idx = hwip.get("job name", 1)
            wsub_idx = hwip.get("sub category", 2)
            wfab_idx = hwip.get("fab #", 4)
            wseq_idx = hwip.get("seq", 13)
            wdate_idx = hwip.get("received date", 23)
            wtime_idx = hwip.get("time", 24)
            wq_idx = hwip.get("qkey", 25)

            for row in pwip.rows:
                cells = row["cells"]
                if len(cells) <= max(wq_idx, wdate_idx, wfab_idx):
                    continue
                wqk = cells[wq_idx]["text"].strip()
                if not wqk.isdigit():
                    continue
                if wqk in items_by_qkey:
                    items_by_qkey[wqk]["tekla_linked"] = True

                fab_lot = cells[wfab_idx]["text"].strip()
                if not fab_lot:
                    continue

                w_site = cells[wsite_idx]["text"].strip()
                w_sub = cells[wsub_idx]["text"].strip()
                w_seq = (cells[wseq_idx]["text"].strip() if wseq_idx < len(cells) else "").upper()
                lot_canon = normalize_job_lot_key("00000", fab_lot).split(":", 1)[1]

                dpm_match = dpm_by_site_lot_seq.get((_norm_match_text(w_site), lot_canon, w_seq)) or dpm_by_sub_lot_seq.get(
                    (_norm_match_text(w_sub), lot_canon, w_seq)
                )

                raw_rdate = cells[wdate_idx]["text"].strip()
                raw_rtime = cells[wtime_idx]["text"].strip() if wtime_idx < len(cells) else ""
                is_not_received = (not raw_rdate) or (raw_rtime.upper() == "NR")

                iso_d, iso_dt, disp_dt = _parse_wip_datetime(raw_rdate, raw_rtime)
                extra_dpm = ""
                extra_cat = ""

                if dpm_match:
                    extra_dpm = dpm_match.get("dpm") or ""
                    extra_cat = dpm_match.get("category") or ""
                    db.save_tekla_release_time(
                        wqk,
                        dpm_match["released_date"],
                        dpm_match["released_at"],
                        dpm_match["released_display"],
                        dpm=extra_dpm,
                        category=extra_cat,
                        overwrite=True,
                    )
                    if is_not_received or not iso_dt:
                        iso_d = dpm_match["released_date"]
                        iso_dt = dpm_match["released_at"]
                        disp_dt = dpm_match["released_display"]
                elif is_not_received:
                    if wqk in saved_rel_times:
                        sr = saved_rel_times[wqk]
                        iso_d = sr["released_date"]
                        iso_dt = sr["released_at"]
                        disp_dt = sr["released_display"]
                        extra_dpm = sr.get("dpm") or ""
                        extra_cat = sr.get("category") or ""
                    else:
                        now_seen = datetime.now()
                        h12 = now_seen.hour % 12 or 12
                        ap_s = "AM" if now_seen.hour < 12 else "PM"
                        iso_d = now_seen.strftime("%Y-%m-%d")
                        iso_dt = now_seen.strftime("%Y-%m-%dT%H:%M:%S")
                        disp_dt = f"{now_seen.strftime('%m/%d/%Y')} {h12}:{now_seen.minute:02d} {ap_s}"
                        db.save_tekla_release_time(wqk, iso_d, iso_dt, disp_dt, overwrite=False)

                is_after_cutoff = (
                    bool(iso_dt and iso_dt >= since_cutoff)
                    if "T" in since_cutoff
                    else bool(iso_d and iso_d >= since_cutoff)
                )
                if is_after_cutoff:
                    meta = admin_meta_by_qkey.get(wqk, {})
                    on_hold = bool(meta.get("on_hold") or wqk in on_hold_qkeys or "onhold" in row.get("tr_class", "").lower())
                    tekla_recent_by_qkey[wqk] = {
                        "qkey": wqk,
                        "job_number": cells[wj_idx]["text"].strip(),
                        "job_site": w_site,
                        "category": meta.get("category") or extra_cat,
                        "sub_category": w_sub,
                        "sequence": w_seq,
                        "lot_number": fab_lot.upper(),
                        "dpm": (meta.get("dpm") if meta.get("dpm") and meta.get("dpm") != "Unassigned" else None)
                        or extra_dpm
                        or "Unassigned",
                        "ps": meta.get("ps") or "Unassigned",
                        "on_hold": on_hold,
                        "not_received_in_wip": is_not_received,
                        "linked_date": iso_d,
                        "linked_at": iso_dt,
                        "linked_display": disp_dt,
                        "edit_url": f"{base}/item/{wqk}/edit",
                    }
    except Exception:
        pass

    # Remove Tekla-linked items from date-overdue tracking
    for qk in [k for k, v in items_by_qkey.items() if v.get("tekla_linked")]:
        del items_by_qkey[qk]

    # Pass 4: Thread-safe parallel fetch of `/item/<QKEY>/edit` (for hidden past-due dates, DPM/PS, and WIP access check)
    wip_qkeys_to_inspect = [
        qk
        for qk, wit in tekla_recent_by_qkey.items()
        if is_my_view or wit.get("dpm") == "Unassigned"
    ]
    qkeys_to_inspect = list(
        dict.fromkeys(
            [
                qkey
                for qkey, it in items_by_qkey.items()
                if qkey in ps_req_needs_edit_lookup
                or it.get("dpm") == "Unassigned"
                or any(it["milestones"][k]["status"] == "unscheduled" for k in DETAILING_CALENDAR_KEYS)
            ]
            + wip_qkeys_to_inspect
        )
    )

    base_cookies = session.cookies.get_dict()
    _tls = threading.local()

    def _get_worker_session() -> requests.Session:
        ws = getattr(_tls, "session", None)
        if ws is None:
            ws = requests.Session()
            ws.mount("http://", HTTPAdapter(pool_connections=4, pool_maxsize=4))
            ws.headers.update(session.headers)
            ws.cookies.update(base_cookies)
            _tls.session = ws
        return ws

    def _fetch_one_edit(qkey: str) -> tuple[str, dict[str, dict] | None, bool, str, str, bool]:
        ws = _get_worker_session()
        for _ in range(2):
            try:
                r = ws.get(f"{base}/item/{qkey}/edit", allow_redirects=True, timeout=timeout)
                if "/login" in r.url.lower():
                    ws.post(login_url, data={"email": email, "password": password}, allow_redirects=True, timeout=timeout)
                    continue
                if "/accessdenied" in r.url.lower() or "not authorized" in r.text.lower():
                    return qkey, None, False, "", "", True
                if r.ok:
                    ms, is_linked, e_dpm, e_ps = _extract_edit_details(r.text, tekla_linked=False)
                    if ms is not None or e_dpm:
                        return qkey, ms, is_linked, e_dpm, e_ps, False
            except Exception:
                pass
        return qkey, None, False, "", "", False

    if qkeys_to_inspect:
        with ThreadPoolExecutor(max_workers=5) as pool:
            edit_futs = [pool.submit(_fetch_one_edit, q) for q in qkeys_to_inspect]
            for fut in as_completed(edit_futs):
                qkey, exact_ms, is_linked, e_dpm, e_ps, denied = fut.result()
                if qkey in items_by_qkey:
                    if is_linked:
                        items_by_qkey[qkey]["tekla_linked"] = True
                    if exact_ms:
                        items_by_qkey[qkey]["milestones"] = exact_ms
                    if e_dpm:
                        items_by_qkey[qkey]["dpm"] = e_dpm
                    if e_ps:
                        items_by_qkey[qkey]["ps"] = e_ps
                if qkey in tekla_recent_by_qkey:
                    if not denied:
                        if e_dpm:
                            tekla_recent_by_qkey[qkey]["dpm"] = e_dpm
                        if e_ps:
                            tekla_recent_by_qkey[qkey]["ps"] = e_ps
                    else:
                        tekla_recent_by_qkey[qkey]["_edit_denied"] = True

    # Remove any items discovered to be Tekla-linked during /edit inspection
    for qk in [k for k, v in items_by_qkey.items() if v.get("tekla_linked")]:
        del items_by_qkey[qk]

    # Map Job # -> (DPM, PS) from active items to enrich WIP items & scope /my/ users cleanly
    job_dpm_ps: dict[str, tuple[str, str]] = {}
    for it in items_by_qkey.values():
        jn = it.get("job_number") or ""
        if jn and it.get("dpm") and it["dpm"] != "Unassigned":
            job_dpm_ps[jn] = (it["dpm"], it.get("ps") or "Unassigned")

    for qk in list(tekla_recent_by_qkey.keys()):
        wit = tekla_recent_by_qkey[qk]
        jn = wit.get("job_number") or ""
        if wit.get("dpm") == "Unassigned" and jn in job_dpm_ps:
            wit["dpm"], wit["ps"] = job_dpm_ps[jn]
        if is_my_view and wit.pop("_edit_denied", False) and jn not in job_dpm_ps:
            del tekla_recent_by_qkey[qk]
        else:
            wit.pop("_edit_denied", None)

    # For non-admin (/my/) users, scope $0 candidates to their own accessible jobs/DPMs
    if is_my_view and items_by_qkey:
        my_dpms = {it["dpm"].lower() for it in items_by_qkey.values() if it.get("dpm") and it["dpm"] != "Unassigned"}
        my_jobs = {it["job_number"] for it in items_by_qkey.values() if it.get("job_number")}
        zero_candidates = {
            qk: cand
            for qk, cand in zero_candidates.items()
            if qk in items_by_qkey
            or cand.get("dpm", "").lower() in my_dpms
            or (cand.get("job_number") and cand["job_number"] in my_jobs)
        }

    # Pass 5: Reliable sequential `/item/<QKEY>/forecastValues` scan grouped by `Job #`!
    cands_by_job: dict[str, list[dict]] = {}
    for cand in zero_candidates.values():
        j_key = (cand.get("job_number") or "").strip() or f"_qkey_{cand['qkey']}"
        cands_by_job.setdefault(j_key, []).append(cand)

    caught_zero_items: list[dict] = []

    # Ensure main session is authenticated before Pass 5
    session.post(login_url, data={"email": email, "password": password}, allow_redirects=True, timeout=timeout)

    for j_key, job_cands in cands_by_job.items():
        job_scopes: list[str] = []
        for sample_cand in job_cands[:3]:
            qkey = sample_cand["qkey"]
            valid_page = False
            for _ in range(2):
                try:
                    r = session.get(f"{base}/item/{qkey}/forecastValues", allow_redirects=True, timeout=timeout)
                    if "/login" in r.url.lower():
                        session.post(login_url, data={"email": email, "password": password}, allow_redirects=True, timeout=timeout)
                        continue
                    if "/accessdenied" in r.url.lower():
                        break
                    if r.ok:
                        valid_page, scopes = _extract_real_scope_options(r.text)
                        if valid_page:
                            job_scopes = scopes
                            break
                except Exception:
                    pass
            if valid_page:
                break

        if job_scopes:
            for cand in job_cands:
                caught_zero_items.append(
                    {
                        **cand,
                        "available_scope_count": len(job_scopes),
                        "sample_scope_options": job_scopes[:5],
                    }
                )

    caught_zero_items.sort(key=lambda x: int(x["qkey"]))

    return {
        "items": sorted(items_by_qkey.values(), key=lambda x: int(x["qkey"])),
        "zero_value_items": caught_zero_items,
        "zero_value_scanned": len(zero_candidates),
        "tekla_recent_items": sorted(
            tekla_recent_by_qkey.values(),
            key=lambda x: (x.get("linked_at") or "", int(x["qkey"])),
            reverse=True,
        ),
        "is_scoped_user": is_my_view,
    }


def _format_elapsed_hours(hours: float) -> str:
    if hours < 1:
        mins = max(1, int(round(hours * 60)))
        return f"{mins}m ago"
    whole_h = int(hours)
    rem_m = int(round((hours - whole_h) * 60))
    if rem_m == 60:
        whole_h += 1
        rem_m = 0
    if whole_h >= 24:
        days = whole_h // 24
        rem_h = whole_h % 24
        return f"{days}d {rem_h}h ago" if rem_h else f"{days}d ago"
    return f"{whole_h}h {rem_m}m ago" if rem_m else f"{whole_h}h ago"


def evaluate_items_and_packets(
    raw_items: list[dict],
    directory: list[dict],
    settings: dict,
    as_of_iso: str | None = None,
    include_due_today: bool | None = None,
    exclude_on_hold: bool | None = None,
    milestone_filter: str | None = None,
    zero_value_items: list[dict] | None = None,
    zero_value_scanned: int = 0,
    due_soon_days: int = 7,
    tekla_recent_items: list[dict] | None = None,
    bom_seen_keys: set[str] | list[str] | dict | None = None,
) -> dict:
    """
    Evaluates:
      - Standard mode (`All` or one of the 6 date milestones): ONLY schedule date overdues.
        `$0 Items` are NEVER included in `All`.
      - Separate `$0 Items` mode (`milestone_filter == "zero_value"`): ONLY caught `$0` items
        (both released & unreleased) that have real job scope values available, routed to DPM ONLY!
    """
    ref_date = date.today()
    if as_of_iso:
        try:
            ref_date = datetime.strptime(as_of_iso, "%Y-%m-%d").date()
        except ValueError:
            pass

    req_filter = (milestone_filter or "").strip()
    is_zero_mode = req_filter == "zero_value"
    is_bom_mode = req_filter == "missing_bom"
    is_special_mode = is_zero_mode or is_bom_mode
    ms_filter = req_filter if req_filter in MILESTONE_BY_KEY else ""

    inc_today = settings.get("include_due_today", False) if include_due_today is None else include_due_today
    exc_hold = settings.get("exclude_on_hold", True) if exclude_on_hold is None else exclude_on_hold
    default_email = (settings.get("default_recipient_email") or "akanday@qiworks.com").strip()
    grouping_mode = settings.get("grouping_mode", "digest")
    try:
        bom_grace_hours = max(0.5, float(settings.get("bom_grace_hours") or 2))
    except (TypeError, ValueError):
        bom_grace_hours = 2.0

    dir_by_name = {d["name"].lower(): d for d in directory}

    def resolve_person(name: str) -> tuple[str, bool]:
        entry = dir_by_name.get((name or "").strip().lower())
        if entry:
            return (entry["email"] or default_email), bool(entry.get("active", True))
        return default_email, True

    # Filter $0 items by On-Hold toggle so the badge count is always ready
    active_zero_items = [
        z for z in (zero_value_items or []) if not (exc_hold and z.get("on_hold"))
    ]

    # Evaluate Missing BOM items (> bom_grace_hours since Tekla link, not in bom_seen_keys, strictly >= bom_since_date)
    bom_since_cutoff = (settings.get("bom_since_date") or "2026-11-25T09:41:00").strip()
    seen_bom_map: dict[str, dict] = (
        bom_seen_keys
        if isinstance(bom_seen_keys, dict)
        else {str(k): {} for k in (bom_seen_keys or [])}
    )
    seen_bom_set = set(seen_bom_map.keys())
    now_dt = datetime.now()
    active_tekla_recent = [
        t
        for t in (tekla_recent_items or [])
        if not (exc_hold and t.get("on_hold"))
        and (
            (t.get("linked_at") or "") >= bom_since_cutoff
            if "T" in bom_since_cutoff
            else (t.get("linked_date") or "") >= bom_since_cutoff
        )
    ]
    missing_bom_candidates: list[dict] = []
    all_tekla_bom_records: list[dict] = []
    bom_within_grace_count = 0
    bom_verified_count = 0

    for t in active_tekla_recent:
        jl_key = normalize_job_lot_key(t.get("job_number", ""), t.get("lot_number", ""))
        linked_iso = t.get("linked_at") or ""
        try:
            linked_dt = datetime.strptime(linked_iso[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            linked_dt = now_dt
        elapsed_h = max(0.0, (now_dt - linked_dt).total_seconds() / 3600.0)
        elapsed_disp = _format_elapsed_hours(elapsed_h)

        if jl_key in seen_bom_set:
            bom_verified_count += 1
            b_meta = seen_bom_map.get(jl_key) or {}
            all_tekla_bom_records.append(
                {
                    **t,
                    "job_lot_key": jl_key,
                    "elapsed_hours": round(elapsed_h, 1),
                    "elapsed_display": elapsed_disp,
                    "bom_status": "sent",
                    "bom_email_subject": b_meta.get("subject") or "",
                    "bom_email_sender": b_meta.get("sender") or "",
                    "bom_email_received_at": b_meta.get("received_at") or "",
                    "is_tekla_bom_tracked": True,
                    "is_missing_bom_item": False,
                    "is_overdue": False,
                }
            )
            continue

        if elapsed_h >= bom_grace_hours:
            cand = {
                **t,
                "job_lot_key": jl_key,
                "elapsed_hours": round(elapsed_h, 1),
                "elapsed_display": elapsed_disp,
                "bom_status": "missing",
                "is_tekla_bom_tracked": True,
                "is_missing_bom_item": True,
            }
            missing_bom_candidates.append(cand)
            all_tekla_bom_records.append(cand)
        else:
            bom_within_grace_count += 1
            all_tekla_bom_records.append(
                {
                    **t,
                    "job_lot_key": jl_key,
                    "elapsed_hours": round(elapsed_h, 1),
                    "elapsed_display": elapsed_disp,
                    "bom_status": "grace",
                    "is_tekla_bom_tracked": True,
                    "is_missing_bom_item": False,
                    "is_overdue": False,
                }
            )

    due_soon_days = max(1, min(365, int(due_soon_days or 7)))

    # Always compute the 6 date milestone counts so the top filter strip keeps live counts
    evaluated_items: list[dict] = []
    overdue_items: list[dict] = []
    due_soon_items: list[dict] = []
    milestone_counts = {m["key"]: 0 for m in TRACKED_MILESTONES}
    all_overdue_items_unfiltered_count = 0
    due_soon_count = 0
    due_soon_milestones_total = 0

    for item in raw_items:
        if item.get("tekla_linked"):
            continue
        if exc_hold and item.get("on_hold"):
            continue

        eval_milestones: dict[str, dict] = {}
        all_item_overdue_list: list[dict] = []
        filtered_item_overdue_list: list[dict] = []
        filtered_item_due_soon_list: list[dict] = []
        item_has_due_soon = False

        for m in TRACKED_MILESTONES:
            m_key = m["key"]
            raw_m = item.get("milestones", {}).get(
                m_key, {"status": "unscheduled", "date": None, "display": "Unscheduled"}
            )
            status = raw_m.get("status", "unscheduled")
            iso_dt = raw_m.get("date")
            days_overdue = None
            days_until = None
            is_overdue = False
            is_due_today = False
            is_due_soon = False

            if status == "scheduled" and iso_dt:
                try:
                    due_dt = datetime.strptime(iso_dt, "%Y-%m-%d").date()
                    delta = (ref_date - due_dt).days
                    days_overdue = delta
                    days_until = -delta
                    is_due_today = delta == 0
                    if inc_today:
                        is_overdue = delta >= 0
                    else:
                        is_overdue = delta > 0
                    if not is_overdue and 0 <= days_until <= due_soon_days:
                        is_due_soon = True
                except ValueError:
                    pass

            if is_due_soon and (not ms_filter or ms_filter == m_key):
                item_has_due_soon = True
                due_soon_milestones_total += 1

            enriched = {
                "key": m_key,
                "label": m["label"],
                "short": m["short"],
                "notify_ps": m["notify_ps"],
                "is_field_dims": m["notify_ps"],
                "status": status,
                "date": iso_dt,
                "display": raw_m.get("display", "—"),
                "days_overdue": days_overdue,
                "days_until": days_until,
                "is_overdue": is_overdue,
                "is_due_today": is_due_today,
                "is_due_soon": is_due_soon,
            }
            eval_milestones[m_key] = enriched
            if is_due_soon and not is_special_mode and (not ms_filter or ms_filter == m_key):
                filtered_item_due_soon_list.append(enriched)
            if is_overdue:
                milestone_counts[m_key] += 1
                all_item_overdue_list.append(enriched)
                if not is_special_mode and (not ms_filter or ms_filter == m_key):
                    filtered_item_overdue_list.append(enriched)

        if all_item_overdue_list:
            all_overdue_items_unfiltered_count += 1
        if item_has_due_soon and not is_special_mode:
            due_soon_count += 1

        has_ps_overdue = any(m["notify_ps"] for m in filtered_item_overdue_list)
        dpm_email, dpm_active = resolve_person(item["dpm"])
        ps_email, ps_active = resolve_person(item["ps"])

        notify_roles = []
        if filtered_item_overdue_list:
            notify_roles.append({"role": "DPM", "name": item["dpm"], "email": dpm_email, "active": dpm_active})
            if has_ps_overdue:
                notify_roles.append({"role": "PS", "name": item["ps"], "email": ps_email, "active": ps_active})

        enriched_item = {
            **item,
            "milestones": eval_milestones,
            "overdue_milestones": filtered_item_overdue_list,
            "due_soon_milestones": filtered_item_due_soon_list,
            "overdue_count": len(filtered_item_overdue_list),
            "due_soon_count": len(filtered_item_due_soon_list),
            "is_overdue": len(filtered_item_overdue_list) > 0,
            "is_due_soon": len(filtered_item_due_soon_list) > 0,
            "has_ps_overdue": has_ps_overdue,
            "max_days_overdue": max((m["days_overdue"] or 0 for m in filtered_item_overdue_list), default=0),
            "min_days_until": min((m["days_until"] for m in filtered_item_due_soon_list if m["days_until"] is not None), default=9999),
            "notify_recipients": notify_roles,
        }
        evaluated_items.append(enriched_item)
        if enriched_item["is_overdue"]:
            overdue_items.append(enriched_item)
        if enriched_item["is_due_soon"]:
            due_soon_items.append(enriched_item)

    due_soon_items.sort(key=lambda x: (x["min_days_until"], int(x["qkey"])))

    # SEPARATE MODE: `$0 Items` (DPM ONLY, Released + Unreleased, NOT in `All`!)
    if is_zero_mode:
        zero_enriched_items: list[dict] = []
        for z in active_zero_items:
            dpm_email, dpm_active = resolve_person(z["dpm"])
            rel_tag = f"Released ({z['lot_number']})" if z.get("released") else "Unreleased"
            scope_cnt = z.get("available_scope_count", 0)
            z_badge = {
                "key": "zero_value",
                "label": "$0 Item — Scope Available",
                "short": "$0 Value",
                "display": f"{scope_cnt} scope item{'s' if scope_cnt != 1 else ''} available",
                "days_overdue": None,
                "is_overdue": True,
                "is_zero_value": True,
                "release_status": rel_tag,
                "sample_scopes": z.get("sample_scope_options", []),
            }
            zero_enriched_items.append(
                {
                    **z,
                    "is_zero_value_item": True,
                    "release_status": rel_tag,
                    "overdue_milestones": [z_badge],
                    "relevant_milestones": [z_badge],
                    "is_overdue": True,
                    "notify_recipients": [
                        {"role": "DPM", "name": z["dpm"], "email": dpm_email, "active": dpm_active}
                    ],
                }
            )

        packets: list[dict] = []
        if grouping_mode == "per_item":
            for zit in zero_enriched_items:
                dpm_email, dpm_active = resolve_person(zit["dpm"])
                if not dpm_active or not dpm_email:
                    continue
                packets.append(
                    {
                        "packet_id": f"zero_item:{zit['qkey']}",
                        "packet_kind": "zero_value",
                        "recipient_name": f"{zit['dpm']} (DPM — $0 Item)",
                        "person_name": zit["dpm"],
                        "role": "DPM ($0 Items)",
                        "to_emails": [dpm_email],
                        "item_count": 1,
                        "milestone_count": 1,
                        "qkeys": [zit["qkey"]],
                        "items": [zit],
                    }
                )
        else:
            dpm_buckets: dict[str, dict] = {}
            for zit in zero_enriched_items:
                dpm_name = zit["dpm"]
                dpm_email, dpm_active = resolve_person(dpm_name)
                if not dpm_active or not dpm_email:
                    continue
                b_key = f"zero_dpm:{dpm_name.strip().lower()}"
                if b_key not in dpm_buckets:
                    dpm_buckets[b_key] = {
                        "packet_id": b_key,
                        "packet_kind": "zero_value",
                        "person_name": dpm_name,
                        "role": "DPM ($0 Items)",
                        "to_emails": [dpm_email],
                        "items": [],
                    }
                dpm_buckets[b_key]["items"].append(zit)

            for b in sorted(dpm_buckets.values(), key=lambda x: x["person_name"].lower()):
                packets.append(
                    {
                        "packet_id": b["packet_id"],
                        "packet_kind": "zero_value",
                        "recipient_name": f"{b['person_name']} ({b['role']})",
                        "person_name": b["person_name"],
                        "role": b["role"],
                        "to_emails": b["to_emails"],
                        "item_count": len(b["items"]),
                        "milestone_count": len(b["items"]),
                        "qkeys": [x["qkey"] for x in b["items"]],
                        "items": b["items"],
                    }
                )

        return {
            "as_of_date": ref_date.isoformat(),
            "as_of_display": ref_date.strftime("%m/%d/%Y"),
            "include_due_today": inc_today,
            "exclude_on_hold": exc_hold,
            "milestone_filter": "zero_value",
            "is_zero_mode": True,
            "summary": {
                "total_active_items": len(evaluated_items),
                "total_raw_items": len(raw_items),
                "on_hold_excluded": sum(1 for x in (zero_value_items or []) if x.get("on_hold")) if exc_hold else 0,
                "overdue_items_count": len(zero_enriched_items),
                "all_overdue_items_count": all_overdue_items_unfiltered_count,
                "overdue_milestones_total": len(zero_enriched_items),
                "all_overdue_milestones_total": sum(milestone_counts.values()),
                "milestone_breakdown": milestone_counts,
                "zero_value_count": len(active_zero_items),
                "zero_value_scanned": zero_value_scanned,
                "zero_value_released_count": sum(1 for z in active_zero_items if z.get("released")),
                "zero_value_unreleased_count": sum(1 for z in active_zero_items if not z.get("released")),
                "missing_bom_count": len(missing_bom_candidates),
                "missing_bom_within_grace_count": bom_within_grace_count,
                "missing_bom_verified_count": bom_verified_count,
                "missing_bom_scanned": len(active_tekla_recent),
                "bom_grace_hours": bom_grace_hours,
                "recipients_to_email": len(packets),
                "due_soon_days": due_soon_days,
                "due_soon_count": 0,
                "due_soon_milestones_total": 0,
                "due_soon_3d_count": 0,
            },
            "items": zero_enriched_items,
            "overdue_items": zero_enriched_items,
            "due_soon_items": [],
            "packets": packets,
        }

    # SEPARATE MODE: `Missing BOM` (> 2h since Tekla link, DPM ONLY, NOT in `All`!)
    if is_bom_mode:
        bom_enriched_items: list[dict] = []
        grace_lbl = f"{int(bom_grace_hours)}h" if float(bom_grace_hours).is_integer() else f"{bom_grace_hours}h"
        for b in sorted(missing_bom_candidates, key=lambda x: (-x["elapsed_hours"], int(x["qkey"]))):
            dpm_email, dpm_active = resolve_person(b["dpm"])
            b_badge = {
                "key": "missing_bom",
                "label": f"Missing BOM Email (>{grace_lbl})",
                "short": "Missing BOM",
                "display": f"Lot {b['lot_number']} · Linked {b['elapsed_display']}",
                "days_overdue": None,
                "is_overdue": True,
                "is_missing_bom": True,
                "lot_number": b["lot_number"],
                "linked_display": b["linked_display"],
                "elapsed_display": b["elapsed_display"],
            }
            bom_enriched_items.append(
                {
                    **b,
                    "is_missing_bom_item": True,
                    "overdue_milestones": [b_badge],
                    "relevant_milestones": [b_badge],
                    "is_overdue": True,
                    "notify_recipients": [
                        {"role": "DPM", "name": b["dpm"], "email": dpm_email, "active": dpm_active}
                    ],
                }
            )

        packets = []
        if grouping_mode == "per_item":
            for bit in bom_enriched_items:
                dpm_email, dpm_active = resolve_person(bit["dpm"])
                if not dpm_active or not dpm_email:
                    continue
                packets.append(
                    {
                        "packet_id": f"bom_item:{bit['qkey']}",
                        "packet_kind": "missing_bom",
                        "recipient_name": f"{bit['dpm']} (DPM — Missing BOM)",
                        "person_name": bit["dpm"],
                        "role": "DPM (Missing BOM)",
                        "to_emails": [dpm_email],
                        "item_count": 1,
                        "milestone_count": 1,
                        "qkeys": [bit["qkey"]],
                        "items": [bit],
                    }
                )
        else:
            dpm_buckets = {}
            for bit in bom_enriched_items:
                dpm_name = bit["dpm"]
                dpm_email, dpm_active = resolve_person(dpm_name)
                if not dpm_active or not dpm_email:
                    continue
                b_key = f"bom_dpm:{dpm_name.strip().lower()}"
                if b_key not in dpm_buckets:
                    dpm_buckets[b_key] = {
                        "packet_id": b_key,
                        "packet_kind": "missing_bom",
                        "person_name": dpm_name,
                        "role": "DPM (Missing BOM)",
                        "to_emails": [dpm_email],
                        "items": [],
                    }
                dpm_buckets[b_key]["items"].append(bit)

            for b in sorted(dpm_buckets.values(), key=lambda x: x["person_name"].lower()):
                packets.append(
                    {
                        "packet_id": b["packet_id"],
                        "packet_kind": "missing_bom",
                        "recipient_name": f"{b['person_name']} ({b['role']})",
                        "person_name": b["person_name"],
                        "role": b["role"],
                        "to_emails": b["to_emails"],
                        "item_count": len(b["items"]),
                        "milestone_count": len(b["items"]),
                        "qkeys": [x["qkey"] for x in b["items"]],
                        "items": b["items"],
                    }
                )

        bom_By_qkey = {x["qkey"]: x for x in bom_enriched_items}
        status_order = {"missing": 0, "grace": 1, "sent": 2}
        all_bom_table_items: list[dict] = []
        for rec in sorted(
            all_tekla_bom_records,
            key=lambda x: (
                status_order.get(x.get("bom_status", "sent"), 2),
                x.get("elapsed_hours", 0.0) if x.get("bom_status") == "sent" else -x.get("elapsed_hours", 0.0),
                int(x["qkey"]),
            ),
        ):
            if rec["qkey"] in bom_By_qkey:
                all_bom_table_items.append(bom_By_qkey[rec["qkey"]])
            else:
                dpm_email, dpm_active = resolve_person(rec["dpm"])
                all_bom_table_items.append(
                    {
                        **rec,
                        "is_tekla_bom_tracked": True,
                        "overdue_milestones": [],
                        "relevant_milestones": [],
                        "notify_recipients": [
                            {"role": "DPM", "name": rec["dpm"], "email": dpm_email, "active": dpm_active}
                        ],
                    }
                )

        return {
            "as_of_date": ref_date.isoformat(),
            "as_of_display": ref_date.strftime("%m/%d/%Y"),
            "include_due_today": inc_today,
            "exclude_on_hold": exc_hold,
            "milestone_filter": "missing_bom",
            "is_zero_mode": False,
            "is_bom_mode": True,
            "summary": {
                "total_active_items": len(evaluated_items),
                "total_raw_items": len(raw_items),
                "on_hold_excluded": sum(1 for x in (tekla_recent_items or []) if x.get("on_hold")) if exc_hold else 0,
                "overdue_items_count": len(bom_enriched_items),
                "all_overdue_items_count": all_overdue_items_unfiltered_count,
                "overdue_milestones_total": len(bom_enriched_items),
                "all_overdue_milestones_total": sum(milestone_counts.values()),
                "milestone_breakdown": milestone_counts,
                "zero_value_count": len(active_zero_items),
                "zero_value_scanned": zero_value_scanned,
                "zero_value_released_count": sum(1 for z in active_zero_items if z.get("released")),
                "zero_value_unreleased_count": sum(1 for z in active_zero_items if not z.get("released")),
                "missing_bom_count": len(missing_bom_candidates),
                "missing_bom_within_grace_count": bom_within_grace_count,
                "missing_bom_verified_count": bom_verified_count,
                "missing_bom_scanned": len(active_tekla_recent),
                "bom_grace_hours": bom_grace_hours,
                "recipients_to_email": len(packets),
                "due_soon_days": due_soon_days,
                "due_soon_count": 0,
                "due_soon_milestones_total": 0,
                "due_soon_3d_count": 0,
            },
            "items": all_bom_table_items,
            "overdue_items": bom_enriched_items,
            "due_soon_items": [],
            "packets": packets,
        }

    # Standard Date-Overdue Packet Builder
    overdue_items.sort(key=lambda x: (-x["max_days_overdue"], int(x["qkey"])))

    packets = []
    if grouping_mode == "per_item":
        for it in overdue_items:
            to_emails: list[str] = []
            recipient_names: list[str] = []
            for r in it["notify_recipients"]:
                if not r["active"]:
                    continue
                recipient_names.append(f"{r['name']} ({r['role']})")
                if r["email"] and r["email"] not in to_emails:
                    to_emails.append(r["email"])
            if not to_emails:
                continue
            packets.append(
                {
                    "packet_id": f"item:{it['qkey']}",
                    "packet_kind": "overdue",
                    "recipient_name": ", ".join(recipient_names),
                    "role": "DPM & PS" if it["has_ps_overdue"] else "DPM",
                    "to_emails": to_emails,
                    "item_count": 1,
                    "milestone_count": len(it["overdue_milestones"]),
                    "qkeys": [it["qkey"]],
                    "items": [
                        {
                            **it,
                            "relevant_milestones": it["overdue_milestones"],
                        }
                    ],
                }
            )
    else:
        buckets: dict[str, dict] = {}
        for it in overdue_items:
            dpm_name = it["dpm"]
            ps_name = it["ps"]
            dpm_email, dpm_active = resolve_person(dpm_name)
            ps_email, ps_active = resolve_person(ps_name)

            same_person = dpm_name.strip().lower() == ps_name.strip().lower()

            if dpm_active and dpm_email:
                b_key = f"dpm:{dpm_name.strip().lower()}"
                if b_key not in buckets:
                    buckets[b_key] = {
                        "packet_id": b_key,
                        "packet_kind": "overdue",
                        "person_name": dpm_name,
                        "role": "DPM",
                        "to_emails": [dpm_email],
                        "items": [],
                    }
                if same_person and it["has_ps_overdue"]:
                    buckets[b_key]["role"] = "DPM & PS"
                buckets[b_key]["items"].append(
                    {
                        **it,
                        "relevant_milestones": it["overdue_milestones"],
                    }
                )

            if it["has_ps_overdue"] and not same_person and ps_active and ps_email:
                b_key = f"ps:{ps_name.strip().lower()}"
                ps_ms = [m for m in it["overdue_milestones"] if m["notify_ps"]]
                ps_role_labels = sorted({m["label"] for m in ps_ms})
                role_label = f"PS ({' & '.join(ps_role_labels)})" if ps_role_labels else "PS"
                if b_key not in buckets:
                    buckets[b_key] = {
                        "packet_id": b_key,
                        "packet_kind": "overdue",
                        "person_name": ps_name,
                        "role": role_label,
                        "to_emails": [ps_email],
                        "items": [],
                    }
                else:
                    existing_r = buckets[b_key]["role"]
                    for lbl in ps_role_labels:
                        if lbl not in existing_r:
                            buckets[b_key]["role"] = "PS (Field Measurements & PS Request)"
                buckets[b_key]["items"].append(
                    {
                        **it,
                        "relevant_milestones": ps_ms,
                    }
                )

        for b in sorted(buckets.values(), key=lambda x: (0 if x["role"].startswith("DPM") else 1, x["person_name"].lower())):
            total_m = sum(len(x["relevant_milestones"]) for x in b["items"])
            packets.append(
                {
                    "packet_id": b["packet_id"],
                    "packet_kind": "overdue",
                    "recipient_name": f"{b['person_name']} ({b['role']})",
                    "person_name": b["person_name"],
                    "role": b["role"],
                    "to_emails": b["to_emails"],
                    "item_count": len(b["items"]),
                    "milestone_count": total_m,
                    "qkeys": [x["qkey"] for x in b["items"]],
                    "items": b["items"],
                }
            )

    active_ms_total = (
        milestone_counts.get(ms_filter, 0) if ms_filter else sum(milestone_counts.values())
    )

    return {
        "as_of_date": ref_date.isoformat(),
        "as_of_display": ref_date.strftime("%m/%d/%Y"),
        "include_due_today": inc_today,
        "exclude_on_hold": exc_hold,
        "milestone_filter": ms_filter,
        "is_zero_mode": False,
        "summary": {
            "total_active_items": len(evaluated_items),
            "total_raw_items": len(raw_items),
            "on_hold_excluded": sum(1 for x in raw_items if x.get("on_hold")) if exc_hold else 0,
            "overdue_items_count": len(overdue_items),
            "all_overdue_items_count": all_overdue_items_unfiltered_count,
            "overdue_milestones_total": active_ms_total,
            "all_overdue_milestones_total": sum(milestone_counts.values()),
            "milestone_breakdown": milestone_counts,
            "zero_value_count": len(active_zero_items),
            "zero_value_scanned": zero_value_scanned,
            "zero_value_released_count": sum(1 for z in active_zero_items if z.get("released")),
            "zero_value_unreleased_count": sum(1 for z in active_zero_items if not z.get("released")),
            "missing_bom_count": len(missing_bom_candidates),
            "missing_bom_within_grace_count": bom_within_grace_count,
            "missing_bom_verified_count": bom_verified_count,
            "missing_bom_scanned": len(active_tekla_recent),
            "bom_grace_hours": bom_grace_hours,
            "recipients_to_email": len(packets),
            "due_soon_days": due_soon_days,
            "due_soon_count": due_soon_count,
            "due_soon_milestones_total": due_soon_milestones_total,
            "due_soon_3d_count": due_soon_count,
        },
        "items": evaluated_items,
        "overdue_items": overdue_items,
        "due_soon_items": due_soon_items,
        "packets": packets,
    }
