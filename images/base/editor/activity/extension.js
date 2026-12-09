const fs = require("node:fs");
const vscode = require("vscode");

const documentSchemes = new Set(["file", "vscode-remote", "untitled"]);
function activate(context) {
  const activityFile = process.env.WORKSPACE_EDITOR_ACTIVITY;
  if (!activityFile) return;
  let lastWrite = 0;

  function recordActivity(document) {
    if (!documentSchemes.has(document.uri.scheme)) return;
    const now = Date.now();
    if (now - lastWrite < 5000) return;
    try {
      fs.writeFileSync(activityFile, "", { mode: 0o600 });
      lastWrite = now;
    } catch (error) {
      console.error("Could not record quark8s editor activity", error);
    }
  }

  // Dirty text changes include unsaved edits. Opening a tab, background
  // keepalives, and file reloads never advance the timestamp.
  context.subscriptions.push(
    vscode.workspace.onDidChangeTextDocument(({ document, contentChanges }) => {
      if (document.isDirty && contentChanges.length > 0) recordActivity(document);
    }),
    vscode.workspace.onDidSaveTextDocument(recordActivity),
  );
}

exports.activate = activate;
