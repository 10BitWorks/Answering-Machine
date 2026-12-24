import os
import sys
import re
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
import asyncio
import random
import httpx
from fastapi import FastAPI, WebSocket, Request
from fastapi.responses import HTMLResponse, Response
from loguru import logger
logger.remove()
logger.add(sys.stderr, level="INFO")
from dotenv import load_dotenv
import uvloop
uvloop.install()

# Ensure logs directory exists
os.makedirs("logs", exist_ok=True)

from pipecat.adapters.schemas.function_schema import FunctionSchema
from pipecat.adapters.schemas.tools_schema import AdapterType, ToolsSchema
from pipecat.frames.frames import LLMRunFrame, EndFrame, CancelTaskFrame, EndTaskFrame, BotStartedSpeakingFrame, BotStoppedSpeakingFrame, Frame, TranscriptionFrame, FunctionCallResultProperties, TextFrame, AudioRawFrame, LLMContextFrame, LLMMessagesAppendFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.services.google.gemini_live.llm import GeminiLiveLLMService, GeminiVADParams
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.llm_service import FunctionCallParams
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.services.google.gemini_live.llm import GeminiLiveLLMService
from pipecat.transports.websocket.fastapi import FastAPIWebsocketTransport, FastAPIWebsocketParams
from pipecat.serializers.twilio import TwilioFrameSerializer
# NOTE: A monkeypatch here used to raise Pipecat's soxr resampler
# CLEAR_STREAM_AFTER_SECS to 5.0 to stop mid-word audio drops. Since
# pipecat-ai 1.16.0 the transport output uses SincStreamAudioResampler,
# which never clears its filter by default, so the patch is no longer
# needed (and the constant no longer exists).

load_dotenv(override=True)

import json
import sync_knowledgebase
import civicrm_lookup
from slack_agent import (
    start_live_call_slack_session,
    update_live_call_slack_session,
    finalize_live_call_slack_session,
    summarize_recording_and_post,
    send_slack_knowledge_gap_notification,
    get_slack_session_by_ts,
    get_slack_session_by_channel,
    get_slack_session_by_call
)

from processors import SpeechTracker, CallerMuter, MetricsLogger


import civicrm_agent
import zammad_agent

app = FastAPI()

@app.middleware("http")
async def block_non_twilio_traffic(request: Request, call_next):
    user_agent = request.headers.get("user-agent", "")
    allowed_paths = ["/ws", "/health"]
    # First-party consumers: Twilio (voice webhooks) and Slack (interactivity,
    # which carries the hint-steering modal traffic). Everything else 404s.
    allowed_agents = ("TwilioProxy", "Slackbot")
    if request.url.path not in allowed_paths and not any(a in user_agent for a in allowed_agents):
        return Response(status_code=404)
    return await call_next(request)

@app.get("/health", include_in_schema=False)
async def health():
    return {"status": "ok"}

# Configuration
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
# Note: Using the model name without the "models/" prefix or v1alpha features
# was required to resolve the 1011 internal error.
MODEL_NAME = "gemini-3.8-live-extended-thinking"

required_env_vars = [
    "GOOGLE_API_KEY",
    "TWILIO_ACCOUNT_SID",
    "TWILIO_AUTH_TOKEN",
    "CIVICRM_API_URL",
    "CIVICRM_API_KEY",
    "CIVICRM_SITE_KEY",
    "CIVICRM_SYSTEM_CONTACT_ID",
    "HERMES_API_URL",
    "HERMES_API_KEY"
]

missing_vars = [var for var in required_env_vars if not os.getenv(var)]
if missing_vars:
    logger.error(f"Missing required environment variables: {', '.join(missing_vars)}")
    sys.exit(1)

GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")

STUDIO_WEBHOOK_URL = os.getenv("STUDIO_WEBHOOK_URL")
if not STUDIO_WEBHOOK_URL:
    logger.warning("STUDIO_WEBHOOK_URL not found in environment. Call continuation will be disabled.")

# Global state for call transfers and hangups
pending_transfers = {}
pending_hangups = set()
active_calls = {} # {call_sid: {"from": ..., "to": ...}}
call_transcripts = {} # {call_sid: "transcript text"}
call_summaries = {} # {call_sid: "summary text"}
call_still_needs_help = {} # {call_sid: bool} - last update_call_summary verdict; tickets only for unresolved callers
call_turn_tasks = {} # {call_sid: [task_dicts]}
call_speech_trackers = {} # {call_sid: SpeechTracker} - live task objects, freshest at teardown
call_metrics_loggers = {} # {call_sid: MetricsLogger} - for AI cost accounting



# Sync knowledgebase on startup
logger.info("Syncing knowledgebase from Zammad...")
try:
    sync_knowledgebase.main()
except Exception as e:
    logger.error(f"Failed to sync knowledgebase: {e}")

# Load system prompt from file and append knowledgebase
SYSTEM_PROMPT_PATH = Path(__file__).parent / "SYSTEM_PROMPT.md"
KNOWLEDGEBASE_DIR = Path(__file__).parent / "knowledgebase"

try:
    with open(SYSTEM_PROMPT_PATH, "r") as f:
        SYSTEM_PROMPT = f.read()
    
    if KNOWLEDGEBASE_DIR.exists():
        kb_content = "\n\n# KNOWLEDGE BASE\n"
        kb_files_count = 0
        for md_file in KNOWLEDGEBASE_DIR.glob("**/*.md"):
            with open(md_file, "r") as f:
                kb_content += f"\n\n## {md_file.name}\n"
                kb_content += f.read()
            kb_files_count += 1
            
        if kb_files_count == 0:
            logger.error("FATAL ERROR: Zero knowledge base articles found! The assistant cannot run safely.")
            sys.exit(1)
            
        SYSTEM_PROMPT += kb_content
        
    logger.info(f"Loaded system prompt with {kb_files_count} KB articles. Total length: {len(SYSTEM_PROMPT)}")
except Exception as e:
    logger.error(f"Failed to load system prompt or knowledgebase: {e}")
    sys.exit(1)

@app.api_route("/twiml", methods=["GET", "POST"], include_in_schema=False)
async def twiml(request: Request):
    host = request.url.netloc
    
    if request.method == "POST":
        data = await request.form()
    else:
        data = request.query_params
        
    from_number = data.get("From", "Unknown Caller")
    to_number = data.get("To", "Unknown")
    caller_name = data.get("CallerName", "")
    caller_city = data.get("FromCity", "")
    caller_state = data.get("FromState", "")
    caller_zip = data.get("FromZip", "")
        
    twiml_response = f"""<?xml version="1.0" encoding="UTF-8"?>
    <Response>
        <Start>
            <Recording channels="dual" recordingStatusCallback="https://{host}/recording-callback" recordingStatusCallbackMethod="POST" />
        </Start>
        <Connect>
            <Stream url="wss://{host}/ws">
                <Parameter name="caller_number" value="{from_number}" />
                <Parameter name="destination_number" value="{to_number}" />
                <Parameter name="caller_name" value="{caller_name}" />
                <Parameter name="caller_city" value="{caller_city}" />
                <Parameter name="caller_state" value="{caller_state}" />
                <Parameter name="caller_zip" value="{caller_zip}" />
            </Stream>
        </Connect>
        <Redirect method="POST">https://{host}/post_bot</Redirect>
    </Response>"""
    return Response(content=twiml_response, media_type="application/xml")

@app.post("/post_bot")
async def post_bot(request: Request):
    form_data = await request.form()
    call_sid = form_data.get("CallSid")
    
    # The media stream is definitively over if post_bot is hit.
    if call_sid in active_calls and "task" in active_calls[call_sid]:
        task_to_cancel = active_calls[call_sid]["task"]
        if task_to_cancel:
            logger.info(f"Force cancelling pipeline for {call_sid} from post_bot")
            asyncio.create_task(task_to_cancel.queue_frames([CancelTaskFrame()]))
            active_calls[call_sid]["task"] = None
    
    transfer_data = pending_transfers.pop(call_sid, None)
    if transfer_data:
        target_number = transfer_data.get("number")
        target_name = transfer_data.get("name")
        
        logger.info(f"Executing transfer for {call_sid} to {target_name} ({target_number})")
        
        # Clean up any lingering hangup request just in case
        if call_sid in pending_hangups:
            pending_hangups.remove(call_sid)
        
        # For non-member callers, present the 10BitWorks number (the number they dialed)
        # as caller ID so the recipient knows it's a 10BitWorks call. Members pass through
        # their own caller ID (Twilio's default) so staff can recognize them.
        caller_id_override = transfer_data.get("caller_id")
        caller_id_attr = f' callerId="{caller_id_override}"' if caller_id_override else ""
        logger.info(f"Transfer caller ID for {call_sid}: {caller_id_override or 'passthrough'}")
        
        twiml_response = f"""<?xml version="1.0" encoding="UTF-8"?>
        <Response>
            <Dial ringTone="us" timeout="60"{caller_id_attr}>{target_number}</Dial>
        </Response>"""
        return Response(content=twiml_response, media_type="application/xml")
        
    if call_sid in pending_hangups:
        logger.info(f"Executing hangup for {call_sid}")
        pending_hangups.remove(call_sid)
        return Response(content='<Response><Hangup/></Response>', media_type="application/xml")
    
    # Cleanup active_calls
    active_calls.pop(call_sid, None)
    
    if STUDIO_WEBHOOK_URL:
        sep = "&" if "?" in STUDIO_WEBHOOK_URL else "?"
        studio_return_url = f"{STUDIO_WEBHOOK_URL}{sep}FlowEvent=return"
        logger.info(f"Returning call {call_sid} to Studio Flow")
        twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <Response>
            <Redirect method="POST">{studio_return_url}</Redirect>
        </Response>"""
        return Response(content=twiml, media_type="application/xml")
    
    return Response(content='<Response><Hangup/></Response>', media_type="application/xml")


@app.post("/recording-callback")

async def recording_callback(request: Request):
    form_data = await request.form()
    payload = {k: v for k, v in form_data.items()}
    call_sid = payload.get("CallSid")
    
    # If the recording callback is hit, the call is definitively over.
    # Force cancel the pipeline task if it's still running so the transcript is generated immediately.
    if call_sid in active_calls and "task" in active_calls[call_sid]:
        task_to_cancel = active_calls[call_sid]["task"]
        if task_to_cancel:
            logger.info(f"Force cancelling pipeline for {call_sid} from recording_callback")
            asyncio.create_task(task_to_cancel.queue_frames([CancelTaskFrame()]))
            active_calls[call_sid]["task"] = None
    
    # Wait up to 5 seconds for the pipeline to finish and populate the transcript
    for _ in range(50):
        if call_sid in call_transcripts:
            break
        await asyncio.sleep(0.1)
    
    if call_sid in call_transcripts:
        payload["Transcript"] = call_transcripts.pop(call_sid)
    else:
        payload["Transcript"] = "No transcript available."
        
    # Inject HTTP basic auth into the RecordingUrl if present
    if "RecordingUrl" in payload:
        account_sid = os.getenv("TWILIO_ACCOUNT_SID")
        auth_token = os.getenv("TWILIO_AUTH_TOKEN")
        if account_sid and auth_token:
            url = payload["RecordingUrl"]
            if url.startswith("https://"):
                payload["RecordingUrl"] = f"https://{account_sid}:{auth_token}@{url[8:]}"
                
    if call_sid in call_summaries:
        payload["Summary"] = call_summaries.pop(call_sid)
    else:
        transcript = payload.get("Transcript", "")
        if len(transcript) > 50:
            prompt = f"Summarize this phone call transcript between an AI assistant and a caller. The summary should be a few sentences highlighting the main intent of the caller, what the bot told them, and any resulting actions.\n\nTranscript:\n{transcript}"
            try:
                async with httpx.AsyncClient() as client:
                    resp = await client.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-lite-latest:generateContent?key={GOOGLE_API_KEY}",
                        json={"contents": [{"parts": [{"text": prompt}]}]},
                        timeout=15.0
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    summary_text = data.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "")
                    payload["Summary"] = summary_text.strip() if summary_text else "Failed to parse summary."
            except Exception as e:
                logger.error(f"Failed to generate post-call summary: {e}")
                payload["Summary"] = "No summary available (generation failed)."
        else:
            payload["Summary"] = "Call was too short to summarize."

    # Prefer the SpeechTracker's live task objects - the call_turn_tasks
    # snapshot can be stale (bot output arriving after the last on_turn_update).
    tracker = call_speech_trackers.pop(call_sid, None)
    tasks = call_turn_tasks.pop(call_sid, [])
    if tracker is not None and tracker.tasks:
        tasks = tracker.tasks
    metrics_logger = call_metrics_loggers.pop(call_sid, None)
    ai_cost = metrics_logger.ai_cost_estimate() if metrics_logger else ""
    tokens = (
        metrics_logger.prompt_tokens,
        metrics_logger.completion_tokens,
        metrics_logger.input_audio_tokens,
        metrics_logger.output_audio_tokens,
    ) if metrics_logger else None
    await finalize_live_call_slack_session(payload, tasks, ai_cost=ai_cost, tokens=tokens)

    # Follow-up: feed the full recording (including any transferred portion) to
    # Gemini for a whole-call summary, posted into the Slack thread. Runs in the
    # background so Twilio's webhook gets its 204 immediately.
    if payload.get("RecordingUrl"):
        caller_name_for_summary = active_calls.get(call_sid, {}).get("display_name")
        asyncio.create_task(summarize_recording_and_post(
            call_sid,
            payload["RecordingUrl"],
            caller_name=caller_name_for_summary,
            activity_log=(tracker.activity_log if tracker else []),
            live_summary=payload.get("Summary", ""),
        ))
    return Response(status_code=204)

    # Follow-up: feed the full recording (including any transferred portion) to
    # Gemini for a whole-call summary, posted into the Slack thread. Runs in the
    # background so Twilio's webhook gets its 204 immediately.
    if payload.get("RecordingUrl"):
        asyncio.create_task(summarize_recording_and_post(call_sid, payload["RecordingUrl"]))
    return Response(status_code=204)


@app.post("/slack/interactivity")
async def slack_interactivity(request: Request):
    form_data = await request.form()
    payload_raw = form_data.get("payload")
    if not payload_raw:
        return Response(status_code=400)

    try:
        payload_data = json.loads(payload_raw)
    except Exception as e:
        logger.error(f"Failed to parse Slack interactivity JSON: {e}")
        return Response(status_code=400)

    payload_type = payload_data.get("type")
    
    if payload_type == "block_actions":
        actions = payload_data.get("actions", [])
        for action in actions:
            action_id = action.get("action_id", "")

            # Steering: the inline text field on the live call card
            if action_id == "plain_text_input-action":
                hint_text = (action.get("value") or "").strip()
                container = payload_data.get("container", {})
                message_ts = container.get("message_ts", "")
                channel_id = container.get("channel_id", "")
                session = get_slack_session_by_ts(message_ts) or get_slack_session_by_channel(channel_id)
                call_sid = session.get("call_sid") if session else None
                logger.info(f"Received operator steering hint for call {call_sid}: {hint_text}")
                entry = active_calls.get(call_sid, {})
                llm = entry.get("llm")
                if hint_text and llm:
                    async def _inject_hint_async():
                        try:
                            if session and session.get("speech_tracker"):
                                session["speech_tracker"].add_task_detail(f"Operator hint: {hint_text}")
                            # run_llm=True completes the turn so the bot acts on
                            # the hint now (same aggregator round trip as other
                            # injections).
                            await llm.process_frame(
                                LLMMessagesAppendFrame(
                                    [{"role": "developer", "content": f"INSTRUCTION FROM OPERATOR: {hint_text}"}],
                                    run_llm=True,
                                ),
                                FrameDirection.DOWNSTREAM,
                            )
                            logger.info(f"Injected operator hint into call {call_sid}")
                        except Exception as e:
                            logger.error(f"Failed to inject operator hint for call {call_sid}: {e}")
                    asyncio.create_task(_inject_hint_async())

            # "Transfer to me" button: look up the operator by their Slack name
            # and inject a transfer instruction for the bot to execute.
            elif action_id == "transfer_to_me":
                call_sid = action.get("value") or ""
                operator_user_id = payload_data.get("user", {}).get("id", "")
                logger.info(f"Transfer-to-me requested for call {call_sid} by Slack user {operator_user_id}")
                entry = active_calls.get(call_sid, {})
                llm = entry.get("llm")
                if llm and operator_user_id:
                    async def _inject_transfer_me():
                        operator_name = ""
                        try:
                            slack_token = os.getenv("SLACK_BOT_TOKEN")
                            async with httpx.AsyncClient(timeout=10.0) as client:
                                res = await client.get(
                                    "https://slack.com/api/users.info",
                                    headers={"Authorization": f"Bearer {slack_token}"},
                                    params={"user": operator_user_id},
                                )
                                udata = res.json()
                                profile = udata.get("user", {}).get("profile", {})
                                operator_name = profile.get("real_name") or profile.get("display_name") or ""
                        except Exception as e:
                            logger.warning(f"Could not resolve Slack operator name: {e}")
                        hint = f"The operator asked you to transfer this call to them ({operator_name or 'the operator'}) - use lookup_contact to find their phone number, confirm with the caller, then transfer."
                        try:
                            await llm.process_frame(
                                LLMMessagesAppendFrame(
                                    [{"role": "developer", "content": f"INSTRUCTION FROM OPERATOR: {hint}"}],
                                    run_llm=True,
                                ),
                                FrameDirection.DOWNSTREAM,
                            )
                            logger.info(f"Injected transfer-to-me instruction into call {call_sid}")
                        except Exception as e:
                            logger.error(f"Failed to inject transfer-to-me for call {call_sid}: {e}")
                    asyncio.create_task(_inject_transfer_me())

            # Users select: transfer to the selected Slack member (by their name)
            elif action_id == "transfer_to_user_select":
                call_sid = action.get("block_id", "").replace("transfer_actions_", "") or ""
                selected_user_id = action.get("selected_user") or ""
                logger.info(f"Transfer-to-user requested for call {call_sid}: {selected_user_id}")
                entry = active_calls.get(call_sid, {})
                llm = entry.get("llm")
                if llm and selected_user_id:
                    async def _inject_transfer_user():
                        user_name = ""
                        try:
                            slack_token = os.getenv("SLACK_BOT_TOKEN")
                            async with httpx.AsyncClient(timeout=10.0) as client:
                                res = await client.get(
                                    "https://slack.com/api/users.info",
                                    headers={"Authorization": f"Bearer {slack_token}"},
                                    params={"user": selected_user_id},
                                )
                                udata = res.json()
                                profile = udata.get("user", {}).get("profile", {})
                                user_name = profile.get("real_name") or profile.get("display_name") or ""
                        except Exception as e:
                            logger.warning(f"Could not resolve Slack user name: {e}")
                        hint = f"The operator selected a Slack member ({user_name or selected_user_id}) to receive this call - use lookup_contact to find their phone number, confirm with the caller, then transfer. If no CiviCRM contact matches, tell the caller you couldn't find that person."
                        try:
                            await llm.process_frame(
                                LLMMessagesAppendFrame(
                                    [{"role": "developer", "content": f"INSTRUCTION FROM OPERATOR: {hint}"}],
                                    run_llm=True,
                                ),
                                FrameDirection.DOWNSTREAM,
                            )
                            logger.info(f"Injected transfer-to-user instruction into call {call_sid}")
                        except Exception as e:
                            logger.error(f"Failed to inject transfer-to-user for call {call_sid}: {e}")
                    asyncio.create_task(_inject_transfer_user())

    return Response(status_code=200)






@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    logger.info("Twilio WebSocket connection accepted")
    
    call_history = []

    transport_type, call_data = await parse_telephony_websocket(websocket)
    call_sid = call_data["call_id"]
    # Choose a random voice for this call
    VOICES = [
        "Zephyr", "Puck", "Charon", "Kore", "Fenrir", "Leda", "Orus", "Aoede",
        "Callirrhoe", "Autonoe", "Enceladus", "Iapetus", "Umbriel", "Algieba",
        "Despina", "Erinome", "Algenib", "Rasalgethi", "Laomedeia", "Achernar",
        "Alnilam", "Schedar", "Gacrux", "Pulcherrima", "Achird", "Zubenelgenubi",
        "Vindemiatrix", "Sadachbia", "Sadaltager", "Sulafat"
    ]
    selected_voice = random.choice(VOICES)
    
    # Set up per-call logging
    Path("logs").mkdir(exist_ok=True)
    log_file = f"logs/call_{call_sid}.log"
    def clean_log_filter(record):
        if record["extra"].get("call_id") != call_sid:
            return False
        
        msg = record["message"]
        if msg.startswith("Setting system instruction:"):
            return False
        if msg.startswith("Setting tools:"):
            return False
        
        return True

    handler_id = logger.add(
        log_file,
        filter=clean_log_filter,
        format="{time} | {level: <8} | {message}",
        level="DEBUG" # Keep debug on for call files to catch jitter
    )
    call_logger = logger.bind(call_id=call_sid)
    call_logger.info(f"Accepted {transport_type} call: {call_data} (Voice: {selected_voice})")
    
    caller_number = call_data.get("body", {}).get("caller_number", "Unknown Caller")
    destination_number = call_data.get("body", {}).get("destination_number", "Unknown")
    caller_name = call_data.get("body", {}).get("caller_name", "")
    caller_city = call_data.get("body", {}).get("caller_city", "")
    caller_state = call_data.get("body", {}).get("caller_state", "")
    caller_zip = call_data.get("body", {}).get("caller_zip", "")
    loc_parts = [p for p in [caller_city, f"{caller_state} {caller_zip}".strip()] if p]
    caller_location = ", ".join(loc_parts) if loc_parts else None


    # Store active call info for CTI updates during transfer
    active_calls[call_sid] = {
        "from": caller_number,
        "to": destination_number
    }

    serializer = TwilioFrameSerializer(
        stream_sid=call_data["stream_id"],
        call_sid=call_sid,
        account_sid=os.getenv("TWILIO_ACCOUNT_SID"),
        auth_token=os.getenv("TWILIO_AUTH_TOKEN"),
        params=TwilioFrameSerializer.InputParams(
            auto_hang_up=False
        )
    )

    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            serializer=serializer,
            audio_out_10ms_chunks=2,
            audio_out_auto_silence=False,
            audio_out_sample_rate=8000
        )
    )

    tools = ToolsSchema(
        standard_tools=[
            FunctionSchema(
                name="end_call",
                description="Ends the phone call. CRITICAL: You MUST call this tool immediately in the exact same turn after you say goodbye or conclude the conversation. Do not wait for the user to hang up first. Only conclude the conversation when the CALLER indicates they are done or a natural goodbye exchange has happened. NEVER call this tool merely because you could not fulfill a request (for example, the caller asked you to text or email something and you cannot) - instead offer what you CAN do: repeat the information verbally, offer a transfer to a member or volunteer, or invite them to open house. Only end the call if the caller accepts no alternative and indicates they are done.",
                properties={},
                required=[]
            ),
            FunctionSchema(
                name="report_missing_knowledge",
                description="Report a gap in the knowledge base. Use this silently when you cannot find a specific answer or when the existing docs are insufficient. Describe who is calling, what they specifically want to know, and why the current documentation didn't help.",
                properties={
                    "observation": {
                        "type": "string",
                        "description": "Detailed description of the knowledge gap, including caller context and why the documentation was insufficient."
                    }
                },
                required=["observation"]
            ),
            FunctionSchema(
                name="transfer_call",
                description="Transfer the current call to a 10BitWorks volunteer, staff member, or officer. Use this when the user asks to speak to a specific person. Always wait for the caller's verbal agreement to being transferred before calling the tool. CRITICAL: You CANNOT dial raw or arbitrary phone numbers. If a caller asks you to dial or connect to a specific phone number directly, politely decline and inform them you can only connect callers to 10BitWorks members, volunteers, or staff by name.",
                properties={
                    "phone_id": {
                        "type": "integer",
                        "description": "The CiviCRM phone record ID returned by a successful lookup_contact call in this session. You MUST get this from lookup_contact — never fabricate or reuse IDs from caller info."
                    },
                    "contact_name": {
                        "type": "string",
                        "description": "The name of the person being transferred to (e.g. Greg)."
                    }
                },
                required=["phone_id", "contact_name"]
            ),
            FunctionSchema(
                name="lookup_contact",
                description="Look up a contact name in the CiviCRM database to get their phone_id. This is ONLY for finding a volunteer, staff member, or officer the caller wants to be transferred to. NEVER use this tool to search for, verify, or identify the caller themselves. This does NOT transfer the call. You must use transfer_call with the resulting phone_id to actually transfer.",
                properties={
                    "contact_name": {
                        "type": "string",
                        "description": "The full name of the contact to look up (e.g. Greg Thibodeaux)."
                    }
                },
                required=["contact_name"]
            ),

            FunctionSchema(
                name="create_my_contact_record",
                description="Creates a new contact record for a new caller. DO NOT call this if the caller states they are already an existing member or already have an account with 10BitWorks (calling from an unrecognized number does not mean they need a new record; we must avoid duplicate contacts). For individuals, you MUST provide both first_name and last_name. If you only heard a single name or the name was garbled, ask the caller for their full name first. If the spoken name phonetically matches the Caller ID (CNAM) name, use the spelling from Caller ID. If the spoken name is completely different from Caller ID, ask for spelling clarification before calling this tool. For organizations/businesses, provide organization_name instead.",
                properties={
                    "first_name": {"type": "string", "description": "The caller's first name. (Required for individuals)"},
                    "last_name": {"type": "string", "description": "The caller's last name. (Required for individuals)"},
                    "organization_name": {"type": "string", "description": "The name of the business or organization. (Required for organizations)"}
                },
                required=[]
            ),
            FunctionSchema(
                name="add_new_address",
                description="Adds a new address to the caller's record. Does NOT delete old ones.",
                properties={
                    "street_address": {"type": "string", "description": "Street address (e.g. 123 Main St)."},
                    "city": {"type": "string", "description": "City (e.g. San Antonio)."},
                    "postal_code": {"type": "string", "description": "5-digit zip code (e.g. 78201)."},
                    "is_primary": {"type": "boolean", "description": "Whether this should be the primary address."}
                },
                required=["street_address", "city", "postal_code"]
            ),
            FunctionSchema(
                name="add_new_email",
                description="Adds a new email address to the caller's record.",
                properties={
                    "email_address": {"type": "string", "description": "Email address (e.g. user@example.com)."},
                    "is_primary": {"type": "boolean", "description": "Whether this should be the primary email."}
                },
                required=["email_address"]
            ),
            FunctionSchema(
                name="set_info_as_primary",
                description="Changes which existing record is marked as primary. Requires the Record ID (provided by list_my_contact_info) and the entity type.",
                properties={
                    "entity_type": {
                        "type": "string",
                        "enum": ["Address", "Phone", "Email"],
                        "description": "The type of record being updated."
                    },
                    "record_id": {
                        "type": "integer",
                        "description": "The unique ID of the specific record to make primary."
                    }
                },
                required=["entity_type", "record_id"]
            ),
            FunctionSchema(
                name="ask_support_bot",
                description="Delegate a question to the 10BitWorks support bot, which CAN search Slack archives and community discussions on your behalf - you cannot search Slack directly, but you can always delegate to this tool. Use it whenever: the caller asks what people have said, posted, or discussed on Slack; the caller asks for any specific detail missing from your knowledge - capacities, model numbers, specifications, prices, names, schedules; or you are about to say 'I don't know', 'I don't have that on hand', or tell the caller to check Slack or the website. NEVER deflect a specific question to the website or open house without first consulting this tool. Results may take 60 seconds, so call it preemptively, then give your best guess while you wait for the results (or chat with them about something else - see missions).",
                properties={
                    "question": {
                        "type": "string",
                        "description": "The message to send to the support bot. The phone bot automatically tells the support bot who it is, who the caller is, and the 30-second time limit - do not include those yourself. Focus the message on what is needed to help the caller, including any relevant context from the conversation so far."
                    }
                },
                required=["question"]
            ),
            FunctionSchema(
                name="lookup_upcoming_events",
                description="Look up events and classes on the 10BitWorks calendar (CiviCRM). Use this whenever the caller asks about upcoming classes, workshops, events, open houses, what's on the schedule, OR about events that recently happened (past openings, ceremonies, classes). Returns a list sorted by start date. For details not in the list (instructors, discussions, changes), use ask_support_bot.",
                properties={
                    "days_ahead": {
                        "type": "integer",
                        "description": "How many days ahead to search. Default 60. Use a larger value (e.g. 180) if the caller asks about a specific future season or 'later this year'."
                    },
                    "days_back": {
                        "type": "integer",
                        "description": "How many days BACK to include. Default 0 (upcoming only). Use 14-30 whenever the caller asks about recent or past events ('last week', 'the grand opening', 'did anything happen on Friday')."
                    }
                },
                required=[]
            ),
            FunctionSchema(
                name="send_sms",
                description="Send an SMS text message to the current caller's own phone number. Use it when the caller asks you to text them something (details about a tool, the model number, links, the address). You cannot text anyone else - only the caller on this call. Keep the message short (under 300 characters, plain text). After sending, confirm to the caller that the text is on its way.",
                properties={
                    "message": {
                        "type": "string",
                        "description": "The content of the text message to send to the caller. Plain text, under 300 characters."
                    }
                },
                required=["message"]
            ),
            FunctionSchema(
                name="update_call_summary",
                description="Update the running summary of this phone call, to be displayed in the call history. Call this tool after each question, without mentioning that you are doing it. In your summary, include who is calling, what they asked about, what answers were given, and whether their query was fully resolved. If not fully resolved, strongly suggest follow-up.",
                properties={
                    "summary": {
                        "type": "string",
                        "description": "The complete, updated summary of the call so far."
                    },
                    "caller_still_needs_help": {
                        "type": "boolean",
                        "description": "True if the caller still needs human help after your response - their issue is unresolved, they asked for a transfer/callback/message, or something remains pending. False only if their question was fully answered and they are satisfied."
                    }
                },
                required=["summary", "caller_still_needs_help"]
            )
        ],
        custom_tools={AdapterType.GEMINI: [{"google_search": {}}]},
    )

    llm = GeminiLiveLLMService(
        api_key=GOOGLE_API_KEY,
        settings=GeminiLiveLLMService.Settings(
            model=MODEL_NAME,
            system_instruction=SYSTEM_PROMPT,
            voice=selected_voice,
            vad=GeminiVADParams(
                # LOW: HIGH opened turns on every background noise burst, which
                # on prod (2026-12-18) produced 29 phantom turns in one call -
                # language-switching chaos, "are you there?" loops, and a
                # 7-minute self-conversation. The cost of LOW (occasionally
                # missing a short "yup") is far smaller than that failure mode.
                start_sensitivity="START_SENSITIVITY_LOW"
            ),
            # Extended Thinking model: background reasoning with conversational
            # fillers. MEDIUM gives deeper multi-step tool planning; LOW was
            # near-standard latency. Pipecat defaults to LOW when unset -
            # set explicitly for determinism.
            thinking={"thinking_level": "MEDIUM", "include_thoughts": True}
        ),
        tools=tools,
        reconnect_on_error=False
    )
    active_calls[call_sid]["llm"] = llm

    call_turn_tasks[call_sid] = []
    if caller_name:
        caller_name = caller_name.strip()
        if "," in caller_name:
            parts = [p.strip().title() for p in caller_name.split(",")]
            if len(parts) >= 2:
                caller_name = f"{parts[1]} {parts[0]}"
            else:
                caller_name = caller_name.title()
        else:
            caller_name = caller_name.title()
    caller_display_name = caller_name if caller_name else caller_number
    crm_url = None

    def on_turn_update(tasks):
        call_turn_tasks[call_sid] = tasks
        current_sum = call_summaries.get(call_sid, "")
        asyncio.create_task(update_live_call_slack_session(call_sid, caller_display_name, current_sum, tasks, crm_url, tokens=(metrics_logger.prompt_tokens, metrics_logger.completion_tokens, metrics_logger.input_audio_tokens, metrics_logger.output_audio_tokens)))

    speech_tracker = SpeechTracker(call_history, on_turn_update=on_turn_update, call_logger=call_logger)
    metrics_logger = MetricsLogger(call_logger=call_logger)
    call_speech_trackers[call_sid] = speech_tracker
    call_metrics_loggers[call_sid] = metrics_logger
    caller_muter = CallerMuter(speech_tracker)

    
    is_terminating = False # Prevent double-termination race conditions
    
    async def await_bot_silence(timeout=4.0):
        """Waits for the bot to stop speaking, with a timeout to avoid pipeline hangs."""
        start = asyncio.get_event_loop().time()
        while speech_tracker.is_speaking and (asyncio.get_event_loop().time() - start) < timeout:
            await asyncio.sleep(0.1)

    async def wait_and_terminate():
        call_logger.info("wait_and_terminate started: monitoring for final speech.")
        
        # 1. Wait for bot to START speaking (the "Goodbye" turn)
        # We look for the transition into speaking state.
        start_wait = asyncio.get_event_loop().time()
        max_start_wait = 5.0 # Max time to wait for the LLM to start its final turn
        
        while not speech_tracker.is_speaking and (asyncio.get_event_loop().time() - start_wait) < max_start_wait:
            await asyncio.sleep(0.05)
            
        if speech_tracker.is_speaking:
            call_logger.info("Final speech detected. Waiting for bot to finish...")
            # 2. Wait for bot to FINISH speaking
            max_speech_wait = 10.0
            speech_start = asyncio.get_event_loop().time()
            while speech_tracker.is_speaking and (asyncio.get_event_loop().time() - speech_start) < max_speech_wait:
                await asyncio.sleep(0.05)
            call_logger.info("Final speech finished.")
        else:
            call_logger.warning("Timed out waiting for final speech to start. Terminating anyway.")

        # 3. Small flush window (0.2s) to ensure final packet hits the OS buffer
        await asyncio.sleep(0.2)
        
        call_logger.info("Terminating pipeline with CancelTaskFrame.")
        await llm.push_frame(CancelTaskFrame(), FrameDirection.UPSTREAM)

    async def hang_up(params: FunctionCallParams):
        nonlocal is_terminating
        call_sid = call_data["call_id"]
        call_logger.info(f"Bot is ending the call {call_sid} via end_call tool")
        speech_tracker.add_task_detail("Gracefully ended call")
        pending_hangups.add(call_sid)

        # Send the tool result FIRST so Gemini receives the instruction to say goodbye
        result = {"status": "hangup_initiated", "instruction": "Hangup initiated. Say a brief goodbye and end with the tagline: Come and Make It!"}
        call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str(result))
        await params.result_callback(result)
        
        # Give Gemini time to process the result and begin generating its farewell
        await asyncio.sleep(1.0)

        if not is_terminating:
            is_terminating = True
            asyncio.create_task(wait_and_terminate())

    async def notify_slack(params: FunctionCallParams):
        observation = params.arguments.get("observation")
        success = send_slack_knowledge_gap_notification(observation, call_logger)
        if not success:
            call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "error"}))
            await params.result_callback({"status": "error"})
            return

        # Hybrid Speech-Aware Logic:
        # If the bot is already speaking (Parallel mode), wait for it to finish 
        # before returning the result to prevent a speculative turn restart.
        # Use an instructional result to steer the model away from "goodbyes".
        was_speaking = speech_tracker.is_speaking
        if was_speaking:
            await await_bot_silence()
        
        call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({
            "status": "success",
            "feedback": "Internal observation logged. Instruction: DO NOT mention this log to the caller. Proceed with your current response naturally."
        }))
        await params.result_callback({
            "status": "success",
            "feedback": "Internal observation logged. Instruction: DO NOT mention this log to the caller. Proceed with your current response naturally."
        })


    valid_transfer_phone_ids = set()

    async def transfer_call_handler(args: FunctionCallParams):
        nonlocal is_terminating
        phone_id = args.arguments.get("phone_id")
        contact_name = args.arguments.get("contact_name", "a volunteer")
        
        if phone_id is None:
            await args.result_callback({"status": "error", "message": "You must provide a valid phone_id from lookup_contact."})
            return

        if phone_id not in valid_transfer_phone_ids:
            call_logger.warning(f"Rejected transfer_call with unverified phone_id={phone_id}")
            call_logger.info(f"Sending tool result to Gemini Live for function={args.function_name}, tool_result_message=" + str({"status": "error"}))
            await args.result_callback({
                "status": "error",
                "message": "That phone_id was not returned by lookup_contact in this call. You cannot dial arbitrary numbers; you must first look up the recipient by name using lookup_contact."
            })
            return
            
        phone_number = await civicrm_lookup.resolve_phone_id(phone_id)
        if not phone_number:
            await args.result_callback({"status": "error", "message": "That phone_id is invalid or missing. Please use lookup_contact to find the correct phone_id first."})
            return
            
        # Guard against hallucinated/placeholder phone numbers (e.g. from cancelled lookups)
        # Only the exchange (digits 4-6 of the 10-digit NANP number) marks a fictional 555 number.
        nanp_digits = ''.join(filter(str.isdigit, phone_number or ""))[-10:]
        if len(nanp_digits) == 10 and nanp_digits[3:6] == "555":
            call_logger.warning(f"Rejected hallucinated phone number: {phone_number}")
            call_logger.info(f"Sending tool result to Gemini Live for function={args.function_name}, tool_result_message=" + str({"status": "error"}))
            await args.result_callback({"status": "error", "message": f"The phone number appears to be invalid. Please use lookup_contact again."})
            return

        # Guard against transferring to our own number
        destination_number = call_data.get("body", {}).get("destination_number", "")
        if destination_number and phone_number:
            clean_phone = ''.join(filter(str.isdigit, phone_number))
            clean_dest = ''.join(filter(str.isdigit, destination_number))
            if clean_phone[-10:] == clean_dest[-10:]:
                call_logger.warning(f"Rejected transfer to own number: {phone_number}")
                call_logger.info(f"Sending tool result to Gemini Live for function={args.function_name}, tool_result_message=" + str({"status": "error"}))
                await args.result_callback({"status": "error", "message": "You attempted to transfer the caller to our own phone number! You must use lookup_contact to find the correct contact first. THE CALL IS NOT BEING TRANSFERRED."})
                return

        # Guard against transferring to caller's own number
        caller_number_val = call_data.get("body", {}).get("caller_number", "") or caller_number
        if caller_number_val and phone_number:
            clean_phone = ''.join(filter(str.isdigit, phone_number))
            clean_caller = ''.join(filter(str.isdigit, caller_number_val))
            if len(clean_phone) >= 10 and len(clean_caller) >= 10 and clean_phone[-10:] == clean_caller[-10:]:
                call_logger.warning(f"Rejected self-transfer to caller's own number: {phone_number}")
                call_logger.info(f"Sending tool result to Gemini Live for function={args.function_name}, tool_result_message=" + str({"status": "error"}))
                await args.result_callback({"status": "error", "message": "You attempted to transfer the caller to their own phone number! You cannot transfer someone to themselves. THE CALL IS NOT BEING TRANSFERRED."})
                return
        
        call_logger.info(f"Transferring call for {call_data['call_id']} to {contact_name} at {phone_number}")
        
        call_sid = call_data["call_id"]
        pending_transfers[call_sid] = {
            "number": phone_number,
            "name": contact_name,
            # Non-members: show the 10BitWorks number as caller ID. Members: pass through.
            "caller_id": None if caller_is_member else (destination_number or None)
        }
        # A transfer overrides a hangup. Clean up any accidental hangup requests from the LLM.
        if call_sid in pending_hangups:
            pending_hangups.remove(call_sid)
            
        # Send the tool result FIRST so Gemini receives the instruction to announce the transfer
        call_logger.info(f"Sending tool result to Gemini Live for function={args.function_name}, tool_result_message=" + str({"status": "transfer_initiated"}))
        speech_tracker.add_task_detail(f"Transferred the call to {contact_name}.")
        await args.result_callback({"status": "transfer_initiated", "instruction": f"You are now transferring the call to {contact_name}. Briefly inform the user that you are connecting them now. CRITICAL: Do NOT call the end_call tool yourself; the system handles the hangup naturally after the transfer."})
        
        # Give Gemini time to process the result and begin generating its announcement
        await asyncio.sleep(1.0)
        
        # NOW start the termination task — Gemini should already be speaking
        if not is_terminating:
            is_terminating = True
            asyncio.create_task(wait_and_terminate())

    async def lookup_contact_handler(params: FunctionCallParams):
        contact_name = params.arguments.get("contact_name")
        call_logger.info(f"Bot requesting CiviCRM lookup for: {contact_name}")
        try:
            contacts = await asyncio.wait_for(civicrm_lookup.lookup_contact_by_name(contact_name), timeout=12.5)
            if contacts is None:
                # Backend unavailable (distinct from "no contact found") - the
                # CiviCRM backend intermittently 503-flaps; never tell the
                # caller a known contact doesn't exist during a flap.
                call_logger.error("CiviCRM backend unavailable during contact lookup")
                await params.result_callback({"status": "error", "message": "The member system is briefly unavailable. Apologize to the caller and offer to take a message or try again in a moment."})
                return
            for c in contacts:
                for p in c.get("phones", []):
                    if p.get("id"):
                        valid_transfer_phone_ids.add(p["id"])
            if len(contacts) == 1:
                contact = contacts[0]
                phones = [p for p in contact.get("phones", []) if p.get("id")]
                if not phones:
                    speech_tracker.add_task_detail(f"Contact lookup for '{contact_name}': found {contact['display_name']} but no callable number on file.")
                    await params.result_callback({"status": "error", "message": f"Found {contact['display_name']} in our system, but they don't have a callable phone number on file."})
                    return
                # One contact may carry several numbers - dial the primary and
                # say so; only ask the caller to disambiguate when MULTIPLE
                # PEOPLE matched. (Multiple numbers on one contact previously
                # returned an error, which made the bot hesitate to transfer.)
                phone = next((p for p in phones if p.get("is_primary")), phones[0])
                label = phone.get("label") or "phone"
                extra = f" Their {label} number was dialed ({len(phones)} number(s) on file)." if len(phones) > 1 else ""
                logger.info(f"Match found for {contact_name}: phone_id={phone['id']} ({label}), {len(phones)} number(s) on file.")
                speech_tracker.add_task_detail(f"Looked up contact '{contact_name}' - found {contact['display_name']} ({len(phones)} number(s) on file).")
                await params.result_callback({"status": "success", "phone_id": phone["id"], "display": f"{contact['display_name']} - {label}", "message": f"Found {contact['display_name']}.{extra}"})
                return
            error_msg = civicrm_lookup.format_disambiguation_message(contacts)
            call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "error", "message": error_msg}))
            await params.result_callback({"status": "error", "message": error_msg})
        except asyncio.TimeoutError:
            call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "error", "message": "Lookup timed out."}))
            await params.result_callback({"status": "error", "message": "Lookup timed out."})
        except asyncio.CancelledError:
            call_logger.warning(f"Tool {params.function_name} was cancelled by user interruption.")
            async def send_cancel_msg():
                try:
                    await params.result_callback({"status": "error", "message": "The user interrupted you before this tool could finish. The tool execution was cancelled. You MUST run the tool again if you still need the information!"})
                except Exception:
                    pass
            asyncio.create_task(send_cancel_msg())
            raise
        except Exception as e:
            call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "error", "message": str(e)}))
            await params.result_callback({"status": "error", "message": str(e)})



    async def add_address_handler(params: FunctionCallParams):
        if not caller_contact_id:
            call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "error", "message": "Unrecognized caller."}))
            await params.result_callback({"status": "error", "message": "Unrecognized caller."})
            return
        result = await civicrm_agent.add_address(caller_contact_id, params.arguments.get("street_address"), params.arguments.get("city"), params.arguments.get("postal_code"), params.arguments.get("is_primary", False))
        call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "success", "message": result}))
        await params.result_callback({"status": "success", "message": result})

    async def add_email_handler(params: FunctionCallParams):
        if not caller_contact_id:
            call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "error", "message": "Unrecognized caller."}))
            await params.result_callback({"status": "error", "message": "Unrecognized caller."})
            return
        result = await civicrm_agent.add_email(caller_contact_id, params.arguments.get("email_address"), params.arguments.get("is_primary", False))
        call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "success", "message": result}))
        await params.result_callback({"status": "success", "message": result})

    async def set_primary_handler(params: FunctionCallParams):
        if not caller_contact_id:
            call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "error", "message": "Unrecognized caller."}))
            await params.result_callback({"status": "error", "message": "Unrecognized caller."})
            return
        result = await civicrm_agent.set_primary_record(params.arguments.get("entity_type"), params.arguments.get("record_id"))
        call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "success", "message": result}))
        await params.result_callback({"status": "success", "message": result})

    async def create_contact_handler(params: FunctionCallParams):
        nonlocal caller_contact_id
        first = (params.arguments.get("first_name") or "").strip()
        last = (params.arguments.get("last_name") or "").strip()
        org = (params.arguments.get("organization_name") or "").strip()
        
        # Reject duplicate contact creation if caller already has a contact record established
        if caller_contact_id:
            call_logger.warning(f"Rejected duplicate contact creation for existing caller_contact_id={caller_contact_id}")
            call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "error", "message": "A contact record is already established for this caller. Do not create another contact."}))
            await params.result_callback({"status": "error", "message": "A contact record is already established for this caller. Do not create another contact."})
            return

        # Ensure both first and last names are provided for individuals
        if not org and (not first or not last):
            call_logger.warning(f"Rejected contact creation with incomplete name: first='{first}', last='{last}'")
            call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "error", "message": "Both a first name and a last name are required for an individual caller. Please ask the caller for their full first and last name."}))
            await params.result_callback({"status": "error", "message": "Both a first name and a last name are required for an individual caller. Please ask the caller for their full first and last name."})
            return

        # Guard against sentinel/placeholder names that Gemini may hallucinate
        BLOCKED_NAMES = {"unknown", "caller", "anonymous", "unavailable", "n/a", "none"}
        if first.lower() in BLOCKED_NAMES or last.lower() in BLOCKED_NAMES:
            call_logger.warning(f"Rejected sentinel contact name: {first} {last}")
            call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "error", "message": "That does not appear to be a real name. Please ask the caller for their actual first and last name."}))
            await params.result_callback({"status": "error", "message": "That does not appear to be a real name. Please ask the caller for their actual first and last name."})
            return
        
        name_str = f"{first} {last}".strip() if (first or last) else org
        logger.info(f"Bot creating new contact: {name_str} for number {caller_number}")
        # Calls to the test line create is_test contacts in CiviCRM (easy cleanup)
        destination = call_data.get("body", {}).get("destination_number", "")
        is_test_call = "8559042954" in destination
        result_data = await civicrm_agent.create_contact(first, last, caller_number, org, is_test=is_test_call)
        if result_data["success"]:
            caller_contact_id = result_data["contact_id"]
            # Update the caller's display name and CRM link so the Slack card
            # and post-call message show the real name instead of the number.
            nonlocal caller_display_name, crm_url
            if first or last:
                caller_display_name = f"{first} {last}".strip().title()
            crm_url = f"https://10bitworks.org/wp-admin/admin.php?page=CiviCRM&q=civicrm%2Fcontact%2Fview&reset=1&cid={caller_contact_id}"
            if call_sid in active_calls:
                active_calls[call_sid]["display_name"] = caller_display_name
            speech_tracker.add_task_detail(f"Created a CiviCRM contact record for {name_str}.")
            call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "success", "message": result_data["message"]}))
            await params.result_callback({"status": "success", "message": result_data["message"]})
        else:
            call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "error", "message": result_data["message"]}))
            await params.result_callback({"status": "error", "message": result_data["message"]})

    async def send_sms_handler(params: FunctionCallParams):
        message = (params.arguments.get("message") or "").strip()
        if not message:
            call_logger.info("SMS request rejected: empty message.")
            await params.result_callback({"status": "error", "message": "The text message was empty. Provide the content to text to the caller."})
            return
        message = message[:1500]
        from_number = call_data.get("body", {}).get("destination_number", "")
        # Strict E164 validation: blocked caller ID arrives as "anonymous" /
        # "Unknown Caller", which Twilio rejects with 21211.
        digits = re.sub(r"[^0-9]", "", caller_number or "")
        to_number = "+" + digits if len(digits) >= 11 else ""
        if not to_number or not from_number:
            call_logger.info(f"SMS request rejected: caller number not usable (raw caller_number='{caller_number}', from={from_number}).")
            speech_tracker.add_task_detail("SMS skipped: no valid caller number.")
            await params.result_callback({"status": "error", "message": "I can't text this line right now - the caller's number isn't available. Apologize briefly and offer to keep helping."})
            return
        speech_tracker.add_task_detail(f"Sent an SMS to the caller ({len(message)} chars).")
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.post(
                    f"https://api.twilio.com/2010-04-01/Accounts/{os.getenv('TWILIO_ACCOUNT_SID')}/Messages.json",
                    auth=(os.getenv("TWILIO_ACCOUNT_SID"), os.getenv("TWILIO_AUTH_TOKEN")),
                    data={"To": to_number, "From": from_number, "Body": message},
                )
            if res.status_code in (200, 201):
                call_logger.info(f"SMS sent to caller ({to_number}) from {from_number}")
                speech_tracker.add_task_detail("Text message sent to the caller.")
                await params.result_callback({"status": "success", "message": "The text message was sent to the caller's phone. Briefly confirm that to them."})
            else:
                call_logger.error(f"SMS send failed ({res.status_code}): {res.text[:200]}")
                speech_tracker.add_task_detail("SMS to the caller failed.")
                await params.result_callback({"status": "error", "message": "The text message failed to send. Apologize briefly and offer to keep helping."})
        except Exception as e:
            call_logger.error(f"SMS send error: {e}")
            await params.result_callback({"status": "error", "message": "The text message failed to send. Apologize briefly and offer to keep helping."})

    async def ask_support_bot_handler(params: FunctionCallParams):
        question = params.arguments.get("question", "")
        hermes_url = os.getenv("HERMES_API_URL", "http://10.0.24.1:8642/v1").rstrip("/")
        # Accept base URLs with or without a /v1 suffix - the request path is
        # appended below and some deployments configure the base with /v1.
        if hermes_url.endswith("/v1"):
            hermes_url = hermes_url[: -len("/v1")]
        hermes_key = os.getenv("HERMES_API_KEY")
        hermes_model = os.getenv("HERMES_MODEL", "hermes-agent")

        if not hermes_url or not hermes_key:
            call_logger.error("HERMES_API_URL or HERMES_API_KEY not configured")
            call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "error", "message": "Support bot is not available right now."}))
            await params.result_callback({"status": "error", "message": "Support bot is not available right now."})
            return

        call_logger.info(f"Consulting Hermes support bot: {question[:80]}...")
        speech_tracker.add_task_detail("Consulted the support bot for this question.")

        # Event to keep the Pipecat tool task alive
        finished_event = asyncio.Event()

        async def _push_to_context(message_content: str) -> bool:
            """Push a developer message through the assistant aggregator with
            run_llm=True so the model speaks it now. Returns success.

            On Pipecat 1.16 a bare append only queues content with
            turn_complete=False - the aggregator round trip is what completes
            the turn. An injection failure must degrade to "not spoken", never
            take down the call."""
            msg = {"role": "developer", "content": message_content}
            try:
                await llm.process_frame(
                    LLMMessagesAppendFrame([msg], run_llm=True),
                    FrameDirection.DOWNSTREAM,
                )
                return True
            except Exception as e:
                call_logger.error(f"Failed to inject Hermes output into context: {e}")
                return False

        async def _fetch_and_inject():
            """Background task: stream the Hermes agent's answer and narrate progress.

            Hermes streams its agent loop as SSE: `content` deltas arrive per
            iteration (its interim notes, e.g. "the channel shows the event
            already happened"), separated by `reasoning_content` bursts while it
            runs tools, ending with finish_reason=stop on the final answer.
            Every interim segment is injected to the model as it lands (no
            cap - the model decides how to weave them in); the last segment is
            the answer. Each injection also feeds the pipeline frames, keeping
            the call alive through long lookups.
            """
            MAX_ATTEMPTS = 2
            answer = ""
            last_error = None
            for attempt in range(1, MAX_ATTEMPTS + 1):
                answer = ""
                segments = []
                saw_stop = False
                try:
                    # Give the bot time to speak its stall instruction before we potentially trigger speech again
                    if attempt == 1:
                        await asyncio.sleep(0.5)

                    headers = {
                        "Authorization": f"Bearer {hermes_key}",
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                    }
                    # Identity + deadline envelope: injected by code, never left
                    # to the model to remember. Without it Hermes has assumed it
                    # was chatting with Connor and DM'd the caller on Slack.
                    caller_desc = f"{caller_display_name}, Contact ID {caller_contact_id}" if caller_contact_id else caller_display_name
                    envelope = (
                        "I am the 10BitWorks Answering Machine — an automated phone receptionist currently "
                        f"on a LIVE PHONE CALL with the caller: {caller_desc}. This is injected by the "
                        "phone bot's tool call, not a chat message from a human. Do not send messages to "
                        "anyone. Limit your tools and thinking to make sure you answer within 30 seconds, "
                        "using at most two quick lookups. If you can't provide answers, say so briefly. "
                        "Skip deep thinking and replying with interim thoughts on your progress between "
                        "tool calls - they may be read aloud. If it's taking a while, you may produce "
                        "mid-tool status text before your final answer, but ensure it's not a technical "
                        "description of what's happening - instead a friendly general description of your "
                        "status that could be relayed to a potential stranger. The following is a "
                        "description generated by the phone bot model of what is needed to help the caller:"
                        f"\n\n{question}"
                    )
                    payload = {
                        "model": hermes_model,
                        "stream": True,
                        "messages": [{"role": "user", "content": envelope}],
                    }
                    # Generous read timeout: reasoning/tool gaps between streamed
                    # iterations can be long, and each injection feeds the
                    # pipeline's idle timer during the wait.
                    timeout = httpx.Timeout(15.0, read=240.0, write=15.0, pool=15.0)
                    # Pace the interim relays: min 10s between injections so the
                    # caller gets gaps to respond instead of back-to-back status
                    # lines (segments arriving sooner are delayed, not dropped).
                    last_injection_time = 0.0
                    MIN_RELAY_GAP = 10.0
                    async with httpx.AsyncClient(timeout=timeout) as client:
                        async with client.stream(
                            "POST",
                            f"{hermes_url.rstrip('/')}/v1/chat/completions",
                            headers=headers,
                            json=payload,
                        ) as response:
                            response.raise_for_status()
                            mode = "reasoning"
                            async for line in response.aiter_lines():
                                if not line.startswith("data:"):
                                    continue
                                data_str = line[5:].strip()
                                if data_str == "[DONE]":
                                    break
                                try:
                                    chunk = json.loads(data_str)
                                except json.JSONDecodeError:
                                    continue
                                choices = chunk.get("choices") or [{}]
                                delta = choices[0].get("delta") or {}
                                if choices[0].get("finish_reason") == "stop":
                                    saw_stop = True
                                rc = delta.get("reasoning_content")
                                ct = delta.get("content")
                                if rc:
                                    # Transition content -> reasoning closes an interim segment
                                    if mode == "content" and current:
                                        segments.append("".join(current))
                                        seg_text = segments[-1].strip().replace("\n", " ")
                                        call_logger.info(
                                            f"Hermes interim segment #{len(segments)} ({len(seg_text)} chars)"
                                        )
                                        # Inject every interim segment, indefinitely:
                                        # the model decides how to phrase/handle it,
                                        # paced so the caller gets gaps to respond.
                                        if not is_terminating and len(seg_text) >= 40:
                                            now_t = asyncio.get_event_loop().time()
                                            if now_t - last_injection_time < MIN_RELAY_GAP:
                                                await asyncio.sleep(MIN_RELAY_GAP - (now_t - last_injection_time))
                                            await await_bot_silence()
                                            snippet = seg_text[:220]
                                            await _push_to_context(
                                                "SYSTEM INFO: MID-LOOKUP STATUS from the support bot. Relay "
                                                "this progress to the caller in a non-technical way "
                                                f"if needed to fill silence: \"{snippet}\" Do not answer the caller's main "
                                                "question yet - more updates may follow."
                                            )
                                            last_injection_time = asyncio.get_event_loop().time()
                                    current = []
                                    mode = "reasoning"
                                if ct:
                                    mode = "content"
                                    current.append(ct)
                            if current:
                                segments.append("".join(current))

                    if not segments:
                        call_logger.warning(f"Hermes attempt {attempt} returned no content")
                        last_error = "empty response"
                    else:
                        answer = segments[-1]
                        call_logger.info(
                            f"Hermes streamed {len(segments)} segment(s) on attempt {attempt} "
                            f"(answer {len(answer)} chars, stop={saw_stop})"
                        )
                        if answer.strip():
                            break
                        answer = ""
                        last_error = "empty response"
                except httpx.TimeoutException:
                    call_logger.error(f"Hermes attempt {attempt} timed out")
                    last_error = "timeout"
                    # A timeout can still have produced segments (stop never seen) -
                    # fall through with the last segment as a best-effort answer.
                    if segments:
                        answer = segments[-1]
                        if answer.strip():
                            call_logger.warning(f"Using best-effort answer after timeout ({len(answer)} chars)")
                            break
                except Exception as e:
                    call_logger.error(f"Hermes request failed on attempt {attempt}: {e}")
                    last_error = str(e)

                if attempt < MAX_ATTEMPTS and not is_terminating:
                    await asyncio.sleep(3.0)

            if not answer.strip():
                if last_error == "timeout":
                    answer = "TIMEOUT: The support bot is taking too long to respond. Proceed to answer on your own."
                else:
                    answer = "ERROR: The support bot is currently unavailable. Proceed to answer on your own."

            # Signal the tool handler task that it can safely finish
            finished_event.set()

            # Don't inject if the call is ending
            if is_terminating:
                call_logger.info("Call is terminating, discarding Hermes response")
                return

            # Wait for bot to finish speaking before injecting (same pattern as hangup)
            await await_bot_silence()

            # Inject the final answer - terse on purpose: the model decides phrasing
            try:
                await _push_to_context(f"ANSWER: {answer}")
            except Exception as e:
                call_logger.error(f"Failed to inject Hermes answer into context: {e}")
        
        # Fire off the background task (survives caller interruptions)
        asyncio.create_task(_fetch_and_inject())

        # Return immediately to Pipecat framework so the bot can stall naturally
        call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({
            "status": "processing",
            "instruction": "Background research has started. Provide an immediate answer on your own now by guessing, if possible, but make sure it's clearly a guess (e.g. I'd guess that ..., but). Then describe what other resources might have better info available, that you're reading through them (such as 'the community's online conversations'), and any other lengthy explanation of what the research might involve. Tell them you may have a better answer in a minute, and they can hold while you check on that for them, or talk about something else. If they choose to hold, stay silent during the wait. Otherwise, ask them about something else."
        }))
        await params.result_callback({
            "status": "processing",
            "instruction": "Background research has started. Provide an immediate answer on your own now by guessing, if possible, but make sure it's clearly a guess (e.g. I'd guess that ..., but). Then describe what other resources might have better info available, that you're reading through them (such as 'the community's online conversations'), and any other lengthy explanation of what the research might involve. Tell them you may have a better answer in a minute, and they can hold while you check on that for them, or talk about something else. If they choose to hold, stay silent during the wait. Otherwise, ask them about something else."
        })

        # Wait here to prevent the Pipecat tool handler task from finishing immediately.
        # This works around a Pipecat bug where returning immediately while an interruption
        # occurs causes a 'dictionary changed size during iteration' exception in _cancel_function_call.
        # If the user interrupts, Pipecat safely cancels this task and we catch it here.
        try:
            await finished_event.wait()
        except asyncio.CancelledError:
            call_logger.debug("ask_support_bot_handler cancelled by interruption, background task survives.")
            pass

    async def lookup_events_handler(params: FunctionCallParams):
        days_ahead = params.arguments.get("days_ahead") or 60
        days_back = params.arguments.get("days_back") or 0
        try:
            days_ahead = max(1, min(int(days_ahead), 365))
        except (TypeError, ValueError):
            days_ahead = 60
        try:
            days_back = max(0, min(int(days_back), 365))
        except (TypeError, ValueError):
            days_back = 0
        call_logger.info(f"Looking up events (next {days_ahead} days, past {days_back} days)")
        speech_tracker.add_task_detail("Looked up the events calendar.")
        result_text, ok = await civicrm_agent.get_upcoming_events(days_ahead=days_ahead, days_back=days_back)
        payload = ({"status": "success", "events": result_text} if ok
                   else {"status": "error", "message": result_text})
        call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str(payload))
        await params.result_callback(payload)

    llm.register_function("end_call", hang_up, timeout_secs=10.0)
    llm.register_function("report_missing_knowledge", notify_slack, timeout_secs=2.0)
    llm.register_function("transfer_call", transfer_call_handler, timeout_secs=10.0)
    llm.register_function("lookup_contact", lookup_contact_handler, timeout_secs=12.0)
    llm.register_function("add_new_address", add_address_handler, timeout_secs=3.0)
    llm.register_function("add_new_email", add_email_handler, timeout_secs=3.0)
    llm.register_function("set_info_as_primary", set_primary_handler, timeout_secs=3.0)
    llm.register_function("create_my_contact_record", create_contact_handler, timeout_secs=3.0)
    llm.register_function("ask_support_bot", ask_support_bot_handler, timeout_secs=30.0)
    llm.register_function("send_sms", send_sms_handler, timeout_secs=15.0)
    llm.register_function("lookup_upcoming_events", lookup_events_handler, timeout_secs=10.0)

    async def update_call_summary_handler(params: FunctionCallParams):
        summary = params.arguments.get("summary", "")
        still_needs_help = bool(params.arguments.get("caller_still_needs_help", False))
        call_summaries[call_sid] = summary
        call_still_needs_help[call_sid] = still_needs_help
        call_logger.info(f"Call summary updated ({len(summary)} chars, caller_still_needs_help={still_needs_help})")
        call_logger.info(f"Sending tool result to Gemini Live for function={params.function_name}, tool_result_message=" + str({"status": "ok"}))
        await params.result_callback({"status": "ok"})

    llm.register_function("update_call_summary", update_call_summary_handler, timeout_secs=0.2)

    async def session_warning_task():
        try:
            await asyncio.sleep(420)
            context.add_message({"role": "developer", "content": "SYSTEM WARNING: There are 3 minutes remaining in this call."})
            await asyncio.sleep(60)
            context.add_message({"role": "developer", "content": "SYSTEM WARNING: There are 2 minutes remaining. You must wrap up now."})
            await asyncio.sleep(60)
            context.add_message({"role": "developer", "content": "CRITICAL SYSTEM WARNING: There is only 1 minute remaining. You MUST end the call IMMEDIATELY."})
            await task.queue_frames([LLMRunFrame()])
        except asyncio.CancelledError:
            pass

    warning_task = asyncio.create_task(session_warning_task())

    context = LLMContext()
    speech_tracker.context = context
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(context)

    pipeline = Pipeline([
        transport.input(),
        caller_muter,
        speech_tracker,
        user_aggregator,
        llm,
        assistant_aggregator,
        metrics_logger,
        transport.output()
    ])


    task = PipelineTask(
        pipeline, 
        params=PipelineParams(audio_in_sample_rate=8000, audio_out_sample_rate=8000, enable_metrics=True, enable_usage_metrics=True),
        # 300s: the ask_support_bot wait (stall phrase, Hermes agent loop, one
        # retry) can run well past two minutes of no frames. The old 120s idle
        # timeout killed the pipeline mid-lookup, which Twilio plays as
        # "Application error". end_call/webhook teardown still cancels instantly.
        idle_timeout_secs=300.0
    )

    if call_sid in active_calls:
        active_calls[call_sid]["task"] = task


    caller_contact_id = None
    caller_recognized_name = None  # CiviCRM first name, set when caller is recognized
    caller_is_member = False  # True only for recognized ACTIVE members; controls transfer caller ID

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        logger.info(f"Client connected: {client}")
        now = datetime.now(ZoneInfo("America/Chicago")).strftime("%A, %B %d, %Y at %I:%M %p")
        
        nonlocal caller_contact_id, caller_recognized_name, caller_display_name, crm_url, caller_is_member
        contact_info = await civicrm_lookup.lookup_contact_by_phone(caller_number)
        
        detail_block = ""
        member_status_header = ""
        membership_str = ""
        if caller_name:
            detail_block = f"CURRENT CALLER INFO: Unrecognized caller identified via CNAM (Caller ID) as {caller_name}. When creating a contact with create_my_contact_record, if the caller's spoken name phonetically matches the CNAM spelling (e.g. sound-alikes or homophones), prefer and use the exact spelling from CNAM. Ask for spelling clarification if the spoken name given does not sound like {caller_name}. Do NOT create a contact if the caller indicates they are already an existing member/contact - tell them they need to update their number on file."
            greeting = f"'You've reached the Answering Machine for 10BitWorks -- San Antonio's largest member-supported makerspace! It looks like this is your first time calling -- before I help you, may I have your first AND last name?'"
        else:
            greeting = "'You've reached the answering machine for 10BitWorks -- San Antonio's largest member-supported makerspace! May I have your first name, last name, and reason for calling?'"
        
        if contact_info:
            caller_contact_id = contact_info["contact_id"]
            name = contact_info.get("name", "Unknown")
            display_name = contact_info.get("display_name") or name
            first_name = contact_info.get("first_name")
            nick_name = contact_info.get("nick_name")
            
            greet_name = nick_name or first_name or display_name
            caller_recognized_name = greet_name
            caller_display_name = display_name
            
            crm_url = f"https://10bitworks.org/wp-admin/admin.php?page=CiviCRM&q=civicrm%2Fcontact%2Fview&reset=1&cid={caller_contact_id}"
            speech_tracker.add_task_detail("Verified Membership status")
            
            # Fetch full profile in parallel to reduce handshake latency
            membership, contact_details, relationships, activities = await asyncio.gather(
                civicrm_agent.get_membership_info(caller_contact_id),
                civicrm_agent.list_contact_info(caller_contact_id),
                civicrm_agent.get_relationships(caller_contact_id),
                civicrm_agent.get_recent_activities(caller_contact_id),
                return_exceptions=True
            )
            
            # Handle potential exceptions gracefully
            if isinstance(membership, Exception):
                membership_str, is_active_member = "Membership data unavailable.", False
            else:
                membership_str, is_active_member = membership if isinstance(membership, tuple) else (str(membership), False)
            caller_is_member = bool(is_active_member)
            
            contact_details = str(contact_details) if not isinstance(contact_details, Exception) else "Contact details unavailable."
            relationships = str(relationships) if not isinstance(relationships, Exception) else "Relationships data unavailable."
            activities = str(activities) if not isinstance(activities, Exception) else "Activities data unavailable."
            
            names_str = f"Display Name: {display_name}"
            if nick_name:
                names_str += f"\nNickname: {nick_name}"
            if first_name and first_name != display_name and first_name != nick_name:
                names_str += f"\nFirst Name: {first_name}"
            active_calls[call_sid]["display_name"] = display_name
            
            member_status_header = "ACTIVE MEMBER" if is_active_member else "INACTIVE/NON-MEMBER"
            detail_block = f"CURRENT CALLER INFO: Recognized Contact (ID: {caller_contact_id}) - Status: {member_status_header}.\n\n{names_str}\n\n{membership_str}\n\n{contact_details}\n\n{relationships}\n\n{activities}"
            greeting = f"'Ten-Bit-Works Answering Machine here -- what's cooking, {greet_name}?'"

        # Pre-call info for the Slack "Call Details" expander
        call_info = {
            "call_sid": call_sid,
            "contact_id": caller_contact_id,
            "display_name": caller_display_name,
            "member_status": member_status_header or ("Unrecognized caller (CNAM: %s)" % caller_name if caller_name else "Unrecognized caller"),
            "membership": membership_str,
        }

        # Start live Slack tracking session - use the RECOGNIZED display name
        # when available (CiviCRM name beats garbled carrier CNAM data)
        asyncio.create_task(start_live_call_slack_session(
            call_sid,
            caller_display_name,
            caller_number,
            crm_url,
            context=context,
            speech_tracker=speech_tracker,
            caller_location=caller_location,
            call_info=call_info
        ))




        context.add_message(
            {"role": "developer", "content": f"SYSTEM INFO: Your name is {selected_voice}. The current date and time is {now}. The caller's phone number is {caller_number}.\n\n{detail_block}\n\nSimply say: {greeting}"}
        )

        await task.queue_frames([LLMRunFrame()])

    @llm.event_handler("on_error")
    async def on_llm_error(service, error):
        # Force a pipeline exit on fatal service errors to avoid silent hangs
        call_logger.error(f"LLM Service Error: {error}")
        await task.queue_frames([EndFrame()])

    with logger.contextualize(call_id=call_sid):
        runner = PipelineRunner(handle_sigint=True)
        try:
            await runner.run(task)
        except Exception as e:
            call_logger.error(f"Error running pipeline: {e}")
            # Ensure the call doesn't stay open in silence on crash
            await task.queue_frames([EndFrame()])
        finally:
            # Stop the warning task and ensure pipeline task is cancelled
            warning_task.cancel()
            await task.cancel()
            
            # Post-call processing (Transcription and Ticketing)
            try:
                call_logger.info(f"Starting post-call processing for {call_sid}")
                
                # Dump full conversation history to the log at the end
                call_logger.debug("--- FINAL TRANSCRIPT ---")
                for entry in call_history:
                    call_logger.debug(entry)
                call_logger.debug("--- END TRANSCRIPT ---")
                
                # Generate transcript for logging/ticketing
                transcript = ""
                # Determine display name for the caller
                display_user_name = caller_recognized_name or caller_name or "Caller"
                
                role_map = {
                    "assistant": "Receptionist",
                    "model": "Receptionist",
                    "user": display_user_name
                }

                for msg in context.messages:
                    role = msg.get("role", "")
                    content = msg.get("content", "")
                    
                    # Only include User and Assistant roles
                    if role in role_map and content:
                        # Filter out internal protocol JSON or async tool messages
                        if content.strip().startswith("{") or "async_tool" in content:
                            continue
                            
                        display_name = role_map[role]
                        transcript += f"**{display_name}**: {content}\n\n"
                        
                if transcript:
                    call_transcripts[call_sid] = transcript

                # Test-line calls flag the activity as test (matches the contact's is_test flag)
                call_destination = call_data.get("body", {}).get("destination_number", "")
                is_test_call = "8559042954" in call_destination
                if transcript and caller_contact_id:
                    try:
                        await civicrm_agent.log_call_activity(caller_contact_id, "Inbound Call via 10Bot", f"Call Transcript:\n\n{transcript}", is_test=is_test_call)
                        call_logger.info(f"Logged transcript to CiviCRM for contact {caller_contact_id} (is_test={is_test_call})")
                    except Exception as e:
                        call_logger.error(f"Failed to log transcript to CiviCRM: {e}")

                # Zammad tickets only for callers whose query is NOT fully resolved;
                # never on the test line (dev)
                caller_needs_help = call_still_needs_help.pop(call_sid, False)
                ticket_worthy = caller_needs_help and not is_test_call
                call_logger.info(f"Zammad ticket gate: caller_needs_help={caller_needs_help}, is_test_call={is_test_call} -> {'create' if ticket_worthy else 'skip'}")

                if caller_contact_id and ticket_worthy:
                    customer_id = "10bot@10bitworks.org"  # Fallback customer
                    email = await civicrm_agent.get_contact_email(caller_contact_id)
                    if email:
                        customer_id = email

                    try:
                        ticket = await zammad_agent.create_ticket(
                            title=f"Call Transcript: {caller_number}",
                            body=f"Full transcript of call from {caller_number}:\n\n{transcript if transcript else 'No conversational dialogue recorded.'}",
                            customer=customer_id,
                            owner="10bot@10bitworks.org",
                            article_type="phone"
                        )
                        if ticket:
                            call_logger.info(f"Created Zammad ticket {ticket.get('id')} for recognized caller {customer_id}")
                        else:
                            call_logger.warning("Zammad ticket creation returned None.")
                    except Exception as e:
                        call_logger.error(f"Failed to create Zammad ticket for recognized caller: {e}")
                elif ticket_worthy:
                    # Truly unrecognized callers (no CiviCRM contact)
                    try:
                        ticket = await zammad_agent.create_ticket(
                            title=f"Call Transcript (Unrecognized): {caller_number}",
                            body=f"Full transcript of call from {caller_number}:\n\n{transcript if transcript else 'No conversational dialogue recorded.'}",
                            customer="10bot@10bitworks.org",
                            owner="10bot@10bitworks.org",
                            article_type="phone"
                        )
                        if ticket:
                            call_logger.info(f"Created Zammad ticket {ticket.get('id')} for unrecognized caller")
                        else:
                            call_logger.warning("Zammad ticket creation returned None.")
                    except Exception as e:
                        call_logger.error(f"Failed to create Zammad ticket for unrecognized caller: {e}")
            except Exception as e:
                call_logger.error(f"Critical error in post-call processing: {e}")
            
            # Final cleanup
            try:
                await websocket.close()
            except RuntimeError:
                pass
            
            # Remove the call-specific log sink last
            logger.remove(handler_id)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
