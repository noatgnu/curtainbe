import json
from datetime import datetime

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings

from curtain.models import Curtain


@database_sync_to_async
def _can_access_curtain_session(session_id: str, user) -> bool:
    """
    If session_id corresponds to a private (enable=False) Curtain,
    require an authenticated owner or staff user.
    """
    curtain = Curtain.objects.filter(link_id=session_id).first()
    if curtain is None or curtain.enable:
        return True
    if not user or not user.is_authenticated:
        return False
    if user.is_staff:
        return True
    return curtain.owners.filter(pk=user.pk).exists()


class CurtainConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.session_id = self.scope['url_route']['kwargs']['session_id']
        self.personal_id = self.scope['url_route']['kwargs']['personal_id']
        user = self.scope.get("user")

        if getattr(settings, "WEBSOCKET_REQUIRE_AUTH", False) and not (user and user.is_authenticated):
            await self.close(code=4401)
            return

        if not await _can_access_curtain_session(self.session_id, user):
            await self.close(code=4403)
            return

        await self.channel_layer.group_add(self.session_id, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        if hasattr(self, "session_id"):
            await self.channel_layer.group_discard(self.session_id, self.channel_name)

    async def receive(self, text_data, **kwargs):
        try:
            data = json.loads(text_data)
            if not isinstance(data, dict):
                return
            message = data['message']
            request_type = data['requestType']
            sender_name = data['senderName']
        except (ValueError, KeyError, TypeError):
            return

        await self.channel_layer.group_send(
            self.session_id,
            {
                'type': 'chat_message',
                'message': {
                    'message': message,
                    'requestType': request_type,
                    'senderName': sender_name,
                    'senderID': self.personal_id,
                }
            }
        )

    async def chat_message(self, event):
        data = event['message']
        await self.send(text_data=json.dumps({
            'message': data['message'],
            'senderID': data.get('senderID', self.personal_id),
            'senderName': data['senderName'],
            'requestType': data['requestType']
        }))


class JobConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.session_id = self.scope['url_route']['kwargs']['session_id']
        self.personal_id = self.scope['url_route']['kwargs']['personal_id']
        user = self.scope.get("user")

        if getattr(settings, "WEBSOCKET_REQUIRE_AUTH", False) and not (user and user.is_authenticated):
            await self.close(code=4401)
            return

        if len(self.session_id) < 16 and not (user and user.is_authenticated):
            await self.close(code=4403)
            return

        await self.channel_layer.group_add(self.session_id, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        if hasattr(self, "session_id"):
            await self.channel_layer.group_discard(self.session_id, self.channel_name)

    async def receive(self, text_data, **kwargs):
        try:
            data = json.loads(text_data)
            if not isinstance(data, dict):
                return
            message = data['message']
            request_type = data['requestType']
            sender_name = data['senderName']
            operation_id = data.get('operationId', '')
        except (ValueError, KeyError, TypeError):
            return

        await self.channel_layer.group_send(
            self.session_id,
            {
                'type': 'job_message',
                'message': {
                    'message': message,
                    'requestType': request_type,
                    'senderName': sender_name,
                    'operationId': operation_id,
                }
            }
        )

    async def job_message(self, event):
        data = event['message']
        await self.send(text_data=json.dumps({
            'message': data.get('message', ''),
            'data': data.get('data', ''),
            'senderName': data.get('senderName', ''),
            'requestType': data.get('requestType', ''),
            'time': data.get('time', str(datetime.now())),
            'operationId': data.get('operationId', '')
        }))

