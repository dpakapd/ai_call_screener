# Building an AI Call Screener

An AI assistant to screen calls from unknown numbers.

What started as a simple call to a mortgage agent to check for current rates turned into a deluge of calls from unknown numbers flooding my phone every 5 minutes. Some of these calls were bots asking if I am looking to refinance, and some were excited sales representatives trying to tell me why *I MUST ACT NOW* to secure a new mortgage. After the first hour I stopped answering calls from unknown numbers, yet the phone didn't stop ringing.

In doing so, I missed a call from my son's doctor about his upcoming appointment, as well as from his swim school about a change in schedule. This got me thinking — is it possible to use an AI assistant to filter through the calls and voicemails, and send me a summary of which calls are important and which aren't?

It is. I got it done using Twilio and Gemini, running on a Raspberry Pi Zero 2 W at home. I wrote up the original build in Towards AI: [Building an AI Call Screener](https://pub.towardsai.net/building-an-ai-call-screener-c2391a1f73a7). This repository is the code as it runs today, and [REPORT.md](REPORT.md) explains in detail how it works and what has changed since the article.

## How it works

1. My phone forwards calls from unknown numbers to a dedicated Twilio number.
2. Twilio hits the `/incoming-call-live` webhook on the Pi (through an ngrok tunnel) and opens a live audio stream to it. The Pi bridges that stream to **Gemini Live**, and Kamakshi actually talks to the caller — *"Hi.. This is Kamakshi, answering Deepak's phone. How can I help you?"*
3. She works like a personal assistant taking a message: get the name, the callback number, and briefly why they called. Sales pitches get politely shown the door. Urgent callers are told to text me directly. The whole conversation is hard-capped at **55 seconds** in code, so no caller — human or bot — can keep her chatting and run up the bill.
4. When the call ends, the transcript goes to Gemini (`gemini-flash-latest`) for a strict JSON verdict: `status` (`legit` or `spam`), `caller_name`, `callback_number`, and a `summary`.
5. I get a Telegram message with the caller's name, number, and a concise summary. Legitimate calls ping me; likely spam arrives silently, so I can check what she caught without being interrupted by it.

The original record-and-screen flow (`/incoming-call` → 20-second recording → Gemini listens to the audio) is still in the code as a fallback. Kamakshi went interactive in December 2026; [REPORT.md](REPORT.md) tells that story.

## Why interactive, and why the cap?

The first version was deliberately one-way: a greeting and a 20-second recording, because a conversational agent could keep a telemarketer talking while Twilio's meter runs ($0.0085 per minute for incoming calls). What changed my mind was the arithmetic. Twilio bills by the minute, so a 20-second call and a 55-second call cost the same voice minute. Add Media Streams ($0.0044/min) and Gemini Live audio (about $0.005/min in, $0.018/min out), and a full interactive call costs roughly **2.7 cents** — for a real conversation where Kamakshi can ask "sorry, who is this?" instead of hoping the caller volunteers it.

The 55-second hard cap is what makes this safe. She is prompted to finish in 40, and the code ends the call at 55 no matter what. The greeting still tells urgent callers to text me directly — that is the safety net if Gemini ever misclassifies a call.

## What's in this repo

| File | What it does |
|---|---|
| `main.py` | The FastAPI app: webhooks, Gemini evaluation, Telegram alert |
| `freya_live.py` | The interactive bridge: Twilio Media Streams ↔ Gemini Live, 55s cap |
| `cleanup_recordings.py` | Deletes Twilio recordings older than 10 days (run nightly by cron) |
| `requirements.txt` | Python dependencies, pinned to the versions running on the Pi |
| `.env.example` | The five secrets you need to provide |
| `REPORT.md` | A detailed report on how the system works, end to end |

## Prerequisites

* A Raspberry Pi (mine is a Zero 2 W) or any always-on machine
* A Twilio account with a voice number
* A Google Gemini API key
* A Telegram bot token and your chat ID
* ngrok with a static domain, so Twilio always knows where to find you

## Setup

```bash
git clone https://github.com/dpakapd/ai_call_screener.git
cd ai_call_screener
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in your keys
```

Run it as a systemd service so it survives reboots and power flickers:

```ini
# /etc/systemd/system/fastapi.service
[Unit]
Description=FastAPI Call Screener
After=network.target

[Service]
User=<your-user>
WorkingDirectory=/home/<your-user>/ai_call_screener
ExecStart=/home/<your-user>/ai_call_screener/venv/bin/uvicorn main:app --host 0.0.0.0 --port 8000
Restart=always

[Install]
WantedBy=multi-user.target
```

Do the same for ngrok (`ngrok http 8000 --url=<your-static-domain>`), enable both, and point your Twilio number's voice webhook at `https://<your-static-domain>/incoming-call-live` (HTTP POST) for interactive Kamakshi, or `/incoming-call` for the original record-and-screen flow. Finally, set up call forwarding for unknown numbers on your phone/carrier to the Twilio number — the exact codes vary by carrier, and some carriers charge for forwarding, so check first.

Add the cleanup job to crontab:

```bash
0 3 * * * /home/<your-user>/ai_call_screener/venv/bin/python /home/<your-user>/ai_call_screener/cleanup_recordings.py
```

## A word of caution

The model can misclassify a call. Tune the prompt to your life, keep the "if it's urgent, text me" line in the greeting, and don't point this at a number where a missed call is an emergency. For everything else, it has given me my phone back.
