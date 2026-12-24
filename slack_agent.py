import os
import asyncio
import base64
import time
import math
import re
import json
import httpx
from loguru import logger

# Active Slack sessions store: {call_sid: {"ts": str, "channel": str, "last_update": float, "cnam_name": str, "caller_number": str, "caller_location": str, "crm_url": str, "summary": str, "tasks": list, "context": object, "speech_tracker": object}}
active_slack_sessions = {}
after_call_posts = {}  # {call_sid: {channel, ts, blocks, text}} - main after-call post, for recording-summary updates

def format_us_phone(phone_str: str) -> str:
    """
    Formats E.164 or raw phone string (+18482180683) into US format: (848) 218-0683.
    """
    if not phone_str:
        return ""
    digits = re.sub(r"\D", "", phone_str)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    return phone_str

def get_slack_session_by_ts(ts: str) -> dict:
    """Find active call session matching a message ts."""
    for call_sid, session in active_slack_sessions.items():
        if session.get("ts") == ts:
            return session
    return None

def get_slack_session_by_channel(channel: str) -> dict:
    """Find most recently updated active call session matching a Slack channel."""
    matching = [s for s in active_slack_sessions.values() if s.get("channel") == channel]
    if matching:
        matching.sort(key=lambda s: s.get("last_update", 0), reverse=True)
        return matching[0]
    return None


def get_slack_session_by_call(call_sid: str) -> dict:
    """Look up the live Slack session by Twilio call SID."""
    return active_slack_sessions.get(call_sid)

def build_rich_text_object(text: str) -> dict:
    """Helper to wrap string text into Slack rich_text block element."""
    val = text.strip() if (text and isinstance(text, str) and text.strip()) else "-"
    return {
        "type": "rich_text",
        "elements": [
            {
                "type": "rich_text_section",
                "elements": [
                    {
                        "type": "text",
                        "text": val
                    }
                ]
            }
        ]
    }

async def fetch_twilio_call_cost(call_sid: str, duration_secs: int = 0) -> str:
    """Fetches or calculates actual call price from Twilio REST API."""
    account_sid = os.getenv("TWILIO_ACCOUNT_SID")
    auth_token = os.getenv("TWILIO_AUTH_TOKEN")
    
    if account_sid and auth_token and call_sid and call_sid != "unknown":
        url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Calls/{call_sid}.json"
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                res = await client.get(url, auth=(account_sid, auth_token))
                if res.status_code == 200:
                    data = res.json()
                    price_raw = data.get("price")
                    if price_raw is not None:
                        val = abs(float(price_raw))
                        return f"${val:.3f}" if val < 0.10 else f"${val:.4f}"
        except Exception as e:
            logger.error(f"Error fetching Twilio call cost for {call_sid}: {e}")

    # Fallback estimation based on call duration if API price is not finalized yet
    mins = max(1, math.ceil(duration_secs / 60)) if duration_secs > 0 else 1
    est_price = (mins * 0.0085) + 0.0050
    return f"${est_price:.3f}"

def build_card_block(cnam_name: str, caller_number: str = None, caller_location: str = None, call_sid: str = None) -> dict:
    """
    Builds Card block containing ONLY CNAM data (not CiviCRM data).
    Uses natural US phone formatting: (848) 218-0683.
    """
    title_text = cnam_name.strip().title() if (cnam_name and cnam_name.strip()) else "Caller"
    formatted_num = format_us_phone(caller_number) if caller_number else ""
    
    subtitle_parts = []
    if formatted_num:
        subtitle_parts.append(formatted_num)
    if caller_location and caller_location.strip():
        subtitle_parts.append(f"⬢ {caller_location.strip()}")
        
    subtitle_text = " ".join(subtitle_parts) if subtitle_parts else "Incoming Telephony Call"

    card = {
        "type": "card",
        "slack_icon": {
            "type": "icon",
            "name": "mobile"
        },
        "title": {
            "type": "mrkdwn",
            "text": title_text,
            "verbatim": False
        },
        "subtitle": {
            "type": "mrkdwn",
            "text": subtitle_text,
            "verbatim": False
        }
    }
    if call_sid:
        card["block_id"] = f"card_block_{call_sid}"
    return card

def build_during_call_blocks(call_sid: str, display_name: str, summary: str, tasks: list, sources: list = None, caller_number: str = None, caller_location: str = None, tokens: tuple = None) -> list[dict]:
    """
    Builds the during-call layout (thinking-steps schema):
    top container (title/subtitle/summary/token context) + live transcript
    task_card + operator steering input + transfer controls.
    """
    display_title = display_name.strip().title() if (display_name and display_name.strip()) else "Caller"
    formatted_num = format_us_phone(caller_number) if caller_number else ""
    subtitle_parts = [p for p in [formatted_num, f"- {caller_location.strip()}" if caller_location and caller_location.strip() else ""] if p]
    subtitle_text = " ".join(subtitle_parts) if subtitle_parts else "Incoming Telephony Call"

    token_line = ""
    if tokens:
        p, c, ai, ao = tokens
        token_line = f"Prompt: {p}\tCompletion: {c}\tAudio-in: {ai}\tAudio-out: {ao}"

    summary_text = summary if summary else f"Incoming call in progress from *{display_title}*..."

    container = {
        "type": "container",
        "block_id": f"bkb_container_header_{call_sid}",
        "title": {
            "type": "plain_text",
            "text": f"Incoming call from {display_title}"
        },
        "subtitle": {
            "type": "plain_text",
            "text": subtitle_text
        },
        "has_header_divider": True,
        "child_blocks": [
            {
                "type": "section",
                "block_id": f"section_summary_{call_sid}",
                "text": {"type": "mrkdwn", "text": summary_text}
            },
        ]
    }
    if token_line:
        container["child_blocks"].append({
            "type": "context",
            "block_id": f"context_tokens_{call_sid}",
            "elements": [{"type": "mrkdwn", "text": token_line}]
        })

    # Live transcript text for the task card output
    transcript_lines = []
    for t in tasks:
        if t.get("title"):
            transcript_lines.append(f"[Caller] {t['title']}")
        if t.get("output_text"):
            transcript_lines.append(f"[Answering Machine] {t['output_text']}")
    transcript_text = "\n".join(transcript_lines) if transcript_lines else "Listening..."

    task_card = {
        "type": "task_card",
        "task_id": f"task_{call_sid}",
        "title": "Live call transcript",
        "status": "in_progress",
        "details": {
            "type": "rich_text",
            "elements": [{
                "type": "rich_text_section",
                "elements": [
                    {"type": "text", "text": "Answered incoming call from "},
                    {"type": "link", "url": f"tel:{caller_number}" if caller_number else "", "text": formatted_num or caller_number or "unknown"},
                ]
            }]
        },
        "output": {
            "type": "rich_text",
            "elements": [{
                "type": "rich_text_section",
                "elements": [{"type": "text", "text": transcript_text}]
            }]
        },
    }
    if sources:
        task_card["sources"] = sources

    input_block = {
        "dispatch_action": True,
        "type": "input",
        "block_id": f"input_block_{call_sid}",
        "element": {
            "type": "plain_text_input",
            "action_id": "plain_text_input-action"
        },
        "label": {
            "type": "plain_text",
            "text": "Give me a hint",
            "emoji": True
        },
        "optional": False
    }

    actions_block = {
        "type": "actions",
        "block_id": f"transfer_actions_{call_sid}",
        "elements": [
            {
                "type": "button",
                "action_id": "transfer_to_me",
                "text": {"type": "plain_text", "text": "Transfer Call", "emoji": True},
                "value": call_sid
            },
            {
                "type": "users_select",
                "placeholder": {"type": "plain_text", "text": "Transfer to...", "emoji": True},
                "action_id": "transfer_to_user_select"
            }
        ]
    }

    return [container, task_card, input_block, actions_block]

def build_after_call_blocks(call_sid: str, cnam_name: str, duration_str: str, summary: str, tasks: list, sources: list = None, caller_number: str = None, caller_location: str = None, call_cost: str = "", ai_cost: str = "", call_info: dict = None, activity_log: list = None, tokens: tuple = None) -> list[dict]:
    """
    Builds Slack Block Kit payload matching after-call-example.json layout:
    1. Top container (header divider style) with native summary, secondary (recording) summary, and token context
    2. Collapsible "Show Rough Transcript (N responses)" expander with completed turn tasks
    3. Collapsible Call Details container (Call Info, Activity, API Cost table)
    """
    display_title = cnam_name.strip().title() if (cnam_name and cnam_name.strip()) else "Caller"
    formatted_num = format_us_phone(caller_number) if caller_number else ""
    subtitle_parts = [p for p in [formatted_num, f"- {caller_location.strip()}" if caller_location and caller_location.strip() else ""] if p]
    subtitle_text = " ".join(subtitle_parts) if subtitle_parts else "Call completed"

    # Number of bot responses = completed turns with a spoken reply
    n_responses = len([t for t in tasks if t.get("output_text")])

    token_line = ""
    if tokens:
        p, c, ai, ao = tokens
        token_line = f"Prompt: {p}\tCompletion: {c}\tAudio-in: {ai}\tAudio-out: {ao}"

    summary_text = summary if summary else f"Call completed with *{display_title}*."

    top_container = {
        "type": "container",
        "block_id": f"bkb_container_header_{call_sid}",
        "title": {
            "type": "plain_text",
            "text": f"Call from {display_title}"
        },
        "subtitle": {
            "type": "plain_text",
            "text": subtitle_text
        },
        "has_header_divider": True,
        "child_blocks": [
            {
                "type": "section",
                "block_id": f"section_summary_{call_sid}",
                "text": {"type": "mrkdwn", "text": summary_text}
            },
        ]
    }
    if token_line:
        top_container["child_blocks"].append({
            "type": "context",
            "block_id": f"context_tokens_{call_sid}",
            "elements": [{"type": "mrkdwn", "text": token_line}]
        })

    plan_tasks = []
    for idx, t in enumerate(tasks, 1):
        task_id = t.get("task_id", f"task_{idx}")
        title = t.get("title", f"Turn {idx}")
        
        task_obj = {
            "task_id": task_id,
            "title": title,
            "status": "complete"
        }
        
        if t.get("details_text"):
            task_obj["details"] = build_rich_text_object(t["details_text"])
            
        if t.get("output_text"):
            task_obj["output"] = build_rich_text_object(t["output_text"])
            
        if t.get("sources"):
            task_obj["sources"] = t["sources"]
        elif sources and idx == 1:
            task_obj["sources"] = sources
            
        plan_tasks.append(task_obj)

    # Fallback task if no tasks were recorded
    if not plan_tasks:
        plan_tasks.append({
            "task_id": f"task_1_{call_sid}",
            "title": "Call conversation completed",
            "status": "complete",
            "details": build_rich_text_object("Gracefully ended call")
        })

    transcript_turns = []
    for idx, t in enumerate(tasks, 1):
        title = (t.get("title") or "").strip()
        output = (t.get("output_text") or "").strip()
        seg = f"*Caller:* {title}" if title else "*Caller:* (unclear)"
        if output:
            seg += f"\n*Answering Machine:* {output}"
        transcript_turns.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": seg}
        })

    transcript_expander = {
        "type": "container",
        "block_id": f"bkb_container_transcript_{call_sid}",
        "title": {
            "type": "plain_text",
            "text": f"Show Rough Transcript ({n_responses} responses)"
        },
        "is_collapsible": True,
        "default_collapsed": True,
        "child_blocks": transcript_turns or [
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "No conversation captured."}
            }
        ]
    }

    try:
        c_val = float(re.sub(r"[^0-9.]", "", call_cost)) if call_cost else 0.0
        a_val = float(re.sub(r"[^0-9.]", "", ai_cost)) if ai_cost else 0.0
        total_val = c_val + 0.0100 + a_val
        total_cost_str = f"${total_val:.4f}"
    except Exception:
        total_cost_str = "$0.00"

    call_info_section = []
    if call_info:
        info_lines = [
            f"• *Call ID:* `{call_info.get('call_sid', '')}`",
            f"• *Contact ID:* {call_info.get('contact_id') or 'not recognized'}",
            f"• *Pre-call status:* {call_info.get('member_status', '')}",
        ]
        membership = (call_info.get("membership") or "").replace("**", "*").strip()
        if membership:
            info_lines.append(f"• *Membership at call start:* {membership[:400]}")
        call_info_section = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "Call Info",
                    "emoji": True
                }
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "\n".join(info_lines)}
            },
        ]

    activity_section = []
    if activity_log:
        activity_section = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "Activity",
                    "emoji": True
                }
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "\n".join(activity_log[-15:])}
            },
        ]

    details_container = {
        "type": "container",
        "block_id": "bkb_container_collapsible",
        "title": {
            "type": "plain_text",
            "text": "Call Details"
        },
        "is_collapsible": True,
        "default_collapsed": True,
        "child_blocks": call_info_section + activity_section + [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "API Cost",
                    "emoji": True
                }
            },
            {
                "type": "table",
                "rows": [
                    [
                        build_rich_text_object("Call"),
                        build_rich_text_object("CNAM (Caller ID)"),
                        build_rich_text_object("AI"),
                        build_rich_text_object("Total")
                    ],
                    [
                        build_rich_text_object(call_cost),
                        build_rich_text_object("$0.01"),
                        build_rich_text_object(ai_cost),
                        build_rich_text_object(total_cost_str)
                    ]
                ]
            }
        ]
    }

    blocks = [top_container, transcript_expander, details_container]
    return blocks


async def start_live_call_slack_session(call_sid: str, cnam_name: str, caller_number: str, crm_url: str = None, context=None, speech_tracker=None, caller_location: str = None, call_info: dict = None) -> str:
    """
    Posts the initial 'during call' Slack Block Kit message when a call connects.
    cnam_name MUST contain CNAM name only (never CiviCRM info).
    """
    slack_token = os.getenv("SLACK_BOT_TOKEN")
    channel_id = os.getenv("SLACK_CHANNEL_ID") or os.getenv("RECORDING_SLACK_CHANNEL_ID")
    if not (slack_token and channel_id):
        logger.info("SLACK_BOT_TOKEN or SLACK_CHANNEL_ID not set; skipping live Slack session.")
        return None

    sources = [{"type": "url", "url": crm_url, "text": f"CiviCRM contact ({cnam_name})"}] if crm_url else None
    blocks = build_during_call_blocks(call_sid, cnam_name, "", [], sources=sources, caller_number=caller_number, caller_location=caller_location)

    async with httpx.AsyncClient(timeout=10.0) as client:
        headers = {"Authorization": f"Bearer {slack_token}"}
        try:
            res = await client.post(
                "https://slack.com/api/chat.postMessage",
                headers=headers,
                json={
                    "channel": channel_id,
                    "blocks": blocks,
                    "text": f"Handling incoming call from {cnam_name or caller_number}"
                }
            )
            data = res.json()
            if data.get("ok"):
                ts = data.get("ts")
                active_slack_sessions[call_sid] = {
                    "ts": ts,
                    "channel": channel_id,
                    "last_update": time.time(),
                    "cnam_name": cnam_name,
                    "caller_number": caller_number,
                    "caller_location": caller_location,
                    "crm_url": crm_url,
                    "summary": "",
                    "tasks": [],
                    "context": context,
                    "speech_tracker": speech_tracker,
                    "call_info": call_info or {}
                }
                logger.info(f"Started live Slack session for call {call_sid} (ts: {ts})")
                return ts
            else:
                logger.error(f"Failed to post initial live call Slack message: {data}")
        except Exception as e:
            logger.error(f"Exception posting initial live call Slack message: {e}")
    return None


async def update_live_call_slack_session(call_sid: str, cnam_name: str, summary: str, tasks: list, crm_url: str = None, caller_number: str = None, caller_location: str = None):
    """
    Updates the existing live call Slack message using chat.update. Enforces rate-limiting.
    """
    session = active_slack_sessions.get(call_sid)
    if not session:
        return

    slack_token = os.getenv("SLACK_BOT_TOKEN")
    if not slack_token:
        return

    # Update session memory
    if summary:
        session["summary"] = summary
    if tasks:
        session["tasks"] = tasks
    if cnam_name:
        session["cnam_name"] = cnam_name
    if caller_number:
        session["caller_number"] = caller_number
    if caller_location:
        session["caller_location"] = caller_location
    if crm_url:
        session["crm_url"] = crm_url

    now = time.time()
    # Debounce: max 1 update per 1.5 seconds to comply with Slack rate limits
    if now - session["last_update"] < 1.5:
        return
    session["last_update"] = now

    cnam = cnam_name or session.get("display_name") or session.get("cnam_name") or "Caller"
    # Persist the effective display name so the after-call card uses it even
    # when the session started without CNAM (e.g. a contact created mid-call).
    session["display_name"] = cnam
    c_number = session.get("caller_number") or caller_number
    c_loc = session.get("caller_location") or caller_location
    url = session.get("crm_url") or crm_url
    current_summary = session.get("summary") or summary
    current_tasks = session.get("tasks") or tasks

    sources = [{"type": "url", "url": url, "text": f"CiviCRM contact ({cnam})"}] if url else None

    blocks = build_during_call_blocks(call_sid, cnam, current_summary, current_tasks, sources=sources, caller_number=c_number, caller_location=c_loc, tokens=tokens)

    async with httpx.AsyncClient(timeout=10.0) as client:
        headers = {"Authorization": f"Bearer {slack_token}"}
        try:
            res = await client.post(
                "https://slack.com/api/chat.update",
                headers=headers,
                json={
                    "channel": session["channel"],
                    "ts": session["ts"],
                    "blocks": blocks,
                    "text": f"Live call update for {cnam}"
                }
            )
            data = res.json()
            if not data.get("ok"):
                logger.warning(f"Slack chat.update returned error: {data}")
        except Exception as e:
            logger.error(f"Error updating live call Slack message: {e}")


async def finalize_live_call_slack_session(payload: dict, tasks: list = None, ai_cost: str = "", tokens: tuple = None):
    """
    Finalizes the live call message to the after-call layout and uploads the recording MP3 into the main channel.
    """
    call_sid = payload.get("CallSid", "unknown")
    caller = payload.get("From", "Caller")
    duration = payload.get("RecordingDuration")
    
    dur_secs = 0
    if duration and str(duration).isdigit():
        dur_secs = int(duration)
        mins = dur_secs // 60
        secs = dur_secs % 60
        duration_str = f"{mins}min {secs}sec" if mins > 0 else f"{secs}sec"
    else:
        duration_str = ""

    summary_from_payload = payload.get("Summary", "").replace("**", "*")
    raw_recording_url = payload.get("RecordingUrl", "")
    session = active_slack_sessions.get(call_sid)
    slack_token = os.getenv("SLACK_BOT_TOKEN")
    channel_id = session["channel"] if session else (os.getenv("SLACK_CHANNEL_ID") or os.getenv("RECORDING_SLACK_CHANNEL_ID"))
    thread_ts = session["ts"] if session else None
    
    cnam_name = (session.get("display_name") if session else None) or (session.get("cnam_name") if session else None) or payload.get("CallerName", "")
    crm_url = session.get("crm_url") if session else None
    
    call_info = (session.get("call_info") if session else None) or {}
    speech_tracker = session.get("speech_tracker") if session else None
    activity_log = speech_tracker.activity_log if speech_tracker else []
    
    summary = (summary_from_payload or (session.get("summary") if session else "")).replace("**", "*")
    final_tasks = tasks or (session.get("tasks") if session else []) or []

    caller_number = (session.get("caller_number") if session else None) or caller
    caller_city = payload.get("CallerCity", "")
    caller_state = payload.get("CallerState", "")
    caller_zip = payload.get("CallerZip", "")
    loc_parts = [p for p in [caller_city, f"{caller_state} {caller_zip}".strip()] if p]
    caller_location = ", ".join(loc_parts) if loc_parts else (session.get("caller_location") if session else None)

    # Fetch actual call cost from Twilio REST API
    call_cost = await fetch_twilio_call_cost(call_sid, duration_secs=dur_secs)

    sources = [{"type": "url", "url": crm_url, "text": f"CiviCRM contact ({cnam_name})"}] if crm_url else None

    blocks = build_after_call_blocks(
        call_sid,
        cnam_name,
        duration_str,
        summary,
        final_tasks,
        sources=sources,
        caller_number=caller_number,
        caller_location=caller_location,
        call_cost=call_cost,
        ai_cost=ai_cost,
        call_info=call_info,
        activity_log=activity_log,
        tokens=tokens
    )

    loc_str = f" · ⬢ {caller_location}" if caller_location else ""
    num_str = f" · {format_us_phone(caller_number)}" if caller_number else ""
    initial_comment_text = f"*{cnam_name or caller}*{num_str}{loc_str}\n{duration_str} · {call_cost}\n\n{summary or 'Call completed.'}"
    completed_tasks = [t for t in final_tasks if t.get("status") == "complete"]
    if completed_tasks:
        task_lines = "\n".join(f"✓ {t.get('title', '')}" for t in completed_tasks[:5])
        initial_comment_text += f"\n\n{task_lines}"

    if slack_token and channel_id:
        async with httpx.AsyncClient(timeout=30.0) as client:
            headers = {"Authorization": f"Bearer {slack_token}"}

            # 1. Download audio file from Twilio
            audio_bytes = None
            if raw_recording_url:
                logger.info(f"Downloading Twilio recording for call {call_sid} from URL: {raw_recording_url}")
                try:
                    account_sid = os.getenv("TWILIO_ACCOUNT_SID")
                    auth_token = os.getenv("TWILIO_AUTH_TOKEN")
                    clean_url = raw_recording_url
                    if "@" in clean_url:
                        clean_url = "https://" + clean_url.split("@", 1)[1]
                    if not clean_url.endswith(".mp3"):
                        clean_url += ".mp3"
                        
                    auth = (account_sid, auth_token) if (account_sid and auth_token) else None
                    rec_res = await client.get(clean_url, auth=auth, follow_redirects=False)
                    if rec_res.status_code in (301, 302, 303, 307, 308):
                        redirect_url = rec_res.headers.get("Location") or rec_res.headers.get("location")
                        if redirect_url:
                            # Use clean unauthenticated client for S3 presigned URL to prevent Basic Auth header collisions
                            async with httpx.AsyncClient(timeout=30.0) as s3_client:
                                s3_res = await s3_client.get(redirect_url, follow_redirects=True)
                                if s3_res.status_code == 200:
                                    audio_bytes = s3_res.content
                                    logger.info(f"Successfully downloaded audio bytes ({len(audio_bytes)} bytes) from S3 for call {call_sid}")
                                else:
                                    logger.error(f"S3 download failed for call {call_sid} with status {s3_res.status_code}: {s3_res.text[:200]}")
                        else:
                            logger.error(f"Twilio recording redirect missing Location header for call {call_sid}")
                    elif rec_res.status_code == 200:
                        audio_bytes = rec_res.content
                        logger.info(f"Successfully downloaded audio bytes ({len(audio_bytes)} bytes) directly for call {call_sid}")
                    else:
                        logger.error(f"Twilio recording download returned HTTP {rec_res.status_code} for call {call_sid}: {rec_res.text[:200]}")
                except Exception as e:
                    logger.error(f"Error downloading Twilio audio for call {call_sid}: {e}")
            else:
                logger.warning(f"No RecordingUrl provided in callback payload for call {call_sid}; skipping audio attachment.")

            # 2. Upload audio file and create file-share message in Slack channel
            recording_uploaded = False
            if audio_bytes:
                try:
                    filename = f"call_recording_{call_sid}.mp3"
                    length = len(audio_bytes)
                    
                    get_url_res = await client.post(
                        "https://slack.com/api/files.getUploadURLExternal",
                        headers=headers,
                        params={
                            "filename": filename,
                            "length": str(length)
                        }
                    )
                    get_url_data = get_url_res.json()
                    if get_url_data.get("ok"):
                        upload_url = get_url_data["upload_url"]
                        file_id = get_url_data["file_id"]
                        
                        upload_res = await client.post(
                            upload_url,
                            content=audio_bytes,
                            headers={"Content-Type": "audio/mpeg"}
                        )
                        if upload_res.status_code == 200:
                            # Send completeUploadExternal with JSON payload (as required by Slack API for channel_id sharing)
                            complete_payload = {
                                "files": [{"id": file_id, "title": f"Recording - {cnam_name or caller}"}],
                                "channel_id": channel_id,
                                "initial_comment": initial_comment_text
                            }

                            complete_res = await client.post(
                                "https://slack.com/api/files.completeUploadExternal",
                                headers=headers,
                                json=complete_payload
                            )
                            comp_data = complete_res.json()
                            logger.info(f"completeUploadExternal response for call {call_sid}: {json.dumps(comp_data)[:1000]}")
                            
                            if comp_data.get("ok"):
                                logger.info(f"Successfully completed Slack audio file upload for call {call_sid}")
                                
                                # Extract file_share_ts directly from response or by polling files.info
                                file_share_ts = None
                                files_arr = comp_data.get("files") or []
                                if files_arr:
                                    file_obj = files_arr[0]
                                    shares = file_obj.get("shares", {})
                                    for share_type in ("public", "private"):
                                        chans = shares.get(share_type, {})
                                        if channel_id in chans and chans[channel_id]:
                                            file_share_ts = chans[channel_id][0].get("ts")
                                            break

                                # Polling files.info fallback: Slack async post processing may take several seconds to publish shares for MP3 files
                                if not file_share_ts and file_id:
                                    for attempt in range(30):
                                        await asyncio.sleep(1.0)
                                        try:
                                            info_res = await client.post(
                                                "https://slack.com/api/files.info",
                                                headers=headers,
                                                data={"file": file_id}
                                            )
                                            info_data = info_res.json()
                                            if info_data.get("ok"):
                                                shares = info_data.get("file", {}).get("shares", {})
                                                logger.info(f"files.info attempt {attempt+1} shares for call {call_sid}: {json.dumps(shares)}")
                                                for share_type in ("public", "private", "channels", "groups"):
                                                    chans = shares.get(share_type, {})
                                                    if channel_id in chans and chans[channel_id]:
                                                        file_share_ts = chans[channel_id][0].get("ts")
                                                        break
                                                if file_share_ts:
                                                    logger.info(f"files.info polling second {attempt+1} retrieved file_share_ts {file_share_ts} for call {call_sid}")
                                                    break
                                            else:
                                                logger.warning(f"files.info attempt {attempt+1} returned error: {info_data.get('error')}")
                                        except Exception as e:
                                            logger.error(f"files.info polling attempt {attempt+1} failed for call {call_sid}: {e}")

                                if file_share_ts:
                                    logger.info(f"Extracted file_share_ts {file_share_ts} for call {call_sid}. Attempting chat.update with Block Kit blocks...")
                                    try:
                                        update_res = await client.post(
                                            "https://slack.com/api/chat.update",
                                            headers=headers,
                                            json={
                                                "channel": channel_id,
                                                "ts": file_share_ts,
                                                "blocks": blocks,
                                                "text": f"Call completed with {cnam_name or caller}"
                                            }
                                        )
                                        update_data = update_res.json()
                                        if update_data.get("ok"):
                                            logger.info(f"Successfully updated file-share message {file_share_ts} with Block Kit blocks for call {call_sid}")
                                            # Remember the final post so the recording-summary task can append to it
                                            after_call_posts[call_sid] = {
                                                "channel": channel_id,
                                                "ts": file_share_ts,
                                                "blocks": blocks,
                                                "text": f"Call completed with {cnam_name or caller}"
                                            }
                                        else:
                                            logger.warning(f"chat.update on file-share message failed for call {call_sid}: {update_data}; preserving initial_comment text.")
                                    except Exception as e:
                                        logger.error(f"Error updating file-share message with blocks for call {call_sid}: {e}")

                                    # Delete old live tracking message so ONLY the single audio file message remains in the channel
                                    if thread_ts and thread_ts != file_share_ts:
                                        try:
                                            del_res = await client.post(
                                                "https://slack.com/api/chat.delete",
                                                headers=headers,
                                                data={"channel": channel_id, "ts": thread_ts}
                                            )
                                            logger.info(f"Deleted live tracking message {thread_ts} for call {call_sid}: {del_res.json()}")
                                        except Exception as del_err:
                                            logger.error(f"Error deleting live message {thread_ts}: {del_err}")

                                    recording_uploaded = True
                                else:
                                    logger.warning(f"Could not extract file_share_ts for call {call_sid}; preserving live tracking message as fallback.")
                            else:
                                logger.error(f"files.completeUploadExternal failed for call {call_sid}: {comp_data}")
                        else:
                            logger.error(f"Upload to Slack binary endpoint failed for call {call_sid} (HTTP {upload_res.status_code}): {upload_res.text[:200]}")
                    else:
                        logger.error(f"files.getUploadURLExternal failed for call {call_sid}: {get_url_data}")
                except Exception as e:
                    logger.error(f"Error uploading audio file to Slack for call {call_sid}: {e}")

            # Fallback path if audio recording download/upload failed: finalize live tracking message or post new message
            if not recording_uploaded:
                if thread_ts:
                    try:
                        await client.post(
                            "https://slack.com/api/chat.update",
                            headers=headers,
                            json={
                                "channel": channel_id,
                                "ts": thread_ts,
                                "blocks": blocks,
                                "text": f"Call completed with {cnam_name or caller}"
                            }
                        )
                        logger.info(f"Finalized live Slack message for call {call_sid} (fallback path without audio attachment)")
                        after_call_posts[call_sid] = {"channel": channel_id, "ts": thread_ts, "blocks": blocks, "text": f"Call completed with {cnam_name or caller}"}
                    except Exception as e:
                        logger.error(f"Error finalizing live Slack message in fallback: {e}")
                else:
                    try:
                        new_post = await client.post(
                            "https://slack.com/api/chat.postMessage",
                            headers=headers,
                            json={
                                "channel": channel_id,
                                "blocks": blocks,
                                "text": f"Call completed with {cnam_name or caller}"
                            }
                        )
                        new_post_data = new_post.json() if new_post.status_code == 200 else {}
                        if new_post_data.get("ok"):
                            after_call_posts[call_sid] = {"channel": channel_id, "ts": new_post_data.get("ts"), "blocks": blocks, "text": f"Call completed with {cnam_name or caller}"}
                        logger.info(f"Posted new final Slack message for call {call_sid} (fallback path without audio attachment)")
                    except Exception as e:
                        logger.error(f"Error posting final Slack message in fallback: {e}")

        active_slack_sessions.pop(call_sid, None)
        return

    # Fallback to Webhook URL
    webhook_url = os.getenv("RECORDING_SLACK_WEBHOOK_URL") or os.getenv("SLACK_WEBHOOK_URL")
    if webhook_url:
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                await client.post(webhook_url, json={"blocks": blocks})
            except Exception as e:
                logger.error(f"Webhook fallback failed: {e}")
    active_slack_sessions.pop(call_sid, None)


async def summarize_recording_and_post(call_sid: str, authed_recording_url: str, caller_name: str = None, activity_log: list = None, live_summary: str = None):
    """Background task: download the full Twilio recording, have Gemini summarize
    the ENTIRE call (including any transferred human-to-human portion, which the
    in-call text transcript never covers), and post the summary into the call's
    Slack thread as a follow-up under the after-call message."""
    session = active_slack_sessions.get(call_sid)
    slack_token = os.getenv("SLACK_BOT_TOKEN")
    channel_id = session["channel"] if session else (os.getenv("SLACK_CHANNEL_ID") or os.getenv("RECORDING_SLACK_CHANNEL_ID"))
    thread_ts = session["ts"] if session else None
    cnam = (session.get("cnam_name") if session else None) or "Caller"

    if not slack_token or not channel_id:
        logger.warning(f"No Slack token/channel for call {call_sid}; skipping recording summary.")
        return

    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        logger.warning(f"GOOGLE_API_KEY not set; skipping recording summary for call {call_sid}.")
        return

    # Download the recording (Twilio may briefly 404 right after the status
    # callback fires, so retry).
    audio_bytes = None
    account_sid = os.getenv("TWILIO_ACCOUNT_SID")
    auth_token = os.getenv("TWILIO_AUTH_TOKEN")
    auth = (account_sid, auth_token) if (account_sid and auth_token) else None

    async with httpx.AsyncClient(timeout=60.0) as client:
        for attempt in range(1, 4):
            try:
                clean_url = authed_recording_url
                if "@" in clean_url:
                    clean_url = "https://" + clean_url.split("@", 1)[1]
                if not clean_url.endswith(".mp3"):
                    clean_url += ".mp3"
                res = await client.get(clean_url, auth=auth, follow_redirects=False)
                if res.status_code in (301, 302, 303, 307, 308):
                    redirect_url = res.headers.get("Location") or res.headers.get("location")
                    if redirect_url:
                        async with httpx.AsyncClient(timeout=60.0) as s3_client:
                            s3_res = await s3_client.get(redirect_url, follow_redirects=True)
                            if s3_res.status_code == 200:
                                audio_bytes = s3_res.content
                    if not audio_bytes:
                        raise RuntimeError(f"redirect ended in HTTP {s3_res.status_code if redirect_url else 'no location'}")
                elif res.status_code == 200:
                    audio_bytes = res.content
                else:
                    raise RuntimeError(f"HTTP {res.status_code}")
                if audio_bytes:
                    logger.info(f"Downloaded recording for call {call_sid} on attempt {attempt} ({len(audio_bytes)} bytes)")
                    break
            except Exception as e:
                logger.warning(f"Recording download attempt {attempt} for call {call_sid} failed: {e}")
            if attempt < 3:
                await asyncio.sleep(10.0)

    if not audio_bytes:
        logger.error(f"Could not download recording for call {call_sid}; skipping recording summary.")
        return

    # QA-review pass: ADDITIONS ONLY - the live summary already covers the
    # basics; this pass flags what it missed plus interaction-quality
    # observations (timing, UX, mishearings). The full recording (including
    # any transferred portion) is what this model hears.
    summary_text = ""
    try:
        b64 = base64.b64encode(audio_bytes).decode("ascii")
        activity_text = "\n".join(activity_log or []) or "none recorded"
        live = (live_summary or "").strip() or "(no live summary was recorded)"
        prompt = (
            "You are a QA reviewer adding a follow-up note to the Slack report of a completed "
            "10BitWorks makerspace phone call. The call began with the 10BitWorks Answering Machine "
            "(an automated phone receptionist). If the call was transferred, the recording then contains "
            "TWO DIFFERENT HUMAN SPEAKERS - the staff member who handled the transfer, and the person "
            "they were transferred to - whose voices can sound similar (both adult, similar quality). "
            "Speaker attribution between those two humans is UNRELIABLE: do not guess which named "
            "person said which line. When uncertain, attribute statements to 'the staff member' and "
            "'the other party', and only use a name when you are confident who was speaking. "
            "Keep each party's statements separate - never merge or swap statements between them. "
            f"The caller who started the call was: {caller_name or 'unknown (no caller ID name)'}. "
            f"Tool calls made during the call, in chronological order:\n{activity_text}\n\n"
            "The Answering Machine posted a live summary DURING the call - it is a mid-call snapshot "
            "and does NOT cover how the call ended:\n"
            f"\"{live}\"\n\n"
            "Your note must pick up where that snapshot ends: describe how the rest of the call went - "
            "the final outcomes, anything discussed after the snapshot (including any transferred "
            "portion), and whether the caller's issues were resolved. Then flag anything about the "
            "interaction quality the team should know: timing issues (long waits, slow responses), UX "
            "problems (confusion, misheard words, dead air, language mix-ups), narration problems (the "
            "model speaking its tool processing aloud), or how the exchange went overall. If nothing "
            "happened after the snapshot and the call was clean, say so briefly. "
            "3-6 sentences max, plain text."
        )
        async with httpx.AsyncClient(timeout=120.0) as client:
            res = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-lite-latest:generateContent?key={api_key}",
                json={"contents": [{"parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": "audio/mpeg", "data": b64}},
                ]}]},
            )
            res.raise_for_status()
            data = res.json()
            summary_text = (data.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text") or "").strip()
    except Exception as e:
        logger.error(f"Gemini audio summarization failed for call {call_sid}: {e}")

    if not summary_text:
        logger.warning(f"No recording summary produced for call {call_sid}.")
        return
    # Gemini emits markdown bold; Slack mrkdwn uses single asterisks
    summary_text = summary_text.replace("**", "*")

    # Append the secondary (outside-model) summary to the main after-call post
    # as a ROOT context block - the original summary style: fine-print font,
    # outside the top container. Falls back to a standalone post when the main
    # post wasn't tracked.
    state = after_call_posts.pop(call_sid, None)
    summary_block = {
        "type": "context",
        "block_id": f"context_recording_summary_{call_sid}",
        "elements": [{"type": "mrkdwn", "text": summary_text}],
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            headers = {"Authorization": f"Bearer {slack_token}"}
            if state and state.get("ts"):
                body = {
                    "channel": state["channel"],
                    "ts": state["ts"],
                    "blocks": state["blocks"] + [summary_block],
                    "text": (state.get("text") or "") + "\n\n" + summary_text,
                }
                res = await client.post("https://slack.com/api/chat.update", headers=headers, json=body)
                data = res.json()
                if data.get("ok"):
                    logger.info(f"Appended recording summary to main post for call {call_sid}")
                    return
                logger.error(f"chat.update for recording summary failed: {data}; posting standalone.")

            body = {
                "channel": channel_id,
                "blocks": [summary_block],
                "text": summary_text,
            }
            res = await client.post("https://slack.com/api/chat.postMessage", headers=headers, json=body)
            data = res.json()
            if data.get("ok"):
                logger.info(f"Posted recording summary to Slack for call {call_sid}")
            else:
                logger.error(f"Slack chat.postMessage failed for recording summary: {data}")
    except Exception as e:
        logger.error(f"Error posting recording summary to Slack for call {call_sid}: {e}")


def send_slack_knowledge_gap_notification(observation: str, logger_instance=None):
    """
    Dispatches a background task to post a knowledge base gap report to Slack.
    """
    log = logger_instance or logger
    webhook_url = os.getenv("SLACK_WEBHOOK_URL")
    if not webhook_url:
        log.error("SLACK_WEBHOOK_URL not found in environment")
        return False
    
    payload = {"message": f"Knowledge Base Gap Reported:\n{observation}"}
    asyncio.create_task(httpx.AsyncClient(timeout=4.5).post(webhook_url, json=payload))
    log.info(f"Notified Slack about missing knowledge: {observation[:50]}...")
    return True
