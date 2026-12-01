from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import date, datetime
from email.message import EmailMessage
from flask import Flask, Response, jsonify, render_template, request
import requests

import bom_scanner
import db
from mailer import (
    _parse_email_list,
    deliver_email,
    render_packet_email,
    resolve_effective_sender,
)
from scoville_client import (
    TRACKED_MILESTONES,
    evaluate_items_and_packets,
    fetch_scoville_data,
)

IS_FROZEN = getattr(sys, "frozen", False)
RESOURCE_DIR = sys._MEIPASS if IS_FROZEN else os.path.dirname(os.path.abspath(__file__))

app = Flask(
    __name__,
    template_folder=os.path.join(RESOURCE_DIR, "templates"),
    static_folder=os.path.join(RESOURCE_DIR, "static"),
)
_sync_lock = threading.Lock()


def _packet_subject(packet: dict, settings: dict) -> str:
    kind = packet.get("packet_kind")
    if kind == "zero_value":
        return settings.get("zero_value_subject") or "$0 Items on Scoville"
    if kind == "missing_bom":
        return settings.get("bom_email_subject") or "Missing BOM Email"
    return settings.get("email_subject") or "Overdues on Scoville"


def _packet_cc_emails(packet: dict, settings: dict) -> list[str]:
    base_cc = _parse_email_list(settings.get("cc_emails", ""))
    if packet.get("packet_kind") == "missing_bom":
        bom_cc = _parse_email_list(settings.get("bom_cc_emails", "bmasta@qiworks.com"))
        for c in bom_cc:
            if c.lower() not in {x.lower() for x in base_cc}:
                base_cc.append(c)
    to_lower = {x.lower() for x in (packet.get("to_emails") or [])}
    return [c for c in base_cc if c.lower() not in to_lower]


def write_public_snapshot(synced_at: str | None, cache_payload: dict, directory: list[dict]) -> None:
    """Writes a password-free snapshot.json when running from the repo folder (full admin syncs only)."""
    if IS_FROZEN or not synced_at or cache_payload.get("is_scoped_user"):
        return
    try:
        snap_path = os.path.join(RESOURCE_DIR, "snapshot.json")
        snap_data = {
            "synced_at": synced_at,
            "milestones": TRACKED_MILESTONES,
            "items": cache_payload.get("items") or [],
            "zero_value_items": cache_payload.get("zero_value_items") or [],
            "zero_value_scanned": int(cache_payload.get("zero_value_scanned") or 0),
            "tekla_recent_items": cache_payload.get("tekla_recent_items") or [],
            "bom_seen_keys": sorted(db.get_bom_seen_map().keys()),
            "directory": directory,
        }
        with open(snap_path, "w", encoding="utf-8") as f:
            json.dump(snap_data, f)

        def _bg_push_snapshot() -> None:
            try:
                if not os.path.isdir(os.path.join(RESOURCE_DIR, ".git")):
                    return
                subprocess.run(["git", "add", "snapshot.json"], cwd=RESOURCE_DIR, capture_output=True, timeout=10)
                subprocess.run(
                    ["git", "commit", "-m", f"Auto-sync snapshot ({synced_at})"],
                    cwd=RESOURCE_DIR,
                    capture_output=True,
                    timeout=10,
                )
                subprocess.run(["git", "push", "origin", "main"], cwd=RESOURCE_DIR, capture_output=True, timeout=20)
            except Exception:
                pass

        threading.Thread(target=_bg_push_snapshot, daemon=True).start()
    except Exception:
        pass


@app.before_request
def _handle_cors_preflight():
    if request.method == "OPTIONS":
        resp = app.make_default_options_response()
        resp.headers["Access-Control-Allow-Origin"] = request.headers.get("Origin", "*")
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Accept"
        resp.headers["Access-Control-Allow-Private-Network"] = "true"
        resp.headers["Access-Control-Allow-Local-Network"] = "true"
        return resp
    return None


APP_VERSION = 20


def _sync_shared_bom_keys_from_snapshot() -> int:
    """Merges verified Detailing Mailbox BOM keys from local & published snapshot.json as an extra safety net."""
    seen_keys: set[str] = set()
    snap_path = os.path.join(RESOURCE_DIR, "snapshot.json")
    if os.path.isfile(snap_path):
        try:
            with open(snap_path, "r", encoding="utf-8") as f:
                local_snap = json.load(f)
            seen_keys.update(local_snap.get("bom_seen_keys") or [])
        except Exception:
            pass

    try:
        resp = requests.get(
            f"https://qiw-detailing.github.io/Scoville-Overdue-Alerts/snapshot.json?t={int(time.time())}",
            timeout=4,
        )
        if resp.ok:
            remote_snap = resp.json()
            seen_keys.update(remote_snap.get("bom_seen_keys") or [])
    except Exception:
        pass

    entries: list[dict] = []
    for raw_key in seen_keys:
        if isinstance(raw_key, str) and ":" in raw_key:
            j_num, l_num = raw_key.split(":", 1)
            entries.append(
                {
                    "job_number": j_num.strip(),
                    "lot_number": l_num.strip(),
                    "subject": "Synced from Detailing Mailbox snapshot",
                    "sender": "Detailing Mailbox",
                    "source": "shared_snapshot",
                }
            )
    return db.upsert_bom_seen_entries(entries) if entries else 0


@app.after_request
def _add_cors_headers(resp):
    resp.headers["Access-Control-Allow-Origin"] = request.headers.get("Origin", "*")
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Accept"
    resp.headers["Access-Control-Allow-Private-Network"] = "true"
    resp.headers["Access-Control-Allow-Local-Network"] = "true"
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.route("/api/ping", methods=["GET"])
def api_ping():
    return jsonify({"ok": True, "app_version": APP_VERSION})


def perform_scoville_sync() -> tuple[str, dict, list[dict]]:
    """Synchronizes items, $0 items, Tekla WIP & Detailing Mailbox BOMs, and updates DPM/PS directory."""
    with _sync_lock:
        settings = db.get_settings()
        bom_since = settings.get("bom_since_date") or "2026-11-25T09:41:00"
        try:
            bom_scanner.scan_outlook_bom_emails(since_iso=bom_since)
        except Exception:
            pass
        try:
            _sync_shared_bom_keys_from_snapshot()
        except Exception:
            pass
        cache_payload = fetch_scoville_data(
            base_url=settings["scoville_url"],
            email=settings["scoville_email"],
            password=settings["scoville_password"],
            bom_since_date=bom_since,
        )
        items = cache_payload.get("items", [])
        z_items = cache_payload.get("zero_value_items", [])
        t_items = cache_payload.get("tekla_recent_items", [])
        all_discovered = items + z_items + t_items
        dpm_names = {
            it["dpm"] for it in all_discovered if it.get("dpm") and it["dpm"] != "Unassigned"
        }
        ps_names = {
            it["ps"] for it in all_discovered if it.get("ps") and it["ps"] != "Unassigned"
        }
        directory = db.sync_directory_names(
            dpm_names=dpm_names,
            ps_names=ps_names,
            default_email=settings.get("default_recipient_email", "akanday@qiworks.com"),
        )
        synced_at = db.save_sync_cache(cache_payload)
        write_public_snapshot(synced_at, cache_payload, directory)
        return synced_at, cache_payload, directory


def _parse_bool_arg(val: str | None, default: bool | None = None) -> bool | None:
    if val is None or val == "":
        return default
    return val.lower() in ("1", "true", "yes", "on")


def _build_current_evaluation(
    as_of: str | None = None,
    include_due_today: bool | None = None,
    exclude_on_hold: bool | None = None,
    milestone_filter: str | None = None,
    auto_sync_if_empty: bool = False,
    due_soon_days: int = 7,
) -> tuple[str | None, dict, list[dict], dict, str | None]:
    settings = db.get_settings()
    synced_at, cache_payload = db.get_sync_cache()
    raw_items = cache_payload.get("items") or []
    zero_items = cache_payload.get("zero_value_items")
    zero_scanned = int(cache_payload.get("zero_value_scanned") or 0)
    tekla_recent = cache_payload.get("tekla_recent_items") or []
    bom_seen_map = db.get_bom_seen_map()
    sync_error = None

    # On a fresh colleague PC install (before their first sync), warm-seed cache from bundled snapshot.json
    if not raw_items and not synced_at:
        snap_path = os.path.join(RESOURCE_DIR, "snapshot.json")
        if os.path.isfile(snap_path):
            try:
                with open(snap_path, "r", encoding="utf-8") as f:
                    snap_data = json.load(f)
                if snap_data.get("items"):
                    raw_items = snap_data.get("items") or []
                    zero_items = snap_data.get("zero_value_items") or []
                    zero_scanned = int(snap_data.get("zero_value_scanned") or 0)
                    tekla_recent = snap_data.get("tekla_recent_items") or []
                    for sk in snap_data.get("bom_seen_keys") or []:
                        if sk not in bom_seen_map:
                            bom_seen_map[sk] = {"source": "snapshot"}
                    synced_at = snap_data.get("synced_at")
            except Exception:
                pass

    has_creds = bool(
        (settings.get("scoville_email") or "").strip()
        and (settings.get("scoville_password") or "").strip()
    )

    if not raw_items and auto_sync_if_empty and has_creds:
        try:
            synced_at, cache_payload, directory = perform_scoville_sync()
            raw_items = cache_payload.get("items") or []
            zero_items = cache_payload.get("zero_value_items") or []
            zero_scanned = int(cache_payload.get("zero_value_scanned") or 0)
            tekla_recent = cache_payload.get("tekla_recent_items") or []
            bom_seen_map = db.get_bom_seen_map()
        except Exception as exc:
            sync_error = str(exc)
            directory = db.get_directory()
    else:
        directory = db.get_directory()

    evaluation = evaluate_items_and_packets(
        raw_items=raw_items,
        directory=directory,
        settings=settings,
        as_of_iso=as_of,
        include_due_today=include_due_today,
        exclude_on_hold=exclude_on_hold,
        milestone_filter=milestone_filter,
        zero_value_items=zero_items or [],
        zero_value_scanned=zero_scanned,
        due_soon_days=due_soon_days,
        tekla_recent_items=tekla_recent,
        bom_seen_keys=bom_seen_map,
    )
    return synced_at, evaluation, directory, settings, sync_error


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/state", methods=["GET"])
def api_state():
    as_of = request.args.get("as_of") or None
    inc_today = _parse_bool_arg(request.args.get("include_due_today"))
    exc_hold = _parse_bool_arg(request.args.get("exclude_on_hold"))
    ms_filter = request.args.get("milestone") or None
    try:
        due_soon_days = int(request.args.get("due_soon_days") or 7)
    except ValueError:
        due_soon_days = 7

    synced_at, evaluation, directory, settings, sync_error = _build_current_evaluation(
        as_of=as_of,
        include_due_today=inc_today,
        exclude_on_hold=exc_hold,
        milestone_filter=ms_filter,
        auto_sync_if_empty=False,
        due_soon_days=due_soon_days,
    )
    needs_creds = not bool(
        (settings.get("scoville_email") or "").strip()
        and (settings.get("scoville_password") or "").strip()
    )
    return jsonify(
        {
            "ok": True,
            "app_version": APP_VERSION,
            "today": date.today().isoformat(),
            "synced_at": synced_at,
            "sync_error": sync_error,
            "needs_credentials": needs_creds,
            "milestones": TRACKED_MILESTONES,
            "evaluation": evaluation,
            "directory": directory,
            "settings": settings,
            "effective_sender": resolve_effective_sender(settings),
            "bom_scan_info": bom_scanner.get_last_bom_scan_info(),
            "logs": db.get_email_logs(limit=50),
        }
    )


@app.route("/api/sync", methods=["POST"])
def api_sync():
    payload = request.get_json(silent=True) or {}
    as_of = payload.get("as_of") or None
    inc_today = payload.get("include_due_today")
    exc_hold = payload.get("exclude_on_hold")
    ms_filter = payload.get("milestone") or None
    try:
        due_soon_days = int(payload.get("due_soon_days") or 7)
    except (TypeError, ValueError):
        due_soon_days = 7

    try:
        synced_at, cache_payload, directory = perform_scoville_sync()
        settings = db.get_settings()
        evaluation = evaluate_items_and_packets(
            raw_items=cache_payload.get("items") or [],
            directory=directory,
            settings=settings,
            as_of_iso=as_of,
            include_due_today=inc_today,
            exclude_on_hold=exc_hold,
            milestone_filter=ms_filter,
            zero_value_items=cache_payload.get("zero_value_items") or [],
            zero_value_scanned=int(cache_payload.get("zero_value_scanned") or 0),
            due_soon_days=due_soon_days,
            tekla_recent_items=cache_payload.get("tekla_recent_items") or [],
            bom_seen_keys=db.get_bom_seen_map(),
        )
        return jsonify(
            {
                "ok": True,
                "synced_at": synced_at,
                "evaluation": evaluation,
                "directory": directory,
                "bom_scan_info": bom_scanner.get_last_bom_scan_info(),
            }
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/preview", methods=["POST"])
def api_preview():
    payload = request.get_json(silent=True) or {}
    packet_id = payload.get("packet_id")
    as_of = payload.get("as_of") or None
    inc_today = payload.get("include_due_today")
    exc_hold = payload.get("exclude_on_hold")
    ms_filter = payload.get("milestone") or None

    _, evaluation, _, settings, _ = _build_current_evaluation(
        as_of=as_of,
        include_due_today=inc_today,
        exclude_on_hold=exc_hold,
        milestone_filter=ms_filter,
        auto_sync_if_empty=False,
    )
    packet = next((p for p in evaluation["packets"] if p["packet_id"] == packet_id), None)
    if not packet:
        return jsonify({"ok": False, "error": "Packet not found for current filters."}), 404

    subj = _packet_subject(packet, settings)
    cc_list = _packet_cc_emails(packet, settings)
    html_body, plain_text = render_packet_email(packet, settings, evaluation["as_of_display"])
    return jsonify(
        {
            "ok": True,
            "packet_id": packet["packet_id"],
            "recipient_name": packet["recipient_name"],
            "from_email": resolve_effective_sender(settings),
            "to_emails": packet["to_emails"],
            "cc_emails": cc_list,
            "subject": subj,
            "html_body": html_body,
            "plain_text": plain_text,
        }
    )


@app.route("/api/send", methods=["POST"])
def api_send():
    payload = request.get_json(silent=True) or {}
    packet_ids = payload.get("packet_ids")  # list[str] or "all"
    override_mode = payload.get("override_mode") or None
    as_of = payload.get("as_of") or None
    inc_today = payload.get("include_due_today")
    exc_hold = payload.get("exclude_on_hold")
    ms_filter = payload.get("milestone") or None

    _, evaluation, _, settings, _ = _build_current_evaluation(
        as_of=as_of,
        include_due_today=inc_today,
        exclude_on_hold=exc_hold,
        milestone_filter=ms_filter,
        auto_sync_if_empty=False,
    )

    all_packets = evaluation["packets"]
    if packet_ids == "all":
        selected = all_packets
    elif isinstance(packet_ids, list):
        wanted = set(packet_ids)
        selected = [p for p in all_packets if p["packet_id"] in wanted]
    else:
        return jsonify({"ok": False, "error": "Provide packet_ids list or 'all'."}), 400

    if not selected:
        return jsonify({"ok": False, "error": "No email packets matched to send."}), 400

    used_mode = override_mode or settings.get("delivery_mode", "outlook_send")

    results = []
    sent_count = 0
    error_count = 0

    for pkt in selected:
        subj = _packet_subject(pkt, settings)
        pkt_cc = _packet_cc_emails(pkt, settings)
        html_body, plain_text = render_packet_email(pkt, settings, evaluation["as_of_display"])
        status, err_msg, actual_from = deliver_email(
            settings=settings,
            to_emails=pkt["to_emails"],
            subject=subj,
            html_body=html_body,
            plain_text=plain_text,
            override_mode=used_mode,
            cc_override=pkt_cc,
        )
        log_id = db.add_email_log(
            recipient_label=pkt["recipient_name"],
            to_emails=pkt["to_emails"],
            cc_emails=pkt_cc,
            from_email=actual_from,
            subject=subj,
            delivery_mode=used_mode,
            status=status,
            item_count=pkt["item_count"],
            qkeys=pkt["qkeys"],
            html_body=html_body,
            error_message=err_msg,
        )
        if status != "error" and pkt.get("packet_kind") == "missing_bom" and used_mode != "outlook_draft":
            db.mark_bom_alerted(
                [
                    {
                        "job_lot_key": it.get("job_lot_key") or "",
                        "job_number": it.get("job_number") or "",
                        "lot_number": it.get("lot_number") or "",
                        "qkey": it.get("qkey") or "",
                        "recipient_email": ", ".join(pkt["to_emails"]),
                    }
                    for it in (pkt.get("items") or [])
                ]
            )
        if status == "error":
            error_count += 1
        else:
            sent_count += 1
        results.append(
            {
                "log_id": log_id,
                "packet_id": pkt["packet_id"],
                "recipient_name": pkt["recipient_name"],
                "to_emails": pkt["to_emails"],
                "status": status,
                "error": err_msg,
            }
        )

    return jsonify(
        {
            "ok": error_count == 0,
            "sent_count": sent_count,
            "error_count": error_count,
            "delivery_mode": used_mode,
            "results": results,
            "logs": db.get_email_logs(limit=50),
        }
    )


@app.route("/api/send-test", methods=["POST"])
def api_send_test():
    """Sends a sample Overdues on Scoville email to verify delivery configuration."""
    payload = request.get_json(silent=True) or {}
    settings = db.get_settings()
    test_to = (payload.get("to_email") or settings.get("default_recipient_email") or "akanday@qiworks.com").strip()
    override_mode = payload.get("override_mode") or settings.get("delivery_mode", "outlook_send")
    scoville_base = (settings.get("scoville_url") or "http://scoville:7555").rstrip("/")

    sample_packet = {
        "packet_id": "test:akash",
        "recipient_name": "Akash (DPM & PS Sample Test)",
        "person_name": "Akash",
        "role": "DPM",
        "to_emails": [test_to],
        "item_count": 1,
        "qkeys": ["22834"],
        "items": [
            {
                "qkey": "22834",
                "job_number": "46012",
                "job_site": "OHT - LBJ (SAMPLE TEST)",
                "category": "04 Ornamental",
                "sub_category": "Building Access Gate & Hardware with Side Panels",
                "sequence": "S0",
                "dpm": "Akash",
                "ps": "Jerrell",
                "edit_url": f"{scoville_base}/item/22834/edit",
                "relevant_milestones": [
                    {
                        "key": "dwg_complete",
                        "label": "DWG Complete",
                        "display": "11/15/2026",
                        "days_overdue": 2,
                        "is_field_dims": False,
                    },
                    {
                        "key": "fm",
                        "label": "Field Measurements",
                        "display": "11/14/2026",
                        "days_overdue": 3,
                        "is_field_dims": True,
                    },
                ],
            }
        ],
    }

    subject = settings.get("email_subject", "Overdues on Scoville")
    cc_emails = _parse_email_list(settings.get("cc_emails", ""))
    html_body, plain_text = render_packet_email(sample_packet, settings, date.today().strftime("%m/%d/%Y"))

    status, err_msg, actual_from = deliver_email(
        settings=settings,
        to_emails=[test_to],
        subject=subject,
        html_body=html_body,
        plain_text=plain_text,
        override_mode=override_mode,
    )
    log_id = db.add_email_log(
        recipient_label="TEST EMAIL — Akash",
        to_emails=[test_to],
        cc_emails=cc_emails,
        from_email=actual_from,
        subject=subject,
        delivery_mode=override_mode,
        status=status,
        item_count=1,
        qkeys=["22834"],
        html_body=html_body,
        error_message=err_msg,
    )
    return jsonify(
        {
            "ok": status != "error",
            "status": status,
            "error": err_msg,
            "log_id": log_id,
            "to_email": test_to,
            "delivery_mode": override_mode,
            "logs": db.get_email_logs(limit=50),
        }
    )


@app.route("/api/directory", methods=["PUT"])
def api_update_directory():
    payload = request.get_json(silent=True) or {}
    entries = payload.get("entries")
    if isinstance(entries, list):
        updated = db.bulk_update_directory(entries)
        synced_at, cache_payload = db.get_sync_cache()
        write_public_snapshot(synced_at, cache_payload, updated)
        return jsonify({"ok": True, "directory": updated})
    return jsonify({"ok": False, "error": "Expected 'entries' array."}), 400


@app.route("/api/settings", methods=["PUT"])
def api_update_settings():
    payload = request.get_json(silent=True) or {}
    updated = db.update_settings(payload)
    return jsonify({"ok": True, "settings": updated})


@app.route("/api/logs", methods=["GET"])
def api_logs():
    return jsonify({"ok": True, "logs": db.get_email_logs(limit=100)})


@app.route("/api/logs", methods=["DELETE"])
def api_clear_logs():
    scope = (request.args.get("scope") or "all").strip().lower()
    deleted = db.clear_email_logs(errors_only=(scope == "errors"))
    return jsonify({"ok": True, "deleted": deleted, "logs": db.get_email_logs(limit=100)})


@app.route("/api/logs/<int:log_id>", methods=["GET"])
def api_log_detail(log_id: int):
    detail = db.get_email_log_detail(log_id)
    if not detail:
        return jsonify({"ok": False, "error": "Log entry not found."}), 404
    return jsonify({"ok": True, "log": detail})


@app.route("/api/logs/<int:log_id>", methods=["DELETE"])
def api_delete_log(log_id: int):
    db.delete_email_log(log_id)
    return jsonify({"ok": True, "logs": db.get_email_logs(limit=100)})


def _scheduler_loop() -> None:
    """Background daily auto-send loop + 10-minute automatic >2h Missing BOM watcher."""
    last_bom_check_ts = 0.0
    while True:
        try:
            settings = db.get_settings()
            now = datetime.now()
            today_iso = now.date().isoformat()

            # 1) Automatic Daily Schedule (Overdue Schedule Dates)
            if settings.get("schedule_enabled"):
                weekdays_only = bool(settings.get("schedule_weekdays_only", True))
                is_valid_day = (now.weekday() < 5) if weekdays_only else True

                sched_time = (settings.get("schedule_time") or "08:00").strip()
                now_hm = now.strftime("%H:%M")

                if is_valid_day and now_hm >= sched_time and settings.get("last_auto_run_date") != today_iso:
                    db.update_settings({"last_auto_run_date": today_iso})
                    _, cache_payload, directory = perform_scoville_sync()
                    settings = db.get_settings()
                    evaluation = evaluate_items_and_packets(
                        raw_items=cache_payload.get("items") or [],
                        directory=directory,
                        settings=settings,
                        as_of_iso=today_iso,
                    )
                    subject = settings.get("email_subject", "Overdues on Scoville")
                    mode = settings.get("delivery_mode", "outlook_send")

                    for pkt in evaluation["packets"]:
                        pkt_cc = _packet_cc_emails(pkt, settings)
                        html_body, plain_text = render_packet_email(pkt, settings, evaluation["as_of_display"])
                        status, err_msg, actual_from = deliver_email(
                            settings=settings,
                            to_emails=pkt["to_emails"],
                            subject=subject,
                            html_body=html_body,
                            plain_text=plain_text,
                            override_mode=mode,
                            cc_override=pkt_cc,
                        )
                        db.add_email_log(
                            recipient_label=f"[Auto] {pkt['recipient_name']}",
                            to_emails=pkt["to_emails"],
                            cc_emails=pkt_cc,
                            from_email=actual_from,
                            subject=subject,
                            delivery_mode=mode,
                            status=status,
                            item_count=pkt["item_count"],
                            qkeys=pkt["qkeys"],
                            html_body=html_body,
                            error_message=err_msg,
                        )

            # 2) Automatic >2-Hour Missing BOM Watcher (runs every 10 minutes when enabled)
            if settings.get("bom_auto_enabled"):
                now_ts = time.time()
                in_work_hours = True
                if settings.get("bom_work_hours_only", True):
                    in_work_hours = (now.weekday() < 5) and (6 <= now.hour < 18)

                has_creds = bool(
                    (settings.get("scoville_email") or "").strip()
                    and (settings.get("scoville_password") or "").strip()
                )

                if in_work_hours and has_creds and (now_ts - last_bom_check_ts >= 600):
                    last_bom_check_ts = now_ts
                    _, cache_payload, directory = perform_scoville_sync()
                    scan_info = bom_scanner.get_last_bom_scan_info()
                    if not scan_info.get("ok"):
                        # Safety guard: never auto-send Missing BOM emails if Classic Outlook could not be read!
                        continue
                    settings = db.get_settings()
                    bom_eval = evaluate_items_and_packets(
                        raw_items=cache_payload.get("items") or [],
                        directory=directory,
                        settings=settings,
                        as_of_iso=today_iso,
                        milestone_filter="missing_bom",
                        zero_value_items=cache_payload.get("zero_value_items") or [],
                        zero_value_scanned=int(cache_payload.get("zero_value_scanned") or 0),
                        tekla_recent_items=cache_payload.get("tekla_recent_items") or [],
                        bom_seen_keys=db.get_bom_seen_map(),
                    )
                    already_alerted = db.get_bom_alerted_keys()
                    mode = settings.get("delivery_mode", "outlook_send")

                    for pkt in bom_eval.get("packets") or []:
                        unalerted_items = [
                            it
                            for it in (pkt.get("items") or [])
                            if (it.get("job_lot_key") or "") not in already_alerted
                        ]
                        if not unalerted_items:
                            continue

                        auto_pkt = {
                            **pkt,
                            "items": unalerted_items,
                            "item_count": len(unalerted_items),
                            "milestone_count": len(unalerted_items),
                            "qkeys": [x["qkey"] for x in unalerted_items],
                        }
                        subj = _packet_subject(auto_pkt, settings)
                        pkt_cc = _packet_cc_emails(auto_pkt, settings)
                        html_body, plain_text = render_packet_email(auto_pkt, settings, bom_eval["as_of_display"])
                        status, err_msg, actual_from = deliver_email(
                            settings=settings,
                            to_emails=auto_pkt["to_emails"],
                            subject=subj,
                            html_body=html_body,
                            plain_text=plain_text,
                            override_mode=mode,
                            cc_override=pkt_cc,
                        )
                        db.add_email_log(
                            recipient_label=f"[Auto-BOM] {auto_pkt['recipient_name']}",
                            to_emails=auto_pkt["to_emails"],
                            cc_emails=pkt_cc,
                            from_email=actual_from,
                            subject=subj,
                            delivery_mode=mode,
                            status=status,
                            item_count=auto_pkt["item_count"],
                            qkeys=auto_pkt["qkeys"],
                            html_body=html_body,
                            error_message=err_msg,
                        )
                        if status == "sent":
                            db.mark_bom_alerted(
                                [
                                    {
                                        "job_lot_key": it.get("job_lot_key") or "",
                                        "job_number": it.get("job_number") or "",
                                        "lot_number": it.get("lot_number") or "",
                                        "qkey": it.get("qkey") or "",
                                        "recipient_email": ", ".join(auto_pkt["to_emails"]),
                                    }
                                    for it in unalerted_items
                                ]
                            )
        except Exception:
            pass
        time.sleep(30)


@app.route("/api/eml", methods=["POST"])
def api_eml():
    """Returns an RFC-822 .eml message with X-Unsent: 1 so any remote PC opens it in its own local Outlook."""
    payload = request.get_json(silent=True) or {}
    packet_id = payload.get("packet_id")
    as_of = payload.get("as_of") or None
    inc_today = payload.get("include_due_today")
    exc_hold = payload.get("exclude_on_hold")
    ms_filter = payload.get("milestone") or None

    _, evaluation, _, settings, _ = _build_current_evaluation(
        as_of=as_of,
        include_due_today=inc_today,
        exclude_on_hold=exc_hold,
        milestone_filter=ms_filter,
        auto_sync_if_empty=False,
    )
    packet = next((p for p in evaluation["packets"] if p["packet_id"] == packet_id), None)
    if not packet:
        return jsonify({"ok": False, "error": "Packet not found for current filters."}), 404

    subj = _packet_subject(packet, settings)
    cc_emails = _packet_cc_emails(packet, settings)
    html_body, plain_text = render_packet_email(packet, settings, evaluation["as_of_display"])

    msg = EmailMessage()
    msg["X-Unsent"] = "1"
    msg["Subject"] = subj
    msg["To"] = ", ".join(packet["to_emails"])
    if cc_emails:
        msg["Cc"] = ", ".join(cc_emails)
    msg.set_content(plain_text)
    msg.add_alternative(html_body, subtype="html")

    db.add_email_log(
        recipient_label=packet["recipient_name"],
        to_emails=packet["to_emails"],
        cc_emails=cc_emails,
        from_email="Client PC Local Outlook (.eml)",
        subject=subj,
        delivery_mode="client_outlook_eml",
        status="draft_saved",
        item_count=packet["item_count"],
        qkeys=packet["qkeys"],
        html_body=html_body,
    )

    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", packet.get("person_name") or "Recipient")
    filename = f"Scoville_{safe_name}.eml"
    return Response(
        msg.as_bytes(),
        mimetype="message/rfc822",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/api/bom/scan", methods=["POST"])
def api_bom_scan():
    """Re-scans Detailing Mailbox & local Outlook for BOM emails without requiring a full Scoville scrape."""
    payload = request.get_json(silent=True) or {}
    settings = db.get_settings()
    scan_res = bom_scanner.scan_outlook_bom_emails(since_iso=settings.get("bom_since_date") or "2026-11-25T09:41:00")
    try:
        _sync_shared_bom_keys_from_snapshot()
    except Exception:
        pass
    synced_at, cache_payload = db.get_sync_cache()
    directory = db.get_directory()
    write_public_snapshot(synced_at, cache_payload, directory)
    _, evaluation, _, _, _ = _build_current_evaluation(
        as_of=payload.get("as_of") or None,
        include_due_today=payload.get("include_due_today"),
        exclude_on_hold=payload.get("exclude_on_hold"),
        milestone_filter=payload.get("milestone") or None,
        due_soon_days=int(payload.get("due_soon_days") or 7),
    )
    return jsonify(
        {
            "ok": True,
            "scan": scan_res,
            "bom_scan_info": bom_scanner.get_last_bom_scan_info(),
            "evaluation": evaluation,
        }
    )


@app.route("/api/bom/mark-sent", methods=["POST"])
def api_bom_mark_sent():
    """Manually marks a (Job #, Lot #) as BOM Sent permanently in SQLite."""
    payload = request.get_json(silent=True) or {}
    job_number = (payload.get("job_number") or "").strip()
    lot_number = (payload.get("lot_number") or "").strip()
    if not job_number or not lot_number:
        return jsonify({"ok": False, "error": "job_number and lot_number are required."}), 400
    key = db.mark_bom_sent_manual(job_number, lot_number, note="Marked BOM Sent in dashboard")
    synced_at, cache_payload = db.get_sync_cache()
    directory = db.get_directory()
    write_public_snapshot(synced_at, cache_payload, directory)
    _, evaluation, _, _, _ = _build_current_evaluation(
        as_of=payload.get("as_of") or None,
        include_due_today=payload.get("include_due_today"),
        exclude_on_hold=payload.get("exclude_on_hold"),
        milestone_filter=payload.get("milestone") or None,
        due_soon_days=int(payload.get("due_soon_days") or 7),
    )
    return jsonify({"ok": True, "job_lot_key": key, "evaluation": evaluation})


def start_background_scheduler() -> None:
    t = threading.Thread(target=_scheduler_loop, daemon=True, name="ScovilleAutoMailer")
    t.start()


if __name__ == "__main__":
    db.init_db()
    start_background_scheduler()
    if IS_FROZEN:
        threading.Timer(1.2, lambda: webbrowser.open("http://127.0.0.1:5055")).start()
    app.run(host="127.0.0.1", port=5055, debug=False, threaded=True)
