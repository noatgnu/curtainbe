"""
ASGI config for curtainbe project.

It exposes the ASGI callable as a module-level variable named ``application``.
"""

import os
from urllib.parse import parse_qs

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'curtainbe.settings')

from django.conf import settings
from django.core.asgi import get_asgi_application

django_asgi_app = get_asgi_application()

from channels.auth import AuthMiddlewareStack
from channels.db import database_sync_to_async
from channels.middleware import BaseMiddleware
from channels.routing import ProtocolTypeRouter, URLRouter
from channels.security.websocket import OriginValidator
from django.contrib.auth.models import AnonymousUser, User
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import AccessToken

from curtainbe.routing import websocket_urlpatterns


@database_sync_to_async
def _get_user_from_jwt(token_str: str):
    try:
        token = AccessToken(token_str)
        user_id = token.get("user_id")
        if not user_id:
            return AnonymousUser()
        user = User.objects.filter(pk=user_id, is_active=True).first()
        return user if user else AnonymousUser()
    except TokenError:
        return AnonymousUser()


class JWTAuthMiddleware(BaseMiddleware):
    """
    Authenticates WebSocket connections via a `?token=<jwt>` query parameter
    (falling back to the session user set by AuthMiddlewareStack).
    """
    async def __call__(self, scope, receive, send):
        query_string = scope.get("query_string", b"").decode("utf-8", errors="ignore")
        params = parse_qs(query_string)
        token_list = params.get("token")
        if token_list and token_list[0]:
            scope["user"] = await _get_user_from_jwt(token_list[0])
        return await super().__call__(scope, receive, send)


application = ProtocolTypeRouter({
    "http": django_asgi_app,
    "websocket": OriginValidator(
        AuthMiddlewareStack(
            JWTAuthMiddleware(
                URLRouter(
                    websocket_urlpatterns
                )
            )
        ),
        settings.WEBSOCKET_ALLOWED_ORIGINS,
    ),
})
