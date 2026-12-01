import json
import time
from contextlib import aclosing

from agentscope.credential import OpenAICredential
from agentscope.message import TextBlock, UserMsg
from agentscope.model import OpenAIChatModel
from openai import BadRequestError

from ..config import Failure
from ..diagnostics import operation


def create_model(runtime, budget_scope="parent"):
    settings = runtime.settings
    key = settings.model_api_key.get_secret_value()
    if not settings.model_name or not (key or settings.model_base_url):
        raise Failure("模型服务尚未配置", 503)
    output_tokens = settings.output_tokens
    if budget_scope.startswith("review-"):
        output_tokens = max(output_tokens, 8192)
    elif budget_scope.startswith("display-"):
        output_tokens = max(output_tokens, 4096)
    return BudgetedModel(
        runtime=runtime,
        budget_scope=budget_scope,
        # The SDK requires a nonempty key even when the configured server has no authentication.
        credential=OpenAICredential(api_key=key or "not-required", base_url=settings.model_base_url),
        model=settings.model_name,
        stream=True,
        max_retries=0,
        context_size=settings.model_context_tokens,
        parameters=BudgetedModel.Parameters(
            max_tokens=output_tokens,
            parallel_tool_calls=budget_scope.startswith("plan-"),
        ),
        client_kwargs={"max_retries": 0, "timeout": 60},
    )


class BudgetedModel(OpenAIChatModel):
    """Count provider attempts, including AgentScope's structured compression calls."""

    def __init__(self, runtime, budget_scope="parent", **kwargs):
        self.runtime = runtime
        self.budget_scope = budget_scope
        self.consecutive_corrections = 0
        self.output_limit_hit = False
        self.missing_tool_call = False
        super().__init__(**kwargs)

    def request_messages(self, messages):
        compact = self._compact_query_messages(messages)
        if self.budget_scope != "parent" or not hasattr(self.runtime, "report_tools"):
            return compact
        return [
            *compact,
            UserMsg(
                name="host",
                content=(
                    f"本次任务剩余模型调用 {max(0, self.runtime.settings.model_calls - self.runtime.model_usage)} 次（包含本轮），"
                    f"工具调用 {max(0, self.runtime.settings.tool_calls - self.runtime.tool_usage)} 次。"
                    "优先完成用户要求的全部内容；复用成功数据集，独立查询合批，"
                    "优先用可用工具合并验证与发布。"
                    "为错误修正留出余量，不追加无关探索，也不要为赶次数省略用户要求。"
                ),
            ),
        ]

    def _compact_query_messages(self, messages):
        datasets = getattr(self.runtime, "datasets", {})
        if not datasets:
            return messages
        results = [block for message in messages for block in message.get_content_blocks("tool_result")]
        calls = {block.id for message in messages for block in message.get_content_blocks("tool_call")}
        summaries = {}
        for block in results[:-1]:
            if (
                block.id not in calls
                or block.state != "success"
                or block.name not in {"trial_report_sql", "explore_sql_batch"}
            ):
                continue
            output = block.output
            if not isinstance(output, str):
                if any(item.type != "text" for item in output):
                    continue
                output = "".join(item.text for item in output)
            try:
                result = json.loads(output)
            except (ValueError, TypeError):
                continue
            if not isinstance(result, dict) or "message" in result:
                continue
            items = result.get("results", [result])
            if not items or any(
                not isinstance(item, dict) or "message" in item or item.get("datasetId") not in datasets
                for item in items
            ):
                continue
            summaries[block.id] = json.dumps(
                [
                    {
                        **{key: value for key, value in item.items() if key != "nextStep"},
                        **{
                            key: datasets[item["datasetId"]][key]
                            for key in ("filters", "parameters", "timeBounds", "timeRange", "filterSources")
                            if key in datasets[item["datasetId"]]
                        },
                    }
                    for item in items
                ],
                ensure_ascii=False,
            )
        if not summaries:
            return messages
        compact = []
        for message in messages:
            content = []
            for block in message.get_content_blocks():
                if block.type == "tool_call" and block.id in summaries:
                    content.append(
                        TextBlock(
                            text="已验证查询；完整定义可用 inspect_dataset(includeDefinition=true) 读取。结果："
                            + summaries[block.id]
                        )
                    )
                elif block.type != "tool_result" or block.id not in summaries:
                    content.append(block)
            if content:
                compact.append(message.model_copy(update={"content": content}))
        return compact

    async def count_tokens(self, messages, tools=None):
        # Measure the actual provider payload without counting SDK-only thinking blocks and metadata.
        payload = {"messages": await self.formatter.format(self.request_messages(messages)), "tools": tools or []}
        size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        return (size + 3) // 4  # SDK compression estimate only.

    def _report_effort(self, last):
        runtime = self.runtime
        if runtime.tool_needs_correction or (last and last.state == "error"):
            self.consecutive_corrections += 1
            if self.consecutive_corrections > 1 or runtime.query_effort == "high":
                return "high"
            if runtime.query_retry_ready:
                return "none"
            return "medium"
        self.consecutive_corrections = 0
        if not runtime.discovered:
            return "low"
        if runtime.query_effort:
            return runtime.query_effort
        return "medium" if runtime.multiple_datasets else "none"

    async def _call_api(self, model_name, messages, tools=None, **kwargs):
        results = messages[-1].get_content_blocks("tool_result") if messages else []
        last = results[-1] if results else None
        messages = self.request_messages(messages)
        number = self.runtime.consume("model", self.budget_scope)
        self.runtime.model_progress(budget_scope=self.budget_scope)
        # Report turns advance by querying, publishing or asking the user through a tool.
        tool_names = {t["function"]["name"] for t in tools or []}
        tool_choice = kwargs.get("tool_choice")
        forced_tool = tool_choice is not None and getattr(tool_choice, "mode", None) not in (None, "auto")
        report_runtime = hasattr(self.runtime, "report_tools")
        if self.budget_scope == "parent" and report_runtime and not forced_tool:
            tools = self.runtime.report_tools(tools or [])
            tool_names = {t["function"]["name"] for t in tools}
        clipped = self.output_limit_hit and (self.missing_tool_call or last and last.state == "error")
        if clipped:
            self.parameters = self.parameters.model_copy(
                update={
                    "max_tokens": min(self.parameters.max_tokens * 2, max(self.runtime.settings.output_tokens, 8192))
                }
            )
        if clipped:
            kwargs["reasoning_effort"] = "none"
        elif self.budget_scope.startswith("display-"):
            # Keep schema/SQL exploration deep, then reserve the final turn for concise structured output.
            correcting = (
                getattr(self.runtime, "tool_corrections", {}).get(self.budget_scope, False)
                or last
                and last.state == "error"
            )
            finished_exploring = (
                not correcting
                and last
                and last.name
                in {
                    "explore_sql_batch",
                    "trial_report_sql",
                    "inspect_dataset",
                    "GenerateStructuredOutput",
                }
            )
            kwargs.setdefault("reasoning_effort", "none" if finished_exploring else "high")
        elif self.budget_scope.startswith("plan-"):
            kwargs.setdefault("reasoning_effort", "low")
        elif self.budget_scope.startswith("review-"):
            kwargs.setdefault("reasoning_effort", "medium")
        elif "read_table_details" in tool_names:
            kwargs.setdefault("reasoning_effort", "low")
        if self.budget_scope == "parent" and report_runtime:
            limit = self.runtime.settings.model_calls
            # 最后一轮没有机会在输出截断后重试，提前使用现有纠错输出上限。
            if number >= limit:
                self.parameters = self.parameters.model_copy(
                    update={"max_tokens": max(self.parameters.max_tokens, self.runtime.settings.output_tokens, 8192)}
                )
            finishing = (
                getattr(self.runtime, "exploration_goal", "")
                and self.runtime.probes
                and (
                    (self.runtime.display_reason and not self.runtime.original)
                    or number >= max(2, limit - min(8, max(1, limit // 3)))
                    or self.runtime.settings.tool_calls - self.runtime.tool_usage <= 2
                )
            )
            retry_layout = (
                self.runtime.exploration_goal
                and self.runtime.probes
                and self.output_limit_hit
                and (self.missing_tool_call or last and last.state == "error")
            )
            correcting = self.runtime.tool_needs_correction
            if clipped:
                kwargs["reasoning_effort"] = "none"
            elif correcting:
                kwargs["reasoning_effort"] = self._report_effort(last)
            elif finishing:
                kwargs["reasoning_effort"] = "none" if self.runtime.display_reason or retry_layout else "low"
            elif (
                self.runtime.exploration_goal
                and self.runtime.probes
                and (retry_layout or last and last.name == "publish_report")
            ):
                # A clipped tool call needs room for its JSON in the next response.
                kwargs["reasoning_effort"] = "none"
            else:
                kwargs.setdefault("reasoning_effort", self._report_effort(last))
        started = time.monotonic()
        report_metrics = getattr(self.runtime, "model_metrics", None)
        if report_metrics:
            report_metrics(call=number, state="waiting", startedAt=time.time(), updatedAt=time.time())
        fields = dict(
            call=number,
            model=model_name,
            reasoningEffort=kwargs.get("reasoning_effort", "default"),
            maxTokens=self.parameters.max_tokens,
        )
        if last:
            fields.update(lastTool=last.name if last.name in tool_names else "unknown", lastToolState=last.state)
        with operation("模型请求", **fields) as info:
            try:
                response = await super()._call_api(model_name, messages, tools, **kwargs)
            except BadRequestError as error:
                if report_metrics:
                    report_metrics(call=number, state="failed", updatedAt=time.time())
                if error.code == "context_length_exceeded":
                    raise Failure("完整会话超过模型上下文容量", 409, phase="context_limit") from None
                raise
            except BaseException:
                if report_metrics:
                    report_metrics(call=number, state="failed", updatedAt=time.time())
                raise
            if not self.stream:
                self.missing_tool_call = not any(block.type == "tool_call" for block in response.content)
                if response.usage:
                    info.update(inputTokens=response.usage.input_tokens, outputTokens=response.usage.output_tokens)
                    self.output_limit_hit = response.usage.output_tokens >= self.parameters.max_tokens
                    if report_metrics:
                        elapsed = max(time.monotonic() - started, 0.001)
                        report_metrics(
                            call=number,
                            state="completed",
                            inputTokens=response.usage.input_tokens,
                            outputTokens=response.usage.output_tokens,
                            tokensPerSecond=round(response.usage.output_tokens / elapsed, 1),
                            elapsedSeconds=round(elapsed, 3),
                            updatedAt=time.time(),
                        )
                elif report_metrics:
                    report_metrics(call=number, state="completed", updatedAt=time.time())
                return response
            info["state"] = "已建立响应流"

        async def read_stream():
            with operation("模型响应流", call=number) as info:
                tool_ids = set()
                first_chunk_at = None
                latest_usage = None
                try:
                    async with aclosing(response):
                        async for chunk in response:
                            if "firstChunkMs" not in info:
                                first_chunk_at = time.monotonic()
                                info["firstChunkMs"] = round((first_chunk_at - started) * 1000)
                                self.runtime.model_progress("model_stream", self.budget_scope)
                                if report_metrics:
                                    report_metrics(
                                        call=number,
                                        state="streaming",
                                        firstChunkMs=info["firstChunkMs"],
                                        updatedAt=time.time(),
                                    )
                            if chunk.usage:
                                latest_usage = chunk.usage
                                info.update(
                                    inputTokens=chunk.usage.input_tokens, outputTokens=chunk.usage.output_tokens
                                )
                                self.output_limit_hit = chunk.usage.output_tokens >= self.parameters.max_tokens
                                if report_metrics:
                                    elapsed = max(time.monotonic() - (first_chunk_at or started), 0.001)
                                    report_metrics(
                                        call=number,
                                        state="streaming",
                                        inputTokens=chunk.usage.input_tokens,
                                        outputTokens=chunk.usage.output_tokens,
                                        tokensPerSecond=round(chunk.usage.output_tokens / elapsed, 1),
                                        elapsedSeconds=round(elapsed, 3),
                                        **({"firstChunkMs": info["firstChunkMs"]} if "firstChunkMs" in info else {}),
                                        updatedAt=time.time(),
                                    )
                            tool_ids.update(block.id for block in chunk.content if block.type == "tool_call")
                            yield chunk
                except BaseException:
                    if report_metrics:
                        report_metrics(call=number, state="failed", updatedAt=time.time())
                    raise
                info["toolCalls"] = len(tool_ids)
                self.missing_tool_call = not tool_ids
                if report_metrics:
                    metrics = dict(call=number, state="completed", updatedAt=time.time())
                    if latest_usage:
                        elapsed = max(time.monotonic() - (first_chunk_at or started), 0.001)
                        metrics.update(
                            inputTokens=latest_usage.input_tokens,
                            outputTokens=latest_usage.output_tokens,
                            tokensPerSecond=round(latest_usage.output_tokens / elapsed, 1),
                            elapsedSeconds=round(elapsed, 3),
                            **({"firstChunkMs": info["firstChunkMs"]} if "firstChunkMs" in info else {}),
                        )
                    report_metrics(**metrics)

        return read_stream()
