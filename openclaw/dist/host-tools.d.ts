/**
 * OpenClaw host tool-id adapter.
 *
 * OpenClaw's standard tool ids are lowercase: `read`, `edit`, `write`,
 * `apply_patch`, `sessions_spawn` (docs/plugins/hooks/reference.md; the
 * `matcher` option on before_tool_call/after_tool_call accepts exactly these
 * ids). Claude Code PascalCase ids ("Read", "Edit", "Task", ...) never reach
 * this plugin on an OpenClaw host, so matching them alone silently disables
 * every in-session hook (issue #384).
 *
 * Ids are matched case-insensitively so both spellings work on any host, and
 * the file path is read from `path` (OpenClaw) with a `file_path` fallback
 * (Claude-shaped callers, and the OpenClaw read tool's own legacy alias).
 */
export declare function toolId(name: string): string;
export declare function isReadTool(name: string): boolean;
export declare function isWriteTool(name: string): boolean;
export declare function isSpawnTool(name: string): boolean;
/**
 * File path carried by a tool call's params. OpenClaw tools take `path`;
 * `file_path` is the Claude Code spelling and an accepted alias on the
 * OpenClaw read tool, so both are honored.
 */
export declare function toolPathParam(params: Record<string, unknown> | undefined): string | undefined;
//# sourceMappingURL=host-tools.d.ts.map