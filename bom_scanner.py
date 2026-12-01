from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime, timedelta

import db


def extract_job_lot_pairs(
    subject: str,
    attachments: list[str] | None = None,
    body_snippet: str = "",
) -> list[tuple[str, str]]:
    """
    Extracts (job_number, lot_number) pairs from a BOM transmittal email.
    Handles all QIWorks Detailing conventions:
      - '45049 - 805-711 Elm - Transmittal #F002 - 00 Embeds : Brick Relief Embeds' -> ('45049', 'F002')
      - 'RE: 45035 - UTSW Ft. Worth - Transmittal #M005' -> ('45035', 'M005')
      - '45050 - Inwood - Transmittal #F201 & #F202' or 'F201, F202' -> both ('45050', 'F201') and ('45050', 'F202')
      - 'Job 45050 ... Lot F209' / 'Xmittal F209' / 'FAB #F209'
      - Attachments/body: 'SR-45050-F201-REV1.pdf', 'PARTS-45049-F002.pdf', '45049-F002'
    """
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(j: str, lot: str) -> None:
        j_clean = (j or "").strip()
        lot_clean = (lot or "").strip().upper().lstrip("#")
        if not re.fullmatch(r"\d{5}", j_clean):
            return
        if not re.fullmatch(r"[A-Z]{1,3}\d{1,4}", lot_clean):
            return
        key = db.normalize_job_lot_key(j_clean, lot_clean)
        if key not in seen:
            seen.add(key)
            _, canon_lot = key.split(":", 1)
            pairs.append((j_clean, canon_lot))

    subj = subject or ""
    att_text = " ".join(attachments or [])
    combined_text = f"{subj}\n{att_text}\n{body_snippet or ''}"

    # 1) Explicit <5-digit Job #>-<Lot #> anywhere in subject, attachment filenames, or body (e.g. 45049-F002, SR-45050-F201)
    for m in re.finditer(r"\b(\d{5})\s*[-_/\s]\s*#?([FMRfmr]\d{1,4})\b", combined_text):
        _add(m.group(1), m.group(2))

    # 2) Subject (or body header) containing a 5-digit Job # plus Transmittal / Xmittal / Lot / FAB / F### / M### / R###
    subj_jobs = re.findall(r"\b(\d{5})\b", subj)
    if not subj_jobs:
        # Check attachment filenames or first lines of body if subject omitted the 5-digit job #
        subj_jobs = re.findall(r"\b(\d{5})\b", f"{att_text}\n{(body_snippet or '')[:300]}")

    if subj_jobs:
        primary_job = subj_jobs[0]
        # Explicit Transmittal / Xmittal / Lot / FAB tag
        for tm in re.finditer(
            r"(?:transmittal|xmittal|trans|lot|fab)\s*#?\s*([A-Za-z]{1,2}\d{1,4})\b",
            combined_text,
            flags=re.IGNORECASE,
        ):
            _add(primary_job, tm.group(1))

        # Standalone F###, M###, or R### tokens anywhere in subject or attachment names (e.g. F002, M018, R003, F2)
        for fm in re.finditer(r"(?:^|[\s#,&/;:\(\[-])([FMRfmr]\d{1,4})\b", f"{subj} {att_text}"):
            _add(primary_job, fm.group(1))

    return pairs


_last_bom_scan_info: dict = {
    "ok": None,
    "checked_at": None,
    "primary_account": "",
    "stores": [],
    "mailbox_found": False,
    "scanned_messages": 0,
    "matched_pairs": 0,
    "total_seen_lots": 0,
    "elapsed_sec": 0.0,
    "error": "",
}


def get_last_bom_scan_info() -> dict:
    info = dict(_last_bom_scan_info)
    try:
        info["total_seen_lots"] = len(db.get_bom_seen_map())
    except Exception:
        pass
    return info


def scan_outlook_bom_emails(since_iso: str = "2026-11-25T09:41:00", timeout_sec: int = 60) -> dict:
    """
    Fast, reliable read-only scan of local Microsoft Outlook across ALL stores & nested folders:
      - Uses Outlook MAPI DASL `.Restrict` index filter (`urn:schemas:httpmail:datereceived`) so even
        50,000-email Manager mailboxes scan in ~1 second without timing out!
      - Falls back to reverse-index traversal (`Count..1`) if `.Restrict` is unsupported on a store.
      - Checks `Class == 43` (MailItem), Subject, To, CC, Recipient SMTP addresses (`bom@qiworks.com` /
        `detailing@qiworks.com`), Attachment filenames, and Body snippet.
      - Writes UTF-8 JSON to a temp file so console codepages/warnings never corrupt output.
    """
    global _last_bom_scan_info

    if os.name != "nt":
        res = {
            "ok": False,
            "error": "Outlook COM is only available on Windows.",
            "stores": [],
            "mailbox_found": False,
            "scanned_messages": 0,
            "matched_pairs": 0,
            "newly_recorded": 0,
        }
        _last_bom_scan_info.update(res)
        return res

    t0 = time.time()
    # Parse date portion safely and look back 2 extra days so timezone/UTC offsets in DASL never clip boundary emails
    raw_date_part = (since_iso or "2026-11-25")[:10]
    try:
        since_dt = datetime.strptime(raw_date_part, "%Y-%m-%d") - timedelta(days=2)
    except ValueError:
        since_dt = datetime.now() - timedelta(days=10)
    dasl_since_utc = since_dt.strftime("%Y-%m-%d 00:00")

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
        out_json_path = tmp.name

    ps_script = r"""
$ErrorActionPreference = 'SilentlyContinue'
$outPath = $env:SCOVILLE_BOM_OUT
$daslDate = $env:SCOVILLE_BOM_DASL_DATE
if (-not $daslDate) { $daslDate = '2026-11-23 00:00' }
$localCutoff = [datetime]::ParseExact($daslDate.Substring(0, 10), 'yyyy-MM-dd', [System.Globalization.CultureInfo]::InvariantCulture)

function Write-Result($obj) {
    $json = $obj | ConvertTo-Json -Depth 6 -Compress
    [System.IO.File]::WriteAllText($outPath, $json, [System.Text.Encoding]::UTF8)
}

$ol = $null
try {
    $ol = [Runtime.InteropServices.Marshal]::GetActiveObject('Outlook.Application')
} catch {}
if (-not $ol) {
    try {
        $ol = New-Object -ComObject Outlook.Application
    } catch {}
}

if (-not $ol) {
    $newOlk = Get-Process -Name 'olk' -ErrorAction SilentlyContinue
    $errMsg = if ($newOlk) {
        'New Outlook (olk.exe) is open instead of Classic Outlook. Please switch to Classic Outlook Desktop so local BOM scanning can read emails.'
    } else {
        'Could not connect to Classic Microsoft Outlook (make sure Classic Outlook is open and not running with mismatched Admin elevation).'
    }
    Write-Result @{ ok = $false; error = $errMsg; stores = @(); mailbox_found = $false; messages = @() }
    exit 0
}

$ns = $ol.GetNamespace('MAPI')
if (-not $ns) {
    Write-Result @{ ok = $false; error = 'Outlook MAPI namespace unavailable.'; primary_account = ''; stores = @(); mailbox_found = $false; messages = @() }
    exit 0
}

$primaryAccount = ''
try {
    if ($ns.Accounts -and $ns.Accounts.Count -gt 0) {
        $primaryAccount = [string]$ns.Accounts.Item(1).SmtpAddress
    }
} catch {}
if (-not $primaryAccount) {
    try {
        $exUser = $ns.CurrentUser.AddressEntry.GetExchangeUser()
        if ($exUser) { $primaryAccount = [string]$exUser.PrimarySmtpAddress }
    } catch {}
}

$results = New-Object System.Collections.Generic.List[object]
$storeSummaries = New-Object System.Collections.Generic.List[string]
$visitedFolders = New-Object 'System.Collections.Generic.HashSet[string]'
$detFound = $false
$skipFolderPattern = '^(Calendar|Contacts|Tasks|Journal|Notes|Outbox|Drafts|Junk|Sync Issues|RSS|Yammer|Conversation Action|Quick Step|Social Activity|ExternalContacts|Files|PersonMetadata|Recipient Cache|GAL Contacts|Companies|Organizational Contacts|\{)'

$daslFilterReceived = '@SQL="urn:schemas:httpmail:datereceived" >= ''' + $daslDate + ''''
$daslFilterSubmitted = '@SQL="urn:schemas:httpmail:datesubmitted" >= ''' + $daslDate + ''''
$smtpPropTag = 'http://schemas.microsoft.com/mapi/proptag/0x39FE001E'

function Test-IsBomMessage($m, [bool]$requireBomFilter) {
    if (-not $requireBomFilter) { return $true }
    $subj = [string]$m.Subject
    $toStr = [string]$m.To
    $ccStr = [string]$m.CC
    $senderStr = [string]$m.SenderName
    $hdrParties = "$toStr $ccStr $senderStr"

    # Must actually involve BOM (BOM@qiworks.com) or Detailing Mailbox (detailing@qiworks.com) as To/CC/Sender!
    # (Prevents internal detailing review or engineer emails with 'Transmittal #F202' in the subject from falsely counting as sent to BOM.)
    if ($hdrParties -match '(?i)\bBOM\b|bom@qiworks|detailing@qiworks|Detailing Mailbox') {
        return $true
    }

    # Also check Exchange SMTP address on Recipients in case a display name hid bom@qiworks.com / detailing@qiworks.com
    $attCnt = 0
    try { $attCnt = [int]$m.Attachments.Count } catch {}
    if (($subj -match '\b\d{5}\b|(?i)transmittal|xmittal|lot|fab|[FMR]\d{1,4}') -or ($attCnt -gt 0)) {
        try {
            foreach ($r in $m.Recipients) {
                $addr = [string]$r.Address
                $rName = [string]$r.Name
                $smtp = ''
                try { $smtp = [string]$r.PropertyAccessor.GetProperty($smtpPropTag) } catch {}
                if ("$addr $rName $smtp" -match '(?i)\bbom\b|bom@qiworks|detailing@qiworks') {
                    return $true
                }
            }
        } catch {}
    }
    return $false
}

function Extract-MailRecord($m, [string]$sourceTag) {
    $subj = [string]$m.Subject
    if ($subj -match '^Security alert for ') { return }

    $dt = $null
    try { $dt = $m.ReceivedTime } catch {}
    if (-not $dt -or $dt.Year -gt 3000 -or $dt.Year -lt 2000) {
        try { $dt = $m.SentOn } catch {}
    }
    if ($dt -and ($dt.Year -lt 2000 -or $dt -lt $localCutoff)) { return }

    $atts = @()
    try {
        if ($m.Attachments.Count -gt 0) {
            foreach ($a in $m.Attachments) {
                $fn = [string]$a.FileName
                if ($fn -and $fn -notmatch '^image\d+\.') { $atts += $fn }
            }
        }
    } catch {}

    $bodySnip = ''
    try {
        $b = [string]$m.Body
        if ($b.Length -gt 1200) { $bodySnip = $b.Substring(0, 1200) } else { $bodySnip = $b }
    } catch {}

    $dtIso = ''
    if ($dt -and $dt.Year -ge 2000 -and $dt.Year -le 3000) {
        $dtIso = $dt.ToString('yyyy-MM-ddTHH:mm:ss')
    }

    $results.Add(@{
        subject = $subj
        to = [string]$m.To
        cc = [string]$m.CC
        sender = [string]$m.SenderName
        received_at = $dtIso
        attachments = $atts
        body_snippet = $bodySnip
        source = $sourceTag
    })
}

function Scan-SingleFolder($folder, [bool]$requireBomFilter, [string]$sourceTag, [bool]$isSentFolder) {
    if (-not $folder) { return }
    try {
        $eid = [string]$folder.EntryID
        if ($eid -and -not $visitedFolders.Add($eid)) { return }
    } catch {}
    try {
        # Skip non-mail folders (olMailItem default item type == 0)
        if ($folder.DefaultItemType -ne $null -and $folder.DefaultItemType -ne 0) { return }
    } catch {}

    $rawItems = $null
    try { $rawItems = $folder.Items } catch {}
    if (-not $rawItems) { return }
    $totalCount = 0
    try { $totalCount = $rawItems.Count } catch {}
    if ($totalCount -le 0) { return }

    $restricted = $null
    $filterUsed = if ($isSentFolder) { $daslFilterSubmitted } else { $daslFilterReceived }
    try {
        $restricted = $rawItems.Restrict($filterUsed)
    } catch {
        $restricted = $null
    }

    if ($restricted -ne $null) {
        $rCount = 0
        try { $rCount = $restricted.Count } catch { $restricted = $null }
        if ($restricted -ne $null -and $rCount -gt 0) {
            # Iterate newest-first from end of restricted collection (cap at 500 recent items per folder)
            $startIdx = $rCount
            $minIdx = [Math]::Max(1, $rCount - 500)
            for ($idx = $startIdx; $idx -ge $minIdx; $idx--) {
                $m = $null
                try { $m = $restricted.Item($idx) } catch {}
                if (-not $m) { continue }
                $cls = 0
                try { $cls = [int]$m.Class } catch {}
                if ($cls -ne 43) { continue }
                if (Test-IsBomMessage $m $requireBomFilter) {
                    Extract-MailRecord $m $sourceTag
                }
            }
            return
        } elseif ($restricted -ne $null -and $rCount -eq 0) {
            return
        }
    }

    # Fallback if DASL Restrict threw: walk backwards from newest item (Count down to 1)
    $oldStreak = 0
    $minWalk = [Math]::Max(1, $totalCount - 300)
    for ($idx = $totalCount; $idx -ge $minWalk; $idx--) {
        $m = $null
        try { $m = $rawItems.Item($idx) } catch {}
        if (-not $m) { continue }
        $cls = 0
        try { $cls = [int]$m.Class } catch {}
        if ($cls -ne 43) { continue }

        $dt = $null
        try { $dt = $m.ReceivedTime } catch {}
        if ($dt -and $dt.Year -ge 2000 -and $dt.Year -le 3000 -and $dt -lt $localCutoff) {
            $oldStreak++
            if ($oldStreak -ge 35) { break }
            continue
        }
        $oldStreak = 0
        if (Test-IsBomMessage $m $requireBomFilter) {
            Extract-MailRecord $m $sourceTag
        }
    }
}

function Walk-FolderTree($folder, [bool]$parentIsDedicatedBom, [string]$pathPrefix, [int]$depth) {
    if (-not $folder -or $depth -gt 4) { return }
    $fName = [string]$folder.Name
    if ($fName -match $skipFolderPattern) { return }

    $isDedicated = $parentIsDedicatedBom -or ($fName -match '(?i)\bBOM\b|Detailing|Transmittal')
    if ($isDedicated) { $script:detFound = $true }
    $isSent = ($fName -match '(?i)^Sent')
    $fullTag = "$pathPrefix/$fName"

    Scan-SingleFolder $folder (-not $isDedicated) $fullTag $isSent

    if ($depth -lt 4) {
        try {
            foreach ($sub in $folder.Folders) {
                Walk-FolderTree $sub $isDedicated $fullTag ($depth + 1)
            }
        } catch {}
    }
}

foreach ($store in $ns.Folders) {
    $sName = [string]$store.Name
    if ($sName -match '(?i)^Public Folders') { continue }
    $storeSummaries.Add($sName)
    $storeIsDedicated = ($sName -match '(?i)Detailing|\bBOM\b')
    if ($storeIsDedicated) { $detFound = $true }

    try {
        foreach ($topFolder in $store.Folders) {
            Walk-FolderTree $topFolder $storeIsDedicated $sName 1
        }
    } catch {}
}

# Also open Exchange Shared 'detailing@qiworks.com' Inbox directly if user has permission
# even when 'Detailing Mailbox' is not manually mounted in the left Outlook folder pane!
if (-not $detFound) {
    try {
        $sharedRecip = $ns.CreateRecipient('detailing@qiworks.com')
        if ($sharedRecip -and $sharedRecip.Resolve()) {
            $sharedInbox = $ns.GetSharedDefaultFolder($sharedRecip, 6)
            if ($sharedInbox) {
                $detFound = $true
                $storeSummaries.Add('Detailing Mailbox (Shared Exchange)')
                Walk-FolderTree $sharedInbox $true 'Detailing Mailbox (Shared)' 1
            }
        }
    } catch {}
}

Write-Result @{
    ok = $true
    primary_account = $primaryAccount
    stores = $storeSummaries
    mailbox_found = $detFound
    messages = $results
}
"""
    env = os.environ.copy()
    env["SCOVILLE_BOM_OUT"] = out_json_path
    env["SCOVILLE_BOM_DASL_DATE"] = dasl_since_utc

    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            env=env,
            capture_output=True,
            timeout=timeout_sec,
        )
        if not os.path.isfile(out_json_path) or os.path.getsize(out_json_path) == 0:
            res = {
                "ok": False,
                "error": "Outlook BOM scanner produced no output (timed out or blocked).",
                "stores": [],
                "mailbox_found": False,
                "scanned_messages": 0,
                "matched_pairs": 0,
                "newly_recorded": 0,
                "elapsed_sec": round(time.time() - t0, 2),
            }
            _last_bom_scan_info.update({**res, "checked_at": datetime.now().isoformat(timespec="seconds")})
            return res

        with open(out_json_path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)

        if not data.get("ok"):
            res = {
                "ok": False,
                "error": data.get("error") or "Outlook COM unavailable.",
                "stores": data.get("stores") or [],
                "mailbox_found": False,
                "scanned_messages": 0,
                "matched_pairs": 0,
                "newly_recorded": 0,
                "elapsed_sec": round(time.time() - t0, 2),
            }
            _last_bom_scan_info.update({**res, "checked_at": datetime.now().isoformat(timespec="seconds")})
            return res

        messages = data.get("messages") or []
        if isinstance(messages, dict):
            messages = [messages]
        stores = data.get("stores") or []
        if isinstance(stores, str):
            stores = [stores]

        to_upsert: list[dict] = []
        for msg in messages:
            subj = msg.get("subject") or ""
            atts = msg.get("attachments") or []
            if isinstance(atts, str):
                atts = [atts]
            body_snip = msg.get("body_snippet") or ""
            pairs = extract_job_lot_pairs(subj, atts, body_snip)
            for j_num, l_num in pairs:
                to_upsert.append(
                    {
                        "job_number": j_num,
                        "lot_number": l_num,
                        "subject": subj,
                        "sender": msg.get("sender") or "",
                        "received_at": msg.get("received_at") or "",
                        "source": msg.get("source") or "outlook",
                    }
                )

        newly_recorded = db.upsert_bom_seen_entries(to_upsert)
        elapsed = round(time.time() - t0, 2)
        res = {
            "ok": True,
            "error": "",
            "primary_account": data.get("primary_account") or "",
            "stores": stores,
            "mailbox_found": bool(data.get("mailbox_found") or len(to_upsert) > 0),
            "scanned_messages": len(messages),
            "matched_pairs": len(to_upsert),
            "newly_recorded": newly_recorded,
            "total_seen_lots": len(db.get_bom_seen_map()),
            "elapsed_sec": elapsed,
        }
        _last_bom_scan_info.update({**res, "checked_at": datetime.now().isoformat(timespec="seconds")})
        return res
    except subprocess.TimeoutExpired:
        res = {
            "ok": False,
            "error": f"Outlook folder scan timed out after {timeout_sec}s.",
            "stores": [],
            "mailbox_found": False,
            "scanned_messages": 0,
            "matched_pairs": 0,
            "newly_recorded": 0,
            "elapsed_sec": round(time.time() - t0, 2),
        }
        _last_bom_scan_info.update({**res, "checked_at": datetime.now().isoformat(timespec="seconds")})
        return res
    except Exception as exc:
        res = {
            "ok": False,
            "error": str(exc),
            "stores": [],
            "mailbox_found": False,
            "scanned_messages": 0,
            "matched_pairs": 0,
            "newly_recorded": 0,
            "elapsed_sec": round(time.time() - t0, 2),
        }
        _last_bom_scan_info.update({**res, "checked_at": datetime.now().isoformat(timespec="seconds")})
        return res
    finally:
        try:
            if os.path.exists(out_json_path):
                os.remove(out_json_path)
        except Exception:
            pass
