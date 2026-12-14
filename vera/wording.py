"""Optional provider-backed choice of CTA wording for merchant outreach."""

import asyncio
import os
import re

import httpx

from bot import Plan

PROVIDERS = {
    "openai": ("OPENAI_API_KEY", "https://api.openai.com/v1/chat/completions"),
    "xai": ("XAI_API_KEY", "https://api.x.ai/v1/responses"),
    "groq": ("GROQ_API_KEY", "https://api.groq.com/openai/v1/chat/completions"),
}

class Wording:
    def __init__(self):
        self.model = os.getenv("VERA_LLM_MODEL", "").strip()
        default_provider = "xai" if self.model.lower().startswith("grok") else "openai"
        self.provider = os.getenv("VERA_LLM_PROVIDER", "").strip().lower() or default_provider
        key_name, self.url = PROVIDERS.get(self.provider, ("", ""))
        self.key = os.getenv(key_name, "").strip() if key_name else ""
        self.in_flight = asyncio.Lock()

    @property
    def enabled(self):
        return bool(self.key and self.model)

    async def choose(self, plan: Plan, category: str, tone: str):
        """Choose among reviewed variants. The provider cannot modify facts or CTA intent."""
        if (not self.enabled or self.in_flight.locked() or plan.cta != "binary_yes_no"
                or plan.language != "en" or not plan.ask.startswith("Want ")):
            return plan.ask
        subject = plan.ask.removeprefix("Want ").removesuffix("?")
        options = (plan.ask, f"Would {subject} help?", f"Shall I put together {subject}?")
        prompt = (
            f"Choose the most natural short WhatsApp CTA for a merchant in category {category!r}, "
            f"using the category register {tone!r} and follow-up type {plan.intent!r}. "
            f"Choose the shortest one when equally natural. Return only its number: "
            f"0={options[0]!r}; 1={options[1]!r}; 2={options[2]!r}."
        )
        try:
            async with self.in_flight, asyncio.timeout(2.0), httpx.AsyncClient() as client:
                payload = {"model": self.model}
                if self.provider != "groq":
                    payload["store"] = False
                if self.provider == "xai":
                    payload["input"] = prompt
                else:
                    payload["messages"] = [{"role": "user", "content": prompt}]
                response = await client.post(
                    self.url,
                    headers={"Authorization": f"Bearer {self.key}"},
                    json=payload,
                )
                response.raise_for_status()
                data = response.json()
                if self.provider == "xai":
                    choice = next((part["text"] for item in data["output"] if item["type"] == "message"
                                   for part in item["content"] if part["type"] == "output_text"), None)
                else:
                    choice = data["choices"][0]["message"]["content"]
                if isinstance(choice, str) and re.fullmatch("[012]", choice.strip()):
                    return options[int(choice.strip())]
        except (TimeoutError, httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
            pass
        return plan.ask
