---
title: Voice desk
description: A phone number for the shift desk, through Twilio ConversationRelay, that answers questions about the recorded shift from the same reads as the web page.
topic_type: task
audience: contributors
---

# Voice desk

The voice desk puts the shift desk on a phone number. A caller asks which station was flagged or how slow putaway ran, and hears an answer read from the recorded shift. It uses five of the reads the [shift desk](../agents/README.md) uses. The web page, another site's agent, and a phone call answer from one set of rules.

## How a call works

1. Twilio receives the call and posts to `/twiml`. The server checks the request's `X-Twilio-Signature` and answers with TwiML that connects the call to ConversationRelay.
2. ConversationRelay opens a WebSocket to `/relay`, which the server also checks against the signature. Twilio turns the caller's speech into text and sends it as a `prompt` message.
3. The server asks a model, through an OpenAI-compatible chat completions API, which reads to run. It runs them on the recorded shift, and the model answers from their results.
4. The server sends the answer as a `text` message, and Twilio speaks it. While the reads run, the caller hears "Let me check the recording."

A caller can cut in. The server stops the turn in progress and keeps only the words the caller heard. A model or read that fails gives the caller an apology, never an invented answer.

## What it needs

Node 22 or newer, and nothing else to install. The WebSocket endpoint and the signature check are written with Node's own modules.

| Setting             | What it holds                                                                            |
| ------------------- | ---------------------------------------------------------------------------------------- |
| `PUBLIC_URL`        | The https address Twilio reaches the server at, with no trailing slash                   |
| `TWILIO_AUTH_TOKEN` | The Twilio account's auth token, to check each request's signature                       |
| `LLM_BASE_URL`      | An OpenAI-compatible endpoint that supports tool calls                                   |
| `LLM_API_KEY`       | Its key                                                                                  |
| `LLM_MODEL`         | Its model                                                                                |
| `BUNDLE_URL`        | The replay bundle's `manifest.json`, a URL or a local path. The published one by default |
| `PORT`              | The port to listen on, 8080 by default                                                   |
| `MAX_CALLS`         | Calls at once, 4 by default                                                              |

## Run it

1. Start the server on a host that serves https and WebSockets at `PUBLIC_URL`:

    ```sh
    just voice-desk
    ```

2. In the Twilio console, set the phone number's voice webhook to `PUBLIC_URL/twiml`, with the POST method.
3. Call the number.

The server reads the bundle the hosted replay publishes, so it needs no clone of the twin. To run it against a bundle you recorded, set `BUNDLE_URL=site/replay/bundle/manifest.json` after `just demo-site`.

## Test it

```sh
node --test "web/voice/tests/*.test.mjs"
```

The tests check the WebSocket frames against RFC 6455, the signature, and the TwiML. They also run a turn that reads and speaks, a failing model, an interruption, and a whole call against a scripted model.

## Limits

Each call runs on the model key the server holds, so `MAX_CALLS` and the 30 turns a call may take bound what one number can spend. The server keeps no record of what a caller says. It logs only that a call started and ended, and the reason a turn failed.
