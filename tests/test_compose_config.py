"""Check rendered development configuration without a Docker daemon or live services."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from ai_service.core.config import Settings

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("configured", [False, True])
def test_compose_passes_optional_llm_settings(configured, monkeypatch):
    if shutil.which("docker") is None:
        pytest.skip("Docker Compose CLI is not installed")
    for key in tuple(os.environ):
        if key.upper().startswith(("LLM_", "RECOMMENDATION_", "BACKEND_API_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("RECOMMENDATION_SERVICE_KEY", "synthetic-recommendation-key-32-chars")
    if configured:
        for key, value in {
            "LLM_API_KEY": "synthetic-provider-key",
            "LLM_BASE_URL": "https://llm.example/v1",
            "LLM_MODEL": "synthetic-model",
            "LLM_TIMEOUT": "12.5",
        }.items():
            monkeypatch.setenv(key, value)
    version = subprocess.run(
        ["docker", "compose", "version"], capture_output=True, text=True, check=False
    )
    if version.returncode:
        pytest.skip("Docker Compose CLI is not installed")
    rendered = subprocess.run(
        ["docker", "compose", "--env-file", "/dev/null", "config", "--format", "json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    services = json.loads(rendered.stdout)["services"]
    assert set(services) == {"ai"}
    service = services["ai"]
    environment = service["environment"]
    assert {"LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "LLM_TIMEOUT"} <= environment.keys()
    # Explicit kwargs model the environment seen by the container, not the host's .env.
    settings = Settings(
        _env_file=None, **{key.lower(): value for key, value in environment.items()}
    )
    if configured:
        assert settings.llm_api_key.get_secret_value() == "synthetic-provider-key"
        assert str(settings.llm_base_url) == "https://llm.example/v1"
        assert settings.llm_model == "synthetic-model"
        assert settings.llm_timeout == 12.5
    else:
        assert settings.llm_api_key is None
        assert settings.llm_base_url is None
        assert settings.llm_model is None
        assert settings.llm_timeout == 30
    assert settings.host == "0.0.0.0" and settings.port == 8001
    assert len(service["ports"]) == 1
    assert service["ports"][0]["host_ip"] == "127.0.0.1"
