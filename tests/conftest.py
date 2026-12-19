"""Hermetic test environment fixtures isolating test runs from local config."""

from __future__ import annotations

import pytest

_TEST_DEFAULT_CONFIG = """
api_keys: []
logging:
  level: INFO
  dump_requests: false
  dump_to_file: false
  dump_dir: dumps
model_defaults:
  drop_unsupported_params: false
  profiles:
    - name: image_models
      match:
        contains:
          - image
          - imagen
      is_image_model: true
      disable_safety_settings: true
    - name: video_models
      match:
        prefixes:
          - veo-
        contains:
          - veo
          - omni
          - video
      disable_safety_settings: true
    - name: gemma_models
      match:
        prefixes:
          - gemma-
      safety_settings:
        Harassment: 5
        Hate: 5
        Sexually Explicit: 5
        Dangerous Content: 5
    # Note: unit tests expect drop_unsupported_params omitted here (differs from production defaults/config.yaml).
    - name: gemini_models
      match:
        prefixes:
          - gemini-
      safety_settings:
        Harassment: 5
        Hate: 5
        Sexually Explicit: 5
        Dangerous Content: 5
  models: {}
paid_model_rules:
  ultra_required:
    contains: ["veo", "ultra", "omni", "carbon"]
    required_tiers: ["Ultra", "Ultra_20X"]
  pro_required:
    contains: ["neon", "image", "imagen", "gemini-3.1-pro"]
    required_tiers: ["Pro", "Ultra", "Ultra_20X"]
rotator:
  max_retries: 5
  strategy: sticky
  stickiness_bonus: 400.0
  stickiness_threshold: 0.8
  drip_penalty: 500.0
  tier_weights:
    Free: 0.0
    Plus: 0.5
    Pro: 1.0
    Ultra: 2.0
    Ultra_20X: 3.0
  cooldowns:
    rate_limited_short: 60
    rate_limited_drip: 300
    rate_limited_drip_extended: 600
tier_quotas:
  Free:
    hydrogen_models:
      match:
        contains: ["hydrogen", "helium"]
      daily_limit: 50
      daily_token_limit: 10000000
    flash_models:
      match:
        contains: ["flash"]
      daily_limit: 50
      daily_token_limit: 5000000
    decision_models:
      match:
        contains: ["decision"]
      daily_limit: 200
    pro_models:
      match:
        contains: ["pro"]
      daily_limit: 10
    default_limit: 20
  Plus:
    hydrogen_models:
      match:
        contains: ["hydrogen", "helium"]
      daily_limit: 50
      daily_token_limit: 10000000
    flash_models:
      match:
        contains: ["flash"]
      daily_limit: 100
      daily_token_limit: 10000000
    decision_models:
      match:
        contains: ["decision"]
      daily_limit: 300
    pro_models:
      match:
        contains: ["pro"]
      daily_limit: 30
    default_limit: 50
  Pro:
    hydrogen_models:
      match:
        contains: ["hydrogen", "helium"]
      daily_limit: 100
      daily_token_limit: 25000000
    neon_models:
      match:
        contains: ["neon"]
      daily_limit: 50
      daily_token_limit: 15000000
    image_models:
      match:
        contains: ["image", "imagen"]
      daily_limit: 50
    flash_models:
      match:
        contains: ["flash"]
      daily_limit: 150
      daily_token_limit: 25000000
    decision_models:
      match:
        contains: ["decision"]
      daily_limit: 500
    pro_models:
      match:
        contains: ["pro"]
      daily_limit: 50
      daily_token_limit: 13000000
    default_limit: 50
  Ultra:
    hydrogen_models:
      match:
        contains: ["hydrogen", "helium"]
      daily_limit: 200
    neon_models:
      match:
        contains: ["neon"]
      daily_limit: 200
    carbon_models:
      match:
        contains: ["carbon"]
      daily_limit: 200
    image_models:
      match:
        contains: ["image", "imagen"]
      daily_limit: 200
    video_models:
      match:
        contains: ["veo"]
      daily_limit: 50
    flash_models:
      match:
        contains: ["flash"]
      daily_limit: 200
    decision_models:
      match:
        contains: ["decision"]
      daily_limit: 1000
    pro_models:
      match:
        contains: ["pro"]
      daily_limit: 100
    default_limit: 200
  Ultra_20X:
    hydrogen_models:
      match:
        contains: ["hydrogen", "helium"]
      daily_limit: 200
    neon_models:
      match:
        contains: ["neon"]
      daily_limit: 200
    carbon_models:
      match:
        contains: ["carbon"]
      daily_limit: 200
    image_models:
      match:
        contains: ["image", "imagen"]
      daily_limit: 200
    video_models:
      match:
        contains: ["veo"]
      daily_limit: 50
    flash_models:
      match:
        contains: ["flash"]
      daily_limit: 200
    decision_models:
      match:
        contains: ["decision"]
      daily_limit: 1000
    pro_models:
      match:
        contains: ["pro"]
      daily_limit: 100
    default_limit: 200
  overrides: {}
account_presets:
  - id: preset_all
    name: 全部启用 (最大并发)
    description: 激活所有可用账号，提供最充沛的并发与负载池
    action: enable_all
    is_system: true
  - id: preset_paid_only
    name: 纯高阶付费池 (Plus/Pro/Ultra)
    description: 仅激活具有付费权益的账号，全力保障高阶模型调用
    action: filter_tier
    target_tiers: ["Plus", "Pro", "Ultra", "Ultra_20X"]
    is_system: true
  - id: preset_ultra_only
    name: 旗舰专属池 (Ultra 独占)
    description: 仅激活 Ultra 顶级算力账号，保障最顶尖模型调用
    action: filter_tier
    target_tiers: ["Ultra", "Ultra_20X"]
    is_system: true
  - id: preset_free_only
    name: 纯免费节能池 (Free)
    description: 仅激活 Free 等级账号，用于日常普通模型测试
    action: filter_tier
    target_tiers: ["Free"]
    is_system: true
  - id: preset_production
    name: 生产专属集群 (Production)
    description: 仅激活 group 标记为 production 的核心业务账号
    action: filter_group
    target_groups: ["production"]
    is_system: true
"""


@pytest.fixture(scope="session")
def _shared_test_env(tmp_path_factory):
    base_dir = tmp_path_factory.mktemp("test_env")
    config_file = base_dir / "test_isolated_config.yaml"
    config_file.write_text(_TEST_DEFAULT_CONFIG, encoding="utf-8")
    data_dir = base_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "accounts").mkdir(exist_ok=True)
    return config_file, data_dir


@pytest.fixture(autouse=True)
def isolate_test_config(monkeypatch, _shared_test_env):
    """Isolate all test runs from repository-level config.yaml modifications and runtime state files."""
    config_file, data_dir = _shared_test_env
    stats_file = data_dir / "stats.json"
    rotator_file = data_dir / "rotator_state.json"
    history_file = data_dir / "call_history.jsonl"
    accounts_dir = data_dir / "accounts"

    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(config_file))
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AISTUDIO_ACCOUNTS_DIR", str(accounts_dir))
    monkeypatch.setenv("AISTUDIO_STATS_FILE", str(stats_file))
    monkeypatch.setenv("AISTUDIO_ROTATOR_STATE_FILE", str(rotator_file))
    monkeypatch.setenv("AISTUDIO_CALL_HISTORY_FILE", str(history_file))
    from aistudio_api.application.call_history import call_history_store
    from aistudio_api.infrastructure.account.credential_cache import (
        invalidate_auth_cookie_cache,
        invalidate_meta_cache,
    )
    from aistudio_api.infrastructure.config import invalidate_config_cache
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    call_history_store.clear(persist=False)
    invalidate_meta_cache()
    invalidate_auth_cookie_cache()
    invalidate_config_cache()
    model_discovery.invalidate_cache()
    yield
    call_history_store.clear(persist=False)
    invalidate_meta_cache()
    invalidate_auth_cookie_cache()
    invalidate_config_cache()
    model_discovery.invalidate_cache()
    if stats_file.exists():
        stats_file.unlink()
    if rotator_file.exists():
        rotator_file.unlink()
    if history_file.exists():
        history_file.unlink()
