import httpx

PROVIDER_CONFIG = {
    "gemini": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "default_model": "gemini-2.5-flash",
    },
    "groq": {
        "base_url": "https://api.groq.com/openai/v1",
        "default_model": "openai/gpt-oss-20b",
    },
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
    },
}


async def chat_completion(
    provider: str,
    api_key: str,
    messages: list[dict],
    model: str | None = None,
    max_tokens: int = 800,
) -> str:
    cfg = PROVIDER_CONFIG.get(provider.lower())
    if not cfg:
        raise ValueError(f"Unsupported provider: {provider}")
    chosen_model = model or cfg["default_model"]
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{cfg['base_url']}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": chosen_model, "messages": messages, "temperature": 0.3, "max_tokens": max_tokens},
        )
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"].strip()
