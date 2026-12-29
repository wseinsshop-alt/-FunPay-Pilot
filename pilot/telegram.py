"""Telegram Bot API transport; no secrets are included in exceptions."""
import asyncio
import json
from urllib.request import Request, urlopen
from urllib.error import HTTPError

class TelegramError(RuntimeError):
    pass

class Telegram:
    def __init__(self, token):
        if not token or ':' not in token or any(c.isspace() for c in token):
            raise ValueError('Некорректный токен Telegram')
        self.token = token

    def _call(self, method, params):
        req = Request(f'https://api.telegram.org/bot{self.token}/{method}',
                      data=json.dumps(params).encode(), headers={'Content-Type':'application/json'})
        try:
            with urlopen(req, timeout=40) as response:
                result = json.load(response)
        except HTTPError as exc:
            raise TelegramError(f'Telegram HTTP {exc.code}') from None
        except Exception:
            raise TelegramError('Telegram недоступен') from None
        if not result.get('ok'):
            raise TelegramError('Telegram отклонил запрос')
        return result['result']

    async def call(self, method, **params):
        return await asyncio.to_thread(self._call, method, params)

    async def send(self, chat, text, rows=None):
        args = {'chat_id':chat, 'text':text[:4000], 'link_preview_options':{'is_disabled':True}}
        if rows is not None:
            def button(x):
                return {'text':x[0], **({'style':x[1]} if x[1] else {})} if isinstance(x,tuple) else {'text':x}
            args['reply_markup']={'keyboard':[[button(x) for x in row] for row in rows], 'resize_keyboard':True,'is_persistent':True}
        try:
            return await self.call('sendMessage', **args)
        except TelegramError as e:
            if rows is None or '400' not in str(e): raise
            for row in args['reply_markup']['keyboard']:
                for b in row: b.pop('style',None)
            return await self.call('sendMessage',**args)
