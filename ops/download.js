#!/usr/bin/env node
/*
 * SFTP download helper.
 *
 *   node ops/download.js <serverAlias> <remotePath> <localPath>
 */
const fs = require('fs');
const path = require('path');
const { Client } = require('ssh2');

function die(msg) {
  process.stderr.write(msg + '\n');
  process.exit(2);
}

const [alias, remotePath, localPath] = process.argv.slice(2);
if (!alias || !remotePath || !localPath) {
  die('usage: node ops/download.js <serverAlias> <remotePath> <localPath>');
}

const servers = JSON.parse(fs.readFileSync(path.join(__dirname, 'servers.json'), 'utf8'));
const srv = servers[alias];
if (!srv) die('unknown server alias: ' + alias);

const conn = new Client();
conn
  .on('ready', () => {
    conn.sftp((err, sftp) => {
      if (err) die('sftp error: ' + err.message);
      fs.mkdirSync(path.dirname(path.resolve(localPath)), { recursive: true });
      sftp.fastGet(remotePath, path.resolve(localPath), (err2) => {
        if (err2) die('download failed: ' + err2.message);
        const size = fs.statSync(path.resolve(localPath)).size;
        process.stdout.write(`downloaded ${remotePath} -> ${localPath} (${size} bytes)\n`);
        sftp.end();
        conn.end();
      });
    });
  })
  .on('error', (err) => die('ssh error: ' + err.message))
  .connect({
    host: srv.host,
    port: srv.port || 22,
    username: srv.username,
    password: srv.password,
    readyTimeout: 20000,
  });
