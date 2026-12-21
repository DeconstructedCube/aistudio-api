"""Validation helpers for config.yaml sections."""

from __future__ import annotations


def validate_config_sections(parsed: dict[str, object]) -> None:
    """校验关键配置段结构合法性，防止非法数值或类型写入 config.yaml。"""

    def _is_pos_int(v: object) -> bool:
        return isinstance(v, int) and not isinstance(v, bool) and v > 0

    def _is_nonneg_num(v: object) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0

    if "tier_quotas" in parsed and parsed["tier_quotas"] is not None:
        tq = parsed["tier_quotas"]
        if not isinstance(tq, dict):
            raise ValueError("tier_quotas 必须是字典结构")
        for tier_key, tier_val in tq.items():
            if tier_key == "overrides":
                if tier_val is None:
                    continue
                if not isinstance(tier_val, dict):
                    raise ValueError("tier_quotas.overrides 必须是字典结构")
                for ov_k, ov_v in tier_val.items():
                    if isinstance(ov_v, dict):
                        if (
                            "daily_limit" in ov_v
                            and ov_v["daily_limit"] is not None
                            and not _is_pos_int(ov_v["daily_limit"])
                        ):
                            raise ValueError(
                                f"tier_quotas.overrides.{ov_k}.daily_limit 必须是正整数"
                            )
                        if (
                            "daily_token_limit" in ov_v
                            and ov_v["daily_token_limit"] is not None
                            and not _is_pos_int(ov_v["daily_token_limit"])
                        ):
                            raise ValueError(
                                f"tier_quotas.overrides.{ov_k}.daily_token_limit 必须是正整数或 null"
                            )
                    elif not _is_pos_int(ov_v):
                        raise ValueError(
                            f"tier_quotas.overrides.{ov_k} 必须是正整数或包含 daily_limit 的对象"
                        )
                continue
            if not isinstance(tier_val, dict):
                raise ValueError(f"tier_quotas.{tier_key} 必须是字典结构")
            if (
                "default_limit" in tier_val
                and tier_val["default_limit"] is not None
                and not _is_pos_int(tier_val["default_limit"])
            ):
                raise ValueError(f"tier_quotas.{tier_key}.default_limit 必须是正整数")
            if (
                "default_token_limit" in tier_val
                and tier_val["default_token_limit"] is not None
                and not _is_pos_int(tier_val["default_token_limit"])
            ):
                raise ValueError(
                    f"tier_quotas.{tier_key}.default_token_limit 必须是正整数或 null"
                )
            for rule_key, rule_val in tier_val.items():
                if rule_key in ("default_limit", "default_token_limit"):
                    continue
                if not isinstance(rule_val, dict):
                    raise ValueError(
                        f"tier_quotas.{tier_key}.{rule_key} 必须是规则对象"
                    )
                if "daily_limit" in rule_val and not _is_pos_int(
                    rule_val["daily_limit"]
                ):
                    raise ValueError(
                        f"tier_quotas.{tier_key}.{rule_key}.daily_limit 必须是正整数"
                    )
                if (
                    "daily_token_limit" in rule_val
                    and rule_val["daily_token_limit"] is not None
                    and not _is_pos_int(rule_val["daily_token_limit"])
                ):
                    raise ValueError(
                        f"tier_quotas.{tier_key}.{rule_key}.daily_token_limit 必须是正整数或 null"
                    )

    if "paid_model_rules" in parsed and parsed["paid_model_rules"] is not None:
        pmr = parsed["paid_model_rules"]
        if not isinstance(pmr, dict):
            raise ValueError("paid_model_rules 必须是字典结构")
        for r_key, r_val in pmr.items():
            if not isinstance(r_val, dict):
                raise ValueError(f"paid_model_rules.{r_key} 必须是字典结构")
            req_tiers = r_val.get("required_tiers")
            if not isinstance(req_tiers, list) or not all(
                isinstance(t, str) and t.strip() for t in req_tiers
            ):
                raise ValueError(
                    f"paid_model_rules.{r_key}.required_tiers 必须是非空字符串列表"
                )

    if "rotator" in parsed and parsed["rotator"] is not None:
        rot = parsed["rotator"]
        if not isinstance(rot, dict):
            raise ValueError("rotator 必须是字典结构")
        for num_field in (
            "max_retries",
            "stickiness_bonus",
            "stickiness_threshold",
            "drip_penalty",
        ):
            if num_field in rot and not _is_nonneg_num(rot[num_field]):
                raise ValueError(f"rotator.{num_field} 必须是非负数字")
        if "stickiness_threshold" in rot:
            thresh = float(str(rot["stickiness_threshold"]))
            if thresh > 1.0:
                raise ValueError("rotator.stickiness_threshold 必须在 0.0 ~ 1.0 之间")
        if "tier_weights" in rot:
            tw = rot["tier_weights"]
            if not isinstance(tw, dict) or not all(
                isinstance(v, (int, float)) and not isinstance(v, bool)
                for v in tw.values()
            ):
                raise ValueError("rotator.tier_weights 必须是数字映射字典")
        if "cooldowns" in rot:
            cds = rot["cooldowns"]
            if not isinstance(cds, dict) or not all(
                _is_nonneg_num(v) for v in cds.values()
            ):
                raise ValueError("rotator.cooldowns 必须是非负数字映射字典")
