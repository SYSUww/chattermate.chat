/** Keep the deployment base path in the Engine.IO transport, not the namespace. */
export function socketEndpoint(baseUrl: string, namespace: string) {
  const endpoint = new URL(baseUrl, window.location.origin)
  return {
    url: `${endpoint.origin}${namespace}`,
    path: `${endpoint.pathname.replace(/\/+$/, '')}/socket.io`,
  }
}
