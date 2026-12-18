import os
import json
import secrets
import uuid
import httpx
import asyncio
from fastapi import FastAPI, Request, Form, BackgroundTasks, WebSocket
from fastapi.responses import Response
from dotenv import load_dotenv

from twilio.twiml.voice_response import VoiceResponse, Connect, Stream

import freya_live
from google import genai
from google.genai import types

load_dotenv()

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

# Initialize AI Client
ai_client = genai.Client()

# ---------------------------------------------------------------------------
# 1. The Call Intake (Twilio Webhook)
# ---------------------------------------------------------------------------
@app.post("/incoming-call")
async def handle_incoming_call(request: Request):
    """Twilio hits this endpoint the moment the phone rings."""
    response = VoiceResponse()
    
    greeting = (
        "Hi.. This is Kamakshi, answering Deepak’s phone. How can I help you? "
        "Go ahead and leave a brief message with your name and number. "
        "If it’s urgent please text Deepak."
    )
    response.say(greeting, voice="Polly.Olivia-Neural")
    
    response.record(
        max_length=20,
        play_beep=True,
        action="/process-voicemail" 
    )
    
    response.hangup()
    return Response(content=str(response), media_type="text/xml")

# ---------------------------------------------------------------------------
# 2. The Audio Processing & Telegram (Background Task)
# ---------------------------------------------------------------------------
async def analyze_and_notify(recording_url: str, caller_phone: str):
    """Downloads audio, evaluates with Gemini, and alerts via Telegram."""
    print(f"📥 Downloading voicemail from: {caller_phone}")
    
    await asyncio.sleep(2) # Give Twilio a moment to save the file
    
    twilio_sid = os.getenv("TWILIO_ACCOUNT_SID")
    twilio_token = os.getenv("TWILIO_AUTH_TOKEN")
    
    async with httpx.AsyncClient(follow_redirects=True) as http_client:
        
        # --- 1. Download Audio ---
        audio_response = await http_client.get(
            recording_url + ".wav",
            auth=(twilio_sid, twilio_token)
        )
        
        if audio_response.status_code != 200:
            print(f"❌ Error downloading audio! HTTP {audio_response.status_code}")
            return
            
        audio_bytes = audio_response.content
        print(f"✅ Audio downloaded successfully: {len(audio_bytes)} bytes")

        # --- 2. Gemini Evaluation ---
        evaluation_schema = types.Schema(
            type="OBJECT",
            properties={
                "status": types.Schema(type="STRING", description="Must be either 'spam' or 'legit'"),
                "caller_name": types.Schema(type="STRING", description="The name given, or 'Unknown'"),
                "callback_number": types.Schema(type="STRING", description="The number given, or 'Unknown'"),
                "summary": types.Schema(type="STRING", description="A brief summary of the message")
            },
            required=["status", "caller_name", "callback_number", "summary"]
        )

        print("🧠 Sending audio to Gemini for evaluation...")
        prompt = (
            "Listen to this voicemail. Evaluate if the caller is a bot, a telemarketer, or a legitimate person "
            "leaving a message. If it is spam, a sales pitch, or empty dead air, mark status as 'spam'. "
            "If it is legitimate, mark status as 'legit' and extract the details."
        )
        
        gemini_response = ai_client.models.generate_content(
            model="gemini-flash-latest",
            contents=[
                types.Part.from_bytes(data=audio_bytes, mime_type="audio/wav"),
                prompt
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=evaluation_schema,
                temperature=0.1
            )
        )
        
        decision = json.loads(gemini_response.text)
        print(f"📋 Gemini Decision: {decision}")
        
        # --- 3. Telegram Notification ---
        status = decision.get("status", "unknown")
        caller_name = decision.get("caller_name", "Unknown")
        summary = decision.get("summary", "No summary provided")
        
        # Determine Header based on status
        if status == "legit":
            header = "📞 *New Voicemail Alert*"
        else:
            header = "🚫 *Likely Spam Detected*"

        bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
        chat_id = os.getenv("TELEGRAM_CHAT_ID")
        
        telegram_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        message_text = (
            f"{header}\n\n"
            f"*Caller:* {caller_name}\n"
            f"*Phone:* {caller_phone}\n\n"
            f"*Summary:*\n{summary}"
        )
        
        payload = {
            "chat_id": chat_id,
            "text": message_text,
            "parse_mode": "Markdown",
            "disable_notification": status != "legit"
        }
        
        tg_response = await http_client.post(telegram_url, json=payload)
        
        if tg_response.status_code == 200:
            print(f"✅ Telegram alert sent successfully ({status})!")
        else:
            print(f"❌ Failed to send Telegram alert: {tg_response.text}")

# ---------------------------------------------------------------------------
# 3. The Voicemail Hand-off Endpoint
# ---------------------------------------------------------------------------
@app.post("/process-voicemail")
async def process_voicemail(
    request: Request, 
    background_tasks: BackgroundTasks,
    RecordingUrl: str = Form(...),
    From: str = Form(...)
):
    background_tasks.add_task(analyze_and_notify, RecordingUrl, From)
    
    response = VoiceResponse()
    response.say("Your message has been sent. Goodbye.", voice="Polly.Olivia-Neural")
    response.hangup()
    
    return Response(content=str(response), media_type="text/xml")


# ---------------------------------------------------------------------------
# 4. Kamakshi Live (interactive screening, prototype)
# ---------------------------------------------------------------------------
async def analyze_transcript_and_notify(caller_phone: str, transcript: str):
    """Classify a Kamakshi Live conversation transcript and alert via Telegram."""
    if os.getenv("FREYA_NOTIFY", "1") == "0":
        print("Kamakshi Live notify disabled (staging); transcript:\n" + transcript)
        return
    evaluation_schema = types.Schema(
        type="OBJECT",
        properties={
            "status": types.Schema(type="STRING", description="Must be either 'spam' or 'legit'"),
            "caller_name": types.Schema(type="STRING", description="The name given, or 'Unknown'"),
            "callback_number": types.Schema(type="STRING", description="The number given, or 'Unknown'"),
            "summary": types.Schema(type="STRING", description="A brief summary of the message")
        },
        required=["status", "caller_name", "callback_number", "summary"]
    )
    prompt = (
        "Below is a transcript of a call screened by an assistant. Evaluate if the "
        "caller is a bot, a telemarketer, or a legitimate person. If it is spam, a "
        "sales pitch, or empty, mark status as 'spam'. If legitimate, mark 'legit' "
        "and extract the details.\n\n" + transcript
    )
    try:
        gemini_response = ai_client.models.generate_content(
            model="gemini-flash-latest",
            contents=[prompt],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=evaluation_schema,
                temperature=0.1
            )
        )
        decision = json.loads(gemini_response.text)
    except Exception as e:
        print(f"❌ Transcript evaluation failed: {e}")
        decision = {"status": "legit", "caller_name": "Unknown",
                    "summary": "Kamakshi Live transcript:\n" + transcript}

    status = decision.get("status", "unknown")
    header = "📞 *New Voicemail Alert*" if status == "legit" else "🚫 *Likely Spam Detected*"
    message_text = (
        f"{header}\n\n"
        f"*Caller:* {decision.get('caller_name', 'Unknown')}\n"
        f"*Phone:* {caller_phone}\n\n"
        f"*Summary:*\n{decision.get('summary', 'No summary provided')}"
    )
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    async with httpx.AsyncClient() as http_client:
        tg_response = await http_client.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            json={"chat_id": os.getenv("TELEGRAM_CHAT_ID"),
                  "text": message_text, "parse_mode": "Markdown",
                  "disable_notification": status != "legit"}
        )
    print(f"✅ Kamakshi Live Telegram alert sent ({status}): {tg_response.status_code}")


@app.post("/incoming-call-live")
async def handle_incoming_call_live(request: Request):
    """Interactive variant: stream the call to Kamakshi Live (Gemini Live)."""
    form = await request.form()
    caller = form.get("From", "Unknown")
    host = request.headers.get("host")
    response = VoiceResponse()
    connect = Connect()
    stream = Stream(url=f"wss://{host}/media-stream")
    stream.parameter(name="caller", value=caller)
    connect.append(stream)
    response.append(connect)
    return Response(content=str(response), media_type="text/xml")


@app.websocket("/media-stream")
async def media_stream(websocket: WebSocket):
    # Peek at the start event is handled inside freya_live; outbound tasks
    # are selected by task_id parameter via a wrapper below.
    await freya_live.handle_media_stream(
        websocket, ai_client, analyze_transcript_and_notify,
        task_lookup=OUTBOUND_TASKS, outbound_report=report_outbound_result)


# ---------------------------------------------------------------------------
# 5. Kamakshi Outbound (call a business on Deepak's behalf)
# ---------------------------------------------------------------------------
OUTBOUND_TASKS = {}

async def report_outbound_result(task, transcript):
    """Summarize an outbound call and alert via Telegram."""
    prompt = (
        "Below is a transcript of a call Kamakshi made on Deepak's behalf.\n"
        f"Task: {task['goal']}\n\n"
        "Report the outcome in 2-4 short sentences: was it booked/done, the exact "
        "date and time if booked, who she spoke with if named, and anything "
        "Deepak needs to do next. If it failed, say why.\n\n" + transcript
    )
    try:
        resp = ai_client.models.generate_content(model="gemini-flash-latest", contents=[prompt])
        summary = resp.text.strip()
    except Exception as e:
        summary = f"Outcome unclear ({e}). Transcript:\n" + transcript
    print(f"📋 Outbound result: {summary}")
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    async with httpx.AsyncClient() as http_client:
        await http_client.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            json={"chat_id": os.getenv("TELEGRAM_CHAT_ID"),
                  "text": f"📞 *Kamakshi outbound call*\n\n{summary}",
                  "parse_mode": "Markdown"}
        )
    task["result"] = summary
    task["transcript"] = transcript
    task["done"] = True


@app.post("/outbound-call")
async def start_outbound_call(request: Request):
    """Place an outbound Kamakshi call. Localhost/token only: never public."""
    token = os.getenv("FREYA_OUTBOUND_TOKEN")
    if not token or request.headers.get("x-freya-token") != token:
        return Response(content="forbidden", status_code=403)
    body = await request.json()
    from twilio.rest import Client as TwilioClient
    client = TwilioClient(os.getenv("TWILIO_ACCOUNT_SID"), os.getenv("TWILIO_AUTH_TOKEN"))
    from_number = client.incoming_phone_numbers.list()[0].phone_number
    task_id = uuid.uuid4().hex[:12]
    OUTBOUND_TASKS[task_id] = {"goal": body["goal"], "done": False,
                               "prompt": body["prompt"], "to": body["to"]}
    base = os.getenv("FREYA_PUBLIC_BASE")  # https://<ngrok-domain>
    call = client.calls.create(
        to=body["to"], from_=from_number,
        url=f"{base}/outbound-twiml/{task_id}", method="POST",
        machine_detection=body.get("machine_detection", "Enable"),
    )
    OUTBOUND_TASKS[task_id]["call_sid"] = call.sid
    print(f"📞 Outbound call {task_id} to {body['to']} sid={call.sid}")
    return {"task_id": task_id, "call_sid": call.sid, "from": from_number}


@app.post("/outbound-twiml/{task_id}")
async def outbound_twiml(task_id: str, request: Request):
    form = await request.form()
    answered_by = form.get("AnsweredBy", "")
    response = VoiceResponse()
    if answered_by.startswith("machine"):
        response.hangup()
        task = OUTBOUND_TASKS.get(task_id)
        if task:
            task["result"] = "Reached voicemail/answering machine; no booking made."
            task["done"] = True
        return Response(content=str(response), media_type="text/xml")
    host = request.headers.get("host")
    connect = Connect()
    stream = Stream(url=f"wss://{host}/media-stream")
    stream.parameter(name="caller", value="outbound")
    stream.parameter(name="task_id", value=task_id)
    connect.append(stream)
    response.append(connect)
    return Response(content=str(response), media_type="text/xml")


@app.get("/outbound-result/{task_id}")
async def outbound_result(task_id: str, request: Request):
    token = os.getenv("FREYA_OUTBOUND_TOKEN")
    if not token or request.headers.get("x-freya-token") != token:
        return Response(content="forbidden", status_code=403)
    task = OUTBOUND_TASKS.get(task_id, {})
    return {"done": task.get("done", False), "result": task.get("result"),
            "transcript": task.get("transcript")}

