#!/usr/bin/env node
/*
 * Injects one synthetic OneBot V11 private-message event into AstrBot's
 * aiocqhttp reverse-WS server, to verify the full path:
 *
 *   synthetic event -> AstrBot -> gateway -> NapCat -> real QQ message
 *
 * The helper connects as an extra `event` role client (AstrBot supports several
 * event clients); the bot's reply still goes out through the adapter gateway
 * because that is the registered `api`/`universal` client for this self_id.
 *
 *   ASTRBOT_PASS=... ASTRBOT_WS_TOKEN=... node ops/inject_test_event.js \
 *     --user <ADMIN_QQ> --self <BOT_QQ> --text "测试"
 */
const WebSocket = require('ws');

const BASE = process.env.ASTRBOT_BASE || 'http://127.0.0.1:6185';
const USER = process.env.ASTRBOT_USER || 'astrbot';
const PASS = process.env.ASTRBOT_PASS || '';
const WS_URL = process.env.ASTRBOT_WS || 'ws://127.0.0.1:6199/ws';
const TOKEN = process.env.ASTRBOT_WS_TOKEN || '';

function argOf(name, fallback) {
  const i = process.argv.indexOf('--' + name);
  return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : fallback;
}

async function main() {
  if (!PASS || !TOKEN) {
    throw new Error('set ASTRBOT_PASS (AstrBot WebUI password) and ASTRBOT_WS_TOKEN (aiocqhttp ws_reverse_token)');
  }
  const targetUser = Number(argOf('user', process.env.ADMIN_QQ || ''));
  if (!targetUser) throw new Error('pass --user <QQ> (or set ADMIN_QQ)');
  const text = argOf('text', '适配器连通性测试');
  const selfId = Number(argOf('self', process.env.BOT_QQ || ''));
  if (!selfId) throw new Error('pass --self <bot QQ> (or set BOT_QQ)');

  const res = await fetch(BASE + '/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username: USER, password: PASS }),
  });
  const token = (await res.json()).data.token;
  const bots = await (await fetch(BASE + '/api/v1/bots', {
    headers: { Authorization: 'Bearer ' + token },
  })).json();
  const platformId = bots.data.bots.find((b) => b.id !== 'default')?.id;
  if (!platformId) throw new Error('no aiocqhttp platform configured');

  const ws = new WebSocket(WS_URL, {
    headers: {
      Authorization: 'Bearer ' + TOKEN,
      'X-Client-Role': 'event',
      'X-Self-ID': String(selfId),
    },
  });

  const now = Math.floor(Date.now() / 1000);
  ws.on('open', () => {
    ws.send(JSON.stringify({
      post_type: 'meta_event',
      meta_event_type: 'lifecycle',
      sub_type: 'connect',
      time: now,
      self_id: selfId,
    }));
    setTimeout(() => {
      const event = {
        post_type: 'message',
        message_type: 'private',
        sub_type: 'friend',
        time: now,
        self_id: selfId,
        user_id: targetUser,
        message_id: 900000 + (now % 100000),
        message: [{ type: 'text', data: { text } }],
        raw_message: text,
        font: 0,
        sender: { user_id: targetUser, nickname: '\u6d4b\u8bd5\u7528\u6237', sex: 'unknown', age: 0 },
      };
      ws.send(JSON.stringify(event));
      console.log('injected private message event', { platformId, targetUser, text });
    }, 400);
  });
  ws.on('error', (err) => {
    console.error('ws error:', err.message);
    process.exitCode = 1;
  });
  ws.on('close', (code, reason) => console.log('closed', code, String(reason)));
  setTimeout(() => {
    ws.close();
    console.log('done');
  }, 8000);
}

main().catch((err) => {
  console.error(err.message);
  process.exit(1);
});
