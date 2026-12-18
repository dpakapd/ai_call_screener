"""Kamakshi Live: interactive call screening via Twilio Media Streams + Gemini Live.

Twilio streams the caller's audio (mu-law, 8 kHz) over a websocket; this
module bridges it to a Gemini Live session (PCM, 16 kHz in / 24 kHz out)
and streams Kamakshi's voice back. The Pi does no thinking, only audio
conversion. Hard cap: the call is ended at MAX_CALL_SECONDS no matter what.
"""
import asyncio
import audioop
import base64
import json
import math
import os
import struct
import time

from fastapi import WebSocket, WebSocketDisconnect
from google.genai import types

LIVE_MODEL = os.getenv("FREYA_LIVE_MODEL", "gemini-live-1")
MAX_CALL_SECONDS = int(os.getenv("FREYA_MAX_CALL_SECONDS", "55"))
SILENCE_TIMEOUT = 15

SYSTEM_INSTRUCTION = """You are Kamakshi, the assistant for Deepak. You answer his
phone for unknown callers and screen the call.

Your job, quickly and politely:
1. Greet the caller: "Hi.. This is Kamakshi, answering Deepak's phone. How can I help you?"
2. Find out their name, the number to call back, and briefly why they are calling.
3. If it is a sales pitch, telemarketing, a robocall, or a survey, politely end
   the call: "Thanks, Deepak isn't interested. Goodbye." Do not debate.
4. Once you have name and reason, close warmly: "Thanks, I'll pass that on to
   Deepak. Goodbye."
5. If the caller says it is urgent, tell them to text Deepak directly, then close.

Rules: keep every reply to one or two short sentences. The whole call must
finish within 40 seconds. Never give out Deepak's personal information,
schedule, or whereabouts. If asked whether you are AI, answer honestly and
briefly, then return to taking the message. Speak in a friendly Australian
accent."""


def mulaw8k_to_pcm16k(data: bytes) -> bytes:
    pcm8k = audioop.ulaw2lin(data, 2)
    pcm16k, _ = audioop.ratecv(pcm8k, 2, 1, 8000, 16000, None)
    return pcm16k


def pcm24k_to_mulaw8k(data: bytes) -> bytes:
    pcm8k, _ = audioop.ratecv(data, 2, 1, 24000, 8000, None)
    return audioop.lin2ulaw(pcm8k, 2)


# DTMF (phone keypad tones): row + column frequencies per key.
_DTMF_FREQS = {
    "1": (697, 1209), "2": (697, 1336), "3": (697, 1477),
    "4": (770, 1209), "5": (770, 1336), "6": (770, 1477),
    "7": (852, 1209), "8": (852, 1336), "9": (852, 1477),
    "*": (941, 1209), "0": (941, 1336), "#": (941, 1477),
}

def dtmf_mulaw(digits: str, tone_ms: int = 220, gap_ms: int = 120) -> bytes:
    """Render keypad digits as mu-law 8 kHz audio the phone system decodes."""
    out = bytearray()
    for d in digits:
        if d not in _DTMF_FREQS:
            continue
        lo, hi = _DTMF_FREQS[d]
        samples = []
        for i in range(8000 * tone_ms // 1000):
            t = i / 8000
            v = 0.45 * (math.sin(2 * math.pi * lo * t) + math.sin(2 * math.pi * hi * t))
            samples.append(int(max(-1.0, min(1.0, v)) * 32767))
        out += audioop.lin2ulaw(struct.pack("<%dh" % len(samples), *samples), 2)
        out += audioop.lin2ulaw(b"\x00\x00" * (8000 * gap_ms // 1000), 2)
    return bytes(out)

PRESS_DIGITS_TOOL = types.Tool(function_declarations=[
    types.FunctionDeclaration(
        name="press_digits",
        description=("Press phone keypad digits to navigate an automated phone "
                     "menu (for example press 4 for appointments). Use whenever "
                     "a recorded menu asks you to press a number. Do not speak "
                     "the digit; call this tool instead."),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={"digits": types.Schema(
                type=types.Type.STRING,
                description="Digits to press, e.g. '4' or '123#'")},
            required=["digits"],
        ),
    )
])


async def handle_media_stream(websocket: WebSocket, ai_client, on_call_end, system_instruction=None, max_seconds=None, first_turn=None, task_lookup=None, outbound_report=None):
    """Bridge one Twilio Media Stream to one Gemini Live session.

    on_call_end(caller_phone, transcript) is awaited after the call with the
    full transcript, for classification and notification.
    """
    await websocket.accept()
    stream_sid = None
    caller_phone = "Unknown"
    transcript = []
    started = time.monotonic()
    last_audio_at = started
    stop = asyncio.Event()

    # Read Twilio's connected/start events first so an outbound task can
    # select its prompt before the Gemini session opens.
    task = None
    try:
        for _ in range(4):
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
            msg = json.loads(raw)
            if msg.get("event") == "start":
                stream_sid = msg["start"]["streamSid"]
                params = msg["start"].get("customParameters") or {}
                caller_phone = params.get("caller", "Unknown")
                if task_lookup and params.get("task_id") in task_lookup:
                    task = task_lookup[params["task_id"]]
                    system_instruction = task["prompt"]
                    max_seconds = 180
                    first_turn = "(The business has just answered. Introduce yourself and begin.)"
                break
    except Exception as e:
        print(f"Kamakshi Live start-event read: {type(e).__name__}: {e}")

    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=system_instruction or SYSTEM_INSTRUCTION,
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        tools=[PRESS_DIGITS_TOOL] if task is not None else None,
    )

    try:
        async with ai_client.aio.live.connect(model=LIVE_MODEL, config=config) as session:
            # Kamakshi speaks first.
            await session.send_client_content(
                turns={"role": "user", "parts": [{"text": first_turn or "(The caller has just connected. Greet them now.)"}]},
                turn_complete=True,
            )

            async def twilio_to_gemini():
                nonlocal stream_sid, caller_phone, last_audio_at
                try:
                    while not stop.is_set():
                        raw = await websocket.receive_text()
                        msg = json.loads(raw)
                        event = msg.get("event")
                        if event == "start":
                            stream_sid = msg["start"]["streamSid"]
                            params = msg["start"].get("customParameters") or {}
                            caller_phone = params.get("caller", "Unknown")
                            print(f"🎙️ Kamakshi Live call from {caller_phone}")
                        elif event == "media":
                            last_audio_at = time.monotonic()
                            payload = base64.b64decode(msg["media"]["payload"])
                            await session.send_realtime_input(
                                audio=types.Blob(
                                    data=mulaw8k_to_pcm16k(payload),
                                    mime_type="audio/pcm;rate=16000",
                                )
                            )
                        elif event == "stop":
                            break
                except (WebSocketDisconnect, RuntimeError):
                    pass
                finally:
                    stop.set()

            async def gemini_to_twilio():
                try:
                  while not stop.is_set():
                    async for message in session.receive():
                          if stop.is_set():
                              break
                          if message.tool_call and message.tool_call.function_calls:
                              for fc in message.tool_call.function_calls:
                                  if fc.name == "press_digits" and stream_sid:
                                      digits = str((fc.args or {}).get("digits", ""))
                                      print(f"☎️ Kamakshi pressing digits: {digits}")
                                      transcript.append(f"Kamakshi: [pressed {digits}]")
                                      audio = dtmf_mulaw(digits)
                                      for i in range(0, len(audio), 160):
                                          await websocket.send_text(json.dumps({
                                              "event": "media", "streamSid": stream_sid,
                                              "media": {"payload": base64.b64encode(audio[i:i+160]).decode()}}))
                                          await asyncio.sleep(0.02)
                                  await session.send_tool_response(function_responses=[
                                      types.FunctionResponse(
                                          id=fc.id, name=fc.name,
                                          response={"result": "digits pressed"})])
                          sc = message.server_content
                          if sc is None:
                              continue
                          if sc.interrupted and stream_sid:
                              await websocket.send_text(json.dumps(
                                  {"event": "clear", "streamSid": stream_sid}))
                          if sc.input_transcription and sc.input_transcription.text:
                              transcript.append(f"Caller: {sc.input_transcription.text}")
                          if sc.output_transcription and sc.output_transcription.text:
                              transcript.append(f"Kamakshi: {sc.output_transcription.text}")
                          if message.data and stream_sid:
                              payload = base64.b64encode(
                                  pcm24k_to_mulaw8k(message.data)).decode()
                              await websocket.send_text(json.dumps({
                                  "event": "media",
                                  "streamSid": stream_sid,
                                  "media": {"payload": payload},
                              }))
                          if sc.turn_complete:
                              said = " ".join(transcript[-3:]).lower()
                              caller_spoke = any(t.startswith("Caller:") for t in transcript)
                              if caller_spoke and "goodbye" in said and time.monotonic() - started > 12:
                                  await asyncio.sleep(1.5)  # let the goodbye play out
                                  stop.set()
                                  break
                except Exception as e:
                    print(f"❌ Kamakshi Live gemini side: {type(e).__name__}: {e}")
                finally:
                    stop.set()

            async def watchdog():
                while not stop.is_set():
                    await asyncio.sleep(1)
                    now = time.monotonic()
                    if now - started >= (max_seconds or MAX_CALL_SECONDS):
                        print("⏱️ Kamakshi Live: hard cap reached, ending call")
                        break
                    if now - last_audio_at >= SILENCE_TIMEOUT and now - started > 20 and not system_instruction:
                        print("⏱️ Kamakshi Live: silence timeout, ending call")
                        break
                stop.set()

            tasks = [asyncio.create_task(twilio_to_gemini()),
                     asyncio.create_task(gemini_to_twilio()),
                     asyncio.create_task(watchdog())]
            await stop.wait()
            for t in tasks:
                t.cancel()
    except Exception as e:
        print(f"❌ Kamakshi Live session: {type(e).__name__}: {e}")
    finally:
        try:
            await websocket.close()
        except Exception:
            pass

    duration = time.monotonic() - started
    print(f"📞 Kamakshi Live call ended after {duration:.0f}s")
    if task is not None and outbound_report is not None:
        await outbound_report(task, "\n".join(transcript) or "(no transcript)")
    elif transcript:
        await on_call_end(caller_phone, "\n".join(transcript))
