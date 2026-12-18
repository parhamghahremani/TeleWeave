/**
 * Telegram WebSocket Relay Worker — TeleWeave v2.0.0
 * ==================================================
 *
 * Purpose
 * -------
 * Relays binary WebSocket messages between TeleWeave and Telegram's
 * official WebSocket MTProto endpoints.
 *
 * Client route:
 *   wss://<worker-host>/<dc-host>/apiws
 *
 * Example upstream:
 *   wss://venus-1.web.telegram.org/apiws
 *
 * HTTP health check:
 *   GET https://<worker-host>/health
 *
 * Compatibility
 * -------------
 * - Keeps the existing /<dc-host>/apiws route and /health endpoint.
 * - Does not require Authentication or external services.
 * - Does not pin or guarantee the Worker's outbound IP address.
 * - Only accepts hosts under *.web.telegram.org.
 *
 * Important
 * ---------
 * This Worker is a transport relay, not a Telegram session manager.
 * It cannot prevent TeleWeave (or another process) from opening two
 * Telegram connections with the same authorization key. Session
 * ownership and reconnect serialization must be enforced by TeleWeave.
 */

const WORKER_VERSION = "2.0.0";
const TELEGRAM_HOST_PATTERN = /^([a-z]+)(-1)?\.web\.telegram\.org(?::([0-9]{1,5}))?$/i;

const DEFAULT_UPSTREAM_PORT = 443;
const MAX_MESSAGE_SIZE = 32 * 1024 * 1024;
// Bound queued payloads in each direction. WebSocket has no native
// backpressure API; close a congested relay rather than buffering forever.
const MAX_PENDING_BYTES_PER_DIRECTION = 32 * 1024 * 1024;
const MAX_CLOSE_REASON_BYTES = 123;

const RESPONSE_HEADERS = {
  "Cache-Control": "no-store",
  "Content-Type": "text/plain; charset=utf-8",
  "X-Content-Type-Options": "nosniff",
};

export default {
  async fetch(request) {
    const url = new URL(request.url);

    // Lightweight worker health check. This verifies that the Worker is
    // responding; it deliberately does not create a Telegram connection.
    if (url.pathname === "/health" || url.pathname === "/health/") {
      if (request.method !== "GET" && request.method !== "HEAD") {
        return textResponse("method not allowed", 405, {
          Allow: "GET, HEAD",
        });
      }

      return new Response(request.method === "HEAD" ? null : "OK", {
        status: 200,
        headers: RESPONSE_HEADERS,
      });
    }

    const destination = parseDestination(url.pathname);
    if (!destination) {
      return textResponse("not found", 404);
    }
    if (destination.error) {
      return textResponse(destination.message, destination.status);
    }

    if (request.method !== "GET") {
      return textResponse("method not allowed", 405, {
        Allow: "GET",
      });
    }

    if (request.headers.get("Upgrade")?.trim().toLowerCase() !== "websocket") {
      return textResponse("expected websocket upgrade", 400);
    }

    const connectionId = crypto.randomUUID();
    const startedAt = Date.now();
    const { host, port } = destination;

    log("info", "upstream_connecting", connectionId, {
      destination: host,
      port,
      version: WORKER_VERSION,
    });

    let upstreamResponse;
    try {
      // Do not forward CF-Connecting-IP or X-Forwarded-For. They do not
      // control the network-level source IP of this outbound connection.
      const upstreamRequest = new Request(
        `https://${host}:${port}/apiws`,
        {
          headers: {
            Upgrade: "websocket",
            "Sec-WebSocket-Protocol": "binary",
          },
        },
      );

      upstreamResponse = await fetch(upstreamRequest);
    } catch (error) {
      log("error", "upstream_connect_failed", connectionId, {
        destination: host,
        port,
        error: describeError(error),
      });
      return textResponse("upstream connection failed", 502);
    }

    if (upstreamResponse.status !== 101 || !upstreamResponse.webSocket) {
      log("warn", "upstream_handshake_rejected", connectionId, {
        destination: host,
        port,
        upstreamStatus: upstreamResponse.status,
      });
      return textResponse(
        `upstream websocket handshake failed (${upstreamResponse.status})`,
        502,
      );
    }

    const telegramSocket = upstreamResponse.webSocket;
    let clientSocket;
    let relaySocket;

    try {
      // WebSocketPair is an indexed object in the Workers runtime.
      const pair = new WebSocketPair();
      clientSocket = pair[0];
      relaySocket = pair[1];

      // Set binaryType before accept(), so the runtime consistently delivers
      // binary messages as ArrayBuffers regardless of compatibility date.
      relaySocket.binaryType = "arraybuffer";
      telegramSocket.binaryType = "arraybuffer";

      const relay = createRelay({
        connectionId,
        host,
        port,
        startedAt,
        clientSocket: relaySocket,
        telegramSocket,
      });

      // Attach handlers before accepting either socket so no early message
      // or close event can be missed.
      relay.attach();

      // Half-open mode is required for a proxy to coordinate the close
      // handshake independently on both sides.
      relaySocket.accept({ allowHalfOpen: true });
      telegramSocket.accept({ allowHalfOpen: true });

      log("info", "relay_open", connectionId, {
        destination: host,
        port,
      });
    } catch (error) {
      log("error", "relay_initialization_failed", connectionId, {
        destination: host,
        port,
        error: describeError(error),
      });

      safeClose(relaySocket, 1011, "Relay initialization failed");
      safeClose(telegramSocket, 1011, "Relay initialization failed");
      return textResponse("relay initialization failed", 502);
    }

    return new Response(null, {
      status: 101,
      webSocket: clientSocket,
    });
  },
};

/**
 * Parse and validate /<telegram-host>[:port]/apiws.
 * Returns either a destination object or a structured route error.
 */
function parseDestination(pathname) {
  const parts = pathname.split("/").filter(Boolean);

  if (parts.length !== 2 || parts[1].toLowerCase() !== "apiws") {
    return null;
  }

  let rawHost;
  try {
    rawHost = decodeURIComponent(parts[0]).toLowerCase();
  } catch {
    return {
      error: true,
      status: 400,
      message: "invalid destination encoding",
    };
  }

  const match = rawHost.match(TELEGRAM_HOST_PATTERN);
  if (!match) {
    return {
      error: true,
      status: 403,
      message: "forbidden destination",
    };
  }

  const port = match[3] === undefined
    ? DEFAULT_UPSTREAM_PORT
    : Number(match[3]);

  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    return {
      error: true,
      status: 400,
      message: "invalid destination port",
    };
  }

  return {
    host: `${match[1]}${match[2] ?? ""}.web.telegram.org`,
    port,
  };
}

/** Create and configure a bidirectional, ordered binary relay. */
function createRelay({
  connectionId,
  host,
  port,
  startedAt,
  clientSocket,
  telegramSocket,
}) {
  let phase = "initializing";
  let closeStarted = false;
  let closeLogged = false;
  let clientCloseSeen = false;
  let telegramCloseSeen = false;
  let closeDetails = null;

  const stats = {
    clientToTelegramBytes: 0,
    telegramToClientBytes: 0,
    clientToTelegramMessages: 0,
    telegramToClientMessages: 0,
  };

  const queues = {
    clientToTelegram: {
      pendingBytes: 0,
      tail: Promise.resolve(),
    },
    telegramToClient: {
      pendingBytes: 0,
      tail: Promise.resolve(),
    },
  };

  function emit(level, event, extra = {}) {
    log(level, event, connectionId, {
      destination: host,
      port,
      ...extra,
    });
  }

  function finishIfClosed() {
    if (closeLogged || !clientCloseSeen || !telegramCloseSeen) return;

    closeLogged = true;
    phase = "closed";

    emit("info", "relay_closed", {
      durationMs: Date.now() - startedAt,
      closeCode: closeDetails?.code ?? null,
      closeReason: closeDetails?.reason ?? "",
      ...stats,
    });
  }

  function beginClose(code, reason, source) {
    const normalized = normalizeClose(code, reason);

    if (!closeStarted) {
      closeStarted = true;
      phase = "closing";
      closeDetails = normalized;
      emit("warn", "relay_closing", {
        source: source ?? "internal",
        closeCode: normalized.code,
        closeReason: normalized.reason,
      });
    }

    // Calling close() on the source socket is intentional in allowHalfOpen
    // mode: it completes that side's close handshake. Repeated calls are
    // safely ignored by the runtime once the socket is closing or closed.
    safeClose(clientSocket, normalized.code, normalized.reason);
    safeClose(telegramSocket, normalized.code, normalized.reason);
  }

  function handleClose(side, eventOrCode, maybeReason) {
    const event = readCloseEvent(eventOrCode, maybeReason);
    const normalized = normalizeClose(event.code, event.reason);

    if (side === "client") {
      clientCloseSeen = true;
    } else {
      telegramCloseSeen = true;
    }

    emit("info", "socket_closed", {
      side,
      receivedCode: event.code,
      receivedReason: truncateCloseReason(event.reason),
      wasClean: event.wasClean,
    });

    if (!closeStarted) {
      beginClose(normalized.code, normalized.reason, side);
    } else {
      safeClose(clientSocket, closeDetails.code, closeDetails.reason);
      safeClose(telegramSocket, closeDetails.code, closeDetails.reason);
    }

    finishIfClosed();
  }

  function handleError(side, event) {
    const error = event?.error ?? event;
    emit("error", "socket_error", {
      side,
      error: describeError(error),
    });
    beginClose(1011, "WebSocket transport error", side);
  }

  function enqueueBinary(direction, destinationSocket, data) {
    if (phase !== "open") return;

    const size = getBinarySize(data);
    if (size === null) {
      emit("warn", "non_binary_message_rejected", { direction });
      beginClose(1003, "Binary WebSocket messages required", direction);
      return;
    }

    if (size > MAX_MESSAGE_SIZE) {
      emit("warn", "message_too_large", {
        direction,
        messageBytes: size,
        maxBytes: MAX_MESSAGE_SIZE,
      });
      beginClose(1009, "Message too large", direction);
      return;
    }

    const queue = queues[direction];
    if (queue.pendingBytes + size > MAX_PENDING_BYTES_PER_DIRECTION) {
      emit("warn", "relay_queue_limit_reached", {
        direction,
        pendingBytes: queue.pendingBytes,
        incomingBytes: size,
        maxPendingBytes: MAX_PENDING_BYTES_PER_DIRECTION,
      });
      beginClose(1013, "Relay temporarily overloaded", direction);
      return;
    }

    queue.pendingBytes += size;

    // A Promise chain preserves message order even if a Blob conversion
    // takes longer than conversion of a later message.
    queue.tail = queue.tail.then(async () => {
      try {
        if (phase !== "open") return;

        const payload = await toArrayBuffer(data);
        if (payload.byteLength !== size) {
          throw new Error("Binary payload size changed during conversion");
        }

        if (phase !== "open") return;
        if (destinationSocket.readyState !== WebSocket.OPEN) {
          throw new Error("Destination WebSocket is not open");
        }

        destinationSocket.send(payload);

        if (direction === "clientToTelegram") {
          stats.clientToTelegramBytes += size;
          stats.clientToTelegramMessages += 1;
        } else {
          stats.telegramToClientBytes += size;
          stats.telegramToClientMessages += 1;
        }
      } catch (error) {
        emit("error", "binary_forward_failed", {
          direction,
          messageBytes: size,
          error: describeError(error),
        });
        beginClose(1011, "Binary relay failed", direction);
      } finally {
        queue.pendingBytes = Math.max(0, queue.pendingBytes - size);
      }
    });
  }

  return {
    attach() {
      phase = "open";

      clientSocket.addEventListener("message", (event) => {
        enqueueBinary("clientToTelegram", telegramSocket, event.data);
      });
      telegramSocket.addEventListener("message", (event) => {
        enqueueBinary("telegramToClient", clientSocket, event.data);
      });

      clientSocket.addEventListener("close", (event, reason) => {
        handleClose("client", event, reason);
      });
      telegramSocket.addEventListener("close", (event, reason) => {
        handleClose("telegram", event, reason);
      });

      clientSocket.addEventListener("error", (event) => {
        handleError("client", event);
      });
      telegramSocket.addEventListener("error", (event) => {
        handleError("telegram", event);
      });
    },
  };
}

function getBinarySize(data) {
  if (data instanceof ArrayBuffer) return data.byteLength;
  if (ArrayBuffer.isView(data)) return data.byteLength;
  if (typeof Blob !== "undefined" && data instanceof Blob) return data.size;
  return null;
}

async function toArrayBuffer(data) {
  if (data instanceof ArrayBuffer) return data;

  if (ArrayBuffer.isView(data)) {
    return data.buffer.slice(
      data.byteOffset,
      data.byteOffset + data.byteLength,
    );
  }

  if (typeof Blob !== "undefined" && data instanceof Blob) {
    return data.arrayBuffer();
  }

  throw new TypeError("Unsupported WebSocket message type");
}

function readCloseEvent(eventOrCode, maybeReason) {
  // The event-object form follows the standard WebSocket API. The numeric
  // form is retained defensively for older Workers runtime behavior.
  if (typeof eventOrCode === "number") {
    return {
      code: eventOrCode,
      reason: typeof maybeReason === "string" ? maybeReason : "",
      wasClean: null,
    };
  }

  return {
    code: Number.isInteger(eventOrCode?.code) ? eventOrCode.code : 1006,
    reason: typeof eventOrCode?.reason === "string" ? eventOrCode.reason : "",
    wasClean: typeof eventOrCode?.wasClean === "boolean"
      ? eventOrCode.wasClean
      : null,
  };
}

function normalizeClose(code, reason) {
  const validCodes = new Set([
    1000, 1001, 1002, 1003, 1007, 1008, 1009,
    1010, 1011, 1012, 1013, 1014,
  ]);

  const normalizedCode = validCodes.has(code) || (code >= 3000 && code <= 4999)
    ? code
    : 1011;

  return {
    code: normalizedCode,
    reason: truncateCloseReason(reason),
  };
}

function truncateCloseReason(reason) {
  if (typeof reason !== "string" || reason.length === 0) return "";

  const encoder = new TextEncoder();
  let result = "";
  let bytes = 0;

  for (const character of reason) {
    const characterBytes = encoder.encode(character).byteLength;
    if (bytes + characterBytes > MAX_CLOSE_REASON_BYTES) break;
    result += character;
    bytes += characterBytes;
  }

  return result;
}

function safeClose(socket, code, reason) {
  if (!socket) return;

  try {
    if (socket.readyState === WebSocket.CLOSED) return;
    const normalized = normalizeClose(code, reason);
    socket.close(normalized.code, normalized.reason);
  } catch {
    // A close can race with a remote close or runtime teardown. The relay's
    // close/error handlers record the observable outcome without masking it.
  }
}

function describeError(error) {
  if (error instanceof Error) {
    return `${error.name}: ${error.message}`.slice(0, 240);
  }
  if (typeof error === "string") return error.slice(0, 240);
  return "Unknown transport error";
}

function log(level, event, connectionId, details = {}) {
  const entry = {
    timestamp: new Date().toISOString(),
    level,
    component: "telegram-websocket-relay",
    event,
    connectionId,
    ...details,
  };

  const line = JSON.stringify(entry);
  if (level === "error") {
    console.error(line);
  } else if (level === "warn") {
    console.warn(line);
  } else {
    console.log(line);
  }
}

function textResponse(message, status, extraHeaders = {}) {
  return new Response(message, {
    status,
    headers: {
      ...RESPONSE_HEADERS,
      ...extraHeaders,
    },
  });
}