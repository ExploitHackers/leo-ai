
import json
import os

CONFIG = {
    "services_key": "",
    "service_key_aichat": "",
    "key_id": "",
    "credential": "",
    "upstream_base": "https://ai-chat.bsg.brave.com",
    "default_model": "automatic",
    "listen_host": "127.0.0.1",
    "listen_port": 8091,
    "verbose": False,
    "local_api_key": "",
}

# Local configuration for development.
_path = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "leo_config.json",
)

if os.path.exists(_path):
    with open(_path, "r", encoding="utf-8") as f:
        CONFIG.update(json.load(f))

# Environment variables override local config.
# This is the configuration used on Render.
ENV_MAP = {
    "services_key": "SERVICES_KEY",
    "service_key_aichat": "SERVICE_KEY_AICHAT",
    "key_id": "KEY_ID",
    "credential": "CREDENTIAL",
    "upstream_base": "UPSTREAM_BASE",
    "default_model": "DEFAULT_MODEL",
    "listen_host": "HOST",
    "listen_port": "PORT",
    "local_api_key": "LOCAL_API_KEY",
}

for config_key, env_key in ENV_MAP.items():
    value = os.environ.get(env_key)
    if value is not None:
        if config_key == "listen_port":
            value = int(value)
        CONFIG[config_key] = value

# Render requires binding to 0.0.0.0.
if os.environ.get("RENDER"):
    CONFIG["listen_host"] = "0.0.0.0"

UPSTREAM_HEADERS_TPL = {
    "x-brave-key": CONFIG["services_key"],
    "braveservicekey": CONFIG["services_key"],
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/158.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-Mode": "no-cors",
    "Sec-Fetch-Dest": "empty",
    "Priority": "u=4, i",
    "Pragma": "no-cache",
    "Cache-Control": "no-cache",
    "Accept-Encoding": "gzip, deflate",
}
