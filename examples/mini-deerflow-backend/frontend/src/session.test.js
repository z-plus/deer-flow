import test from 'node:test'
import assert from 'node:assert/strict'
import { createSessionTransport } from './session.js'

test('Cookie/CSRF 每次写入现读，GET 不加 token，401 清理页面会话', async () => {
  let cookie = 'csrf_token=one', cleared = 0
  const requests = []
  const api = createSessionTransport(async (url, options) => {
    requests.push(options)
    return new Response('{}', { status: url === '/expired' ? 401 : 200 })
  }, () => cookie, () => { cleared++ })
  await api('/read')
  await api('/write', { method: 'POST' })
  cookie = 'csrf_token=two'
  await api('/write', { method: 'DELETE' })
  await api('/expired')
  assert.equal(requests[0].headers.has('X-CSRF-Token'), false)
  assert.equal(requests[1].headers.get('X-CSRF-Token'), 'one')
  assert.equal(requests[2].headers.get('X-CSRF-Token'), 'two')
  assert.equal(requests[1].credentials, 'same-origin')
  assert.equal(cleared, 1)
})

test('旧请求迟到的401不清除已轮换的新会话', async () => {
  let finish, cookie = 'csrf_token=old', cleared = 0
  const api = createSessionTransport(() => new Promise(resolve => { finish = resolve }), () => cookie, () => { cleared++ })
  const oldRequest = api('/old')
  cookie = 'csrf_token=new'
  finish(new Response('{}', { status: 401 }))
  await oldRequest
  assert.equal(cleared, 0)
})
