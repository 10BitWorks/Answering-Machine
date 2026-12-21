import asyncio
from datetime import datetime
from pipecat.processors.frame_processor import FrameProcessor, FrameDirection
from pipecat.metrics.metrics import LLMUsageMetricsData
from pipecat.frames.frames import (
    Frame,
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    TranscriptionFrame,
    LLMContextFrame,
    LLMThoughtTextFrame,
    TextFrame,
    AudioRawFrame,
    MetricsFrame,
    TTSAudioRawFrame,
    TTSStoppedFrame,
    InterruptionFrame,
)
from loguru import logger

class SpeechTracker(FrameProcessor):
    """
    Custom Pipecat FrameProcessor for tracking user and bot speech events,
    VAD status, chronologically recording call history transcripts, and
    structuring turn tasks for real-time Slack updates.
    """
    def __init__(self, call_history: list = None, context = None, on_turn_update = None, call_logger = None):
        super().__init__()
        self.is_speaking = False
        self.first_utterance_finished = False
        self.call_history = call_history if call_history is not None else []
        self.context = context
        self.tasks = []  # List of turn dicts for Slack plan block schema
        self.on_turn_update = on_turn_update
        self.call_logger = call_logger
        self.current_task = None
        # Chronological tool/operator activity notes for the Slack expander's
        # Activity section. Kept separate from turns: attaching notes to turns
        # drifts when 3.8 transcription/context pairing lags.
        self.activity_log = []

    def add_task_detail(self, detail_text: str):
        """Records a tool/operator activity note with a timestamp for the Slack
        expander's Activity section. Chronological by nature - no turn
        attachment, so ordering is always correct."""
        if not detail_text:
            return
        ts = datetime.now().strftime("%H:%M:%S")
        self.activity_log.append(f"{ts} — {detail_text}")
        if self.call_logger:
            self.call_logger.info(f"[Activity] {detail_text}")

    def sync_from_context(self, context_messages: list):
        """
        Reconciles tasks list from LLM context messages to ensure turns
        are accurately captured even if standalone TranscriptionFrames are missing.
        """
        user_turns = []
        current_user_msg = None
        
        for msg in context_messages:
            role = msg.get("role")
            content = str(msg.get("content") or "").strip()
            
            # Skip system/developer messages and operator instructions
            if role == "developer" or content.startswith("SYSTEM INFO:") or content.startswith("INSTRUCTION:"):
                continue
                
            if role == "user":
                if current_user_msg:
                    user_turns.append(current_user_msg)
                current_user_msg = {
                    "title": content,
                    "output_text": "",
                    "details_text": "",
                    "status": "in_progress"
                }
            elif role == "assistant" and current_user_msg:
                current_user_msg["output_text"] = content
                current_user_msg["status"] = "complete"
                user_turns.append(current_user_msg)
                current_user_msg = None
                
        if current_user_msg:
            user_turns.append(current_user_msg)

        if not user_turns:
            return

        # Update tasks while preserving task_ids, details_text, and any bot
        # output captured from transcription events. The context rebuild runs
        # on every frame and the assistant message may not have landed in the
        # context yet - without the output fallback, a rebuild WIPES bot lines
        # that were captured earlier (missing agent lines in the Slack
        # transcript dropdown).
        new_tasks = []
        for idx, turn in enumerate(user_turns, 1):
            task_id = f"task_{idx}"
            existing_detail = ""
            existing_status = ""
            existing_output = ""
            if idx - 1 < len(self.tasks):
                existing_detail = self.tasks[idx - 1].get("details_text", "")
                existing_status = self.tasks[idx - 1].get("status", "")
                existing_output = self.tasks[idx - 1].get("output_text", "")

            new_task = {
                "task_id": task_id,
                "title": turn["title"],
                "status": turn["status"],
                "output_text": turn["output_text"] or existing_output,
                "details_text": existing_detail or turn["details_text"]
            }
            new_tasks.append(new_task)
            
            # If a turn just became complete, log its output and add to the flat call_history
            if turn["status"] == "complete" and existing_status != "complete" and turn["output_text"]:
                if self.call_logger:
                    self.call_logger.info(f"[Transcription:bot] [{turn['output_text']}]")
                self.call_history.append(f"[Bot] {turn['output_text']}")
            
        self.tasks = new_tasks
        if self.tasks:
            self.current_task = self.tasks[-1]

    async def _trigger_update(self):
        if self.on_turn_update:
            try:
                res = self.on_turn_update(self.tasks)
                if asyncio.iscoroutine(res):
                    await res
            except Exception as e:
                pass

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        
        # Continuously sync from context if context reference exists
        if self.context and hasattr(self.context, "messages"):
            old_task_count = len(self.tasks)
            self.sync_from_context(self.context.messages)
            if len(self.tasks) != old_task_count:
                await self._trigger_update()

        if isinstance(frame, BotStartedSpeakingFrame):
            self.is_speaking = True
            if self.call_logger:
                self.call_logger.info("Bot started speaking")
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self.is_speaking = False
            self.first_utterance_finished = True
            if self.call_logger:
                self.call_logger.info("Bot stopped speaking")
            if self.current_task and self.current_task.get("status") == "in_progress":
                self.current_task["status"] = "complete"
                await self._trigger_update()
        elif isinstance(frame, TranscriptionFrame):
            text = (frame.text or "").strip()
            if text:
                if frame.user_id == "user":
                    self.call_history.append(f"[User] {text}")
                    if self.call_logger:
                        self.call_logger.info(f"[Transcription:user] [{text}]")
                    task_id = f"task_{len(self.tasks) + 1}"
                    self.current_task = {
                        "task_id": task_id,
                        "title": text,
                        "status": "in_progress",
                        "output_text": "",
                        "details_text": ""
                    }
                    self.tasks.append(self.current_task)
                    await self._trigger_update()
                else:
                    self.call_history.append(f"[Bot] {text}")
                    if self.call_logger:
                        self.call_logger.info(f"[Transcription:bot] [{text}]")
                    if self.current_task:
                        self.current_task["output_text"] = text
                        await self._trigger_update()
        elif isinstance(frame, TextFrame):
            text = (frame.text or "").strip()
            if text and self.current_task:
                self.current_task["output_text"] = text
                await self._trigger_update()
        elif isinstance(frame, LLMContextFrame):
            if frame.context and frame.context.messages:
                self.sync_from_context(frame.context.messages)
                await self._trigger_update()

        await self.push_frame(frame, direction)


class MetricsLogger(FrameProcessor):
    """
    Custom Pipecat FrameProcessor for extracting and logging token usage metrics
    natively, and accumulating them for per-call AI cost accounting.
    """
    # Gemini 3.8 Live pricing estimate (USD). Google publishes audio rates per
    # minute ($0.005/min input, $0.018/min output); Gemini audio is tokenized
    # at ~25 tokens/second. Text token rates are estimates for the flash tier.
    AUDIO_IN_PER_MIN = 0.005
    AUDIO_OUT_PER_MIN = 0.018
    AUDIO_TOKENS_PER_SEC = 25
    TEXT_IN_PER_MTOK = 0.15
    TEXT_OUT_PER_MTOK = 0.60

    def __init__(self, call_logger):
        super().__init__()
        self.call_logger = call_logger
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.input_audio_tokens = 0
        self.output_audio_tokens = 0

    def ai_cost_estimate(self):
        """Estimated Gemini cost for the whole call, or None if no usage seen."""
        if not (self.prompt_tokens or self.completion_tokens):
            return None
        in_min = self.input_audio_tokens / self.AUDIO_TOKENS_PER_SEC / 60
        out_min = self.output_audio_tokens / self.AUDIO_TOKENS_PER_SEC / 60
        text_in = max(0, self.prompt_tokens - self.input_audio_tokens)
        text_out = max(0, self.completion_tokens - self.output_audio_tokens)
        cost = (
            in_min * self.AUDIO_IN_PER_MIN
            + out_min * self.AUDIO_OUT_PER_MIN
            + text_in / 1e6 * self.TEXT_IN_PER_MTOK
            + text_out / 1e6 * self.TEXT_OUT_PER_MTOK
        )
        return f"${cost:.3f}"

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMThoughtTextFrame):
            # Thinking-model audit trail: log the model's background reasoning
            # summaries as they stream (requires include_thoughts in the
            # thinking config). Thoughts are fully-formed text, not chunks.
            if self.call_logger:
                self.call_logger.info(f"[Thought] [{frame.text.strip()[:300]}]")
        if isinstance(frame, MetricsFrame):
            for data in frame.data:
                if isinstance(data, LLMUsageMetricsData):
                    usage = data.value
                    self.prompt_tokens += usage.prompt_tokens
                    self.completion_tokens += usage.completion_tokens
                    self.input_audio_tokens += usage.input_audio_tokens or 0
                    self.output_audio_tokens += usage.output_audio_tokens or 0
            if self.call_logger:
                # Stringify the frame data naturally
                self.call_logger.info(f"Metrics: {frame}")
        await self.push_frame(frame, direction)


class CallerMuter(FrameProcessor):
    """
    Custom Pipecat FrameProcessor for muting incoming caller audio
    until the bot completes its initial greeting utterance.
    """
    def __init__(self, tracker: SpeechTracker):
        super().__init__()
        self.tracker = tracker

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        # Mute caller audio until the bot finishes its first utterance
        if not self.tracker.first_utterance_finished and isinstance(frame, AudioRawFrame) and direction == FrameDirection.DOWNSTREAM:
            return  # Drop caller audio
        await self.push_frame(frame, direction)


