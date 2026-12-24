#!/usr/bin/env node
/*
 * Minimal remote-exec helper over SSH (password auth, Windows-friendly).
 *
 *   node ops/rsh.js <serverAlias> [--script file] [--cmd "command"] [--timeout ms] [--user name]
 *
 * When --script is used the file content itself is executed as the remote command,
 * which avoids all Windows shell quoting problems.
 */
const fs = require('fs');
const path = require('path');
const { Client } = require('ssh2');

function die(msg) {
  process.stderr.write(msg + '\n');
  process.exit(2);
}

function parseArgs(argv) {
  const out = { timeout: 120000 };
  const positional = [];
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--script') out.script = argv[++i];
    else if (a === '--cmd') out.cmd = argv[++i];
    else if (a === '--timeout') out.timeout = parseInt(argv[++i], 10);
    else if (a === '--user') out.user = argv[++i];
    else if (a === '--port') out.port = parseInt(argv[++i], 10);
    else if (a.startsWith('--')) die('unknown flag: ' + a);
    else positional.push(a);
  }
  out.alias = positional[0];
  out.rest = positional.slice(1);
  return out;
}

const args = parseArgs(process.argv.slice(2));
if (!args.alias) die('usage: node ops/rsh.js <serverAlias> [--script file] [--cmd "command"] [--timeout ms]');

const serversPath = path.join(__dirname, 'servers.json');
const servers = JSON.parse(fs.readFileSync(serversPath, 'utf8'));
const srv = servers[args.alias];
if (!srv) die('unknown server alias: ' + args.alias);

let command;
// Windows-authored scripts may carry CRLF; a remote bash would choke on the \r.
if (args.script) command = fs.readFileSync(path.resolve(args.script), 'utf8').replace(/\r\n/g, '\n');
else if (args.cmd) command = args.cmd;
else if (args.rest.length) command = args.rest.join(' ');
else die('nothing to run: pass --script or --cmd');

const conn = new Client();
let done = false;
let chunks = [];

function finish(code, extra) {
  if (done) return;
  done = true;
  if (extra) process.stderr.write(extra + '\n');
  const text = Buffer.concat(chunks).toString('utf8');
  process.stdout.write(text);
  if (!text.endsWith('\n')) process.stdout.write('\n');
  process.stdout.write('[remote exit: ' + code + ']\n');
  try { conn.end(); } catch (_) {}
  process.exit(code === 0 ? 0 : 1);
}

const timer = setTimeout(() => finish(124, 'TIMEOUT after ' + args.timeout + 'ms'), args.timeout);

async function uploadScript(content) {
  // Upload the script instead of passing it on the remote command line: a
  // `bash -c "<script>"` command line would expose any secret in /proc/cmdline.
  return new Promise((resolve, reject) => {
    conn.sftp((err, sftp) => {
      if (err) return reject(err);
      const remote = `/tmp/.rsh-${Date.now()}-${Math.random().toString(16).slice(2)}.sh`;
      sftp.writeFile(remote, content, { mode: 0o600 }, (writeErr) => {
        sftp.end();
        if (writeErr) return reject(writeErr);
        resolve(remote);
      });
    });
  });
}

async function runRemote() {
  let cmd = command;
  if (args.script) {
    const remote = await uploadScript(command);
    cmd = `bash ${remote}; rc=$?; rm -f ${remote}; exit $rc`;
  }
  return new Promise((resolve) => {
    conn.exec(cmd, { pty: false }, (err, stream) => {
      if (err) return finish(125, 'exec error: ' + err.message);
      stream
        .on('close', (code, signal) => {
          clearTimeout(timer);
          finish(code === null ? (signal ? 128 : 1) : code, signal ? 'signal: ' + signal : undefined);
          resolve();
        })
        .on('data', (d) => chunks.push(d));
      stream.stderr.on('data', (d) => chunks.push(d));
    });
  });
}

conn
  .on('ready', () => {
    runRemote().catch((err) => finish(125, 'exec error: ' + err.message));
  })
  .on('error', (err) => {
    clearTimeout(timer);
    finish(126, 'ssh error: ' + err.message);
  })
  .connect({
    host: srv.host,
    port: args.port || srv.port || 22,
    username: args.user || srv.username,
    password: srv.password,
    privateKey: srv.privateKeyPath ? fs.readFileSync(path.resolve(srv.privateKeyPath)) : undefined,
    readyTimeout: 20000,
    keepaliveInterval: 10000,
    algorithms: srv.algorithms,
  });
