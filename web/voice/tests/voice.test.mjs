// Node tests for the voice desk: the WebSocket frames, Twilio's signature, the TwiML,
// and whole calls against a scripted model. Run with:
//   node --test "web/voice/tests/*.test.mjs"
import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { createServer, request as httpRequest } from "node:http";
import test from "node:test";

import { MANIFEST, bundleFiles, fakeFetch } from "../../agents/tests/fixture.mjs";
import { loadShift } from "../../agents/shift-data.js";
import { CHECKING, CallSession, SORRY, argumentProblem, spoken, TOOLS } from "../desk.mjs";
import { settings, start, twiml } from "../server.mjs";
import { expectedSignature, validSignature } from "../signature.mjs";
import { acceptValue, decodeFrames, encodeFrame } from "../websocket.mjs";

const TOKEN = "test-auth-token";
const PUBLIC = "https://voice.example.test";

/**
 * A masked frame, as a client sends it.
 *
 * :param opcode: The opcode.
 * :param text: The payload text.
 * :param fin: Whether this frame ends the message.
 * :return: The frame bytes.
 */
function clientFrame(opcode, text, fin = true) {
    const payload = Buffer.from(text, "utf8");
    const mask = randomBytes(4);
    const masked = Buffer.from(payload.map((byte, index) => byte ^ mask[index % 4]));
    let header;
    if (payload.length < 126) {
        header = Buffer.from([(fin ? 0x80 : 0) | opcode, 0x80 | payload.length]);
    } else {
        header = Buffer.alloc(4);
        header[0] = (fin ? 0x80 : 0) | opcode;
        header[1] = 0x80 | 126;
        header.writeUInt16BE(payload.length, 2);
    }
    return Buffer.concat([header, mask, masked]);
}

/**
 * Read the server's unmasked text frames out of raw bytes.
 *
 * :param buffer: Bytes from the server.
 * :return: The text messages.
 */
function serverTexts(buffer) {
    const texts = [];
    let offset = 0;
    while (offset + 2 <= buffer.length) {
        let length = buffer[offset + 1] & 0x7f;
        let cursor = offset + 2;
        if (length === 126) {
            length = buffer.readUInt16BE(cursor);
            cursor += 2;
        }
        if ((buffer[offset] & 0x0f) === 0x1) {
            texts.push(buffer.subarray(cursor, cursor + length).toString("utf8"));
        }
        offset = cursor + length;
    }
    return texts;
}

/**
 * A model endpoint that answers from a script, one reply per request.
 *
 * :param replies: Assistant messages, in order.
 * :return: A promise of the server, its base URL, and the requests it received.
 */
async function scriptedModel(replies) {
    const received = [];
    const server = createServer((request, response) => {
        const chunks = [];
        request.on("data", (chunk) => chunks.push(chunk));
        request.on("end", () => {
            received.push({ headers: request.headers, body: JSON.parse(Buffer.concat(chunks).toString("utf8")) });
            const message = replies.shift() || { role: "assistant", content: "Done." };
            response.writeHead(200, { "content-type": "application/json" });
            response.end(JSON.stringify({ choices: [{ message }] }));
        });
    });
    await new Promise((resolve) => server.listen(0, resolve));
    return { server, baseUrl: `http://127.0.0.1:${server.address().port}/v1`, received };
}

/**
 * Open a signed WebSocket to /relay and collect the server's text messages.
 *
 * :param port: The voice desk's port.
 * :param signature: The X-Twilio-Signature to send.
 * :return: A promise of the socket and the messages, or of the HTTP status when refused.
 */
function openRelay(port, signature) {
    return new Promise((resolve) => {
        const req = httpRequest({
            port,
            path: "/relay",
            headers: {
                connection: "Upgrade",
                upgrade: "websocket",
                "sec-websocket-version": "13",
                "sec-websocket-key": randomBytes(16).toString("base64"),
                "x-twilio-signature": signature,
            },
        });
        req.on("upgrade", (response, socket) => {
            const messages = [];
            let raw = Buffer.alloc(0);
            socket.on("data", (chunk) => {
                raw = Buffer.concat([raw, chunk]);
                messages.splice(0, messages.length, ...serverTexts(raw).map((text) => JSON.parse(text)));
            });
            resolve({ socket, messages, accept: response.headers["sec-websocket-accept"] });
        });
        req.on("response", (response) => resolve({ status: response.statusCode }));
        req.end();
    });
}

/**
 * Wait until a condition holds.
 *
 * :param check: Returns true once the wait is over.
 * :return: A promise that settles when it holds, or rejects after two seconds.
 */
async function until(check) {
    for (let attempt = 0; attempt < 200; attempt += 1) {
        if (check()) return;
        await new Promise((resolve) => setTimeout(resolve, 10));
    }
    throw new Error("the condition never held");
}

const shift = await loadShift(MANIFEST, fakeFetch(bundleFiles()).impl);

test("the accept value is the one RFC 6455 section 1.3 gives for its sample key", () => {
    assert.equal(acceptValue("dGhlIHNhbXBsZSBub25jZQ=="), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=");
});

test("masked client frames decode, across a fragmented message and a split buffer", () => {
    const bytes = Buffer.concat([clientFrame(0x1, "hel", false), clientFrame(0x0, "lo"), clientFrame(0x1, "x".repeat(300))]);
    const first = decodeFrames(bytes.subarray(0, 10));
    const all = decodeFrames(bytes);
    assert.equal(first.frames.length, 1);
    assert.deepEqual(all.frames.map((frame) => frame.payload.toString()), ["hel", "lo", "x".repeat(300)]);
    assert.equal(all.rest.length, 0);
});

test("an unmasked client frame is refused", () => {
    assert.match(decodeFrames(encodeFrame(0x1, Buffer.from("hi"))).error, /not masked/);
});

test("the signature covers the URL and every parameter, in any order", () => {
    const params = { CallSid: "CA1", From: "+15550000000", To: "+15551111111" };
    const signature = expectedSignature(TOKEN, `${PUBLIC}/twiml`, params);
    assert.ok(validSignature(TOKEN, signature, `${PUBLIC}/twiml`, { To: params.To, CallSid: params.CallSid, From: params.From }));
    assert.ok(!validSignature(TOKEN, signature, `${PUBLIC}/twiml`, { ...params, To: "+15552222222" }));
    assert.ok(!validSignature(TOKEN, signature, `${PUBLIC}/other`, params));
    assert.ok(!validSignature("another-token", signature, `${PUBLIC}/twiml`, params));
    assert.ok(!validSignature(TOKEN, undefined, `${PUBLIC}/twiml`, params));
});

test("the TwiML connects the call to the relay and escapes the address", () => {
    const xml = twiml('wss://voice.example.test/relay?a=1&b="2"');
    assert.match(xml, /<Connect><ConversationRelay url="wss:\/\/voice\.example\.test\/relay\?a=1&amp;b=&quot;2&quot;"/);
    assert.match(xml, /welcomeGreeting="Shift desk\./);
});

test("settings name what is missing and refuse a plain http address", () => {
    assert.throws(() => settings({}), /PUBLIC_URL, TWILIO_AUTH_TOKEN, LLM_BASE_URL, LLM_API_KEY, LLM_MODEL/);
    const base = { TWILIO_AUTH_TOKEN: "t", LLM_BASE_URL: "u", LLM_API_KEY: "k", LLM_MODEL: "m" };
    assert.throws(() => settings({ ...base, PUBLIC_URL: "http://voice.example.test" }), /https/);
    const ok = settings({ ...base, PUBLIC_URL: `${PUBLIC}/` });
    assert.equal(ok.relayUrl, "wss://voice.example.test/relay");
    assert.ok(ok.bundle.startsWith("https://"));
});

test("a tool call with an id that is not an id, or an unknown argument, runs nothing", () => {
    const pallet = TOOLS.find((tool) => tool.name === "get_pallet");
    assert.match(argumentProblem(pallet, {}), /required/);
    assert.match(argumentProblem(pallet, { pallet_id: "P 1; drop" }), /not an id/);
    assert.match(argumentProblem(pallet, { pallet_id: "P-1", extra: "x" }), /not an argument/);
    assert.equal(argumentProblem(pallet, { pallet_id: "P-0001" }), null);
});

test("spoken text has no markdown and no address", () => {
    assert.equal(spoken("**Putaway** was flagged. See https://example.test/x for more"), "Putaway was flagged. See the project's web page for more");
});

test("a turn runs the reads the model asks for and speaks its answer", async () => {
    const model = await scriptedModel([
        { role: "assistant", content: null, tool_calls: [{ id: "c1", type: "function", function: { name: "get_findings", arguments: '{"station":"PUT-1"}' } }] },
        { role: "assistant", content: "In the recorded shift, **PUT-1** was flagged for one slow putaway." },
    ]);
    const sent = [];
    const session = new CallSession((message) => sent.push(message), shift, { baseUrl: model.baseUrl, apiKey: "k", model: "m", fetch });
    await session.receive(JSON.stringify({ type: "setup", callSid: "CA1" }));
    await session.receive(JSON.stringify({ type: "prompt", voicePrompt: "Which station was flagged?", last: true }));
    model.server.close();
    assert.deepEqual(sent, [
        { type: "text", token: CHECKING, last: false },
        { type: "text", token: "In the recorded shift, PUT-1 was flagged for one slow putaway.", last: true },
    ]);
    const toolResult = JSON.parse(model.received[1].body.messages.at(-1).content);
    assert.equal(toolResult.matched, 1);
    assert.equal(model.received[0].headers.authorization, "Bearer k");
    assert.deepEqual(model.received[0].body.tools.map((tool) => tool.function.name), TOOLS.map((tool) => tool.name));
});

test("a model endpoint that fails gives the caller an apology, not an invented answer", async () => {
    const failing = async () => new Response("down", { status: 503 });
    const sent = [];
    const session = new CallSession((message) => sent.push(message), shift, { baseUrl: "https://model.test/v1", apiKey: "k", model: "m", fetch: failing });
    await session.turn("Which station was flagged?");
    assert.deepEqual(sent, [{ type: "text", token: SORRY, last: true }]);
});

test("an interruption stops the turn and keeps only what the caller heard", async () => {
    let release;
    const slow = (url, init) =>
        new Promise((resolve, reject) => {
            release = () => resolve(new Response(JSON.stringify({ choices: [{ message: { role: "assistant", content: "late" } }] })));
            init.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
        });
    const sent = [];
    const session = new CallSession((message) => sent.push(message), shift, { baseUrl: "https://model.test/v1", apiKey: "k", model: "m", fetch: slow });
    const turn = session.turn("Tell me everything about the shift.");
    session.interrupt("");
    await turn;
    release();
    assert.deepEqual(sent, []);
});

test("a whole call: Twilio's webhook, then the relay, then a spoken answer", async () => {
    const model = await scriptedModel([{ role: "assistant", content: "In the recorded shift, two pallets arrived." }]);
    const config = {
        publicUrl: PUBLIC,
        relayUrl: "wss://voice.example.test/relay",
        authToken: TOKEN,
        port: 0,
        maxCalls: 1,
        model: { baseUrl: model.baseUrl, apiKey: "k", model: "m", fetch },
    };
    const server = await start(config, shift, () => {});
    const port = server.address().port;

    const unsigned = await fetch(`http://127.0.0.1:${port}/twiml`, { method: "POST", body: "CallSid=CA1" });
    assert.equal(unsigned.status, 403);
    const form = { CallSid: "CA1", From: "+15550000000" };
    const signed = await fetch(`http://127.0.0.1:${port}/twiml`, {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded", "x-twilio-signature": expectedSignature(TOKEN, `${PUBLIC}/twiml`, form) },
        body: new URLSearchParams(form).toString(),
    });
    assert.equal(signed.status, 200);
    assert.match(await signed.text(), /ConversationRelay url="wss:\/\/voice\.example\.test\/relay"/);

    const refused = await openRelay(port, "not-a-signature");
    assert.equal(refused.status, 403);

    const relay = await openRelay(port, expectedSignature(TOKEN, "wss://voice.example.test/relay"));
    assert.ok(relay.accept);
    const busy = await openRelay(port, expectedSignature(TOKEN, "wss://voice.example.test/relay"));
    assert.equal(busy.status, 503);

    relay.socket.write(clientFrame(0x1, JSON.stringify({ type: "setup", callSid: "CA1" })));
    relay.socket.write(clientFrame(0x1, JSON.stringify({ type: "prompt", voicePrompt: "How many pallets arrived?", last: true })));
    await until(() => relay.messages.length === 1);
    assert.deepEqual(relay.messages[0], { type: "text", token: "In the recorded shift, two pallets arrived.", last: true });

    relay.socket.destroy();
    const health = await (await fetch(`http://127.0.0.1:${port}/healthz`)).json();
    assert.equal(health.run_id, "run-1");
    server.close();
    model.server.close();
});
