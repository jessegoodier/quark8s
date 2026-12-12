// Propagate host CLAUDE_CODE_EXECUTABLE into Paperclip's local Claude ACP config.env so the
// ACP lane uses the workspace image's managed Claude Code binary instead of the older version
// bundled with @anthropic-ai/claude-agent-sdk. Per-agent config.env still takes precedence.
import fs from "node:fs";

const target = "/opt/paperclip/node_modules/@paperclipai/adapter-claude-local/dist/server/acp.js";
const original = `    return {
        ...config,
        model,
        // ACP reads ANTHROPIC_MODEL at startup; keep it aligned with CLI precedence.
        ...(model ? { env: { ...env, ANTHROPIC_MODEL: model } } : {}),`;

const replacement = `    const claudeExecutable = firstNonEmptyString(env.CLAUDE_CODE_EXECUTABLE, inheritedEnv.CLAUDE_CODE_EXECUTABLE);
    const nextEnv = {
        ...env,
        ...(model ? { ANTHROPIC_MODEL: model } : {}),
        ...(claudeExecutable ? { CLAUDE_CODE_EXECUTABLE: claudeExecutable } : {}),
    };
    return {
        ...config,
        model,
        // ACP reads ANTHROPIC_MODEL and CLAUDE_CODE_EXECUTABLE at startup; keep them aligned with host env.
        ...(Object.keys(nextEnv).length > 0 ? { env: nextEnv } : {}),`;

const src = fs.readFileSync(target, "utf8");
if (src.includes(replacement)) {
  process.exit(0);
}
if (!src.includes(original)) {
  throw new Error(`Expected buildClaudeAcpConfig snippet not found in ${target}`);
}
fs.writeFileSync(target, src.replace(original, replacement), "utf8");
