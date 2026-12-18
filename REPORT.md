# How My AI Call Screener Works — A Detailed Report

*An AI assistant to screen calls from unknown numbers, running on a Raspberry Pi Zero 2 W at home.*

## Why I built this

What started as a simple call to a mortgage agent to check for current rates turned into a deluge of calls from unknown numbers flooding my phone every 5 minutes. Some were bots asking if I am looking to refinance. Some were excited sales representatives telling me why *I MUST ACT NOW* to secure a new mortgage. After the first hour I stopped answering calls from unknown numbers, yet the phone didn't stop ringing. Every 5 minutes or so, I would have to reject a call.

In doing so, I missed a call from my son's doctor about his upcoming appointment, as well as from his swim school about a change in schedule. That is the real problem with unknown numbers: most of them are junk, but the one you ignore might be the doctor.

So I decided to hire an AI call assistant who would screen these calls and send me an update after every call screened. This report explains how she works. I first wrote about the build in Towards AI ([Building an AI Call Screener](https://pub.towardsai.net/building-an-ai-call-screener-c2391a1f73a7), February 2026); the system has kept running since then, and a few things have changed, which I have noted along the way.

## Why not just use the iPhone's built-in features?

The iPhone already has Live Voicemail, which transcribes a voicemail so you can read it from the missed call, and you can silence unknown callers so they go straight to voicemail. These work most of the time, but they don't solve my actual problem. The bot, the telemarketer, and the doctor all still land in the same list, and I still have to open each one and triage it myself.

Transcription was never the bottleneck. Judgment was. I wanted something that would listen, decide, and only bother me with a summary — ideally one I can read in two seconds.

## The design, in one paragraph

My phone forwards calls from unknown numbers to a dedicated Twilio number. Twilio asks my Raspberry Pi what to do; the Pi answers with a greeting and records a short message. When the caller hangs up, the Pi downloads the recording, hands the raw audio to Google's Gemini, and asks one question: is this spam or legitimate, and if legitimate, who called and why? Gemini answers in strict JSON. The Pi then sends me a Telegram message with the caller's name, number, and a summary. Spam gets flagged as spam; legitimate calls get flagged as voicemail worth reading. Either way, my phone stays silent and I stay in control.

Notice what is *not* in this design: there is no live conversation. The assistant does not talk back and forth with the caller. That was a deliberate choice, mostly about cost. Twilio charges $0.0085 per minute for incoming calls, and a conversational AI would happily keep a telemarketer talking while the meter runs, burning AI tokens on top. A 20-second recorded message costs a fraction of a cent and captures everything a screener needs. Simple, cheap, and honestly more polite — nobody wants to argue with a robot.

## The pieces

### 1. Twilio — the front door

Twilio provides the phone number and the telephony. When a forwarded call arrives, Twilio sends an HTTP POST to my webhook and expects TwiML back — a small XML script telling it what to say and do. Twilio also records the caller's message and hosts the audio file until I download it.

One thing to know before you copy this: call forwarding codes vary by carrier, and some carriers charge for forwarded calls. Check yours first.

### 2. The greeting — generated, not recorded

I could have recorded my own voice, or generated a fancy natural voice with an AI model, but both felt like over-engineering. Twilio can speak using Amazon Polly voices directly from TwiML, so the greeting is just a line of code:

> "Hi, I'm Freya, the assistant for Deepak. Go ahead and leave a brief message with your name and number. If it's urgent please text Deepak."

She speaks in `Polly.Olivia-Neural`, an Australian English voice. In the original build she introduced herself as Aditi, in Indian English; she has since been renamed Freya and given the Australian voice, because it sits better alongside the other assistant in our house. The last sentence of the greeting matters more than the voice, though: *if it's urgent, text me*. That is the escape hatch if the AI ever judges a call wrongly.

Generating the TwiML in my own backend, instead of hardcoding it in Twilio's console, means I can change the greeting, the voice, or the recording length with a code edit and a service restart. No clicking through dashboards.

### 3. FastAPI on a Raspberry Pi Zero 2 W — the orchestrator

The backend is a small Python FastAPI app, `main.py`, running on a Raspberry Pi Zero 2 W. FastAPI is incredibly fast and lightweight, which matters on a board with 416 MB of RAM, and its async support fits this workload perfectly: the app mostly waits on network calls.

It has exactly two endpoints:

- **`POST /incoming-call`** — Twilio hits this the moment the phone rings. The app returns TwiML that speaks the greeting, beeps, records up to 20 seconds, and then hands off to the second endpoint.
- **`POST /process-voicemail`** — Twilio posts the recording URL and the caller's number here when recording finishes. The app immediately replies "Your message has been sent. Goodbye," and does the real work in a background task. The caller is never kept waiting while AI thinks.

The app runs as a systemd service with `Restart=always`, so it comes back on its own after a reboot or a power flicker. The Pi's desktop GUI is disabled — she is a headless appliance now, and every megabyte counts. (On this little board, uvicorn takes a couple of minutes after boot before it starts accepting connections. Worth knowing before you panic during a test.)

One hardening note: FastAPI's interactive documentation pages (`/docs`, `/openapi.json`) are disabled in the code. On a public tunnel, there is no reason to publish a map of your endpoints to the internet.

### 4. ngrok — the tunnel home

Twilio needs a public HTTPS address for the webhook, but the Pi sits on my home network, and dealing with router port-forwarding is a headache I did not want. ngrok solves this: a small agent on the Pi maintains an outbound tunnel, and Twilio talks to a permanent static ngrok domain that forwards to port 8000 on the Pi.

ngrok also runs as a systemd service with automatic restart, so the tunnel heals itself. I considered replacing it with a Tailscale funnel later — the Pi is on my tailnet now for administration — but honestly, ngrok works, so I kept it. If it works, don't fix it.

### 5. Gemini — the brain

This is the part that makes the whole thing worthwhile. When a recording is ready, the Pi downloads the `.wav` file from Twilio (authenticated with my Twilio credentials) and sends the raw audio bytes straight to Gemini — currently `gemini-flash-latest`; the original build used Gemini 2.5 Flash.

Because Gemini is multimodal, it listens to the audio directly. There is no separate speech-to-text step, and the model can use tone and intent, not just words. A flat robotic pitch sounds different from a school receptionist, and Gemini hears that difference.

The prompt is deliberately narrow. I ask it to evaluate whether the caller is a bot, a telemarketer, or a legitimate person leaving a message, and I enforce a strict JSON schema on the reply:

```json
{
  "status": "legit",
  "caller_name": "…",
  "callback_number": "…",
  "summary": "…"
}
```

`status` must be `spam` or `legit`; dead air and sales pitches count as spam. The temperature is set to 0.1, because I want a consistent judge, not a creative one. Structured output is what makes this reliable enough to act on — the Pi never has to parse free-form prose, it just reads fields.

### 6. Telegram — the delivery

The verdict arrives on my phone as a Telegram message from my own bot:

- 📞 **New Voicemail Alert** — with the caller's name, their number, and Gemini's summary.
- 🚫 **Likely Spam Detected** — same format, so I can see what was filtered without opening anything.

In the original article, the notification went out over WhatsApp via Twilio, and only for legitimate calls. Two things changed in practice. First, delivery moved to Telegram, which is simpler to run for a personal bot. Second, I now get told about spam too, clearly labelled — knowing what she caught is how I trust what she lets through.

### 7. Cleanup — keeping the bill at zero

Twilio stores every recording, and storage is billed. A small script, `cleanup_recordings.py`, runs from cron every night at 3 AM and deletes recordings older than 10 days. Ten days is plenty of time to act on a message, and the storage bill stays at $0.00.

## What it costs

Very little, by design. The main meter is Twilio's $0.0085 per minute for incoming calls, and a screened call is well under a minute. Gemini processes a few seconds of audio per call. The Pi sips power. The expensive version of this idea — a real-time conversational agent — is exactly what I chose not to build.

## What can go wrong

The honest caveat, same as in the article: **the model can misclassify a call.** A legitimate caller who sounds like a script might get flagged as spam, and a smooth telemarketer might slip through as legit. My mitigations are simple ones: tune the prompt to your own life, read the spam summaries occasionally to check her judgment, and keep the "if it's urgent, text me" line in the greeting so a human with something real always has another way through.

The other failure modes are mundane: the tunnel drops, the Pi loses power, a recording takes a moment to become available (the code waits two seconds before downloading, for exactly this reason). systemd restarts handle most of it. She has been running quietly at home for months, which is the highest praise infrastructure can earn.

## Where this could go next

The ideas from the article still stand. She could check my calendar and tell callers when I will be free. She could hold a genuine two-way conversation for callers who sound legitimate. She could learn which numbers matter to my family and wave them straight through.

For now, though, she does the one job I hired her for: my phone no longer rings for strangers, the doctor's message still reaches me, and every unknown number gets a polite Australian greeting and twenty seconds to make its case.
