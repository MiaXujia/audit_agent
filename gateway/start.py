"""Run with gateway/.venv/Scripts/python.exe -m gateway.start from the project root."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile

import yaml

from env_config import load_env


ROOT = Path(__file__).resolve().parents[1]


def resolved_config(path: Path) -> dict:
    """LiteLLM's Rust router requires integer quotas after env substitution."""
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    for row in config.get("model_list", []):
        params = row.get("litellm_params") or {}
        for key in ("max_parallel_requests", "rpm", "tpm"):
            value = params.get(key)
            if isinstance(value, str) and value.startswith("os.environ/"):
                params[key] = int(os.environ[value.removeprefix("os.environ/")])
    def public(value, name=""):
        secret_names = {"api_key", "master_key", "authorization", "password", "headers", "extra_headers",
                        "default_headers", "credentials", "access_token", "refresh_token", "client_secret",
                        "aws_access_key_id", "aws_secret_access_key", "audit_configuration_fingerprint"}
        if name.lower() in secret_names or name.lower().endswith(("_api_key", "_password", "_secret")):
            return "<redacted>"
        if isinstance(value, dict):
            return {key: public(item, key) for key, item in value.items()}
        if isinstance(value, list):
            return [public(item) for item in value]
        if isinstance(value, str) and value.startswith("os.environ/"):
            env_name = value.removeprefix("os.environ/")
            if any(word in env_name.upper() for word in ("KEY", "SECRET", "PASSWORD", "TOKEN")) and name not in ("max_tokens", "max_completion_tokens"):
                return "<redacted>"
            return os.getenv(env_name)
        return value
    signature = hashlib.sha256(json.dumps(public(config), sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    for row in config.get("model_list", []):
        row.setdefault("model_info", {})["audit_configuration_fingerprint"] = signature
    return config


def main() -> None:
    parser = argparse.ArgumentParser(description="Start the local LiteLLM audit gateway")
    parser.add_argument("--config", type=Path, default=ROOT / "gateway/config.yaml")
    parser.add_argument("--port", type=int, default=4000)
    args = parser.parse_args()
    load_env()
    os.environ.setdefault("AUDIT_UPSTREAM_MODEL", "dashscope/qwen-plus")
    os.environ.setdefault("DASHSCOPE_COMPAT_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    os.environ.setdefault("LITELLM_TELEMETRY", "False")
    os.environ.setdefault("AUDIT_GATEWAY_MAX_PARALLEL", "4")
    os.environ.setdefault("AUDIT_GATEWAY_RPM", "60")
    os.environ.setdefault("AUDIT_GATEWAY_TPM", "120000")
    if not os.getenv("AUDIT_LLM_API_KEY"):
        parser.error("请先在 .env 中设置 AUDIT_LLM_API_KEY")
    config_path = args.config.resolve()
    os.chdir(ROOT)
    from litellm.proxy.proxy_cli import run_server

    # Resolve only numeric limits. Credentials remain os.environ references.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".yaml", prefix=".resolved-",
                                     dir=ROOT / "gateway", delete=False) as stream:
        yaml.safe_dump(resolved_config(config_path), stream)
        resolved_path = Path(stream.name)
    try:
        run_server(["--config", str(resolved_path), "--host", "127.0.0.1", "--port", str(args.port), "--num_workers", "1"])
    finally:
        resolved_path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
