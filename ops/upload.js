#!/usr/bin/env node
/*
 * Recursive SFTP upload helper.
 *
 *   node ops/upload.js <serverAlias> <localPath> <remotePath> [--mode 0644]
 *
 * A directory is created remotely (including parents) and uploaded recursively.
 * A file is written to <remotePath>; if <remotePath> ends with "/" the basename
 * of <localPath> is appended.
 */
const fs = require('fs');
const path = require('path');
const { Client } = require('ssh2');

function die(msg) {
  process.stderr.write(msg + '\n');
  process.exit(2);
}

const argv = process.argv.slice(2);
const positional = [];
let mode = 0o644;
// Config files carry tokens/password hashes; never leave them world-readable.
const modeFor = (remote) => (remote.endsWith('.json') ? 0o600 : mode);
for (let i = 0; i < argv.length; i++) {
  if (argv[i] === '--mode') mode = parseInt(argv[++i], 8);
  else positional.push(argv[i]);
}
const [alias, localPath, remotePath] = positional;
if (!alias || !localPath || !remotePath) {
  die('usage: node ops/upload.js <serverAlias> <localPath> <remotePath> [--mode 0644]');
}

const servers = JSON.parse(fs.readFileSync(path.join(__dirname, 'servers.json'), 'utf8'));
const srv = servers[alias];
if (!srv) die('unknown server alias: ' + alias);
if (!fs.existsSync(localPath)) die('local path does not exist: ' + localPath);

function walk(dir, base, out) {
  // Remote paths are always POSIX, never Windows-style backslashes.
  const basePosix = base.replace(/\\/g, '/').replace(/\/+$/, '');
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === '__pycache__' || entry.name === '.git') continue;
    const abs = path.join(dir, entry.name);
    const rel = basePosix + '/' + entry.name;
    if (entry.isDirectory()) {
      out.push({ type: 'dir', remote: rel });
      walk(abs, rel, out);
    } else if (entry.isFile()) {
      out.push({ type: 'file', local: abs, remote: rel });
    }
  }
  return out;
}

const isDir = fs.statSync(localPath).isDirectory();
const remoteRoot = isDir
  ? remotePath.replace(/\\/g, '/').replace(/\/+$/, '')
  : remotePath.endsWith('/')
    ? path.posix.join(remotePath, path.basename(localPath))
    : remotePath;

const items = isDir ? walk(localPath, remoteRoot, []) : [{ type: 'file', local: localPath, remote: remoteRoot }];
if (isDir) items.unshift({ type: 'dir', remote: remoteRoot });

const conn = new Client();
let uploaded = 0;

function connect() {
  return new Promise((resolve, reject) => {
    conn
      .on('ready', resolve)
      .on('error', reject)
      .connect({
        host: srv.host,
        port: srv.port || 22,
        username: srv.username,
        password: srv.password,
        readyTimeout: 20000,
        keepaliveInterval: 10000,
      });
  });
}

function sftpSession() {
  return new Promise((resolve, reject) => {
    conn.sftp((err, sftp) => (err ? reject(err) : resolve(sftp)));
  });
}

function p(fn, ...args) {
  return new Promise((resolve, reject) => {
    fn(...args, (err, result) => (err ? reject(err) : resolve(result)));
  });
}

async function ensureDir(sftp, dir) {
  const parts = dir.split('/').filter(Boolean);
  let cur = '';
  for (const part of parts) {
    cur += '/' + part;
    try {
      await p(sftp.mkdir.bind(sftp), cur);
    } catch (err) {
      if (err.code !== 4) throw err; // 4 = already exists
    }
  }
}

async function main() {
  await connect();
  const sftp = await sftpSession();
  for (const item of items) {
    if (item.type === 'dir') {
      await ensureDir(sftp, item.remote);
      continue;
    }
    const dir = path.posix.dirname(item.remote);
    await ensureDir(sftp, dir);
    await p(sftp.fastPut.bind(sftp), item.local, item.remote);
    await p(sftp.chmod.bind(sftp), item.remote, modeFor(item.remote));
    uploaded += 1;
    process.stdout.write('  -> ' + item.remote + '\n');
  }
  sftp.end();
  conn.end();
  process.stdout.write(`uploaded ${uploaded} file(s) to ${srv.host}:${remoteRoot}\n`);
}

main().catch((err) => {
  conn.end();
  die('upload failed: ' + err.message);
});
