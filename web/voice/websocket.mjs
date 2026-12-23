// A small WebSocket server endpoint over Node's own HTTP upgrade, with no dependency.
//
// ConversationRelay sends JSON text messages and reads JSON text messages back, so the
// voice desk needs text frames, ping and pong, and the close handshake of RFC 6455.
// It needs no extension, no binary messages, and no client side. Writing that much here
// keeps the voice desk to Node alone, the way the agent package keeps its hosted model
// path to the Python standard library.
import { createHash } from "node:crypto";
import { EventEmitter } from "node:events";

/** The GUID RFC 6455 section 1.3 appends to the client's key. */
const GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

/** The largest message this endpoint accepts. A ConversationRelay message is small. */
export const MAX_MESSAGE_BYTES = 1 << 20;

const OP_CONTINUATION = 0x0;
const OP_TEXT = 0x1;
const OP_BINARY = 0x2;
const OP_CLOSE = 0x8;
const OP_PING = 0x9;
const OP_PONG = 0xa;

/**
 * The Sec-WebSocket-Accept value for a client's key.
 *
 * :param key: The Sec-WebSocket-Key header.
 * :return: The accept value.
 */
export function acceptValue(key) {
    return createHash("sha1").update(key + GUID).digest("base64");
}

/**
 * Encode one unmasked frame, as a server sends it.
 *
 * :param opcode: The frame's opcode.
 * :param payload: The payload bytes.
 * :return: The frame bytes.
 */
export function encodeFrame(opcode, payload) {
    const length = payload.length;
    let header;
    if (length < 126) {
        header = Buffer.from([0x80 | opcode, length]);
    } else if (length < 65536) {
        header = Buffer.alloc(4);
        header[0] = 0x80 | opcode;
        header[1] = 126;
        header.writeUInt16BE(length, 2);
    } else {
        header = Buffer.alloc(10);
        header[0] = 0x80 | opcode;
        header[1] = 127;
        header.writeBigUInt64BE(BigInt(length), 2);
    }
    return Buffer.concat([header, payload]);
}

/**
 * Read as many whole frames as the buffer holds.
 *
 * :param buffer: Bytes received and not yet read.
 * :return: The frames read and the bytes left over, or an error for a frame a server
 *   must refuse.
 */
export function decodeFrames(buffer) {
    const frames = [];
    let offset = 0;
    while (buffer.length - offset >= 2) {
        const first = buffer[offset];
        const second = buffer[offset + 1];
        if (first & 0x70) {
            return { error: "a frame set a reserved bit, and no extension was agreed" };
        }
        if (!(second & 0x80)) {
            return { error: "a client frame was not masked" };
        }
        let length = second & 0x7f;
        let cursor = offset + 2;
        if (length === 126) {
            if (buffer.length - cursor < 2) break;
            length = buffer.readUInt16BE(cursor);
            cursor += 2;
        } else if (length === 127) {
            if (buffer.length - cursor < 8) break;
            const big = buffer.readBigUInt64BE(cursor);
            if (big > BigInt(MAX_MESSAGE_BYTES)) {
                return { error: "a frame was larger than this endpoint accepts" };
            }
            length = Number(big);
            cursor += 8;
        }
        if (length > MAX_MESSAGE_BYTES) {
            return { error: "a frame was larger than this endpoint accepts" };
        }
        if (buffer.length - cursor < 4 + length) break;
        const mask = buffer.subarray(cursor, cursor + 4);
        cursor += 4;
        const payload = Buffer.from(buffer.subarray(cursor, cursor + length));
        for (let index = 0; index < payload.length; index += 1) {
            payload[index] ^= mask[index % 4];
        }
        frames.push({ fin: Boolean(first & 0x80), opcode: first & 0x0f, payload });
        offset = cursor + length;
    }
    return { frames, rest: buffer.subarray(offset) };
}

/**
 * One accepted connection. Emits "message" with each text message as a string, and
 * "close" once, when either side closes or the socket ends.
 */
export class Connection extends EventEmitter {
    /**
     * :param socket: The upgraded socket.
     * :param head: Bytes the HTTP parser read past the upgrade request.
     */
    constructor(socket, head) {
        super();
        this.socket = socket;
        this.pending = Buffer.alloc(0);
        this.fragments = [];
        this.fragmentBytes = 0;
        this.closed = false;
        socket.on("data", (chunk) => this.receive(chunk));
        socket.on("close", () => this.finish());
        socket.on("error", () => this.finish());
        if (head && head.length) {
            this.receive(head);
        }
    }

    /**
     * Send one text message.
     *
     * :param text: The message.
     */
    send(text) {
        if (!this.closed) {
            this.socket.write(encodeFrame(OP_TEXT, Buffer.from(text, "utf8")));
        }
    }

    /**
     * Start the close handshake.
     *
     * :param code: The close code.
     * :param reason: A short reason.
     */
    close(code = 1000, reason = "") {
        if (this.closed) {
            return;
        }
        const body = Buffer.alloc(2 + Buffer.byteLength(reason));
        body.writeUInt16BE(code, 0);
        body.write(reason, 2);
        this.socket.write(encodeFrame(OP_CLOSE, body));
        this.socket.end();
        this.finish();
    }

    /** Mark the connection closed and tell the listener once. */
    finish() {
        if (!this.closed) {
            this.closed = true;
            this.emit("close");
        }
    }

    /**
     * Read received bytes into frames and act on each.
     *
     * :param chunk: Bytes from the socket.
     */
    receive(chunk) {
        this.pending = Buffer.concat([this.pending, chunk]);
        const decoded = decodeFrames(this.pending);
        if (decoded.error) {
            this.close(1002, decoded.error.slice(0, 120));
            return;
        }
        this.pending = Buffer.from(decoded.rest);
        for (const frame of decoded.frames) {
            this.handle(frame);
            if (this.closed) {
                return;
            }
        }
    }

    /**
     * Act on one frame: answer a ping, finish a close, or gather a text message.
     *
     * :param frame: The decoded frame.
     */
    handle(frame) {
        if (frame.opcode === OP_PING) {
            this.socket.write(encodeFrame(OP_PONG, frame.payload));
        } else if (frame.opcode === OP_PONG) {
            // Nothing to do: this endpoint sends no pings of its own.
        } else if (frame.opcode === OP_CLOSE) {
            this.close(1000);
        } else if (frame.opcode === OP_BINARY) {
            this.close(1003, "this endpoint takes text messages only");
        } else if (frame.opcode === OP_TEXT || frame.opcode === OP_CONTINUATION) {
            if (frame.opcode === OP_TEXT && this.fragments.length) {
                this.close(1002, "a new message started before the last one finished");
                return;
            }
            this.fragments.push(frame.payload);
            this.fragmentBytes += frame.payload.length;
            if (this.fragmentBytes > MAX_MESSAGE_BYTES) {
                this.close(1009, "the message was too large");
                return;
            }
            if (frame.fin) {
                const text = Buffer.concat(this.fragments).toString("utf8");
                this.fragments = [];
                this.fragmentBytes = 0;
                this.emit("message", text);
            }
        } else {
            this.close(1002, "an unknown opcode");
        }
    }
}

/**
 * Accept an HTTP upgrade request as a WebSocket connection.
 *
 * :param request: The upgrade request.
 * :param socket: Its socket.
 * :param head: Bytes read past the request.
 * :return: The connection, or null when the request was not a valid upgrade.
 */
export function accept(request, socket, head) {
    const key = request.headers["sec-websocket-key"];
    const upgrade = String(request.headers.upgrade || "").toLowerCase();
    if (upgrade !== "websocket" || !key || request.headers["sec-websocket-version"] !== "13") {
        socket.end("HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n");
        return null;
    }
    socket.write(
        "HTTP/1.1 101 Switching Protocols\r\n" +
            "Upgrade: websocket\r\n" +
            "Connection: Upgrade\r\n" +
            `Sec-WebSocket-Accept: ${acceptValue(key)}\r\n\r\n`,
    );
    return new Connection(socket, head);
}
