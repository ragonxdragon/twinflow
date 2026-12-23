// Twilio's request signature, so the voice desk answers only Twilio.
//
// Twilio signs each webhook with HMAC-SHA1 over the full URL it called, followed by each
// POST parameter's name and value with the names sorted, keyed by the account's auth
// token, and sends the base64 digest in the X-Twilio-Signature header. A WebSocket
// upgrade carries no body, so its signature covers the URL alone.
import { createHmac, timingSafeEqual } from "node:crypto";

/**
 * The signature Twilio would send for a request.
 *
 * :param authToken: The account's auth token.
 * :param url: The full URL Twilio called, with any query string.
 * :param params: The POST parameters, as an object of name to value.
 * :return: The base64 HMAC-SHA1 digest.
 */
export function expectedSignature(authToken, url, params = {}) {
    let data = url;
    for (const name of Object.keys(params).sort()) {
        data += name + params[name];
    }
    return createHmac("sha1", authToken).update(Buffer.from(data, "utf8")).digest("base64");
}

/**
 * Whether a request's signature is the one Twilio would send.
 *
 * :param authToken: The account's auth token.
 * :param signature: The X-Twilio-Signature header, or undefined.
 * :param url: The full URL Twilio called.
 * :param params: The POST parameters.
 * :return: True only for a matching signature.
 */
export function validSignature(authToken, signature, url, params = {}) {
    if (!authToken || typeof signature !== "string" || !signature) {
        return false;
    }
    const expected = Buffer.from(expectedSignature(authToken, url, params));
    const given = Buffer.from(signature);
    return expected.length === given.length && timingSafeEqual(expected, given);
}
