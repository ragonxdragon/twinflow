// The voice desk: a phone number for the shift desk, through Twilio ConversationRelay.
//
//   node web/voice/server.mjs
//
// Twilio calls POST /twiml when the number rings, and the answer connects the call to
// ConversationRelay, which opens a WebSocket to /relay. ConversationRelay sends what the
// caller says as text, and speaks the text this server sends back. Every request from
// Twilio must carry a valid X-Twilio-Signature.
//
// Settings, all from the environment:
//   PUBLIC_URL          the https address Twilio reaches this server at, no trailing slash
//   TWILIO_AUTH_TOKEN   the account's auth token, to check each request's signature
//   LLM_BASE_URL        an OpenAI-compatible endpoint, such as https://api.otari.ai/api/v1
//   LLM_API_KEY         its key
//   LLM_MODEL           its model, such as alibaba/qwen3.8-flash
//   BUNDLE_URL          the replay bundle's manifest.json, a URL or a local path
//   PORT                the port to listen on, 8080 by default
//   MAX_CALLS           calls at once, 4 by default
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import path from "node:path";
import { pathToFileURL } from "node:url";

import { loadShift } from "../agents/shift-data.js";
import { CallSession } from "./desk.mjs";
import { validSignature } from "./signature.mjs";
import { accept } from "./websocket.mjs";

/** The bundle the hosted replay plays. */
export const PUBLISHED_BUNDLE = "https://ragonxdragon.github.io/twinflow/replay/bundle/manifest.json";

/** What the caller hears first. */
export const GREETING = "Shift desk. Ask me about the recorded warehouse shift, like which station was flagged, or how slow putaway ran.";

/** The largest webhook body this server reads. */
const MAX_BODY_BYTES = 64 * 1024;

/**
 * Escape text for an XML attribute.
 *
 * :param text: The text.
 * :return: The escaped text.
 */
function xmlAttribute(text) {
    return String(text).replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

/**
 * The TwiML that connects a call to ConversationRelay.
 *
 * :param relayUrl: The wss address of /relay.
 * :return: The TwiML document.
 */
export function twiml(relayUrl) {
    return (
        '<?xml version="1.0" encoding="UTF-8"?>' +
        "<Response><Connect>" +
        `<ConversationRelay url="${xmlAttribute(relayUrl)}" welcomeGreeting="${xmlAttribute(GREETING)}" interruptible="any" />` +
        "</Connect></Response>"
    );
}

/**
 * A fetch that also reads local files, so a bundle on disk can stand in for the published one.
 *
 * :param url: A URL or a file URL.
 * :param init: Options for a network fetch.
 * :return: A promise of a Response.
 */
export async function fetchAny(url, init) {
    const text = String(url);
    if (text.startsWith("file:")) {
        try {
            return new Response(await readFile(new URL(text)), { status: 200 });
        } catch {
            return new Response("missing", { status: 404 });
        }
    }
    return fetch(url, init);
}

/**
 * The settings from an environment, with every required one checked.
 *
 * :param env: The environment.
 * :return: The settings.
 * :raises Error: Naming each required setting that is missing. No value is printed.
 */
export function settings(env) {
    const missing = ["PUBLIC_URL", "TWILIO_AUTH_TOKEN", "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"].filter((name) => !env[name]);
    if (missing.length) {
        throw new Error(`set ${missing.join(", ")} in the environment`);
    }
    const publicUrl = env.PUBLIC_URL.replace(/\/$/, "");
    if (!publicUrl.startsWith("https://")) {
        throw new Error("PUBLIC_URL must be an https address");
    }
    let bundle = env.BUNDLE_URL || PUBLISHED_BUNDLE;
    if (!/^[a-z]+:/.test(bundle)) {
        bundle = pathToFileURL(path.resolve(bundle)).href;
    }
    return {
        publicUrl,
        relayUrl: `${publicUrl.replace(/^https:/, "wss:")}/relay`,
        authToken: env.TWILIO_AUTH_TOKEN,
        bundle,
        port: Number(env.PORT) || 8080,
        maxCalls: Number(env.MAX_CALLS) || 4,
        model: { baseUrl: env.LLM_BASE_URL, apiKey: env.LLM_API_KEY, model: env.LLM_MODEL, fetch: (...args) => fetch(...args) },
    };
}

/**
 * Read a form-encoded webhook body.
 *
 * :param request: The request.
 * :return: A promise of the parameters, or null when the body is too large.
 */
function readForm(request) {
    return new Promise((resolve, reject) => {
        const chunks = [];
        let size = 0;
        request.on("data", (chunk) => {
            size += chunk.length;
            if (size > MAX_BODY_BYTES) {
                resolve(null);
                request.destroy();
                return;
            }
            chunks.push(chunk);
        });
        request.on("end", () => resolve(Object.fromEntries(new URLSearchParams(Buffer.concat(chunks).toString("utf8")))));
        request.on("error", reject);
    });
}

/**
 * Start the voice desk.
 *
 * :param config: The settings.
 * :param shift: The loaded shift. Loaded from config.bundle when not given.
 * :param log: Logs one line.
 * :return: A promise of the listening server.
 */
export async function start(config, shift = null, log = (line) => console.log(line)) {
    const recorded = shift || (await loadShift(config.bundle, fetchAny));
    let calls = 0;
    const server = createServer(async (request, response) => {
        const route = new URL(request.url, "http://local").pathname;
        if (request.method === "GET" && route === "/healthz") {
            response.writeHead(200, { "content-type": "application/json" });
            response.end(JSON.stringify({ ok: true, run_id: recorded.run.run_id, calls }));
            return;
        }
        if (request.method === "POST" && route === "/twiml") {
            const form = await readForm(request);
            const signed = form && validSignature(config.authToken, request.headers["x-twilio-signature"], `${config.publicUrl}${request.url}`, form);
            if (!signed) {
                response.writeHead(403, { "content-type": "text/plain" });
                response.end("Forbidden");
                return;
            }
            response.writeHead(200, { "content-type": "text/xml" });
            response.end(twiml(config.relayUrl));
            return;
        }
        response.writeHead(404, { "content-type": "text/plain" });
        response.end("Not found");
    });
    server.on("upgrade", (request, socket, head) => {
        const route = new URL(request.url, "http://local").pathname;
        const url = `${config.publicUrl.replace(/^https:/, "wss:")}${request.url}`;
        if (route !== "/relay" || !validSignature(config.authToken, request.headers["x-twilio-signature"], url)) {
            socket.end("HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n");
            return;
        }
        if (calls >= config.maxCalls) {
            socket.end("HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n\r\n");
            return;
        }
        const connection = accept(request, socket, head);
        if (!connection) {
            return;
        }
        calls += 1;
        const session = new CallSession((message) => connection.send(JSON.stringify(message)), recorded, config.model, log);
        connection.on("message", (text) => {
            session.receive(text).catch((error) => log(`message failed: ${error.message}`));
        });
        connection.on("close", () => {
            calls -= 1;
            session.interrupt("");
            log(`call ${session.callSid} ended`);
        });
    });
    await new Promise((resolve) => server.listen(config.port, resolve));
    log(`voice desk on port ${server.address().port} for run ${recorded.run.run_id}`);
    return server;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
    try {
        await start(settings(process.env));
    } catch (error) {
        console.error(`voice desk did not start: ${error.message}`);
        process.exit(1);
    }
}
