import { Marked } from "marked";
import DOMPurify from "dompurify";

const form = document.querySelector("#chat-form");
const input = document.querySelector("#message");
const sendButton = document.querySelector("#send");
const resetButton = document.querySelector("#reset");
const stopButton = document.querySelector("#stop");
const welcome = document.querySelector("#welcome");
const conversation = document.querySelector("#conversation");
const messages = document.querySelector("#messages");
const replyStatus = document.querySelector("#reply-status");
const suggestions = document.querySelectorAll("[data-prompt]");

const MAX_EXCHANGES = 5;
const MAX_REQUEST_BYTES = 24 * 1024;
const MAX_REPLY_LENGTH = 1024 * 1024;
const encoder = new TextEncoder();
const history = [];
let pendingReply = null;
const markdown = new Marked({
  gfm: true,
  renderer: {
    html({ text }) { return escapeHtml(text); },
    image({ text }) { return escapeHtml(text); },
    heading({ tokens, depth }) {
      const level = Math.min(depth + 2, 6);
      return `<h${level}>${this.parser.parseInline(tokens)}</h${level}>`;
    },
  },
});

function escapeHtml(text) {
  const element = document.createElement("span");
  element.textContent = text;
  return element.innerHTML;
}

async function showDeploymentInfo() {
  try {
    const response = await fetch("./deployment.json", { cache: "no-store" });
    if (!response.ok) throw new Error(`Metadata request failed: ${response.status}`);
    const metadata = await response.json();
    if (typeof metadata.image === "string" && metadata.image) {
      document.querySelector("#deployment-image").textContent = metadata.image;
    }
    if (typeof metadata.deployedAt === "string" && metadata.deployedAt.endsWith("Z")) {
      const timestamp = new Date(metadata.deployedAt);
      if (!Number.isNaN(timestamp.getTime())) {
        const element = document.querySelector("#deployment-time");
        element.dateTime = metadata.deployedAt;
        element.textContent = `${timestamp.toISOString().replace("T", " ").replace(".000Z", " UTC").replace("Z", " UTC")}`;
      }
    }
  } catch (error) {
    console.error("Deployment metadata is unavailable.", error);
  }
}

function updateSendState() {
  sendButton.disabled = pendingReply !== null || input.value.trim().length === 0;
  sendButton.hidden = pendingReply !== null;
  stopButton.hidden = pendingReply === null;
  suggestions.forEach((button) => { button.disabled = pendingReply !== null; });
}

function renderAssistantMessage(body, text) {
  const positions = [...body.querySelectorAll(".table-scroll")].map((table) => table.scrollLeft);
  const fragment = DOMPurify.sanitize(markdown.parse(text), {
    RETURN_DOM_FRAGMENT: true,
    ALLOWED_TAGS: ["p", "br", "h3", "h4", "h5", "h6", "ul", "ol", "li", "strong",
      "em", "del", "a", "blockquote", "pre", "code", "hr", "table", "thead", "tbody", "tr", "th", "td"],
    ALLOWED_ATTR: ["href", "title", "start"],
    ALLOWED_URI_REGEXP: /^https?:\/\//i,
  });
  fragment.querySelectorAll("a[href]").forEach((link) => {
    link.target = "_blank";
    link.rel = "noopener noreferrer";
  });
  fragment.querySelectorAll("table").forEach((table, index) => {
    const wrapper = document.createElement("div");
    wrapper.className = "table-scroll";
    wrapper.tabIndex = 0;
    wrapper.setAttribute("role", "region");
    wrapper.setAttribute("aria-label", `Response table ${index + 1}; scroll horizontally for more columns`);
    table.replaceWith(wrapper);
    wrapper.append(table);
  });
  body.replaceChildren(fragment);
  body.querySelectorAll(".table-scroll").forEach((table, index) => {
    table.scrollLeft = positions[index] || 0;
  });
}

async function* readEvents(response) {
  if (!response.body) throw new Error("Streaming is unavailable in this browser.");
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let buffer = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      let boundary;
      while ((boundary = /\r?\n\r?\n/.exec(buffer)) !== null) {
        const frame = buffer.slice(0, boundary.index);
        buffer = buffer.slice(boundary.index + boundary[0].length);
        if (frame.length > MAX_REPLY_LENGTH) throw new Error("The response is too large.");
        let event = "message";
        const data = [];
        for (const line of frame.split(/\r?\n/)) {
          if (line.startsWith("event:")) event = line.slice(6).trim();
          if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
        }
        if (data.length) yield { event, data: JSON.parse(data.join("\n")) };
      }
      if (buffer.length > MAX_REPLY_LENGTH) throw new Error("The response is too large.");
      if (done) return;
    }
  } finally {
    reader.releaseLock();
  }
}

function appendMessage(role, text, model = null) {
  const article = document.createElement("article");
  article.className = `message message-${role}`;
  const label = document.createElement("h2");
  label.className = "message-label";
  label.textContent = role === "user" ? "You" : "Ski School";
  const body = document.createElement(role === "assistant" ? "div" : "p");
  body.className = "message-body";
  if (role === "assistant" && text) {
    renderAssistantMessage(body, text);
  } else {
    body.textContent = text;
  }
  article.append(label, body);
  if (role === "assistant") {
    const attribution = document.createElement("p");
    attribution.className = "message-model";
    attribution.hidden = !text;
    attribution.textContent = typeof model === "string" && model.trim()
      ? `Model: ${model.trim()}`
      : "Model unavailable";
    article.append(attribution);
  }
  messages.append(article);
  return article;
}

function messageBody(message) {
  const exchanges = history.slice();
  while (true) {
    const body = JSON.stringify({ message, history: exchanges });
    if (encoder.encode(body).byteLength <= MAX_REQUEST_BYTES) return body;
    if (exchanges.length === 0) throw new Error("The chat request is too large.");
    exchanges.shift();
  }
}

async function submitMessage(text) {
  const message = text.trim();
  if (!message || pendingReply !== null) return;
  const currentReply = new AbortController();
  pendingReply = currentReply;
  welcome.hidden = true;
  conversation.hidden = false;
  appendMessage("user", message);
  input.value = "";
  replyStatus.textContent = "Ski School is thinking...";
  const assistant = appendMessage("assistant", "");
  const body = assistant.querySelector(".message-body");
  body.hidden = true;
  assistant.setAttribute("aria-busy", "true");
  let reply = "";
  let renderTimer = null;
  let completed = false;
  function paint() {
    renderTimer = null;
    if (pendingReply !== currentReply) return;
    const follow = document.documentElement.scrollHeight - window.innerHeight - window.scrollY < 160;
    body.hidden = !reply.trim();
    renderAssistantMessage(body, reply);
    if (follow) window.scrollTo(0, document.documentElement.scrollHeight);
  }
  updateSendState();
  form.scrollIntoView({ block: "nearest" });
  try {
    const result = await fetch("/api/messages", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: messageBody(message),
      cache: "no-store",
      credentials: "omit",
      signal: currentReply.signal,
    });
    if (!result.ok) {
      const data = result.headers.get("content-type")?.startsWith("application/json")
        ? await result.json() : null;
      throw new Error(typeof data?.error === "string" ? data.error : "The service is unavailable.");
    }
    if (!result.headers.get("content-type")?.startsWith("text/event-stream")) {
      throw new Error("The service did not return a streaming response.");
    }
    for await (const { event, data } of readEvents(result)) {
      if (pendingReply !== currentReply) return;
      currentReply.signal.throwIfAborted();
      if (event === "delta" && typeof data?.text === "string") {
        reply += data.text;
        if (reply.length > MAX_REPLY_LENGTH) throw new Error("The response is too large.");
        if (reply.trim() && replyStatus.textContent !== "Ski School is responding...") {
          replyStatus.textContent = "Ski School is responding...";
        }
        if (renderTimer === null) renderTimer = setTimeout(paint, 60);
      } else if (event === "done" && typeof data?.reply === "string" && data.reply.trim()
          && data.reply.length <= MAX_REPLY_LENGTH) {
        reply = data.reply;
        clearTimeout(renderTimer);
        paint();
        const attribution = assistant.querySelector(".message-model");
        attribution.hidden = false;
        attribution.textContent = typeof data.model === "string" && data.model.trim()
          ? `Model: ${data.model.trim()}` : "Model unavailable";
        history.push({ user: message, assistant: reply });
        if (history.length > MAX_EXCHANGES) history.shift();
        completed = true;
        replyStatus.textContent = "Response complete.";
        break;
      } else if (event === "error" && typeof data?.error === "string") {
        throw new Error(data.error);
      } else {
        throw new Error("The service returned an invalid response.");
      }
    }
    if (!completed) throw new Error("The response ended before it was complete.");
  } catch (error) {
    if (pendingReply !== currentReply) return;
    if (!input.value.trim()) input.value = message;
    clearTimeout(renderTimer);
    paint();
    const stopped = currentReply.signal.aborted;
    const status = stopped ? "Response stopped." : "Response interrupted.";
    const note = document.createElement("p");
    note.className = "message-state";
    note.textContent = `${status} ${reply ? "Partial answer; not included in chat history." : "No answer received."}`;
    assistant.append(note);
    replyStatus.textContent = stopped
      ? "Response stopped. You can send the message again."
      : `${error.message} You can send the message again.`;
  } finally {
    clearTimeout(renderTimer);
    currentReply.abort();
    assistant.removeAttribute("aria-busy");
    if (pendingReply === currentReply) {
      pendingReply = null;
      const focusComposer = document.activeElement === stopButton;
      updateSendState();
      if (focusComposer) input.focus({ preventScroll: true });
    }
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  submitMessage(input.value);
});
input.addEventListener("input", updateSendState);
input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (!sendButton.disabled) form.requestSubmit();
  }
});
suggestions.forEach((button) => {
  button.addEventListener("click", () => submitMessage(button.dataset.prompt));
});
stopButton.addEventListener("click", () => {
  pendingReply?.abort();
});
resetButton.addEventListener("click", () => {
  pendingReply?.abort();
  pendingReply = null;
  history.length = 0;
  messages.replaceChildren();
  welcome.hidden = false;
  conversation.hidden = true;
  input.value = "";
  replyStatus.textContent = "New chat started.";
  input.focus({ preventScroll: true });
  welcome.scrollIntoView({ block: "start" });
  updateSendState();
});

showDeploymentInfo();
updateSendState();
