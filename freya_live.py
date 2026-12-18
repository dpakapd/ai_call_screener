"""Freya Live: interactive call screening via Twilio Media Streams + Gemini Live.

Twilio streams the caller's audio (mu-law, 8 kHz) over a websocket; this
module bridges it to a Gemini Live session (PCM, 16 kHz in / 24 kHz out)
and streams Freya's voice back. The Pi does no thinking, only audio
conversion. Hard cap: the call is ended at MAX_CALL_SECONDS no matter what.
"""
import asyncio
import audioop
import base64
import json
import os
import time

from fastapi import WebSocket, WebSocketDisconnect
from google.genai import types

LIVE_MODEL = os.getenv("FREYA_LIVE_MODEL", "gemini-live-1")
MAX_CALL_SECONDS = int(os.getenv("FREYA_MAX_CALL_SECONDS", "55"))
SILENCE_TIMEOUT = 15

SYSTEM_INSTRUCTION = """You are Freya, the assistant for Deepak. You answer his
phone for unknown callers and screen the call.

Your job, quickly and politely:
1. Greet the caller: "Hi.. This is Freya, answering Deepak's phone. How can I help you?"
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


async def handle_media_stream(websocket: WebSocket, ai_client, on_call_end):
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

    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=SYSTEM_INSTRUCTION,
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
    )

    try:
        async with ai_client.aio.live.connect(model=LIVE_MODEL, config=config) as session:
            # Freya speaks first.
            await session.send_client_content(
                turns={"role": "user", "parts": [{"text": "(The caller has just connected. Greet them now.)"}]},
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
                            print(f"🎙️ Freya Live call from {caller_phone}")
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
                          sc = message.server_content
                          if sc is None:
                              continue
                          if sc.interrupted and stream_sid:
                              await websocket.send_text(json.dumps(
                                  {"event": "clear", "streamSid": stream_sid}))
                          if sc.input_transcription and sc.input_transcription.text:
                              transcript.append(f"Caller: {sc.input_transcription.text}")
                          if sc.output_transcription and sc.output_transcription.text:
                              transcript.append(f"Freya: {sc.output_transcription.text}")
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
                    print(f"❌ Freya Live gemini side: {type(e).__name__}: {e}")
                finally:
                    stop.set()

            async def watchdog():
                while not stop.is_set():
                    await asyncio.sleep(1)
                    now = time.monotonic()
                    if now - started >= MAX_CALL_SECONDS:
                        print("⏱️ Freya Live: hard cap reached, ending call")
                        break
                    if now - last_audio_at >= SILENCE_TIMEOUT and now - started > 20:
                        print("⏱️ Freya Live: silence timeout, ending call")
                        break
                stop.set()

            tasks = [asyncio.create_task(twilio_to_gemini()),
                     asyncio.create_task(gemini_to_twilio()),
                     asyncio.create_task(watchdog())]
            await stop.wait()
            for t in tasks:
                t.cancel()
    except Exception as e:
        print(f"❌ Freya Live session: {type(e).__name__}: {e}")
    finally:
        try:
            await websocket.close()
        except Exception:
            pass

    duration = time.monotonic() - started
    print(f"📞 Freya Live call ended after {duration:.0f}s")
    if transcript:
        await on_call_end(caller_phone, "\n".join(transcript))
