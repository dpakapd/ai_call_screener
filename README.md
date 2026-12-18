# Building an AI Call Screener

An AI assistant to screen calls from unknown numbers.

What started as a simple call to a mortgage agent to check for current rates turned into a deluge of calls from unknown numbers flooding my phone every 5 minutes. Some of these calls were bots asking if I am looking to refinance, and some were excited sales representatives trying to tell me why *I MUST ACT NOW* to secure a new mortgage. After the first hour I stopped answering calls from unknown numbers, yet the phone didn't stop ringing.

In doing so, I missed a call from my son's doctor about his upcoming appointment, as well as from his swim school about a change in schedule. This got me thinking — is it possible to use an AI assistant to filter through the calls and voicemails, and send me a summary of which calls are important and which aren't?

It is. I got it done using Twilio and Gemini, running on a Raspberry Pi Zero 2 W at home. I wrote up the original build in Towards AI: [Building an AI Call Screener](https://pub.towardsai.net/building-an-ai-call-screener-c2391a1f73a7). This repository is the code as it runs today, and [REPORT.md](REPORT.md) explains in detail how it works and what has changed since the article.

## How it works

1. My phone forwards calls from unknown numbers to a dedicated Twilio number.
2. Twilio hits the `/incoming-call` webhook on the Pi (through an ngrok tunnel). The Pi replies with TwiML: a greeting in an Australian voice — *"Hi, I'm Freya, the assistant for Deepak"* — and records up to 20 seconds of audio.
3. When the recording finishes, Twilio posts to `/process-voicemail`. The Pi acknowledges immediately and does the real work in a background task, so the caller is never kept waiting.
4. The Pi downloads the `.wav` recording from Twilio and sends the raw audio to Gemini (`gemini-flash-latest`). Gemini listens to it directly — no separate transcription step — and returns strict JSON: `status` (`legit` or `spam`), `caller_name`, `callback_number`, and a `summary`.
5. I get a Telegram message with the caller's name, number, and a concise summary. Legitimate calls and likely spam get different headers, so I can glance and move on.
6. A nightly cron job deletes Twilio recordings older than 10 days, so storage stays at $0.00.

## Why one-way screening?

I deliberately did not build a conversational agent that talks back and forth with the caller. Every extra minute on the call is billed by Twilio ($0.0085 per minute for incoming calls), and a chatty AI burns tokens on top of that. A 20-second recorded message costs almost nothing, and honestly, for screening, it is all you need. The greeting also tells urgent callers to text me directly — that is the safety net if Gemini ever misclassifies a call.

## What's in this repo

| File | What it does |
|---|---|
| `main.py` | The FastAPI app: greeting, recording, Gemini evaluation, Telegram alert |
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

Do the same for ngrok (`ngrok http 8000 --url=<your-static-domain>`), enable both, and point your Twilio number's voice webhook at `https://<your-static-domain>/incoming-call` (HTTP POST). Finally, set up call forwarding for unknown numbers on your phone/carrier to the Twilio number — the exact codes vary by carrier, and some carriers charge for forwarding, so check first.

Add the cleanup job to crontab:

```bash
0 3 * * * /home/<your-user>/ai_call_screener/venv/bin/python /home/<your-user>/ai_call_screener/cleanup_recordings.py
```

## A word of caution

The model can misclassify a call. Tune the prompt to your life, keep the "if it's urgent, text me" line in the greeting, and don't point this at a number where a missed call is an emergency. For everything else, it has given me my phone back.
