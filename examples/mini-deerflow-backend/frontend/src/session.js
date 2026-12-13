// Cookie 中的 access_token 是 HttpOnly，前端不读取、不复制到 localStorage。
// 每次写请求现读 csrf_token，登录/改密轮换 Cookie 后不会继续使用旧缓存。
export function createSessionTransport(fetcher, cookieSource, unauthorized) {
  return async (path, options = {}) => {
    const cookieSnapshot = cookieSource()
    const headers = new Headers(options.headers)
    if (['POST', 'PUT', 'PATCH', 'DELETE'].includes((options.method || 'GET').toUpperCase())) {
      const pair = cookieSnapshot.split(';').map(s => s.trim()).find(s => s.startsWith('csrf_token='))
      if (pair) headers.set('X-CSRF-Token', decodeURIComponent(pair.slice('csrf_token='.length)))
    }
    const response = await fetcher(path, { ...options, headers, credentials: 'same-origin' })
    // 登录/改密会轮换 CSRF Cookie。旧账号在途请求的迟到 401 不应清掉新会话。
    if (response.status === 401 && cookieSource() === cookieSnapshot) unauthorized()
    return response
  }
}
