"""Unit tests for local stdio IPC WAA proof signing client."""

from __future__ import annotations

import asyncio
import hashlib
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aistudio_api.domain.errors import (
    AccountRestrictedError,
    SessionExpiredError,
    TransportError,
)
from aistudio_api.infrastructure.gateway.wire_types import AistudioContent, AistudioPart
from aistudio_api.infrastructure.waa.daemon import LocalSignerProcess
from aistudio_api.infrastructure.waa.signer import (
    LocalIpcProofSigner,
    WaaSigner,
    extract_content_digest,
)


def test_extract_content_digest_exact_alignment():
    """Verify content digest only hashes message parts joined by single spaces."""
    contents = [
        AistudioContent(role="user", parts=[AistudioPart(text="hello")]),
        AistudioContent(role="model", parts=[AistudioPart(text="world")]),
    ]
    prompt, digest = extract_content_digest(contents)
    assert prompt == "hello world"
    assert digest == hashlib.sha256(b"hello world").hexdigest()


@pytest.mark.asyncio
async def test_local_ipc_proof_signer_success():
    """Verify LocalIpcProofSigner sends proof.mint IPC payload and parses proof token."""
    fake_proc = MagicMock(spec=LocalSignerProcess)

    async def fake_request(method: str, params=None, **_kwargs):
        assert method == "proof.mint"
        assert isinstance(params, dict)
        assert params["cookies"] == "SAPISID=test_cookie"
        assert params["authUser"] == 0
        assert params["prompt"] == "hello"
        assert params["wireContents"] == [[[[None, "hello"]], "user"]]
        return {
            "id": 1,
            "ok": True,
            "proof": "!mock_minted_proof",
            "poolState": "hot",
            "headers": {"X-Aistudio-Visit-Id": "v1_test"},
        }

    fake_proc.request = AsyncMock(side_effect=fake_request)
    signer = LocalIpcProofSigner(process=fake_proc)

    proof = await signer.mint_proof(
        cookies={"SAPISID": "test_cookie"},
        auth_user="0",
        tier="Free",
        model="models/gemini-3.7-flash",
        prompt="hello",
        wire_contents=[[[[None, "hello"]], "user"]],
    )

    assert proof == "!mock_minted_proof"
    assert signer.last_pool_state == "hot"
    assert signer.last_headers == {"X-Aistudio-Visit-Id": "v1_test"}
    await signer.close()


@pytest.mark.asyncio
async def test_local_ipc_proof_signer_logical_error_no_retry():
    """Verify LocalIpcProofSigner raises TransportError immediately on logical WAA failure."""
    fake_proc = MagicMock(spec=LocalSignerProcess)
    fake_proc.request = AsyncMock(
        return_value={"id": 1, "ok": False, "error": "Cookie expired or invalid"}
    )
    signer = LocalIpcProofSigner(process=fake_proc)

    with pytest.raises(TransportError, match="Cookie expired or invalid"):
        await signer.mint_proof(
            cookies={"SAPISID": "expired"},
            auth_user="0",
            prompt="test",
        )
    assert fake_proc.request.await_count == 1
    await signer.close()


@pytest.mark.asyncio
async def test_local_ipc_proof_signer_retries_on_pipe_error():
    """Verify LocalIpcProofSigner retries once on transient IPC pipe failure."""
    fake_proc = MagicMock(spec=LocalSignerProcess)
    fake_proc.request = AsyncMock(
        side_effect=[
            TransportError("waa-signer IPC 管道中断: Broken pipe"),
            {
                "id": 2,
                "ok": True,
                "proof": "!mock_recovered_proof",
                "poolState": "cold",
            },
        ]
    )
    signer = LocalIpcProofSigner(process=fake_proc)

    proof = await signer.mint_proof(
        cookies={"SAPISID": "valid_cookie"},
        prompt="retry test",
    )
    assert proof == "!mock_recovered_proof"
    assert fake_proc.request.await_count == 2
    await signer.close()


@pytest.mark.asyncio
async def test_waa_signer_facade():
    """Verify WaaSigner sends precomputed pagePrompt and digest without redundant wireContents."""
    fake_proc = MagicMock(spec=LocalSignerProcess)
    fake_proc.request = AsyncMock(
        return_value={"id": 1, "ok": True, "proof": "!facade_token", "poolState": "hot"}
    )
    signer = WaaSigner(process=fake_proc)

    contents = [
        AistudioContent(role="user", parts=[AistudioPart(text="first")]),
        AistudioContent(
            role="model",
            parts=[
                AistudioPart(text="thinking", thought=True),
                AistudioPart(text="ping"),
            ],
        ),
    ]
    token = await signer.generate_snapshot(
        contents=contents,
        cookies={"SAPISID": "session_cookie"},
        auth_user="0",
        tier="Free",
        model="models/gemini-3.7-flash",
    )

    assert token == "!facade_token"
    _, params = fake_proc.request.call_args.args
    assert params["pagePrompt"] == "ping"
    assert params["digest"] == hashlib.sha256(b"first thinking ping").hexdigest()
    assert "wireContents" not in params
    await signer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("err_msg", "expected_exc"),
    [
        (
            "AI Studio 账号服务受限 (servicerestricted): url=https://myaccount.google.com/restrictions/200",
            AccountRestrictedError,
        ),
        (
            "隔离登录态失效 url=https://accounts.google.com/v3/signin",
            SessionExpiredError,
        ),
        (
            "AI Studio 页面缺少 WIu0Nc (url=https://aistudio.google.com/prompts/new_chat)",
            TransportError,
        ),
    ],
)
async def test_local_ipc_proof_signer_classifies_loadpage_errors(
    err_msg: str, expected_exc: type[Exception]
):
    """LocalIpcProofSigner surfaces diagnostic loadPage failures as typed errors."""
    fake_proc = MagicMock(spec=LocalSignerProcess)
    fake_proc.request = AsyncMock(return_value={"id": 1, "ok": False, "error": err_msg})
    signer = LocalIpcProofSigner(process=fake_proc)

    with pytest.raises(expected_exc, match=r"AI Studio|登录态失效"):
        await signer.mint_proof(cookies={"SAPISID": "sap"}, auth_user="0", prompt="hi")
    assert fake_proc.request.await_count == 1
    await signer.close()


@pytest.mark.asyncio
async def test_local_signer_process_stdio_roundtrip(tmp_path):
    """Verify LocalSignerProcess exchanges NDJSON messages over stdio pipes."""
    fake_bin = tmp_path / "waa-signer"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    stdout_reader = asyncio.StreamReader()
    stderr_reader = asyncio.StreamReader()
    stdout_reader.feed_data(
        b'{"id":0,"event":"ready","ok":true,"engine":"spidermonkey-152"}\n'
    )

    written: list[bytes] = []

    class FakeStdin:
        def write(self, data: bytes) -> None:
            written.append(data)
            req = json.loads(data.decode("utf-8"))
            method = req.get("method")
            req_id = req.get("id")
            if method == "health":
                resp = {
                    "id": req_id,
                    "ok": True,
                    "engine": "spidermonkey-152",
                    "workers": 0,
                }
            elif method == "shutdown":
                resp = {"id": req_id, "ok": True}
            else:
                resp = {
                    "id": req_id,
                    "ok": True,
                    "proof": "!ipc_proof",
                    "poolState": "cold",
                }
            stdout_reader.feed_data((json.dumps(resp) + "\n").encode("utf-8"))
            if method == "shutdown":
                stdout_reader.feed_eof()
                stderr_reader.feed_eof()

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    fake_subproc = MagicMock()
    fake_subproc.pid = 42424
    fake_subproc.returncode = None
    fake_subproc.stdin = FakeStdin()
    fake_subproc.stdout = stdout_reader
    fake_subproc.stderr = stderr_reader

    async def fake_wait() -> int:
        fake_subproc.returncode = 0
        return 0

    fake_subproc.wait = fake_wait

    proc = LocalSignerProcess(binary_path=fake_bin)
    with patch(
        "asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_subproc)
    ):
        health = await proc.health()
        assert health["ok"] is True
        assert health["engine"] == "spidermonkey-152"
        mint = await proc.request("proof.mint", {"cookies": "SAPISID=x"})
        assert mint["proof"] == "!ipc_proof"
        await proc.stop()
    assert len(written) == 3


@pytest.mark.asyncio
async def test_local_signer_process_startup_crash_diagnostics_and_termux_env(
    tmp_path, monkeypatch
):
    """Verify LocalSignerProcess strips Termux LD_PRELOAD, stages noexec binaries, and reports exit signal + stderr tail."""
    fake_bin = tmp_path / "waa-signer"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    monkeypatch.setenv("PREFIX", "/data/data/com.termux/files/usr")
    monkeypatch.setenv(
        "LD_PRELOAD", "/data/data/com.termux/files/usr/lib/libtermux-exec.so"
    )
    monkeypatch.setenv("LD_LIBRARY_PATH", "/data/data/com.termux/files/usr/lib")

    # Exercise the Termux branch even when the test runner is on Windows.
    with monkeypatch.context() as termux:
        termux.setattr("sys.platform", "linux")
        child_env = LocalSignerProcess._build_child_env()
    assert "LD_PRELOAD" not in child_env
    assert "LD_LIBRARY_PATH" not in child_env

    stdout_reader = asyncio.StreamReader()
    stderr_reader = asyncio.StreamReader()
    stderr_reader.feed_data(b"SIGSYS: bad system call\n")
    stderr_reader.feed_eof()
    stdout_reader.feed_eof()

    fake_subproc = MagicMock()
    fake_subproc.pid = 51515
    fake_subproc.returncode = -31
    fake_subproc.stdin = MagicMock()
    fake_subproc.stdout = stdout_reader
    fake_subproc.stderr = stderr_reader

    async def fake_wait() -> int:
        return -31

    fake_subproc.wait = fake_wait

    proc = LocalSignerProcess(binary_path=fake_bin)
    with (
        patch(
            "asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_subproc)
        ) as mock_exec,
        pytest.raises(TransportError) as exc_info,
    ):
        await proc.ensure_started()

    err_text = str(exc_info.value)
    assert "SIGSYS" in err_text
    assert "bad system call" in err_text
    # Ensure unsafe post-fork preexec_fn is never passed
    assert "preexec_fn" not in mock_exec.call_args.kwargs


@pytest.mark.asyncio
async def test_local_signer_process_stream_request_and_ipc_transport(tmp_path):
    """Verify LocalSignerProcess.stream_request and HTTPStreamTransport IPC rpc.send."""
    import base64

    from aistudio_api.infrastructure.gateway.transport import HTTPStreamTransport

    fake_bin = tmp_path / "waa-signer"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    stdout_reader = asyncio.StreamReader()
    stderr_reader = asyncio.StreamReader()
    stdout_reader.feed_data(
        b'{"id":0,"event":"ready","ok":true,"engine":"spidermonkey-159"}\n'
    )

    class FakeStdin:
        def write(self, data: bytes) -> None:
            req = json.loads(data.decode("utf-8"))
            method = req.get("method")
            req_id = req.get("id")
            params = req.get("params") or {}
            if method == "rpc.send" and params.get("stream"):
                for ev in (
                    {
                        "id": req_id,
                        "event": "response",
                        "ok": True,
                        "status": 200,
                        "setCookie": ["SIDCC=from_ipc; Path=/; Domain=.google.com"],
                    },
                    {
                        "id": req_id,
                        "event": "chunk",
                        "ok": True,
                        "data": base64.b64encode(b"part1").decode("ascii"),
                    },
                    {
                        "id": req_id,
                        "event": "chunk",
                        "ok": True,
                        "data": base64.b64encode(b"part2").decode("ascii"),
                    },
                    {"id": req_id, "event": "done", "ok": True},
                ):
                    stdout_reader.feed_data((json.dumps(ev) + "\n").encode("utf-8"))
            elif method == "rpc.send":
                resp = {
                    "id": req_id,
                    "ok": True,
                    "status": 200,
                    "body": base64.b64encode(b'["unary_ok"]').decode("ascii"),
                }
                stdout_reader.feed_data((json.dumps(resp) + "\n").encode("utf-8"))
            elif method == "shutdown":
                stdout_reader.feed_data(
                    (json.dumps({"id": req_id, "ok": True}) + "\n").encode("utf-8")
                )
                stdout_reader.feed_eof()
                stderr_reader.feed_eof()

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    fake_subproc = MagicMock()
    fake_subproc.pid = 62626
    fake_subproc.returncode = None
    fake_subproc.stdin = FakeStdin()
    fake_subproc.stdout = stdout_reader
    fake_subproc.stderr = stderr_reader

    async def fake_wait() -> int:
        fake_subproc.returncode = 0
        return 0

    fake_subproc.wait = fake_wait

    proc = LocalSignerProcess(binary_path=fake_bin)
    with patch(
        "asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_subproc)
    ):
        transport = HTTPStreamTransport(ipc_process=proc)
        cookies = {"SAPISID": "sap1", "SID": "s1"}
        url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/GenerateContent"
        status, body = await transport.send_request(
            url=url,
            headers={},
            body='["models/gemini-3.7-flash",[],null,"!embedded_proof"]',
            cookies=cookies,
        )
        assert status == 200
        assert body == b'["unary_ok"]'

        events = []
        async for tag, payload in transport.send_streaming_request(
            url=url,
            headers={},
            body='["models/gemini-3.7-flash",[],null,"!embedded_proof"]',
            cookies=cookies,
        ):
            events.append((tag, payload))
        assert events == [("status", 200), ("chunk", b"part1"), ("chunk", b"part2")]
        assert cookies.get("SIDCC") == "from_ipc"
        await proc.stop()
