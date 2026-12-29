import http.cookiejar
import logging
import ssl
from functools import lru_cache

import requests
from requests.adapters import HTTPAdapter

logger = logging.getLogger(__name__)

ICON_HTTP_POOL_SIZE = 16


class SystemTrustAdapter(HTTPAdapter):
    """
    Verify HTTPS certificates with the OS trust store instead of only certifi.

    Explicit CA bundles (`verify=<path>` or REQUESTS_CA_BUNDLE) are left untouched.
    """

    def __init__(self, ssl_context: ssl.SSLContext, **kwargs):
        self.ssl_context = ssl_context
        super().__init__(**kwargs)

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(
            request, verify, cert
        )
        if verify is True:
            pool_kwargs["ssl_context"] = self.ssl_context
        return host_params, pool_kwargs

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        if proxy.lower().startswith("https://"):
            proxy_kwargs.setdefault("proxy_ssl_context", self.ssl_context)
        return super().proxy_manager_for(proxy, **proxy_kwargs)


def _build_https_adapter(pool_size: int = ICON_HTTP_POOL_SIZE) -> HTTPAdapter:
    try:
        import truststore

        ssl_context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        return SystemTrustAdapter(
            ssl_context,
            pool_connections=pool_size,
            pool_maxsize=pool_size,
        )
    except Exception as e:
        logger.debug("Falling back to default HTTPS adapter: %s", e)
        return HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)


@lru_cache(maxsize=1)
def get_icon_session() -> requests.Session:
    """Return a shared, cookie-less pooled HTTP session for concurrent icon downloads."""
    session = requests.Session()
    # Prevent Set-Cookie mutations across worker threads sharing this session.
    session.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
    session.mount("https://", _build_https_adapter())
    return session
