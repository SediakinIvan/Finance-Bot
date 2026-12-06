"""Bounded GigaChat function selection over the existing HTTP client."""
import asyncio
import ssl
import time
from uuid import uuid4

import httpx


class ModelError(Exception):
    pass


class GigaChat:
    def __init__(self, settings):
        self.settings = settings
        self.token = ""
        self.expires = 0
        self.lock = asyncio.Lock()

    async def choose(self, instruction, context, functions):
        import json

        try:
            async with asyncio.timeout(15), self.lock:
                verify = True
                if self.settings.gigachat_ca_pem:
                    verify = ssl.create_default_context(cadata=self.settings.gigachat_ca_pem)
                async with httpx.AsyncClient(verify=verify, timeout=8) as http:
                    if not self.token or time.time() >= self.expires:
                        response = await http.post(
                            "https://ngw.devices.sberbank.ru:9443/api/v2/oauth",
                            headers={"Authorization": "Basic " + self.settings.gigachat_key,
                                     "RqUID": str(uuid4())},
                            data={"scope": self.settings.gigachat_scope},
                        )
                        response.raise_for_status()
                        self.token = response.json()["access_token"]
                        self.expires = time.time() + 25 * 60
                    response = await http.post(
                        "https://api.giga.chat/v1/chat/completions",
                        headers={"Authorization": "Bearer " + self.token},
                        json={
                            "model": self.settings.gigachat_model,
                            "messages": [{"role": "system", "content": instruction},
                                         {"role": "user", "content": json.dumps(context, ensure_ascii=False)}],
                            "functions": functions,
                            "function_call": "auto",
                            "max_tokens": 500,
                            "temperature": 0.1,
                        },
                    )
                    if response.status_code == 401:
                        self.token = ""
                    response.raise_for_status()
                    message = response.json()["choices"][0]["message"]
                    if call := message.get("function_call"):
                        arguments = call["arguments"]
                        if isinstance(arguments, str):
                            arguments = json.loads(arguments)
                        if not isinstance(arguments, dict):
                            raise ModelError
                        return call["name"], arguments
                    content = message.get("content")
                    if isinstance(content, str) and content.strip():
                        return "reply", {"text": content.strip()[:1500]}
                    raise ModelError
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError, IndexError, AttributeError):
            raise ModelError from None
