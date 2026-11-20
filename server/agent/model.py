import json
import time
from contextlib import aclosing

from agentscope.credential import OpenAICredential
from agentscope.model import OpenAIChatModel
from agentscope.tool import ToolChoice
from openai import BadRequestError

from ..config import Failure
from ..diagnostics import operation


def create_model(runtime):
    settings = runtime.settings
    key = settings.model_api_key.get_secret_value()
    if not settings.model_name or not (key or settings.model_base_url):
        raise Failure("模型服务尚未配置", 503)
    return BudgetedModel(
        runtime=runtime,
        # The SDK requires a nonempty key even when the configured server has no authentication.
        credential=OpenAICredential(api_key=key or "not-required", base_url=settings.model_base_url),
        model=settings.model_name,
        stream=True,
        max_retries=0,
        context_size=settings.model_context_tokens,
        parameters=BudgetedModel.Parameters(max_tokens=settings.output_tokens, parallel_tool_calls=False),
        client_kwargs={"max_retries": 0, "timeout": 60},
    )


class BudgetedModel(OpenAIChatModel):
    """Count provider attempts, including AgentScope's structured compression calls."""

    def __init__(self, runtime, **kwargs):
        self.runtime = runtime
        self.fast_query_attempted = False
        self.consecutive_corrections = 0
        super().__init__(**kwargs)

    async def count_tokens(self, messages, tools=None):
        # Measure the actual provider payload without counting SDK-only thinking blocks and metadata.
        payload = {"messages": await self.formatter.format(messages), "tools": tools or []}
        size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        return (size + 3) // 4  # SDK compression estimate only.

    def _report_effort(self, last):
        runtime = self.runtime
        if runtime.tool_needs_correction or (last and last.state == "error"):
            self.consecutive_corrections += 1
            if self.consecutive_corrections > 1 or runtime.query_effort == "high":
                return "high"
            return "medium"
        self.consecutive_corrections = 0
        if not runtime.discovered:
            return "low"
        if runtime.query_effort:
            return runtime.query_effort
        return "medium" if runtime.multiple_datasets else "none"

    async def _call_api(self, model_name, messages, tools=None, **kwargs):
        number = self.runtime.consume("model")
        self.runtime.model_progress()
        # Report turns advance by querying, publishing or asking the user through a tool.
        tool_names = {t["function"]["name"] for t in tools or []}
        results = messages[-1].get_content_blocks("tool_result") if messages else []
        last = results[-1] if results else None
        if "publish_query_report" in tool_names:
            tools = self.runtime.report_tools(tools)
            if self.runtime.settings.adaptive_reasoning:
                kwargs.setdefault("reasoning_effort", self._report_effort(last))
            elif (self.runtime.settings.fast_single_query and not self.fast_query_attempted
                    and self.runtime.task["kind"] == "generate" and self.runtime.discovered
                    and not self.runtime.multiple_datasets and not self.runtime.datasets):
                # Once the schema is known, try the single-query turn without extended reasoning.
                # A correction on the next turn uses the provider's normal reasoning settings.
                kwargs.setdefault("reasoning_effort", "none")
                self.fast_query_attempted = True
        if kwargs.get("tool_choice") is None and any(t["function"]["name"] == "request_clarification" for t in tools or []):
            kwargs["tool_choice"] = ToolChoice(mode="required")
        started = time.monotonic()
        fields = dict(call=number, model=model_name, reasoningEffort=kwargs.get("reasoning_effort", "default"))
        if last:
            fields.update(lastTool=last.name if last.name in tool_names else "unknown", lastToolState=last.state)
        with operation("模型请求", **fields) as info:
            try:
                response = await super()._call_api(model_name, messages, tools, **kwargs)
            except BadRequestError as error:
                if error.code == "context_length_exceeded":
                    raise Failure("完整会话超过模型上下文容量", 409, phase="context_limit") from None
                raise
            if not self.stream:
                if response.usage:
                    info.update(inputTokens=response.usage.input_tokens, outputTokens=response.usage.output_tokens)
                return response
            info["state"] = "已建立响应流"

        async def read_stream():
            with operation("模型响应流", call=number) as info:
                tool_ids = set()
                async with aclosing(response):
                    async for chunk in response:
                        if "firstChunkMs" not in info:
                            info["firstChunkMs"] = round((time.monotonic() - started) * 1000)
                            self.runtime.model_progress("model_stream")
                        if chunk.usage:
                            info.update(inputTokens=chunk.usage.input_tokens, outputTokens=chunk.usage.output_tokens)
                        tool_ids.update(block.id for block in chunk.content if block.type == "tool_call")
                        yield chunk
                info["toolCalls"] = len(tool_ids)

        return read_stream()
