"""Use responses-router from the official OpenAI Python SDK.

pip install openai
"""

from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8799/v1", api_key="unused")

# Responses API (routed by model name)
response = client.responses.create(model="deepseek-flash", input="Say hello in one sentence.")
print(response.output_text)

# Chat Completions client against a Responses-only route (bridged by the router)
chat = client.chat.completions.create(
    model="gpt-6.3-astra",
    messages=[{"role": "user", "content": "Say hello in one sentence."}],
)
print(chat.choices[0].message.content)

# Streaming
stream = client.chat.completions.create(
    model="deepseek-flash",
    messages=[{"role": "user", "content": "Stream a short haiku."}],
    stream=True,
)
for chunk in stream:
    if chunk.choices and chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="", flush=True)
print()
