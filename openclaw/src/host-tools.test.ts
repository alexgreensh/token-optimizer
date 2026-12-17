/**
 * Regression tests for issue #384: the in-session hooks matched Claude Code
 * tool ids ("Read", "Edit", "Task") and params ("file_path"), which never
 * appear on an OpenClaw host, so read interception, write invalidation, and
 * the pre-fanout checkpoint never fired.
 *
 * OpenClaw 2026.12.x standard tool ids are lowercase (read, edit, write,
 * apply_patch, sessions_spawn) and the read tool's path param is `path`
 * (docs/plugins/hooks/reference.md; src/agents/sessions/tools/read.ts).
 */
import { test, expect } from "bun:test";

import { isReadTool, isWriteTool, isSpawnTool, toolPathParam } from "./host-tools";

test("read tool: OpenClaw lowercase id matches", () => {
  expect(isReadTool("read")).toBe(true);
  expect(isReadTool("exec")).toBe(false);
  expect(isReadTool("write")).toBe(false);
});

test("read tool: legacy PascalCase spelling still matches", () => {
  expect(isReadTool("Read")).toBe(true);
  expect(isReadTool("READ")).toBe(true);
});

test("write tools: OpenClaw ids match, including apply_patch", () => {
  expect(isWriteTool("edit")).toBe(true);
  expect(isWriteTool("write")).toBe(true);
  expect(isWriteTool("apply_patch")).toBe(true);
  expect(isWriteTool("read")).toBe(false);
  expect(isWriteTool("exec")).toBe(false);
  expect(isWriteTool("sessions_spawn")).toBe(false);
});

test("write tools: legacy Claude Code spellings still match", () => {
  expect(isWriteTool("Edit")).toBe(true);
  expect(isWriteTool("Write")).toBe(true);
  expect(isWriteTool("MultiEdit")).toBe(true);
  expect(isWriteTool("NotebookEdit")).toBe(true);
});

test("spawn tools: OpenClaw sessions_spawn matches", () => {
  expect(isSpawnTool("sessions_spawn")).toBe(true);
  expect(isSpawnTool("exec")).toBe(false);
  expect(isSpawnTool("read")).toBe(false);
});

test("spawn tools: legacy Agent/Task spellings still match", () => {
  expect(isSpawnTool("Agent")).toBe(true);
  expect(isSpawnTool("Task")).toBe(true);
});

test("toolPathParam: OpenClaw `path` wins, file_path is the alias", () => {
  expect(toolPathParam({ path: "/a/b.txt" })).toBe("/a/b.txt");
  expect(toolPathParam({ file_path: "/a/b.txt" })).toBe("/a/b.txt");
  expect(toolPathParam({ path: "/x.txt", file_path: "/y.txt" })).toBe("/x.txt");
  expect(toolPathParam({ path: "" })).toBeUndefined();
  expect(toolPathParam({ path: 42 })).toBeUndefined();
  expect(toolPathParam({})).toBeUndefined();
  expect(toolPathParam(undefined)).toBeUndefined();
});
