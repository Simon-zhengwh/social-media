from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import re
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from PIL import Image

from app.config import Settings
from app.services import image_payload, poster_costs
from app.services.image_ref import ImageRef

MAX_REFERENCE_BYTES = image_payload.MAX_REFERENCE_BYTES
MAX_TOTAL_REFERENCE_BYTES = image_payload.MAX_TOTAL_REFERENCE_BYTES


@dataclass(frozen=True)
class AgentArtifact:
    file_name: str
    content_type: str
    download_url: str
    title: str = ""
    description: str = ""
    size: int | None = None


@dataclass(frozen=True)
class AgentRunResult:
    run_id: str
    status: str
    output: str
    artifacts: list[AgentArtifact] = field(default_factory=list)
    token_usage: dict[str, Any] = field(default_factory=dict)
    started_at: str | None = None
    completed_at: str | None = None


@dataclass(frozen=True)
class DownloadedAgentImage:
    data: bytes
    source_url: str
    file_name: str
    content_type: str

class CoreAIError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def validate_public_url(url: str) -> None:
    """Reject non-HTTPS and internal addresses before downloading a provider result."""
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise CoreAIError("unsafe_download", "生图结果地址不是合法的 HTTPS URL")
    if parsed.username or parsed.password:
        raise CoreAIError("unsafe_download", "生图结果地址不能包含认证信息")
    try:
        addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise CoreAIError(
            "download_failed",
            f"无法解析生图结果地址：{parsed.hostname}",
        ) from exc
    for address in addresses:
        ip = ipaddress.ip_address(address[4][0].split("%", 1)[0])
        candidates = [ip]
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            candidates.append(ip.ipv4_mapped)
        if any(
            value.is_private
            or value.is_loopback
            or value.is_link_local
            or value.is_multicast
            or value.is_reserved
            or value.is_unspecified
            for value in candidates
        ):
            raise CoreAIError("unsafe_download", "生图结果地址指向内网，已拒绝下载")


class CoreAIClient:
    def __init__(
        self,
        settings: Settings,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.settings = settings
        headers = {}
        if settings.core_ai_api_key:
            headers["Authorization"] = f"Bearer {settings.core_ai_api_key}"
        self._client = httpx.Client(
            timeout=httpx.Timeout(
                connect=15.0,
                read=settings.core_ai_image_timeout_seconds,
                write=60.0,
                pool=10.0,
            ),
            headers=headers,
            transport=transport,
        )
        self._upload_client = httpx.Client(
            timeout=httpx.Timeout(connect=15.0, read=60.0, write=180.0, pool=10.0),
            follow_redirects=True,
            transport=transport,
        )
        self._download_client = httpx.Client(
            timeout=httpx.Timeout(connect=15.0, read=120.0, write=15.0, pool=10.0),
            follow_redirects=True,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()
        self._download_client.close()
        self._upload_client.close()

    def _post_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        timeout_seconds: int | float | None = None,
    ) -> dict[str, Any]:
        if not self.settings.core_ai_api_key:
            raise CoreAIError("not_configured", "未配置 CORE_AI_API_KEY", 503)
        url = f"{self.settings.core_ai_gateway_base_url.rstrip('/')}{path}"
        timeout = timeout_seconds or self.settings.core_ai_image_timeout_seconds
        kind = "image" if path.startswith("/images/") else "llm"
        for attempt in range(2):
            call_id = poster_costs.begin(kind, str(payload.get("model") or ""))
            headers = {"x-session-id": call_id} if call_id else None
            try:
                response = self._client.post(url, json=payload, timeout=timeout, headers=headers)
            except httpx.TimeoutException as exc:
                poster_costs.finish(call_id, status="unknown")
                raise CoreAIError(
                    "gateway_timeout",
                    "core-ai 网关请求超时，结果未知，可能已产生费用；请确认后再重新生成。",
                    504,
                ) from exc
            except httpx.ConnectError as exc:
                poster_costs.finish(call_id, status="failed", sync=False)
                raise CoreAIError(
                    "gateway_unavailable",
                    "无法连接 core-ai 网关，请检查网络和 CORE_AI_GATEWAY_BASE_URL。",
                    502,
                ) from exc
            except httpx.HTTPError as exc:
                poster_costs.finish(call_id, status="unknown")
                raise CoreAIError(
                    "gateway_error",
                    f"core-ai 网关请求失败：{exc}",
                    502,
                ) from exc
            if response.status_code != 429 or attempt == 1:
                try:
                    result = self._json_or_error(response)
                except CoreAIError:
                    self._record_gateway_error(call_id, response)
                    raise
                poster_costs.finish(call_id, result, status="completed")
                return result
            self._record_gateway_error(call_id, response)
            try:
                delay = float(response.headers.get("Retry-After", "5"))
            except ValueError:
                delay = 5.0
            time.sleep(min(max(delay, 1.0), 30.0))
        raise AssertionError("Core AI retry loop did not return")

    @staticmethod
    def _record_gateway_error(call_id: str | None, response: httpx.Response) -> None:
        if call_id is None:
            return
        try:
            body = response.json()
        except ValueError:
            body = None
        poster_costs.finish(
            call_id, body if isinstance(body, dict) else None, status="failed",
            sync=False if response.status_code in {401, 403, 429} else None,
        )

    def _json_or_error(self, response: httpx.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            if response.status_code >= 400:
                message = response.text.strip()[:500] or f"HTTP {response.status_code}"
                raise CoreAIError(
                    "core_ai_http_error",
                    f"core-ai 请求失败（HTTP {response.status_code}）：{message}",
                    response.status_code,
                ) from exc
            raise CoreAIError(
                "invalid_response",
                f"core-ai 返回了非 JSON 响应（HTTP {response.status_code}）",
            ) from exc
        if response.status_code >= 400:
            message = ""
            code = ""
            if isinstance(payload, dict):
                error = payload.get("error")
                if isinstance(error, dict):
                    message = str(error.get("message") or "")
                    code = str(error.get("code") or "")
                elif isinstance(error, str):
                    message = error
                message = str(payload.get("message") or message)
                code = str(payload.get("errorCode") or code)
            if not message:
                message = response.text.strip()[:500] or f"HTTP {response.status_code}"
            if response.status_code in {401, 403}:
                code = code or "core_ai_auth"
            elif response.status_code == 429:
                code = code or "core_ai_rate_limited"
            elif response.status_code >= 500:
                code = code or "core_ai_upstream"
            raise CoreAIError(
                code or "core_ai_http_error",
                f"core-ai 请求失败（HTTP {response.status_code}）：{message}",
                response.status_code,
            )
        if not isinstance(payload, dict):
            raise CoreAIError("invalid_response", "core-ai 返回内容不是 JSON 对象")
        return payload

    def run_agent(self, agent_id: str, input_text: str, *, timeout_seconds: int) -> str:
        """Trigger a published Core AI agent and wait for its text result."""
        result = self.run_agent_detail(agent_id, input_text, timeout_seconds=timeout_seconds)
        output = result.output.strip()
        if output:
            return output
        raise CoreAIError("prompt_optimizer_empty", "Agent 没有返回文本结果")

    def run_agent_detail(
        self,
        agent_id: str,
        input_text: str,
        *,
        timeout_seconds: int,
        poll_interval: float = 2.0,
        on_run_id: Callable[[str], None] | None = None,
    ) -> AgentRunResult:
        """Trigger a published Core AI agent and return its full terminal run detail."""
        run_id = self.trigger_agent(
            agent_id,
            input_text,
            timeout_seconds=timeout_seconds,
        )
        if on_run_id is not None:
            on_run_id(run_id)
        return self.wait_agent_detail(
            run_id,
            timeout_seconds=timeout_seconds,
            poll_interval=poll_interval,
        )

    def trigger_agent(
        self,
        agent_id: str,
        input_text: str,
        *,
        timeout_seconds: int,
        attachments: list[dict[str, str]] | None = None,
    ) -> str:
        """Start an agent run and return its run_id without waiting for completion."""
        if not self.settings.core_ai_api_key:
            raise CoreAIError("not_configured", "未配置 CORE_AI_API_KEY", 503)
        if not agent_id.strip():
            raise CoreAIError("invalid_agent", "Agent ID 不能为空", 422)
        if timeout_seconds <= 0:
            raise CoreAIError("invalid_timeout", "Agent 超时时间必须大于 0", 422)
        base = self.settings.core_ai_server_base_url.rstrip("/")
        call_id = poster_costs.begin("agent", agent_id)
        try:
            response = self._client.post(
                f"{base}/api/runs/agent/{agent_id}/trigger",
                json={"input": input_text, **({"attachments": attachments} if attachments else {})},
                timeout=min(timeout_seconds, 30),
            )
            run = self._json_or_error(response)
            candidate = run.get("run_id")
            if not isinstance(candidate, str) or not candidate:
                raise CoreAIError("invalid_agent_run", "Agent 未返回有效 run_id")
            poster_costs.finish(call_id, status="running", run_id=candidate)
            return candidate
        except httpx.TimeoutException as exc:
            poster_costs.finish(call_id, status="unknown", sync=False)
            raise CoreAIError("agent_timeout", "图片 Agent 请求超时，结果未知", 504) from exc
        except httpx.HTTPError as exc:
            poster_costs.finish(call_id, status="unknown", sync=False)
            raise CoreAIError("agent_unavailable", f"无法连接图片 Agent：{exc}") from exc

        except CoreAIError:
            poster_costs.finish(call_id, status="failed", sync=False)
            raise

    def get_agent_run(self, run_id: str) -> dict[str, Any]:
        """Read the same run, including its transcript, trace_id and all artifact types."""
        if not self.settings.core_ai_api_key:
            raise CoreAIError("not_configured", "未配置 CORE_AI_API_KEY", 503)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
            raise CoreAIError("invalid_agent_run", "Agent run_id 无效", 422)
        base = self.settings.core_ai_server_base_url.rstrip("/")
        return self._json_or_error(self._client.get(f"{base}/api/runs/{run_id}", timeout=30))

    def get_cost_trace(self, trace_id: str) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", trace_id):
            raise CoreAIError("invalid_agent_trace", "Core AI trace_id 无效", 422)
        base = self.settings.core_ai_server_base_url.rstrip("/")
        return self._json_or_error(self._client.get(f"{base}/api/traces/{trace_id}", timeout=10))

    def list_cost_traces(self, session_id: str) -> list[dict[str, Any]]:
        base = self.settings.core_ai_server_base_url.rstrip("/")
        traces: dict[str, dict[str, Any]] = {}
        offset = 0
        while True:
            payload = self._json_or_error(self._client.get(
                f"{base}/api/traces",
                params={"sessionId": session_id, "limit": 100, "offset": offset},
                timeout=10,
            ))
            rows = payload.get("traces") or []
            for row in rows:
                if row.get("sessionId") == session_id and row.get("traceId"):
                    traces[row["traceId"]] = row
            offset += len(rows)
            if not rows or offset >= (payload.get("total") or offset):
                return list(traces.values())

    def get_agent_trace_spans(self, trace_id: str) -> list[dict[str, Any]]:
        """Read the persisted OTEL spans for one trace.

        Run-detail rows can carry null tool names/arguments while the trace span records
        the native ``generate_image`` call. This endpoint is the authoritative fallback
        for proving a tool actually ran when structured arguments are not published.
        """
        if not self.settings.core_ai_api_key:
            raise CoreAIError("not_configured", "未配置 CORE_AI_API_KEY", 503)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", trace_id):
            raise CoreAIError("invalid_agent_trace", "Agent trace_id 无效", 422)
        base = self.settings.core_ai_server_base_url.rstrip("/")
        payload = self._json_or_error(
            self._client.get(f"{base}/api/traces/{trace_id}/spans", timeout=30)
        )
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict):
            spans = payload.get("spans") or payload.get("items") or []
            if isinstance(spans, list):
                return [item for item in spans if isinstance(item, dict)]
        return []

    def read_agent_html(self, url: str) -> bytes:
        """Read a submitted HTML artifact without forwarding API credentials to downloads."""
        base, initial = urlparse(self.settings.core_ai_server_base_url), urlparse(url)
        if (initial.scheme, initial.netloc) != (base.scheme, base.netloc) or not initial.path.startswith('/api/public/artifacts/'):
            raise CoreAIError('unsafe_preview', '仅预览当前平台已提交的 HTML 产物', 422)
        try:
            for _ in range(6):
                self._validate_public_url(url)
                with self._download_client.stream('GET', url, follow_redirects=False) as response:
                    if response.is_redirect:
                        location = response.headers.get('location')
                        if not location:
                            break
                        url = urljoin(url, location)
                        continue
                    if response.status_code >= 300:
                        raise CoreAIError('preview_download_failed', f'HTML 预览读取失败（HTTP {response.status_code}）')
                    chunks, size = [], 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > self.settings.max_download_bytes:
                            raise CoreAIError('preview_too_large', 'HTML 超过预览大小限制，请下载原文件查看', 413)
                        chunks.append(chunk)
                    return b''.join(chunks)
            raise CoreAIError('preview_download_failed', 'HTML 产物重定向次数过多')
        except httpx.HTTPError as exc:
            raise CoreAIError('preview_download_failed', 'HTML 预览暂时无法读取，可下载原文件查看') from exc

    def agent_artifact_redirect(self, url: str) -> str | None:
        """Read the storage URL declared by a registered Core AI file."""
        try:
            base, artifact = urlparse(self.settings.core_ai_server_base_url), urlparse(url)
            if artifact.scheme != "https" or artifact.netloc != base.netloc:
                return None
            if not re.fullmatch(r"/api/public/artifacts/[\w-]+/content", artifact.path):
                return None
            with self._download_client.stream("GET", url, follow_redirects=False, timeout=5.0) as response:
                location = response.headers.get("location")
                return urljoin(url, location) if response.is_redirect and location else None
        except (httpx.HTTPError, ValueError):
            return None

    ARTIFACT_CONTENT_TYPES = (
        "text/html",
        "application/zip",
        "application/json",
        "text/markdown",
        "text/plain",
    )

    def download_agent_file(self, url: str, *, content_type: str) -> bytes:
        """Download a non-image Agent deliverable (HTML editor, result bundle)."""
        expected = content_type.split(";")[0].strip().lower()
        if expected not in self.ARTIFACT_CONTENT_TYPES:
            raise CoreAIError("invalid_artifact", "不支持的 Agent产物类型", 422)
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                self._validate_public_url(url)
                with self._download_client.stream("GET", url) as response:
                    if response.status_code >= 400:
                        raise CoreAIError(
                            "artifact_download_failed",
                            f"Agent产物下载失败（HTTP {response.status_code}）",
                        )
                    self._validate_public_url(str(response.url))
                    actual = (
                        response.headers.get("Content-Type", "")
                        .split(";")[0]
                        .strip()
                        .lower()
                    )
                    if actual and actual != expected:
                        raise CoreAIError(
                            "invalid_artifact", "Agent产物类型与声明不一致", 422
                        )
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in response.iter_bytes():
                        total += len(chunk)
                        if total > self.settings.max_agent_artifact_bytes:
                            raise CoreAIError(
                                "artifact_too_large", "Agent产物超过体积限制", 413
                            )
                        chunks.append(chunk)
                data = b"".join(chunks)
                if not data:
                    raise CoreAIError("empty_artifact", "Agent产物为空")
                return data
            except CoreAIError:
                raise
            except (httpx.HTTPError, OSError) as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(1.5 + attempt)
        raise CoreAIError(
            "artifact_download_failed", f"Agent产物下载失败：{last_error}"
        )

    def wait_agent_detail(
        self,
        run_id: str,
        *,
        timeout_seconds: int,
        poll_interval: float = 2.0,
    ) -> AgentRunResult:
        """Wait for an existing agent run so a service restart can resume polling."""
        if not self.settings.core_ai_api_key:
            raise CoreAIError("not_configured", "未配置 CORE_AI_API_KEY", 503)
        if not run_id.strip():
            raise CoreAIError("invalid_agent_run", "Agent run_id 不能为空", 422)
        if timeout_seconds <= 0:
            raise CoreAIError("invalid_timeout", "Agent 超时时间必须大于 0", 422)
        base = self.settings.core_ai_server_base_url.rstrip("/")
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                response = self._client.get(f"{base}/api/runs/{run_id}", timeout=30)
                detail = self._json_or_error(response)
            except (httpx.TimeoutException, httpx.NetworkError):
                if time.monotonic() >= deadline:
                    break
                time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
                continue
            status = str(detail.get("status") or "")
            if status == "COMPLETED":
                output = detail.get("output")
                return AgentRunResult(
                    run_id=run_id,
                    status=status,
                    output=output if isinstance(output, str) else "",
                    artifacts=self._agent_artifacts(
                        detail.get("artifacts"), include_files=True
                    ),
                    token_usage=detail.get("token_usage") if isinstance(detail.get("token_usage"), dict) else {},
                    started_at=detail.get("started_at") if isinstance(detail.get("started_at"), str) else None,
                    completed_at=detail.get("completed_at") if isinstance(detail.get("completed_at"), str) else None,
                )
            if status in {"FAILED", "TIMEOUT", "CANCELLED", "SKIPPED"}:
                message = str(detail.get("error") or "Agent 运行失败")
                raise CoreAIError("agent_run_failed", f"图片 Agent 运行失败：{message}")
            if status not in {"PENDING", "RUNNING"}:
                raise CoreAIError("invalid_agent_run", "Agent 返回了未知运行状态")
            time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
        raise CoreAIError("agent_timeout", f"图片 Agent 等待超时（run_id: {run_id}）", 504)

    def poll_agent_detail(self, run_id: str, *, include_files: bool = False) -> AgentRunResult | None:
        """Query an existing run once; never trigger a replacement run."""
        if not self.settings.core_ai_api_key:
            raise CoreAIError("not_configured", "未配置 CORE_AI_API_KEY", 503)
        if not run_id.strip():
            raise CoreAIError("invalid_agent_run", "Agent run_id 不能为空", 422)
        base = self.settings.core_ai_server_base_url.rstrip("/")
        response = self._client.get(f"{base}/api/runs/{run_id}", timeout=30)
        detail = self._json_or_error(response)
        status = str(detail.get("status") or "")
        if status in {"PENDING", "RUNNING"}:
            return None
        if status == "COMPLETED":
            return AgentRunResult(
                run_id=run_id, status=status,
                output=detail.get("output") if isinstance(detail.get("output"), str) else "",
                artifacts=self._agent_artifacts(detail.get("artifacts"), include_files=include_files),
            )
        if status in {"FAILED", "TIMEOUT", "CANCELLED", "SKIPPED"}:
            raise CoreAIError("agent_run_failed", f"图片 Agent 运行失败：{detail.get('error') or status}")
        raise CoreAIError("invalid_agent_run", "Agent 返回了未知运行状态")

    def _agent_artifacts(
        self, raw: Any, *, include_files: bool = False
    ) -> list[AgentArtifact]:
        artifacts: list[AgentArtifact] = []
        if not isinstance(raw, list):
            return artifacts
        for item in raw:
            if not isinstance(item, dict):
                continue
            url = item.get("download_url")
            content_type = str(item.get("content_type") or "")
            if not isinstance(url, str) or not url.startswith("https://"):
                continue
            if content_type and not content_type.startswith("image/"):
                if not (
                    include_files
                    and content_type.split(";")[0].strip().lower()
                    in self.ARTIFACT_CONTENT_TYPES
                ):
                    continue
            artifacts.append(
                AgentArtifact(
                    file_name=str(item.get("file_name") or "agent-image.png"),
                    content_type=content_type or "image/png",
                    download_url=url,
                    title=str(item.get("title") or ""),
                    description=str(item.get("description") or ""),
                    size=int(item["size"]) if isinstance(item.get("size"), int) else None,
                )
            )
        return artifacts

    def download_agent_images(self, result: AgentRunResult) -> list[DownloadedAgentImage]:
        artifacts = {artifact.download_url: artifact for artifact in result.artifacts}
        # Artifacts include intermediate tool images; the final reply identifies deliverables.
        delivered_urls = self._markdown_image_links(result.output)
        image_fallback_urls = [
            url
            for url, artifact in artifacts.items()
            if artifact.content_type.split(";")[0].strip().lower().startswith("image/")
        ]
        selected_urls = delivered_urls or image_fallback_urls
        urls: list[tuple[str, str, str]] = []
        for index, url in enumerate(selected_urls, start=1):
            artifact = artifacts.get(url)
            urls.append((
                url,
                artifact.file_name if artifact else f"agent-image-{index}.png",
                artifact.content_type if artifact else "image/png",
            ))
        if not urls:
            raise CoreAIError("agent_image_missing", "Agent 已完成，但没有返回图片")
        images: list[DownloadedAgentImage] = []
        seen_digests: set[str] = set()
        last_error: CoreAIError | None = None
        for url, file_name, content_type in urls:
            try:
                data = self.download_image(url)
                digest = hashlib.sha256(data).hexdigest()
                if digest in seen_digests:
                    continue
                seen_digests.add(digest)
                images.append(
                    DownloadedAgentImage(
                        data=data,
                        source_url=url,
                        file_name=file_name,
                        content_type=content_type,
                    )
                )
            except CoreAIError as exc:
                if delivered_urls:
                    raise
                last_error = exc
        if not images:
            raise last_error or CoreAIError("download_failed", "Agent 图片下载失败")
        return images

    def _markdown_image_links(self, output: str) -> list[str]:
        links = re.findall(r"!\[[^\]]*\]\(<?([^\s)>]+)>?(?:\s+\"[^\"]*\")?\)", output)
        return list(dict.fromkeys(link for link in links if link.startswith("https://")))

    def upload_image_blob(self, data: bytes, *, content_type: str = "image/png") -> str:
        """Upload an image through Core AI's public blob credential flow and return its URL."""
        if not self.settings.core_ai_api_key:
            raise CoreAIError("not_configured", "未配置 CORE_AI_API_KEY", 503)
        if not data:
            raise CoreAIError("empty_upload", "待上传图片为空", 422)
        base = self.settings.core_ai_server_base_url.rstrip("/")
        response = self._client.get(
            f"{base}/api/blob/upload-credential",
            params={"content_type": content_type, "category": "multimodal"},
            timeout=30,
        )
        credential = self._json_or_error(response)
        upload_url = credential.get("upload_url")
        blob_url = credential.get("blob_url")
        if not isinstance(upload_url, str) or not upload_url.startswith("https://"):
            raise CoreAIError("invalid_upload_credential", "Core AI 未返回有效的图片上传地址")
        if not isinstance(blob_url, str) or not blob_url.startswith("https://"):
            raise CoreAIError("invalid_upload_credential", "Core AI 未返回有效的公网图片地址")
        try:
            upload = self._upload_client.put(
                upload_url,
                content=data,
                headers={
                    "Content-Type": content_type,
                    "x-ms-blob-type": "BlockBlob",
                    "x-ms-blob-content-type": content_type,
                },
                timeout=180,
            )
        except httpx.HTTPError as exc:
            raise CoreAIError("image_upload_failed", f"图片上传 Core AI 失败：{exc}") from exc
        if upload.status_code >= 400:
            raise CoreAIError(
                "image_upload_failed",
                f"图片上传 Core AI 失败（HTTP {upload.status_code}）",
            )
        self._validate_public_url(blob_url)
        return blob_url

    def generate_image(
        self,
        prompt: str,
        *,
        size: str,
        model: str | None = None,
        quality: str | None = None,
    ) -> bytes:
        if not prompt.strip():
            raise CoreAIError("image_prompt_required", "生图提示词不能为空", 422)
        payload = {
            "model": model or self.settings.core_ai_image_model,
            "prompt": prompt,
            "n": 1,
            "size": size,
            "quality": quality or self.settings.core_ai_image_quality,
            "output_format": "png",
        }
        result = self._post_json("/images/generations", payload)
        return self._image_bytes(result)

    def edit_image(
        self,
        prompt: str,
        references: list[Path | ImageRef],
        *,
        size: str,
        model: str | None = None,
        quality: str | None = None,
        mask: Path | None = None,
    ) -> bytes:
        if not prompt.strip():
            raise CoreAIError("image_prompt_required", "改图提示词不能为空", 422)
        if not references and mask is None:
            raise CoreAIError("image_required", "改图至少需要一张输入图片或蒙版", 422)
        payload: dict[str, Any] = {
            "model": model or self.settings.core_ai_image_model,
            "prompt": prompt,
            "n": 1,
            "size": size,
            "quality": quality or self.settings.core_ai_image_quality,
            "output_format": "png",
            "input_images": self._references_payload(references),
        }
        if mask is not None:
            payload["mask"] = {"b64Json": self._reference_data_url(mask, keep_alpha=True)}
        result = self._post_json("/images/edits", payload)
        return self._image_bytes(result)

    def chat_json_detail(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        timeout_seconds: int | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        payload = {
            "model": model or self.settings.core_ai_design_model,
            "messages": messages,
            "stream": False,
        }
        data = self._post_json(
            "/chat/completions",
            payload,
            timeout_seconds=timeout_seconds or self.settings.llm_timeout_seconds,
        )
        choices = data.get("choices")
        message = choices[0].get("message") if isinstance(choices, list) and choices else None
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            content = "".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict)
            )
        if not isinstance(content, str) or not content.strip():
            raise CoreAIError("design_empty", "设计模型没有返回内容")
        text = content.strip()
        if text.startswith("```"):
            text = text.strip("`").strip()
            if text.lower().startswith("json"):
                text = text[4:].lstrip()
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            raise CoreAIError("design_invalid_json", "设计模型没有返回 JSON 对象")
        try:
            parsed = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise CoreAIError("design_invalid_json", "设计模型返回的 JSON 无法解析") from exc
        if not isinstance(parsed, dict):
            raise CoreAIError("design_invalid_json", "设计模型返回内容不是对象")
        usage = data.get("usage")
        return parsed, usage if isinstance(usage, dict) else {}

    def chat_json(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        parsed, _ = self.chat_json_detail(messages, model=model, timeout_seconds=timeout_seconds)
        return parsed

    def _references_payload(self, references: list[Path | ImageRef]) -> list[dict[str, str]]:
        payload: list[dict[str, str]] = []
        total = 0
        for reference in references:
            if isinstance(reference, ImageRef):
                if reference.url:
                    payload.append({"url": reference.url})
                    continue
                if reference.path is None:
                    raise CoreAIError(
                        "invalid_reference",
                        "参考图没有可用的本地路径或公网地址",
                        422,
                    )
                path = reference.path
            else:
                path = reference
            # Transparency matters for logos; opaque product photos stay JPEG.
            data_url = self._reference_data_url(path)
            total += len(data_url.encode("utf-8"))
            if total > MAX_TOTAL_REFERENCE_BYTES:
                raise CoreAIError(
                    "references_too_large",
                    "参考图总大小超过网关限制，请减少商品图数量或尺寸。",
                    413,
                )
            payload.append({"b64Json": data_url})
        return payload

    def _reference_data_url(self, path: Path, *, keep_alpha: bool | None = None) -> str:
        return image_payload.reference_data_url(path, keep_alpha=keep_alpha)

    def _encode_jpeg(self, image: Image.Image) -> bytes:
        return image_payload.encode_jpeg(image)

    def _encode_png(self, image: Image.Image) -> bytes:
        return image_payload.encode_png(image)

    def _image_bytes(self, payload: dict[str, Any]) -> bytes:
        data = payload.get("data")
        item = data[0] if isinstance(data, list) and data else None
        if not isinstance(item, dict):
            raise CoreAIError("image_missing", "core-ai 返回成功但没有图片数据")
        b64_json = item.get("b64_json") or item.get("b64Json")
        if isinstance(b64_json, str) and b64_json.strip():
            value = b64_json.strip()
            if value.startswith("data:"):
                comma = value.find(",")
                value = value[comma + 1 :] if comma >= 0 else value
            try:
                return base64.b64decode(value)
            except ValueError as exc:
                raise CoreAIError("invalid_image", "core-ai 返回的 base64 图片无法解析") from exc
        url = item.get("url")
        if isinstance(url, str) and url.strip():
            return self.download_image(url.strip())
        raise CoreAIError("image_missing", "core-ai 返回成功但没有图片 URL 或 base64")

    def download_image(self, url: str) -> bytes:
        self._validate_public_url(url)
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                with self._download_client.stream("GET", url) as response:
                    if response.status_code >= 400:
                        raise CoreAIError(
                            "download_failed",
                            f"下载生图结果失败（HTTP {response.status_code}）",
                        )
                    self._validate_public_url(str(response.url))
                    content_type = response.headers.get("Content-Type", "")
                    if content_type and not content_type.lower().startswith("image/"):
                        raise CoreAIError("invalid_download", "生图结果不是图片")
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in response.iter_bytes():
                        total += len(chunk)
                        if total > self.settings.max_download_bytes:
                            raise CoreAIError("download_too_large", "生图结果超过体积限制")
                        chunks.append(chunk)
                data = b"".join(chunks)
                if not data:
                    raise CoreAIError("empty_download", "生图结果为空")
                return data
            except CoreAIError:
                raise
            except (httpx.HTTPError, OSError) as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(1.5 + attempt)
        raise CoreAIError(
            "download_failed",
            f"生图结果下载失败：{last_error}",
        )

    def _validate_public_url(self, url: str) -> None:
        validate_public_url(url)
