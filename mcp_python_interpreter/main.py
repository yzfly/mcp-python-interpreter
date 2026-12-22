"""Main module for mcp-python-interpreter."""

import hmac
import ipaddress
import os

from mcp_python_interpreter.server import MCP_SDK_V2, mcp


def is_loopback_host(host):
    """Return True only for hosts that cannot be reached from other machines.

    Anything unrecognised (including regular hostnames, which may resolve
    to a non-loopback address) is treated as non-loopback, so the check
    fails closed.
    """
    host = host.strip().lower().strip('[]')
    if host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def require_auth_token_for_host(host, token):
    """Refuse to expose the code-execution tools beyond loopback unauthenticated.

    The HTTP/SSE transports give every caller ``run_python_code``, i.e.
    arbitrary code execution with the server user's permissions. Binding
    them to a non-loopback interface without authentication is the
    CVE-2026-155815 exposure, so fail closed instead of serving.
    """
    if not is_loopback_host(host) and not token:
        raise SystemExit(
            f"Refusing to bind MCP HTTP transport to non-loopback host "
            f"{host!r} without authentication: run_python_code would be "
            f"reachable by anyone who can connect (CVE-2026-155815). "
            f"Set MCP_AUTH_TOKEN to require a bearer token, or bind "
            f"MCP_HOST=127.0.0.1 for local-only access."
        )


class BearerTokenMiddleware:
    """Pure ASGI middleware requiring ``Authorization: Bearer <token>``.

    Lifespan scopes pass through untouched so the SDK app's own lifespan
    (session manager startup) still runs.
    """

    def __init__(self, app, token):
        self.app = app
        self._token = token.encode()

    async def __call__(self, scope, receive, send):
        if scope['type'] in ('http', 'websocket'):
            headers = dict(scope.get('headers') or [])
            scheme, _, value = headers.get(b'authorization', b'').partition(b' ')
            authorised = (
                scheme.lower() == b'bearer'
                and hmac.compare_digest(value.strip(), self._token)
            )
            if not authorised:
                if scope['type'] == 'websocket':
                    await send({'type': 'websocket.close', 'code': 4401})
                    return
                body = b'{"error": "unauthorized"}'
                await send({
                    'type': 'http.response.start',
                    'status': 401,
                    'headers': [
                        [b'content-type', b'application/json'],
                        [b'content-length', str(len(body)).encode()],
                        [b'www-authenticate', b'Bearer'],
                    ],
                })
                await send({'type': 'http.response.body', 'body': body})
                return
        await self.app(scope, receive, send)


def _run_authenticated(transport, options, token):
    """Serve the SDK's ASGI app behind bearer-token authentication."""
    import uvicorn

    host = options['host']
    port = options['port']
    app_options = {
        name: value for name, value in options.items()
        if name not in ('host', 'port')
    }
    factory = (
        mcp.streamable_http_app if transport == 'streamable-http'
        else mcp.sse_app
    )

    if MCP_SDK_V2:
        # SDK 2 takes transport options (and the bind host, which arms
        # DNS-rebinding protection for loopback) on the app factory.
        try:
            app = factory(host=host, **app_options)
        except TypeError:
            app = factory(**app_options)
    else:
        # SDK 1 keeps transport options on .settings.
        for name, value in options.items():
            if name != 'transport_security':
                setattr(mcp.settings, name, value)
        if 'transport_security' not in app_options:
            app = factory()
        else:
            try:
                mcp.settings.transport_security = app_options['transport_security']
            except (AttributeError, ValueError):
                try:
                    app = factory(
                        transport_security=app_options['transport_security'],
                    )
                except TypeError:
                    raise SystemExit(
                        'This MCP SDK version cannot combine '
                        'MCP_AUTH_TOKEN with the requested transport-'
                        'security settings; please upgrade the mcp '
                        'package.'
                    )
            else:
                app = factory()

    uvicorn.run(BearerTokenMiddleware(app, token), host=host, port=port)


def main():
    """Run the MCP Python Interpreter server.

    Transport selection (env-driven so existing stdio users are unaffected):

      MCP_TRANSPORT=stdio           (default) — original behavior
      MCP_TRANSPORT=streamable-http — HTTP transport on MCP_HOST:MCP_PORT
                                      (defaults 127.0.0.1:8000, path /mcp)
      MCP_TRANSPORT=sse             — SSE transport on MCP_HOST:MCP_PORT

    Authentication:

      The HTTP transports expose run_python_code, so they default to
      loopback only. Binding a non-loopback MCP_HOST (e.g. 0.0.0.0)
      requires MCP_AUTH_TOKEN; every request must then carry
      ``Authorization: Bearer <MCP_AUTH_TOKEN>``. Without a token the
      server refuses to start on a non-loopback host
      (CVE-2026-155815). Setting MCP_AUTH_TOKEN also enforces the
      token on loopback binds.

    DNS-rebinding protection:

      The MCP SDK ships a transport-security layer that rejects requests
      whose Host header isn't in {127.0.0.1:*, localhost:*, [::1]:*} when
      using SSE / streamable-http. That's the right default for a server
      bound to 127.0.0.1 on a developer laptop, but it kills any remote
      MCP deployment behind a gateway / reverse proxy / container name.

      Two knobs are exposed via env:

        MCP_ALLOWED_HOSTS=h1,h2  — extra Host values to accept
                                   (e.g. "mcp-python:*,my-gateway.local:*")
        MCP_DISABLE_DNS_REBINDING_PROTECTION=true — turn the check off
                                                    entirely (suitable when
                                                    the server is on a
                                                    trusted network only).
    """
    transport = os.environ.get('MCP_TRANSPORT', 'stdio')

    if transport == 'stdio':
        mcp.run(transport='stdio')
        return

    if transport not in ('streamable-http', 'sse'):
        raise SystemExit(
            f"Unknown MCP_TRANSPORT={transport!r}; expected "
            f"'stdio', 'streamable-http', or 'sse'."
        )

    # SDK 1 keeps transport options on .settings; SDK 2 accepts them on
    # .run(). Keep our MCP_* environment interface identical for both.
    # Default to loopback: the HTTP transports must not be reachable
    # from other machines unless the operator opts in explicitly.
    options = {
        'host': os.environ.get('MCP_HOST', '127.0.0.1'),
        'port': int(os.environ.get('MCP_PORT', '8000')),
    }

    # streamable-http response framing: SSE-streamed (default) vs single
    # application/json reply. Some MCP gateways (e.g. bifrost) only parse
    # the JSON form during background tool-discovery, so default to JSON
    # when running streamable-http for broader compatibility. Override
    # with MCP_JSON_RESPONSE=false to force SSE.
    json_resp_env = os.environ.get('MCP_JSON_RESPONSE', '').lower()
    if transport == 'streamable-http':
        if json_resp_env in ('1', 'true', 'yes', ''):
            options['json_response'] = True
        elif json_resp_env in ('0', 'false', 'no'):
            options['json_response'] = False

        # Stateless mode: spawn a fresh transport per request, no session
        # tracking required. This is what most MCP gateways (bifrost,
        # supergateway, mcp-proxy) actually want when proxying for many
        # downstream callers — the gateway handles session continuity, and
        # the upstream MCP just needs to answer one request at a time.
        # Default ON for streamable-http; override with
        # MCP_STATELESS_HTTP=false to keep stateful sessions.
        stateless_env = os.environ.get('MCP_STATELESS_HTTP', '').lower()
        if stateless_env in ('1', 'true', 'yes', ''):
            options['stateless_http'] = True
        elif stateless_env in ('0', 'false', 'no'):
            options['stateless_http'] = False

    # Transport-security (DNS-rebinding) config.
    disable_dns_rebinding = os.environ.get(
        'MCP_DISABLE_DNS_REBINDING_PROTECTION', ''
    ).lower() in ('1', 'true', 'yes')
    allowed_hosts_env = os.environ.get('MCP_ALLOWED_HOSTS', '').strip()

    if disable_dns_rebinding or allowed_hosts_env:
        # Only import + construct when actually needed (older SDKs without
        # the security layer raise ImportError, which is fine — those users
        # are on the default-trusted-localhost path anyway).
        from mcp.server.transport_security import TransportSecuritySettings

        if disable_dns_rebinding:
            tss = TransportSecuritySettings(
                enable_dns_rebinding_protection=False,
            )
        else:
            extra = [h.strip() for h in allowed_hosts_env.split(',') if h.strip()]
            tss = TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=extra,
            )
        options['transport_security'] = tss

    auth_token = os.environ.get('MCP_AUTH_TOKEN', '').strip()
    require_auth_token_for_host(options['host'], auth_token)
    if auth_token:
        _run_authenticated(transport, options, auth_token)
        return

    if MCP_SDK_V2:
        mcp.run(transport=transport, **options)
        return

    for name, value in options.items():
        if name != 'transport_security':
            setattr(mcp.settings, name, value)

    if 'transport_security' in options:
        # FastMCP threads transport_security through .settings only on very
        # recent SDKs; on older ones we have to drop down a level and pass
        # it directly to the async runner.
        try:
            mcp.settings.transport_security = tss  # type: ignore[attr-defined]
            mcp.run(transport=transport)
            return
        except (AttributeError, ValueError):
            import anyio
            if transport == 'streamable-http':
                anyio.run(
                    lambda: mcp.run_streamable_http_async(
                        transport_security=tss,
                    )
                )
            else:
                anyio.run(
                    lambda: mcp.run_sse_async(transport_security=tss)
                )
            return

    mcp.run(transport=transport)


if __name__ == "__main__":
    main()
