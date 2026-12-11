"""AI Studio client gateway."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import aclosing
from dataclasses import dataclass

from aistudio_api.config import DEFAULT_TEXT_MODEL
from aistudio_api.domain.errors import (
    RequestError,
    SessionExpiredError,
    TransportError,
    classify_error,
    is_html_payload,
    is_login_redirect_payload,
)
from aistudio_api.domain.models import ModelOutput
from aistudio_api.infrastructure.gateway.headers import (
    merge_header_case_insensitive,
)
from aistudio_api.infrastructure.gateway.session import (
    COUNT_TOKENS_URL,
    CREATE_DECISION_URL,
    DEFAULT_UPSTREAM_HEADERS,
    GENERATE_CONTENT_URL,
    GatewaySession,
    SessionContext,
)
from aistudio_api.infrastructure.gateway.wire_codec import (
    encode_count_tokens_body,
    encode_decision_request_body,
    encode_request_body,
    extract_decision_digest_contents,
)
from aistudio_api.infrastructure.gateway.wire_parser import (
    is_upstream_policy_block_text,
    parse_count_tokens_response,
    parse_decision_response,
    parse_text_output,
)
from aistudio_api.infrastructure.gateway.wire_types import AistudioContent
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("client")


@dataclass(slots=True)
class PreparedRequest:
    url: str
    headers: dict[str, str]
    body: str
    model: str = ""
    snapshot: str = ""
    ctx: SessionContext | None = None
    max_tokens: int | None = None
    function_name_map: dict[str, str] | None = None

class AIStudioClient:
    def __init__(self):
        from aistudio_api.infrastructure.gateway.streaming import StreamingGateway

        self._session = GatewaySession()
        self._streaming_gateway = StreamingGateway(session=self._session)
        self.last_prepared_request: PreparedRequest | None = None

    @property
    def session(self) -> GatewaySession:
        """Expose active gateway session facade."""
        return self._session

    async def warmup(self) -> None:
        """初始化活跃账号会话。"""
        if self._session is not None:
            await self._session.ensure_ready()
            logger.info("网关会话已就绪")

    async def switch_auth(self, auth_file: str | None) -> None:
        if self._session is not None:
            await self._session.switch_auth(auth_file)

    async def close(self) -> None:
        """关闭会话与传输层连接。"""
        if self._session is not None:
            await self._session.close()

    async def prepare_request(
        self,
        prompt: str = "",
        model: str = DEFAULT_TEXT_MODEL,
        images: list[tuple[str, str]] | None = None,
        contents: list[AistudioContent] | None = None,
        system_instruction: str | None = None,
        system_instruction_content: AistudioContent | None = None,
        tools: list[list] | None = None,
        tool_config: list[object] | None = None,
        safety_settings: list[list] | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
        max_tokens: int | None = None,
        generation_config_overrides: dict | None = None,
        force_recreate_signer: bool = False,
        ctx: SessionContext | None = None,
    ) -> PreparedRequest:
        active_ctx = (
            ctx
            if isinstance(ctx, SessionContext)
            else await self._session.ensure_ready()
        )
        effective_contents = contents or [
            AistudioContent.from_user_prompt(prompt=prompt, images=images)
        ]
        if force_recreate_signer:
            snapshot = await self._session.generate_snapshot(
                effective_contents,
                ctx=active_ctx,
                model=model,
                force_recreate=True,
            )
        else:
            snapshot = await self._session.generate_snapshot(
                effective_contents, ctx=active_ctx, model=model
            )
        body = encode_request_body(
            model=model,
            prompt=prompt,
            contents=effective_contents,
            system_instruction=system_instruction,
            system_instruction_content=system_instruction_content,
            tools=tools,
            tool_config=tool_config,
            safety_settings=safety_settings,
            images=images,
            temperature=temperature,
            top_p=top_p,
            top_k=top_k,
            max_tokens=max_tokens,
            generation_config_overrides=generation_config_overrides,
            snapshot=snapshot,
        )
        headers = self._build_upstream_headers(active_ctx)
        prepared = PreparedRequest(
            url=GENERATE_CONTENT_URL,
            headers=headers,
            body=body,
            model=model,
            snapshot=snapshot,
            ctx=active_ctx,
            max_tokens=max_tokens,
        )
        logger.debug(
            "请求签名完成: model=%s, proof_len=%d, body_len=%d",
            prepared.model,
            len(prepared.snapshot),
            len(prepared.body),
        )
        self.last_prepared_request = prepared
        return prepared

    async def stream_generate_content(
        self,
        *,
        model: str = DEFAULT_TEXT_MODEL,
        contents: list[AistudioContent] | None = None,
        system_instruction_content: AistudioContent | None = None,
        tools: list[list] | None = None,
        tool_config: list[object] | None = None,
        safety_settings: list[list] | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
        max_tokens: int | None = None,
        generation_config_overrides: dict | None = None,
        force_recreate_signer: bool = False,
        prepared: PreparedRequest | None = None,
    ):
        effective_prep = prepared or await self.prepare_request(
            model=model,
            contents=contents,
            system_instruction_content=system_instruction_content,
            tools=tools,
            tool_config=tool_config,
            safety_settings=safety_settings,
            temperature=temperature,
            top_p=top_p,
            top_k=top_k,
            max_tokens=max_tokens,
            generation_config_overrides=generation_config_overrides,
            force_recreate_signer=force_recreate_signer,
        )
        async with aclosing(
            self._streaming_gateway.stream_chat(
                request=effective_prep,
                model=model,
            )
        ) as events:
            async for event in events:
                yield event

    async def generate_content(
        self,
        *,
        model: str = DEFAULT_TEXT_MODEL,
        contents: list[AistudioContent] | None = None,
        system_instruction_content: AistudioContent | None = None,
        tools: list[list] | None = None,
        tool_config: list[object] | None = None,
        safety_settings: list[list] | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
        max_tokens: int | None = None,
        generation_config_overrides: dict | None = None,
        force_recreate_signer: bool = False,
        prepared: PreparedRequest | None = None,
    ) -> ModelOutput:
        if prepared is not None:
            effective_prep = prepared
            logger.debug("重放已签名请求: model=%s", model)
        else:
            logger.debug("构建生成请求: model=%s", model)
            effective_prep = await self.prepare_request(
                model=model,
                contents=contents,
                system_instruction_content=system_instruction_content,
                tools=tools,
                tool_config=tool_config,
                safety_settings=safety_settings,
                temperature=temperature,
                top_p=top_p,
                top_k=top_k,
                max_tokens=max_tokens,
                generation_config_overrides=generation_config_overrides,
                force_recreate_signer=force_recreate_signer,
            )
        from aistudio_api.infrastructure.gateway.streaming import (
            _CONTINUATION_ROUND_TOKENS,
            _MAX_CONTINUATION_ROUNDS,
            _build_continuation_body,
            _merge_continuation_usage,
        )
        from aistudio_api.infrastructure.gateway.wire_codec import (
            _supports_long_output_capability,
        )
        from aistudio_api.infrastructure.gateway.wire_spec import (
            WIRE_FINISH_REASON_CONTINUING,
        )

        supports_continuation = _supports_long_output_capability(model)
        total_output_limit = effective_prep.max_tokens or 1048576
        current_body = effective_prep.body
        merged_output: ModelOutput | None = None

        for continuation_round in range(_MAX_CONTINUATION_ROUNDS + 1):
            status, raw = await self._session.send_request(
                body=current_body,
                url=effective_prep.url,
                headers=effective_prep.headers,
                ctx=effective_prep.ctx,
            )
            raw_text = raw.decode("utf-8", errors="replace")
            if status != 200:
                raise classify_error(status, raw_text)
            if not raw_text.strip():
                raise TransportError("empty 200 body (connection truncated)")
            if is_login_redirect_payload(raw_text):
                raise SessionExpiredError("登录态已失效: 被重定向至 Google 登录页")
            if is_html_payload(raw_text):
                raise TransportError("upstream returned HTML error page on HTTP 200")
            output = parse_text_output(raw_text)
            if is_upstream_policy_block_text(output.text):
                raise RequestError(400, "Upstream prompt blocked by Google policy")
            if merged_output is None:
                merged_output = output
            elif output.candidates and merged_output.candidates:
                mc = merged_output.candidates[0]
                nc = output.candidates[0]
                mc.text += nc.text
                mc.thinking += nc.thinking
                mc.parts.extend(nc.parts)
                mc.images.extend(nc.images)
                mc.reasoning_images.extend(nc.reasoning_images)
                mc.function_calls.extend(nc.function_calls)
                mc.function_responses.extend(nc.function_responses)
                if nc.finish_reason is not None:
                    mc.finish_reason = nc.finish_reason
                if nc.finish_message:
                    mc.finish_message = nc.finish_message
                if nc.continuation_token:
                    mc.continuation_token = nc.continuation_token
                merged_usage = _merge_continuation_usage(
                    merged_output.usage or None, output.usage or None
                )
                if merged_usage:
                    merged_output.usage = merged_usage

            cand = output.candidates[0] if output.candidates else None
            cont_token = output.continuation_token or (
                cand.continuation_token if cand else ""
            )
            raw_fr = cand.finish_reason if cand else None
            should_continue = (
                supports_continuation
                and continuation_round < _MAX_CONTINUATION_ROUNDS
                and bool(cont_token)
                and (
                    raw_fr == WIRE_FINISH_REASON_CONTINUING
                    or (
                        raw_fr == 2
                        and (continuation_round + 1) * _CONTINUATION_ROUND_TOKENS
                        < total_output_limit
                    )
                )
            )
            if should_continue:
                current_body = _build_continuation_body(
                    effective_prep.body,
                    cont_token,
                    continuation_round + 1,
                    total_output_limit,
                )
                continue
            break

        assert merged_output is not None
        merged_output.model = model
        return merged_output

    def _build_upstream_headers(self, ctx: SessionContext) -> dict[str, str]:
        headers = dict(DEFAULT_UPSTREAM_HEADERS)
        dyn_headers: object = None
        get_ctx_headers = getattr(self._session, "get_signer_headers", None)
        if callable(get_ctx_headers):
            cand = get_ctx_headers(ctx)
            if isinstance(cand, dict):
                dyn_headers = cand
        if dyn_headers is None:
            dyn_headers = getattr(self._session, "last_signer_headers", None)
        if isinstance(dyn_headers, dict):
            for k, v in dyn_headers.items():
                if k.lower() not in ("cookie", "authorization"):
                    merge_header_case_insensitive(headers, str(k), str(v))
        merge_header_case_insensitive(headers, "X-Goog-AuthUser", ctx.auth_user)
        return headers

    async def prepare_decision_request(
        self,
        *,
        model: str = "models/gemini-decision-1",
        raw_input: str | dict[str, object] | Sequence[object],
        questions: dict[str, dict[str, object]],
        temperature: float | None = None,
        force_recreate_signer: bool = False,
        ctx: SessionContext | None = None,
    ) -> PreparedRequest:
        active_ctx = (
            ctx
            if isinstance(ctx, SessionContext)
            else await self._session.ensure_ready()
        )
        digest_contents = extract_decision_digest_contents(raw_input)
        if force_recreate_signer:
            snapshot = await self._session.generate_snapshot(
                digest_contents,
                ctx=active_ctx,
                model=model,
                force_recreate=True,
            )
        else:
            snapshot = await self._session.generate_snapshot(
                digest_contents, ctx=active_ctx, model=model
            )
        body = encode_decision_request_body(
            model=model,
            raw_input=raw_input,
            questions=questions,
            temperature=temperature,
            snapshot=snapshot,
        )
        headers = self._build_upstream_headers(active_ctx)
        prepared = PreparedRequest(
            url=CREATE_DECISION_URL,
            headers=headers,
            body=body,
            model=model,
            snapshot=snapshot,
            ctx=active_ctx,
        )
        self.last_prepared_request = prepared
        return prepared

    async def create_decision(
        self,
        *,
        model: str = "models/gemini-decision-1",
        raw_input: str | dict[str, object] | Sequence[object] = "",
        questions: dict[str, dict[str, object]] | None = None,
        temperature: float | None = None,
        force_recreate_signer: bool = False,
        prepared: PreparedRequest | None = None,
    ) -> dict[str, object]:
        effective_prep = prepared or await self.prepare_decision_request(
            model=model,
            raw_input=raw_input,
            questions=questions or {},
            temperature=temperature,
            force_recreate_signer=force_recreate_signer,
        )
        status, raw = await self._session.send_request(
            body=effective_prep.body,
            url=effective_prep.url,
            headers=effective_prep.headers,
            ctx=effective_prep.ctx,
        )
        raw_text = raw.decode("utf-8", errors="replace")
        if status != 200:
            raise classify_error(status, raw_text)
        if not raw_text.strip():
            raise TransportError("empty 200 body (connection truncated)")
        if is_login_redirect_payload(raw_text):
            raise SessionExpiredError("登录态已失效: 被重定向至 Google 登录页")
        if is_html_payload(raw_text):
            raise TransportError("upstream returned HTML error page on HTTP 200")
        return parse_decision_response(raw_text)

    async def count_tokens(
        self,
        *,
        model: str = DEFAULT_TEXT_MODEL,
        contents: list[AistudioContent],
        system_instruction: AistudioContent | None = None,
        tools: list[list] | None = None,
        generation_config: object | None = None,
        ctx: SessionContext | None = None,
    ) -> dict[str, object]:
        from aistudio_api.infrastructure.gateway.wire_types import (
            AistudioGenerationConfig,
        )

        active_ctx = (
            ctx
            if isinstance(ctx, SessionContext)
            else await self._session.ensure_ready()
        )
        gc = (
            generation_config
            if isinstance(generation_config, AistudioGenerationConfig)
            else None
        )
        body, has_system = encode_count_tokens_body(
            model=model,
            contents=contents,
            system_instruction=system_instruction,
            tools=tools,
            generation_config=gc,
        )
        headers = self._build_upstream_headers(active_ctx)
        status, raw = await self._session.send_request(
            body=body,
            url=COUNT_TOKENS_URL,
            headers=headers,
            ctx=active_ctx,
        )
        raw_text = raw.decode("utf-8", errors="replace")
        if status != 200:
            raise classify_error(status, raw_text)
        if not raw_text.strip():
            raise TransportError("empty 200 body (connection truncated)")
        if is_login_redirect_payload(raw_text):
            raise SessionExpiredError("登录态已失效: 被重定向至 Google 登录页")
        if is_html_payload(raw_text):
            raise TransportError("upstream returned HTML error page on HTTP 200")
        return parse_count_tokens_response(raw_text, has_system_instruction=has_system)

__all__ = ["AIStudioClient", "PreparedRequest"]
