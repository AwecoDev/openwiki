import assert from "node:assert/strict";
import test from "node:test";
import { HumanMessage, ToolMessage } from "@langchain/core/messages";
import {
  DEFAULT_OPENAI_MAX_TOKENS,
  normalizeToolMessages,
  resolveOpenAIMaxTokens,
  SafeChatOpenAI,
} from "../src/agent/index.js";

test("normalizeToolMessages decodes valid UTF-8 file blocks to plain text", () => {
  const goMod = "module example.com/service\n\ngo 1.24.0\n";
  const encoded = Buffer.from(goMod, "utf-8").toString("base64");

  const toolMsg = new ToolMessage({
    content: [
      {
        type: "file",
        mimeType: "text/plain",
        data: encoded,
      },
    ],
    name: "read_file",
    tool_call_id: "call_1",
  });

  const humanMsg = new HumanMessage("keep untouched");
  const normalized = normalizeToolMessages([humanMsg, toolMsg]);

  assert.equal(normalized[0], humanMsg);
  assert.ok(normalized[1] instanceof ToolMessage);
  assert.equal(normalized[1].content, goMod);
  assert.equal(normalized[1].tool_call_id, "call_1");
  assert.equal(normalized[1].name, "read_file");
});

test("normalizeToolMessages replaces invalid UTF-8 binary file blocks with placeholder", () => {
  const pngHeader = Buffer.from([
    0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0xff, 0xfe,
  ]);
  const encoded = pngHeader.toString("base64");

  const toolMsg = new ToolMessage({
    content: [
      {
        type: "file",
        mimeType: "image/png",
        data: encoded,
      },
    ],
    name: "read_file",
    tool_call_id: "call_2",
  });

  const [normalized] = normalizeToolMessages([toolMsg]);
  assert.ok(normalized instanceof ToolMessage);
  assert.equal(
    normalized.content,
    `[binary file omitted: image/png, ${pngHeader.length} bytes]`,
  );
});

test("normalizeToolMessages falls back to application/octet-stream when mimeType is absent", () => {
  const raw = Buffer.from([0xff, 0xfe, 0xfd]);
  const toolMsg = new ToolMessage({
    content: [
      {
        type: "file",
        data: raw.toString("base64"),
      },
    ],
    tool_call_id: "call_3",
  });

  const [normalized] = normalizeToolMessages([toolMsg]);
  assert.ok(normalized instanceof ToolMessage);
  assert.equal(
    normalized.content,
    `[binary file omitted: application/octet-stream, ${raw.length} bytes]`,
  );
});

test("SafeChatOpenAI defaults maxTokens to 49152 and respects OPENWIKI_MAX_TOKENS", () => {
  const prev = process.env.OPENWIKI_MAX_TOKENS;
  try {
    delete process.env.OPENWIKI_MAX_TOKENS;
    const defaultClient = new SafeChatOpenAI({
      apiKey: "test-key",
      model: "openwiki",
    });
    assert.equal(defaultClient.maxTokens, 49152);
    assert.equal(DEFAULT_OPENAI_MAX_TOKENS, 49152);

    assert.equal(resolveOpenAIMaxTokens("32768"), 32768);
    assert.equal(resolveOpenAIMaxTokens("not-a-number"), 49152);
    assert.equal(resolveOpenAIMaxTokens("-100"), 49152);
    assert.equal(resolveOpenAIMaxTokens("0"), 49152);
    assert.equal(resolveOpenAIMaxTokens("12.5"), 49152);
  } finally {
    if (prev === undefined) {
      delete process.env.OPENWIKI_MAX_TOKENS;
    } else {
      process.env.OPENWIKI_MAX_TOKENS = prev;
    }
  }
});
