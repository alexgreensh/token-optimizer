// Command handlers: open the dashboard and a manual refresh.
import * as fs from 'fs';
import * as http from 'http';
import * as vscode from 'vscode';
import type { ClaudePaths } from './paths';

const REPO_URL = 'https://github.com/alexgreensh/token-optimizer#install';
// The canonical Claude Code install pair (marketplace add + plugin install).
const CLAUDE_INSTALL_CMD =
  '/plugin marketplace add alexgreensh/token-optimizer\n' +
  '/plugin install token-optimizer@alexgreensh-token-optimizer';

export interface CommandDeps {
  // Accept a getter so openDashboard always resolves paths lazily,
  // picking up any runtime switch that happened after activation.
  getPaths: () => ClaudePaths;
  onConfigChanged: () => void; // re-read from disk + re-render immediately
}

export function registerCommands(
  context: vscode.ExtensionContext,
  deps: CommandDeps
): void {
  context.subscriptions.push(
    vscode.commands.registerCommand('tokenOptimizer.openDashboard', () => openDashboard(deps.getPaths())),
    vscode.commands.registerCommand('tokenOptimizer.refresh', () => deps.onConfigChanged()),
    vscode.commands.registerCommand('tokenOptimizer.install', () => copyInstallCommand()),
    vscode.commands.registerCommand('tokenOptimizer.installDocs', () =>
      vscode.env.openExternal(vscode.Uri.parse(REPO_URL))
    )
  );
}

// Copy the Claude Code install command to the clipboard and tell the user where
// to paste it. The extension can surface the plugin but can't install a CLI
// plugin into Claude Code itself, so the funnel hands off with one paste.
async function copyInstallCommand(): Promise<void> {
  await vscode.env.clipboard.writeText(CLAUDE_INSTALL_CMD);
  const choice = await vscode.window.showInformationMessage(
    'Install command copied. Paste it into Claude Code (run both lines), then reload this window.',
    'All platforms & docs'
  );
  if (choice === 'All platforms & docs') {
    await vscode.env.openExternal(vscode.Uri.parse(REPO_URL));
  }
}

async function openDashboard(paths: ClaudePaths): Promise<void> {
  if (paths.sessionStateDir) {
    vscode.window.showInformationMessage('Copilot supports the Token Optimizer status bar and copilot-summary. Dashboard generation is unavailable.');
    return;
  }
  const cursor = !!paths.cursorSessionsDir;
  const base = 'http://127.0.0.1:' + (cursor ? 24846 : 24842);
  const identity = cursor ? 'token-optimizer-cursor-dashboard-v1' : 'token-optimizer-dashboard-v1';
  if (await daemonAlive(base, identity)) {
    await vscode.env.openExternal(vscode.Uri.parse(base + '/token-optimizer'));
    return;
  }
  if (fs.existsSync(paths.dashboardFile)) {
    await vscode.env.openExternal(vscode.Uri.file(paths.dashboardFile));
    return;
  }
  vscode.window.showInformationMessage(
    cursor ? 'Cursor dashboard unavailable. Check the Cursor installation with cursor-doctor.'
      : 'Token Optimizer dashboard not found yet. Run /token-dashboard once in Claude Code to generate it.'
  );
}

function daemonAlive(base: string, identity: string): Promise<boolean> {
  return new Promise((resolve) => {
    const finish = (ok: boolean) => {
      clearTimeout(timer);
      resolve(ok);
    };
    const req = http.get(base + '/__to_ping', (res) => {
      let body = '';
      res.setEncoding('utf8');
      res.on('data', (chunk: string) => {
        body += chunk;
        if (body.length > 256) {
          finish(false);
          res.destroy();
        }
      });
      res.on('error', () => finish(false));
      res.on('end', () => {
        if (res.statusCode !== 200) return finish(false);
        // The persistent daemon sends text. The interactive server returns JSON.
        if (body.trim() === identity) return finish(true);
        try {
          const ping = JSON.parse(body);
          finish(ping?.ok === true && ping.magic === identity);
        } catch {
          finish(false);
        }
      });
    });
    const timer = setTimeout(() => {
      finish(false);
      req.destroy();
    }, 600);
    req.on('error', () => finish(false));
  });
}
