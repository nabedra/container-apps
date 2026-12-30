// Runs in the local half of the editor. The folder it opens belongs to Remote SSH, so every
// file call below travels through that connection. It writes what it saw and closes the editor.
const vscode = require('vscode');
const fs = require('fs');
const path = require('path');

const read = async uri => Buffer.from(await vscode.workspace.fs.readFile(uri)).toString();

exports.activate = async () => {
  const run = JSON.parse(fs.readFileSync(path.join(__dirname, 'run.json')));
  const seen = { version: vscode.version, remote: vscode.env.remoteName };
  try {
    const folder = vscode.workspace.workspaceFolders[0].uri;
    seen.folder = folder.toString(true);
    const file = vscode.Uri.joinPath(folder, 'note.txt');
    const limit = Date.now() + run.seconds * 1000;
    for (;;) {
      try { await vscode.workspace.fs.stat(file); break; } catch (e) {
        if (Date.now() > limit) throw e;
        await new Promise(done => setTimeout(done, 1000));
      }
    }
    const doc = await vscode.workspace.openTextDocument(file);
    const editor = await vscode.window.showTextDocument(doc);
    seen.before = doc.getText();
    const end = doc.lineAt(doc.lineCount - 1).range.end;
    seen.edited = await editor.edit(change => change.insert(end, run.line + '\n'));
    seen.saved = await doc.save();
    seen.after = await read(file);
    if (run.kernel) seen.kernel = (await read(folder.with({ path: '/proc/sys/kernel/osrelease' }))).trim();
  } catch (e) {
    seen.error = String(e);
  }
  fs.writeFileSync(run.out + '.tmp', JSON.stringify(seen));
  fs.renameSync(run.out + '.tmp', run.out);
  await vscode.commands.executeCommand('workbench.action.quit');
};
